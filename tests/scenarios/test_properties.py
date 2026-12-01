"""
Property-based scenarios: random source and destination trees, options and
topologies, checked against the oracle and the invariants of the scenario
matrix (tests/scenarios/test_matrix.py).

Names come from a small pool so that sources and destinations collide: merges,
conflicts, backup names already taken, symlinks where directories are expected,
hardlink groups spread over several directories or partly outside the source.
"""

from __future__ import annotations

import itertools
import os

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from .model import T_NEW, T_NEWER, T_OLD, Dir, Fifo, File, Symlink, ancestors
from .oracle import Options
from .test_matrix import OPTION_SETS, problems_of_run

NAMES = ("a", "a~", "b", "sub")
SYMLINK_TARGETS = ("a", "sub", "nowhere", "../a")
GROUPS = ("g1", "g2")
MTIMES = st.sampled_from((T_OLD, T_NEW, T_NEWER))
FILE_MODES = st.sampled_from((0o600, 0o644, 0o755))
DIR_MODES = st.sampled_from((0o700, 0o750, 0o755))
EXAMPLES = int(os.environ.get("SMARTMOVE_PROPERTY_EXAMPLES", "150"))

RULES = (
    "OPER-01",
    "ENTRY-01",
    "ENTRY-02",
    "ENTRY-05",
    "ENTRY-06",
    "CONFL-01",
    "CONFL-02",
    "CONFL-03",
    "CONFL-04",
    "CONFL-05",
    "CONFL-06",
    "CONFL-07",
    "CONFL-08",
    "LINK-02",
    "LINK-03",
    "LINK-04",
    "SAFE-06",
    "SAFE-07",
    "SAFE-08",
    "DRY-01",
    "DRY-02",
    "DRY-03",
    "EXIT-01",
    "EXIT-02",
)


@st.composite
def _node(draw, rel, origin, groups):
    kind = draw(st.sampled_from(("file", "file", "dir", "symlink", "fifo")))
    if kind == "dir":
        return Dir(mode=draw(DIR_MODES), mtime=draw(MTIMES))
    if kind == "symlink":
        return Symlink(draw(st.sampled_from(SYMLINK_TARGETS)))
    if kind == "fifo":
        return Fifo()
    group = draw(st.sampled_from((None, None, *groups)))
    if group is not None:  # one inode: same content and metadata
        return File(f"{origin}:{group}", group=group)
    return File(f"{origin}:{rel}", mode=draw(FILE_MODES), mtime=draw(MTIMES))


@st.composite
def _tree(draw, top, origin, groups=()):
    """Random entries under `top` (a directory node)"""
    tree = {"tree": top}
    paths = draw(
        st.lists(st.lists(st.sampled_from(NAMES), min_size=1, max_size=3), max_size=8)
    )
    for parts in paths:
        rel = "/".join(("tree", *parts))
        if rel in tree or any(
            a in tree and not isinstance(tree[a], Dir) for a in ancestors(rel)
        ):
            continue
        for directory in ancestors(rel):
            if directory not in tree:
                tree[directory] = Dir(mode=draw(DIR_MODES), mtime=draw(MTIMES))
        tree[rel] = draw(_node(rel, origin, groups))
    return tree


@st.composite
def source_trees(draw):
    tree = draw(_tree(Dir(mode=draw(DIR_MODES), mtime=draw(MTIMES)), "src", GROUPS))
    grouped = {n.group for n in tree.values() if isinstance(n, File) and n.group}
    if grouped and draw(st.booleans()):  # LINK-04: a link outside the source
        group = sorted(grouped)[0]
        tree["outside"] = File(f"src:{group}", group=group)
    return tree


@st.composite
def _clash(draw, rel):
    """What the destination holds at a source path"""
    kind = draw(st.sampled_from(("file", "file", "dir", "symlink")))
    if kind == "dir":
        return Dir(mode=draw(DIR_MODES), mtime=draw(MTIMES))
    if kind == "symlink":
        return Symlink(draw(st.sampled_from(SYMLINK_TARGETS)))
    return File(f"dst:{rel}", mode=draw(FILE_MODES), mtime=draw(MTIMES))


@st.composite
def destination_trees(draw, src_tree):
    """Mostly the source's own paths, holding other entries or backup names"""
    top = draw(st.sampled_from(("absent", "dir", "dir", "dir", "file")))
    if top == "absent":
        return {}
    if top == "file":
        return {"tree": File("dst:tree", mtime=draw(MTIMES))}
    tree = {"tree": Dir(mode=draw(DIR_MODES), mtime=draw(MTIMES))}
    inside = sorted(
        (p for p in src_tree if p.startswith("tree/")), key=lambda p: p.count("/")
    )
    for rel in inside:
        if any(a in tree and not isinstance(tree[a], Dir) for a in ancestors(rel)):
            continue
        for directory in ancestors(rel):
            tree.setdefault(directory, Dir())
        choice = draw(st.sampled_from(("none", "same", "clash", "backup-taken")))
        if choice == "same" and isinstance(src_tree[rel], Dir):
            tree[rel] = Dir(mode=draw(DIR_MODES), mtime=draw(MTIMES))
        elif choice == "same" or choice == "clash":
            tree[rel] = draw(_clash(rel))
        elif choice == "backup-taken":
            tree[rel] = File(f"dst:{rel}", mtime=draw(MTIMES))
            tree[rel + "~"] = draw(_clash(rel + "~"))
    return tree


options = st.builds(
    lambda opts, dry: Options(**{**opts.__dict__, "dry_run": dry}),
    st.sampled_from(OPTION_SETS),
    st.booleans(),
)


@pytest.fixture
def base_pairs(request, tmp_path):
    """A fresh (source base, destination base) pair for every example"""
    if request.param == "cross-fs":
        src_root, dst_root = request.getfixturevalue("cross_fs")
    else:
        src_root, dst_root = tmp_path / "src", tmp_path / "dst"
    counter = itertools.count()

    def fresh():
        n = next(counter)
        pair = src_root / f"example-{n}", dst_root / f"example-{n}"
        for base in pair:
            base.mkdir(parents=True)
        return pair

    return fresh


@pytest.mark.spec(*RULES)
@pytest.mark.parametrize("base_pairs", ["same-fs", "cross-fs"], indirect=True)
@settings(
    max_examples=EXAMPLES,
    deadline=None,
    database=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow],
)
@given(data=st.data(), src_tree=source_trees(), opts=options)
def test_random_trees_match_the_oracle(
    base_pairs, request, data, src_tree, opts, monkeypatch
):
    dst_tree = data.draw(destination_trees(src_tree), label="dst_tree")
    same_fs = request.node.callspec.params["base_pairs"] == "same-fs"
    problems = problems_of_run(
        base_pairs(), "tree", src_tree, dst_tree, opts, same_fs, "into-dir", monkeypatch
    )
    assert not problems, "\n".join(problems)
