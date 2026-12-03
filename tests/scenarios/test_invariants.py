"""
Property-based runs checked against invariants instead of the oracle, where the
oracle does not reach: several sources sharing names and hardlinks, a FAT
destination, destinations behind or holding a mount.

Each example builds the trees, runs a dry run and then the real run, and checks:
- the dry run changes nothing and reports what the real run does (DRY-02);
- no content of the source is lost, nor of the destination unless replaced
  without a backup (SAFE-06);
- no temporary file remains (SAFE-07);
- the links of a hardlink group that reach the destination are still one inode
  (LINK-02), where the destination can hold hardlinks;
- the exit status matches the report (EXIT-01, EXIT-02, EXIT-03).
"""

from __future__ import annotations

import itertools
import os
import shutil
import subprocess
import uuid

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from .model import Dir, Fifo, File, Symlink, ancestors, build, snapshot
from .test_matrix import OPTION_SETS, run_smv
from .test_properties import EXAMPLES, NAMES, _tree, destination_trees

RULES = (
    "OPER-01",
    "LINK-02",
    "LINK-06",
    "CONFL-09",
    "SAFE-06",
    "SAFE-07",
    "DRY-02",
    "EXIT-01",
    "EXIT-02",
    "EXIT-03",
)
SETTINGS = settings(
    max_examples=EXAMPLES,
    deadline=None,
    database=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow],
)
# a dry run assumes "yes" (DRY-01): only these answers keep both runs alike
ALIKE = [o for o in OPTION_SETS if o.interactive in (None, "y")]
COUNTERS = (
    "exit_code",
    "entries_moved",
    "backups_created",
    "reflinked_files",
    "hardlink_groups",
    "directories_created",
    "method",
)


def _rooted(tree, top):
    """The same tree with 'tree' renamed to `top`"""
    return {top + rel[len("tree") :]: node for rel, node in tree.items()}


@st.composite
def several_sources(draw):
    """2-3 sources, some with one name, linked to each other (LINK-06)"""
    names = draw(
        st.lists(st.sampled_from(("tree", "tree", "other")), min_size=2, max_size=3)
    )
    src, tops, trees = {}, [], []
    for n, name in enumerate(names):
        top = f"p{n}/{name}"
        tree = draw(_tree(Dir(), f"s{n}", ("g1", "g2")))
        src[f"p{n}"] = Dir()
        src.update(_rooted(tree, top))
        tops.append(top)
        trees.append(tree)
    return src, tops, trees[0]


def _counters(report):
    values = {name: getattr(report, name) for name in COUNTERS}
    values["skipped"] = len(report.skipped)
    values["failed"] = len(report.failed)
    values["up_to_date"] = len(report.up_to_date)
    return values


def _contents(snap):
    return [entry[1] for entry in snap.values() if entry[0] == "file"]


def _run(argv, stdin, monkeypatch):
    try:
        return run_smv(argv, stdin, monkeypatch)
    except SystemExit as e:  # refused before anything moved (OPER-06)
        return e


def invariant_problems(src_base, dst_base, argv, opts, monkeypatch, links=True):
    """Dry run, then real run, of `smv OPTS ARGV`; what breaks an invariant"""
    problems = []
    before_src, before_dst = snapshot(src_base), snapshot(dst_base)
    common = [*opts.argv, "-q", "--no-progress"]
    dry = _run([*common, "--dry-run", *argv], opts.stdin, monkeypatch)
    if (snapshot(src_base), snapshot(dst_base)) != (before_src, before_dst):
        problems.append("INVARIANT dry run changed the filesystem")
    real = _run([*common, *argv], opts.stdin, monkeypatch)
    after_src, after_dst = snapshot(src_base), snapshot(dst_base)

    if isinstance(dry, SystemExit) or isinstance(real, SystemExit):
        if not (isinstance(dry, SystemExit) and isinstance(real, SystemExit)):
            problems.append(f"only one run refused: dry {dry!r}, real {real!r}")
        if (after_src, after_dst) != (before_src, before_dst):
            problems.append("INVARIANT a refused run changed the filesystem")
        return problems

    expected, actual = _counters(dry), _counters(real)
    problems += [
        f"DRY-02 {name}: dry run {expected[name]}, real run {actual[name]}"
        for name in expected
        if expected[name] != actual[name]
    ]
    after = _contents(after_src) + _contents(after_dst)
    for content in _contents(before_src):
        if content not in after:
            problems.append(f"INVARIANT data lost: source content {content!r}")
    replaces = not opts.backup and (
        opts.force or opts.update or opts.interactive == "y"
    )
    if not replaces:
        for content in _contents(before_dst):
            if content not in after:
                problems.append(f"INVARIANT data lost: destination {content!r}")
    for rel in [*after_src, *after_dst]:
        if ".smartmove" in rel:
            problems.append(f"INVARIANT temporary file left: {rel!r}")
    if links:
        problems += _split_groups(before_src, dst_base)
    if real.skipped and real.exit_code == 0:
        problems.append("INVARIANT skipped entries but exit status 0")
    if real.failed and real.exit_code != 1:
        problems.append(f"INVARIANT failures but exit status {real.exit_code}")
    return problems


def _split_groups(before_src, dst_base):
    """Contents of a source hardlink group found under more than one inode"""
    grouped = {
        entry[1] for entry in before_src.values() if entry[0] == "file" and entry[4]
    }
    inodes = {}
    for dirpath, _dirs, files in os.walk(dst_base):
        for name in files:
            path = os.path.join(dirpath, name)
            st_ = os.lstat(path)
            if os.path.isfile(path) and not os.path.islink(path):
                with open(path) as f:
                    content = f.read()
                if content in grouped:
                    inodes.setdefault(content, set()).add((st_.st_dev, st_.st_ino))
    return [
        f"INVARIANT hardlink group {content!r} split into {len(found)} inodes"
        for content, found in sorted(inodes.items())
        if len(found) > 1
    ]


@pytest.fixture
def fresh_pairs(request, tmp_path):
    """fresh(): a new (source base, destination base) for every example"""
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


# --- several sources ----------------------------------------------------------


@pytest.mark.spec(*RULES)
@pytest.mark.parametrize("fresh_pairs", ["same-fs", "cross-fs"], indirect=True)
@SETTINGS
@given(data=st.data(), sources=several_sources(), opts=st.sampled_from(ALIKE))
def test_several_sources_keep_the_invariants(
    fresh_pairs, data, sources, opts, monkeypatch
):
    src_tree, tops, first = sources
    dst_tree = data.draw(destination_trees(first), label="dst_tree")
    src_base, dst_base = fresh_pairs()
    build(src_base, src_tree)
    build(dst_base, _rooted(dst_tree, os.path.basename(tops[0])))

    argv = [*(str(src_base / top) for top in tops), f"{dst_base}/"]
    problems = invariant_problems(src_base, dst_base, argv, opts, monkeypatch)
    assert not problems, "\n".join(problems)


# --- a FAT destination (root) --------------------------------------------------


@st.composite
def plain_trees(draw, origin, special):
    """Files and directories; with `special` also hardlinks, symlinks, FIFOs"""
    kinds = ("file", "file", "dir", *(("linked", "symlink", "fifo") if special else ()))
    tree = {"tree": Dir()}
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
            tree.setdefault(directory, Dir())
        kind = draw(st.sampled_from(kinds))
        if kind == "dir":
            tree[rel] = Dir()
        elif kind == "linked":
            tree[rel] = File(f"{origin}:g1", group="g1")
        elif kind == "symlink":
            tree[rel] = Symlink("a")
        elif kind == "fifo":
            tree[rel] = Fifo()
        else:
            tree[rel] = File(f"{origin}:{rel}")
    return tree


@st.composite
def plain_destinations(draw, src_tree):
    """Files and directories at the source's paths, or backup names taken"""
    if draw(st.booleans()):
        return {}
    tree = {"tree": Dir()}
    for rel in sorted((p for p in src_tree if p != "tree"), key=lambda p: p.count("/")):
        if any(a in tree and not isinstance(tree[a], Dir) for a in ancestors(rel)):
            continue
        for directory in ancestors(rel):
            tree.setdefault(directory, Dir())
        choice = draw(st.sampled_from(("none", "file", "dir", "backup-taken")))
        if choice == "dir":
            tree[rel] = Dir()
        elif choice in ("file", "backup-taken"):
            tree[rel] = File(f"dst:{rel}")
        if choice == "backup-taken":
            tree[rel + "~"] = File(f"dst:{rel}~")
    return tree


def build_plain(root, tree):
    """Like model.build, without modes and times (FAT has neither)"""
    root.mkdir(parents=True, exist_ok=True)
    for rel in sorted(tree, key=lambda p: (p.count("/"), p)):
        node = tree[rel]
        if isinstance(node, Dir):
            (root / rel).mkdir()
        else:
            (root / rel).write_text(node.content)


@pytest.fixture
def on_fat(loopfs, tmp_path):
    """fresh(): a source on the test filesystem, a destination on FAT"""
    fat = loopfs.mount(tmp_path / "fat", size_mb=64, fstype="vfat")
    counter, made = itertools.count(), []

    def fresh():
        for base in made:
            shutil.rmtree(base, ignore_errors=True)
        n = next(counter)
        made[:] = [tmp_path / "src" / f"example-{n}", fat / f"example-{n}"]
        for base in made:
            base.mkdir(parents=True)
        return tuple(made)

    return fresh


@pytest.mark.spec(*RULES, "ENTRY-07")
@pytest.mark.parametrize("special", [False, True], ids=["files", "special"])
@SETTINGS
@given(data=st.data(), opts=st.sampled_from(ALIKE))
def test_a_fat_destination_keeps_the_invariants(
    on_fat, special, data, opts, monkeypatch
):
    src_tree = data.draw(plain_trees("src", special), label="src_tree")
    dst_tree = data.draw(plain_destinations(src_tree), label="dst_tree")
    src_base, dst_base = on_fat()
    build(src_base, src_tree)
    build_plain(dst_base, dst_tree)

    argv = [str(src_base / "tree"), f"{dst_base}/"]
    problems = invariant_problems(
        src_base, dst_base, argv, opts, monkeypatch, links=False
    )
    if special:  # what FAT cannot hold fails at run time only (ENTRY-07)
        problems = [p for p in problems if not p.startswith("DRY-02")]
    assert not problems, "\n".join(problems)


# --- destinations behind or holding a bind mount (root) ------------------------


def _bind(path):
    subprocess.run(["mount", "--bind", str(path), str(path)], check=True)


def _unbind(path):
    subprocess.run(["umount", "-l", str(path)], capture_output=True)


@pytest.mark.spec(*RULES, "METHOD-03")
@pytest.mark.parametrize("where", ["behind", "holding"])
@SETTINGS
@given(data=st.data(), opts=st.sampled_from(ALIKE))
def test_bind_mounts_in_the_destination_keep_the_invariants(
    loopfs, tmp_path, where, data, opts, monkeypatch
):
    src_tree = data.draw(_tree(Dir(), "src", ("g1", "g2")), label="src_tree")
    dst_tree = data.draw(destination_trees(src_tree), label="dst_tree")
    example = tmp_path / uuid.uuid4().hex
    src_base, dst_base = example / "src", example / "dst"
    build(src_base, src_tree)
    build(dst_base, dst_tree)
    if where == "behind":
        points = [dst_base]
    else:
        dirs = sorted(p for p, n in dst_tree.items() if isinstance(n, Dir))
        chosen = (
            data.draw(st.sets(st.sampled_from(dirs)), label="binds") if dirs else ()
        )
        points = [dst_base / p for p in sorted(chosen, key=lambda p: p.count("/"))]
    for point in points:
        _bind(point)
    try:
        argv = [str(src_base / "tree"), f"{dst_base}/"]
        # links copied by separate parts of a merge are separate files, with
        # an outside-links warning (METHOD-03): only "behind" keeps the groups
        problems = invariant_problems(
            src_base, dst_base, argv, opts, monkeypatch, links=where == "behind"
        )
    finally:
        for point in reversed(points):
            _unbind(point)
        shutil.rmtree(example, ignore_errors=True)
    assert not problems, "\n".join(problems)


# --- btrfs, xfs, subvolumes, mergerfs, NFS (root) ------------------------------

TOPOLOGY_NAMES = [
    "btrfs-to-xfs",
    "xfs-to-btrfs",
    "btrfs-subvolumes",
    "to-mergerfs",
    "from-mergerfs",
    "to-nfs",
    "from-nfs",
]


@pytest.fixture
def on_topology(request, topologies, tmp_path):
    """fresh(): a new (source base, destination base) on the topology"""
    src_root, dst_root = topologies.make(request.param, tmp_path / "fs")
    counter = itertools.count()

    def fresh():
        n = next(counter)
        pair = src_root / f"example-{n}", dst_root / f"example-{n}"
        for base in pair:
            base.mkdir()
        return pair

    return fresh


@pytest.mark.spec(*RULES)
@pytest.mark.parametrize("on_topology", TOPOLOGY_NAMES, indirect=True)
@SETTINGS
@given(data=st.data(), opts=st.sampled_from(ALIKE))
def test_other_filesystems_keep_the_invariants(on_topology, data, opts, monkeypatch):
    src_tree = data.draw(_tree(Dir(), "src", ("g1", "g2")), label="src_tree")
    dst_tree = data.draw(destination_trees(src_tree), label="dst_tree")
    src_base, dst_base = on_topology()
    build(src_base, src_tree)
    build(dst_base, dst_tree)

    argv = [str(src_base / "tree"), f"{dst_base}/"]
    problems = invariant_problems(src_base, dst_base, argv, opts, monkeypatch)
    try:
        assert not problems, "\n".join(problems)
    finally:
        for base in (src_base, dst_base):
            shutil.rmtree(base, ignore_errors=True)


@pytest.mark.spec("LINK-08", "SAFE-06", "DRY-02")
@pytest.mark.parametrize("on_topology", ["xfs-to-btrfs", "btrfs-to-xfs"], indirect=True)
@SETTINGS
@given(data=st.data(), opts=st.sampled_from(ALIKE))
def test_reflinks_keep_the_invariants(on_topology, data, opts, monkeypatch):
    """--reflink: groups become clones, so only the link check is left out"""
    src_tree = data.draw(_tree(Dir(), "src", ("g1", "g2")), label="src_tree")
    dst_tree = data.draw(destination_trees(src_tree), label="dst_tree")
    src_base, dst_base = on_topology()
    build(src_base, src_tree)
    build(dst_base, dst_tree)

    argv = ["--reflink", str(src_base / "tree"), f"{dst_base}/"]
    problems = invariant_problems(
        src_base, dst_base, argv, opts, monkeypatch, links=False
    )
    try:
        assert not problems, "\n".join(problems)
    finally:
        for base in (src_base, dst_base):
            shutil.rmtree(base, ignore_errors=True)
