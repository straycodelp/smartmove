"""
Scenario matrix: every documented option against every documented destination
state, for every entry type, on the same filesystem and across filesystems.

Each case builds real trees, runs `smv SOURCE DEST_DIR` in-process and checks:
1. the complete resulting trees (every entry: type, content, mode, mtime,
   hardlinks) against the oracle (tests/scenarios/oracle.py);
2. exit status and report counters against the oracle;
3. invariants that do not depend on the oracle (no data lost, no temporary
   files, dry run changes nothing).
"""

from __future__ import annotations

import io
import itertools
import os
import sys

import pytest

from smartmove import cli

from .model import (
    T_NEWER,
    T_OLD,
    Dir,
    Fifo,
    File,
    Symlink,
    build,
    differences,
    expected_snapshot,
    snapshot,
)
from .oracle import Options, Oracle

SENTINEL = {"sentinel.txt": File("must never change", mtime=T_OLD)}

DIRECTORY_SOURCE = {
    "tree": Dir(mode=0o751),
    "tree/a.txt": File("a"),
    "tree/secret": File("s", mode=0o600),
    "tree/setuid": File("x", mode=0o4755),
    "tree/empty": Dir(mode=0o700),
    "tree/sub": Dir(mode=0o750, mtime=T_OLD),
    "tree/sub/b.txt": File("b", mtime=T_OLD),
    "tree/h1": File("h", group="h"),
    "tree/sub/h2": File("h", group="h"),
    "tree/link": Symlink("a.txt"),
    "tree/broken": Symlink("nowhere"),
    "tree/dirlink": Symlink("sub"),
    "tree/pipe": Fifo(),
    "tree/line\nbreak": File("w"),
}

DIRECTORY_DESTINATIONS = {
    "absent": {},
    "empty-dir": {"tree": Dir(mode=0o700)},
    "older-file": {"tree": Dir(), "tree/a.txt": File("old a", mtime=T_OLD)},
    "newer-file": {"tree": Dir(), "tree/a.txt": File("newer a", mtime=T_NEWER)},
    "hardlink-member": {
        "tree": Dir(),
        "tree/sub": Dir(),
        "tree/sub/h2": File("old h2", mtime=T_OLD),
    },
    "file-for-symlink": {"tree": Dir(), "tree/link": File("old", mtime=T_OLD)},
    "dir-for-file": {"tree": Dir(), "tree/a.txt": Dir(), "tree/a.txt/k": File("k")},
    "file-for-dir": {"tree": Dir(), "tree/sub": File("i am a file")},
    "backup-name-is-dir": {
        "tree": Dir(),
        "tree/a.txt": File("old a", mtime=T_OLD),
        "tree/a.txt~": Dir(),
    },
    "backup-name-is-file": {
        "tree": Dir(),
        "tree/a.txt": File("old a", mtime=T_OLD),
        "tree/a.txt~": File("older backup", mtime=T_OLD),
    },
    "target-is-file": {"tree": File("tree is a file")},
}

FILE_SOURCE = {"f.txt": File("f", mode=0o640)}
FILE_DESTINATIONS = {
    "absent": {},
    "older-file": {"f.txt": File("old f", mtime=T_OLD)},
    "newer-file": {"f.txt": File("newer f", mtime=T_NEWER)},
    "dir-for-file": {"f.txt": Dir(), "f.txt/k": File("k")},
    "backup-name-is-dir": {"f.txt": File("old f", mtime=T_OLD), "f.txt~": Dir()},
}

SYMLINK_SOURCE = {"lnk": Symlink("some/target")}
SYMLINK_DESTINATIONS = {
    "absent": {},
    "older-file": {"lnk": File("old", mtime=T_OLD)},
}

# A tree whose hardlink group also has a link outside the source (LINK-04)
OUTSIDE_LINK_SOURCE = {
    "tree": Dir(),
    "tree/sub": Dir(mode=0o750),
    "tree/o1": File("o", group="o"),
    "tree/sub/o2": File("o", group="o"),
    "outside": File("o", group="o"),
    "tree/plain": File("p"),
}
OUTSIDE_LINK_DESTINATIONS = {
    "absent": {},
    "empty-dir": {"tree": Dir(mode=0o700)},
}

SOURCES = {
    "dir": ("tree", DIRECTORY_SOURCE, DIRECTORY_DESTINATIONS),
    "outside-link": ("tree", OUTSIDE_LINK_SOURCE, OUTSIDE_LINK_DESTINATIONS),
    "file": ("f.txt", FILE_SOURCE, FILE_DESTINATIONS),
    "symlink": ("lnk", SYMLINK_SOURCE, SYMLINK_DESTINATIONS),
}

OPTION_SETS = [
    Options(),
    Options(force=True),
    Options(backup=True),
    Options(backup=True, suffix=".bak"),
    Options(update=True),
    Options(update=True, backup=True),
    Options(interactive="y"),
    Options(interactive="n"),
    Options(interactive=""),
    Options(force=True, verify=True),
]


# Rules of docs/SPEC.md each part of a case exercises (see test_spec_coverage)
ALWAYS_RULES = ("OPER-01", "ENTRY-05", "SAFE-06", "SAFE-07", "SAFE-08", "EXIT-01")
TOPOLOGY_RULES = {
    "same-fs": ("METHOD-01", "META-06", "LINK-03"),
    "cross-fs": ("METHOD-02", "META-01", "META-02", "META-03", "LINK-02", "SAFE-03"),
}
SOURCE_RULES = {
    "dir": ("ENTRY-01", "ENTRY-02", "ENTRY-06", "OPER-05"),
    "file": ("ENTRY-01",),
    "symlink": ("ENTRY-01", "OPER-05"),
    "outside-link": ("LINK-04", "LINK-02", "LINK-03"),
}

# How the command is written. "into-dir": smv SRC DSTDIR; "T": smv -T SRC
# DSTDIR/NAME; "p": smv -p SRC DSTDIR/new/deep/ (parents created).
FORM_RULES = {"into-dir": (), "T": ("OPER-03",), "p": ("OPER-04",)}
FORM_CASES = {  # extra forms only for these destination states and options
    "T": (("absent", "empty-dir", "older-file"), (0, 1, 2)),
    "p": (("absent",), (0, 1)),
}
DESTINATION_RULES = {
    "empty-dir": ("CONFL-02",),
    "older-file": ("CONFL-02", "CONFL-03"),
    "newer-file": ("CONFL-02", "CONFL-03"),
    "hardlink-member": ("CONFL-02", "CONFL-03"),
    "file-for-symlink": ("CONFL-02", "CONFL-03"),
    "dir-for-file": ("CONFL-01", "EXIT-02"),
    "file-for-dir": ("CONFL-01", "EXIT-02"),
    "backup-name-is-dir": ("CONFL-05",),
    "backup-name-is-file": ("CONFL-05",),
    "target-is-file": ("CONFL-01", "EXIT-02"),
}


def _option_rules(opts, topology):
    rules = ["CONFL-03"] if not (opts.force or opts.backup or opts.update) else []
    rules += ["CONFL-04"] if opts.force else []
    rules += ["CONFL-05"] if opts.backup else []
    rules += ["CONFL-06"] if opts.update else []
    rules += ["CONFL-08"] if sum([opts.force, opts.backup, opts.update]) > 1 else []
    rules += ["CONFL-07"] if opts.interactive is not None else []
    if opts.verify:
        rules.append("VERIFY-02" if topology == "same-fs" else "VERIFY-01")
    if opts.dry_run:
        rules += ["DRY-01", "DRY-02"]
        rules += ["DRY-03"] if opts.interactive is not None else []
    return rules


def _combinations():
    for topology, (kind, (name, tree, destinations)) in itertools.product(
        ("same-fs", "cross-fs"), SOURCES.items()
    ):
        for dest_name, (index, opts), dry in itertools.product(
            destinations, enumerate(OPTION_SETS), (False, True)
        ):
            yield topology, kind, name, tree, destinations, dest_name, index, opts, dry
            if kind != "dir":
                continue
            for form, (dests, option_indexes) in FORM_CASES.items():
                if dest_name in dests and index in option_indexes:
                    yield (
                        topology,
                        kind,
                        name,
                        tree,
                        destinations,
                        dest_name,
                        index,
                        opts,
                        dry,
                        form,
                    )


def _cases():
    for combo in _combinations():
        topology, kind, name, tree, destinations, dest_name, _i, opts, dry = combo[:9]
        form = combo[9] if len(combo) > 9 else "into-dir"
        opts = Options(**{**opts.__dict__, "dry_run": dry})
        case_id = f"{topology}-{kind}-{dest_name}-{opts.label}"
        if form != "into-dir":
            case_id += f"-form={form}"
        rules = {
            *ALWAYS_RULES,
            *TOPOLOGY_RULES[topology],
            *SOURCE_RULES[kind],
            *DESTINATION_RULES.get(dest_name, ()),
            *_option_rules(opts, topology),
            *FORM_RULES[form],
        }
        yield pytest.param(
            topology,
            name,
            tree,
            destinations[dest_name],
            opts,
            form,
            id=case_id,
            marks=pytest.mark.spec(*sorted(rules)),
        )


@pytest.fixture
def bases(request, tmp_path):
    topology = request.node.callspec.params["topology"]
    if topology == "cross-fs":
        return request.getfixturevalue("cross_fs")
    src, dst = tmp_path / "src-base", tmp_path / "dst-base"
    src.mkdir()
    dst.mkdir()
    return src, dst


def run_smv(argv, stdin_text, monkeypatch):
    monkeypatch.setattr(sys, "stdin", io.StringIO(stdin_text))
    parser = cli.build_parser()
    args = parser.parse_args(argv)
    cli.configure_logging(args, parser)
    report, _document = cli.run_all(args)
    return report


def _file_contents(tree_snapshot):
    return [entry[1] for entry in tree_snapshot.values() if entry[0] == "file"]


@pytest.mark.parametrize(
    "topology, source, src_tree, dst_tree, opts, form", list(_cases())
)
def test_scenario(topology, source, src_tree, dst_tree, opts, form, bases, monkeypatch):
    src_base, dst_base = bases
    same_fs = topology == "same-fs"
    if same_fs:
        assert os.stat(src_base).st_dev == os.stat(dst_base).st_dev
    else:
        assert os.stat(src_base).st_dev != os.stat(dst_base).st_dev
    problems = problems_of_run(
        bases, source, src_tree, dst_tree, opts, same_fs, form, monkeypatch
    )
    assert not problems, "\n".join(problems)


def problems_of_run(
    bases, source, src_tree, dst_tree, opts, same_fs, form, monkeypatch
):
    """Build both trees, run smv and compare everything with the oracle"""
    src_base, dst_base = bases
    src_full = {**SENTINEL, **src_tree}
    dst_full = {**SENTINEL, **dst_tree}
    build(src_base, src_full)
    build(dst_base, dst_full)
    before_src, before_dst = snapshot(src_base), snapshot(dst_base)

    common = [*opts.argv, "-q", "--no-progress"]
    target = None
    if form == "T":
        argv = [*common, "-T", str(src_base / source), str(dst_base / source)]
    elif form == "p":
        target = f"new/deep/{source}"
        argv = [*common, "-p", str(src_base / source), str(dst_base / "new/deep") + "/"]
        if not opts.dry_run:  # -p creates them with the default mode (OPER-04)
            dst_full = {**dst_full, "new": Dir(None, None), "new/deep": Dir(None, None)}
    else:
        argv = [*common, str(src_base / source), str(dst_base)]
    report = run_smv(argv, opts.stdin, monkeypatch)

    after_src, after_dst = snapshot(src_base), snapshot(dst_base)
    expected = Oracle(src_full, dst_full, source, opts, same_fs, target=target).run()

    # 1. complete trees
    problems = differences(
        expected_snapshot(expected.src, expected.dst, same_fs), after_src
    )
    problems += differences(
        expected_snapshot(expected.dst, expected.src, same_fs), after_dst
    )
    # 2. exit status and counters
    counters = {
        "exit_code": (expected.exit_code, report.exit_code),
        "entries_moved": (expected.entries_moved, report.entries_moved),
        "skipped": (expected.skipped, len(report.skipped)),
        "up_to_date": (expected.up_to_date, len(report.up_to_date)),
        "backups_created": (expected.backups, report.backups_created),
        "hardlink_groups": (expected.hardlink_groups, report.hardlink_groups),
        "outside_links": (expected.outside_links, len(report.outside_links)),
        "failed": (0, len(report.failed)),
    }
    problems += [
        f"counter {name}: expected {exp}, got {act}"
        for name, (exp, act) in counters.items()
        if exp != act
    ]
    # 3. invariants independent of the oracle
    after_contents = _file_contents(after_src) + _file_contents(after_dst)
    for content in _file_contents(before_src):
        if content not in after_contents:
            problems.append(f"INVARIANT data lost: source content {content!r}")
    replaces_without_backup = not opts.backup and (
        opts.force or opts.update or opts.interactive == "y"
    )
    if not replaces_without_backup:
        for content in _file_contents(before_dst):
            if content not in after_contents:
                problems.append(f"INVARIANT data lost: destination {content!r}")
    for rel in list(after_src) + list(after_dst):
        if ".smartmove" in rel:
            problems.append(f"INVARIANT temporary file left: {rel!r}")
    if opts.dry_run and (after_src != before_src or after_dst != before_dst):
        problems.append("INVARIANT dry run changed the filesystem")
    if report.skipped and report.exit_code == 0:
        problems.append("INVARIANT skipped entries but exit status 0")
    return problems
