"""
Real filesystems other than ext4 and tmpfs (root only, loop devices).

- POSIX filesystems (ext4, btrfs, xfs) in mixed pairs: scenarios of the matrix
  with the full oracle comparison (every entry, counters, exit status).
- vfat and NTFS (ntfs-3g) cannot hold symlinks, FIFOs or POSIX modes, so the
  POSIX oracle does not apply; checked instead: no data lost, nothing reported
  as moved that is still at the source, exit status 0 only if everything moved.

Missing mkfs tools skip the tests, or fail them with SMARTMOVE_REQUIRE_FILESYSTEMS=1.
"""

from __future__ import annotations

import itertools
import os
import shutil
import subprocess
import uuid
from pathlib import Path

import pytest
from conftest import LoopFilesystems
from scenarios.model import (
    Dir,
    File,
    build,
    differences,
    expected_snapshot,
    snapshot,
)
from scenarios.oracle import Options, Oracle
from scenarios.test_matrix import (
    DIRECTORY_DESTINATIONS,
    DIRECTORY_SOURCE,
    SENTINEL,
    run_smv,
)

from smartmove.core.ledger import (
    CREATED_IN_THIS_RUN,
    SAME_NAME_THERE,
    RunLedger,
)
from smartmove.core.mover import FileMover

pytestmark = pytest.mark.skipif(os.geteuid() != 0, reason="loop devices need root")

POSIX_PAIRS = [("btrfs", "xfs"), ("xfs", "btrfs"), ("ext4", "btrfs"), ("btrfs", "ext4")]
NON_POSIX_PAIRS = [
    ("ext4", "vfat"),
    ("ext4", "ntfs"),
    ("vfat", "ext4"),
    ("ntfs", "ext4"),
]
DESTINATIONS = [
    "absent",
    "older-file",
    "hardlink-member",
    "backup-name-is-file",
    "dir-for-file",
]
OPTIONS = [Options(), Options(force=True), Options(backup=True), Options(update=True)]


def _tools_available(*fstypes):
    tools = {
        "ext4": "mkfs.ext4",
        "btrfs": "mkfs.btrfs",
        "xfs": "mkfs.xfs",
        "vfat": "mkfs.vfat",
        "ntfs": "ntfs-3g",
    }
    return all(shutil.which(tools[f]) for f in fstypes)


@pytest.fixture(scope="module")
def mounts():
    """One loop filesystem per type, shared by the module (cases use subdirs)"""
    fs = LoopFilesystems()
    mounted = {}

    def get(fstype):
        if fstype not in mounted:
            if not _tools_available(fstype):
                missing = f"tools for {fstype} not installed"
                if os.environ.get("SMARTMOVE_REQUIRE_FILESYSTEMS"):
                    pytest.fail(missing)  # CI: a skip would hide the gap
                pytest.skip(missing)
            mounted[fstype] = fs.mount(fs.workdir / fstype, size_mb=64, fstype=fstype)
        return mounted[fstype]

    try:
        yield get
    finally:
        fs.cleanup()


def _bases(mounts, src_type, dst_type):
    case = uuid.uuid4().hex[:8]
    src, dst = mounts(src_type) / f"s-{case}", mounts(dst_type) / f"d-{case}"
    src.mkdir()
    dst.mkdir()
    return src, dst


@pytest.mark.spec("METHOD-02", "META-01", "META-02", "LINK-02", "CONFL-03", "SAFE-06")
@pytest.mark.parametrize(
    "dest_name, opts",
    list(itertools.product(DESTINATIONS, OPTIONS)),
    ids=lambda v: v if isinstance(v, str) else v.label,
)
@pytest.mark.parametrize("src_type, dst_type", POSIX_PAIRS, ids=lambda v: v)
def test_posix_filesystems_match_the_oracle(
    src_type, dst_type, dest_name, opts, mounts, monkeypatch
):
    src_base, dst_base = _bases(mounts, src_type, dst_type)
    src_full = {**SENTINEL, **DIRECTORY_SOURCE}
    dst_full = {**SENTINEL, **DIRECTORY_DESTINATIONS[dest_name]}
    build(src_base, src_full)
    build(dst_base, dst_full)

    argv = [*opts.argv, "-q", "--no-progress", str(src_base / "tree"), str(dst_base)]
    report = run_smv(argv, opts.stdin, monkeypatch)

    expected = Oracle(src_full, dst_full, "tree", opts, same_fs=False).run()
    problems = differences(
        expected_snapshot(expected.src, expected.dst, False), snapshot(src_base)
    )
    problems += differences(
        expected_snapshot(expected.dst, expected.src, False), snapshot(dst_base)
    )
    if report.exit_code != expected.exit_code:
        problems.append(f"exit {report.exit_code}, expected {expected.exit_code}")
    if len(report.skipped) != expected.skipped:
        problems.append(f"skipped {len(report.skipped)}, expected {expected.skipped}")
    assert not problems, "\n".join(problems)


def _portable_tree(with_posix_entries: bool):
    tree = {
        "tree": Dir(),
        "tree/a.txt": File("a"),
        "tree/sub": Dir(),
        "tree/sub/b.txt": File("b"),
        "tree/empty": Dir(),
        "tree/naïve résumé.txt": File("unicode"),
    }
    if with_posix_entries:  # only where the source filesystem can hold them
        from scenarios.model import Fifo, Symlink

        tree.update(
            {
                "tree/h1": File("h", group="h"),
                "tree/sub/h2": File("h", group="h"),
                "tree/link": Symlink("a.txt"),
                "tree/pipe": Fifo(),
            }
        )
    return tree


def _contents(root):
    found = []
    for dirpath, _dirs, files in os.walk(root):
        for name in files:
            path = os.path.join(dirpath, name)
            if os.path.isfile(path) and not os.path.islink(path):
                with open(path) as f:
                    found.append(f.read())
    return found


@pytest.mark.spec("SAFE-06", "SAFE-07", "EXIT-03", "ENTRY-01", "ENTRY-07")
@pytest.mark.parametrize("src_type, dst_type", NON_POSIX_PAIRS, ids=lambda v: v)
def test_non_posix_filesystems_never_lose_data(src_type, dst_type, mounts, monkeypatch):
    src_base, dst_base = _bases(mounts, src_type, dst_type)
    tree = _portable_tree(with_posix_entries=src_type == "ext4")
    build_tree = {
        k: (Dir(mode=0o755, mtime=v.mtime) if isinstance(v, Dir) else v)
        for k, v in tree.items()
    }
    if src_type in ("vfat", "ntfs"):  # no POSIX modes there: keep defaults
        build_tree = {
            k: (Dir() if isinstance(v, Dir) else File(v.content))
            for k, v in build_tree.items()
        }
    build(src_base, build_tree)
    before = _contents(src_base)

    report = run_smv(
        ["-q", "--no-progress", str(src_base / "tree"), str(dst_base)], "", monkeypatch
    )

    after = _contents(src_base) + _contents(dst_base)
    for content in before:
        assert content in after, f"data lost: {content!r}"
    leftovers = [p for p in dst_base.rglob("*") if ".smartmove" in p.name]
    assert leftovers == []
    if report.exit_code == 0:
        assert not (src_base / "tree").exists(), "exit 0 but the source is still there"
    else:
        assert report.failed or report.skipped, "non-zero exit without a reason"
    # regular files must really be moved, whatever the destination can't hold
    for rel, content in (
        ("a.txt", "a"),
        ("sub/b.txt", "b"),
        ("naïve résumé.txt", "unicode"),
    ):
        assert (dst_base / "tree" / rel).read_text() == content, f"{rel} not moved"
        assert not (src_base / "tree" / rel).exists(), f"{rel} still at the source"


# --- names differing only in case on FAT (CONFL-09) ---------------------------

CASE_OPTIONS = [(), ("-f",), ("-u",), ("-i",), ("-b",)]


def _case_contents(*roots):
    return sorted(c for root in roots for c in _contents(root))


@pytest.mark.spec("CONFL-09", "SAFE-06")
@pytest.mark.parametrize("options", CASE_OPTIONS, ids=lambda o: "+".join(o) or "none")
@pytest.mark.parametrize("dest_dir_exists", [False, True])
def test_names_differing_only_in_case_never_replace_each_other(
    mounts, monkeypatch, options, dest_dir_exists
):
    src_base, dst_base = _bases(mounts, "ext4", "vfat")
    (src_base / "tree").mkdir()
    (src_base / "tree" / "Photo").write_text("upper")
    (src_base / "tree" / "photo").write_text("lower")
    if dest_dir_exists:
        (dst_base / "tree").mkdir()

    argv = [*options, "-q", "--no-progress", str(src_base / "tree"), str(dst_base)]
    report = run_smv(argv, "y\n" * 5, monkeypatch)

    assert _case_contents(src_base, dst_base) == ["lower", "upper"]
    assert (dst_base / "tree" / "Photo").read_text() == "upper"  # name order
    assert (src_base / "tree" / "photo").read_text() == "lower"
    reason = SAME_NAME_THERE if dest_dir_exists else CREATED_IN_THIS_RUN
    assert report.skipped == [(dst_base / "tree" / "photo", reason)]
    assert report.exit_code == 2


@pytest.mark.spec("CONFL-09", "SAFE-06", "OPER-02")
@pytest.mark.parametrize("options", CASE_OPTIONS, ids=lambda o: "+".join(o) or "none")
@pytest.mark.parametrize("src_type", ["ext4", "vfat"], ids=["cross-fs", "same-fs"])
def test_sources_differing_only_in_case_never_replace_each_other(
    mounts, monkeypatch, options, src_type
):
    src_base, dst_base = _bases(mounts, src_type, "vfat")
    for name, content in (("one/Photo", "upper"), ("two/photo", "lower")):
        (src_base / name).parent.mkdir()
        (src_base / name).write_text(content)

    argv = [*options, "-q", "--no-progress"]
    argv += [str(src_base / "one" / "Photo"), str(src_base / "two" / "photo")]
    report = run_smv([*argv, str(dst_base)], "y\n" * 5, monkeypatch)

    assert _case_contents(src_base, dst_base) == ["lower", "upper"]
    assert (dst_base / "Photo").read_text() == "upper"
    assert (src_base / "two" / "photo").read_text() == "lower"
    assert [reason for _, reason in report.skipped] == [SAME_NAME_THERE]
    assert report.exit_code == 2


@pytest.mark.spec("CONFL-04", "CONFL-09")
@pytest.mark.parametrize("src_type", ["ext4", "vfat"], ids=["cross-fs", "same-fs"])
def test_force_replaces_an_existing_file_named_in_another_case(
    mounts, monkeypatch, src_type
):
    src_base, dst_base = _bases(mounts, src_type, "vfat")
    (src_base / "Photo").write_text("new")
    (dst_base / "photo").write_text("old")

    argv = ["-f", "-q", "--no-progress", str(src_base / "Photo"), str(dst_base)]
    report = run_smv(argv, "", monkeypatch)

    assert report.exit_code == 0
    assert (dst_base / "photo").read_text() == "new"
    assert _case_contents(src_base, dst_base) == ["new"]


@pytest.mark.spec("CONFL-09", "SAFE-06")
def test_after_replacing_through_another_name_the_run_keeps_that_file(
    mounts, monkeypatch
):
    src_base, dst_base = _bases(mounts, "ext4", "vfat")
    (src_base / "tree").mkdir()
    (src_base / "tree" / "Photo").write_text("upper")
    (src_base / "tree" / "photo").write_text("lower")
    (dst_base / "tree").mkdir()
    (dst_base / "tree" / "photo").write_text("old")

    argv = ["-f", "-q", "--no-progress", str(src_base / "tree"), str(dst_base)]
    report = run_smv(argv, "", monkeypatch)

    assert (dst_base / "tree" / "photo").read_text() == "upper"
    assert (src_base / "tree" / "photo").read_text() == "lower"
    assert [reason for _, reason in report.skipped] == [SAME_NAME_THERE]


@pytest.mark.spec("CONFL-09", "SAFE-06", "OPER-02")
@pytest.mark.parametrize("src_type", ["ext4", "vfat"], ids=["cross-fs", "same-fs"])
def test_directories_differing_only_in_case_never_replace_each_others_files(
    mounts, monkeypatch, src_type
):
    src_base, dst_base = _bases(mounts, src_type, "vfat")
    for name, content in (("one/Dir/f", "upper"), ("two/dir/f", "lower")):
        (src_base / name).parent.mkdir(parents=True)
        (src_base / name).write_text(content)

    argv = ["-f", "-q", "--no-progress"]
    argv += [str(src_base / "one" / "Dir"), str(src_base / "two" / "dir")]
    report = run_smv([*argv, str(dst_base)], "", monkeypatch)

    assert _case_contents(src_base, dst_base) == ["lower", "upper"]
    assert report.exit_code == 2


@pytest.mark.spec("CONFL-09", "SAFE-06")
def test_a_short_name_alias_never_replaces_the_long_name(mounts, monkeypatch):
    src_base, dst_base = _bases(mounts, "ext4", "vfat")
    (src_base / "tree").mkdir()
    (src_base / "tree" / "LongFileName.txt").write_text("long")
    (src_base / "tree" / "longfi~1.txt").write_text("short")

    argv = ["-f", "-q", "--no-progress", str(src_base / "tree"), str(dst_base)]
    run_smv(argv, "", monkeypatch)

    assert _case_contents(src_base, dst_base) == ["long", "short"]


@pytest.mark.spec("CONFL-09", "SAFE-06")
def test_protection_does_not_depend_on_inode_numbers(mounts, monkeypatch):
    """FAT inode numbers change when the kernel drops its caches"""
    src_base, dst_base = _bases(mounts, "ext4", "vfat")
    for name, content in (("one/Photo", "upper"), ("two/photo", "lower")):
        (src_base / name).parent.mkdir()
        (src_base / name).write_text(content)
    ledger = RunLedger(dry_run=False)
    first = FileMover(src_base / "one" / "Photo", dst_base / "Photo", ledger=ledger)
    assert first.move()
    subprocess.run(["sync", "-f", str(dst_base)], check=True)
    Path("/proc/sys/vm/drop_caches").write_text("2")

    second = FileMover(
        src_base / "two" / "photo", dst_base / "photo", force=True, ledger=ledger
    )
    second.move()

    assert _case_contents(src_base, dst_base) == ["lower", "upper"]


@pytest.mark.spec("CONFL-09", "SAFE-06")
@pytest.mark.parametrize(
    "first, second",
    [
        ("one/photo.", "two/photo"),  # FAT drops the trailing dot
        ("one/photo", "two/photo."),
        ("one/Album./p", "two/album/p"),
    ],
)
def test_names_fat_reads_as_one_never_replace_each_other(
    mounts, monkeypatch, first, second
):
    src_base, dst_base = _bases(mounts, "ext4", "vfat")
    for name, content in ((first, "first"), (second, "second")):
        (src_base / name).parent.mkdir(parents=True)
        (src_base / name).write_text(content)
    sources = [str(src_base / "/".join(n.split("/")[:2])) for n in (first, second)]

    run_smv(["-f", "-q", "--no-progress", *sources, str(dst_base)], "", monkeypatch)

    assert _case_contents(src_base, dst_base) == ["first", "second"]


@pytest.mark.spec("CONFL-09", "SAFE-06")
@pytest.mark.parametrize(
    "first, second",
    [("one/longfi~1.txt", "two/LongFileName.txt"), ("one/Notes.", "two/notes")],
)
def test_an_existing_file_replaced_under_another_name_stays_of_the_run(
    mounts, monkeypatch, first, second
):
    src_base, dst_base = _bases(mounts, "ext4", "vfat")
    (dst_base / second.split("/")[1]).write_text("old")
    for name, content in ((first, "first"), (second, "second")):
        (src_base / name).parent.mkdir(parents=True)
        (src_base / name).write_text(content)

    argv = ["-f", "-q", "--no-progress", str(src_base / first), str(src_base / second)]
    run_smv([*argv, str(dst_base)], "", monkeypatch)

    assert (src_base / second).read_text() == "second"
    assert (dst_base / second.split("/")[1]).read_text() == "first"
