"""Source scan, find output, mount points and filesystem types."""

import os
import stat
from pathlib import Path

import pytest

from smartmove.core import scanner
from smartmove.core.scanner import (
    detect_filesystem_type,
    find_mount_point,
    inode_key,
    parse_find_output,
    run_find,
    scan_source,
)


@pytest.mark.spec("SAFE-09")
def test_counts_entries_and_dedupes_hardlinked_bytes(tmp_path):
    (tmp_path / "sub").mkdir()
    (tmp_path / "a").write_bytes(b"x" * 100)
    os.link(tmp_path / "a", tmp_path / "sub" / "a_link")
    (tmp_path / "b").write_bytes(b"y" * 10)
    os.symlink("a", tmp_path / "sym")
    os.mkfifo(tmp_path / "pipe")

    scan = scan_source(tmp_path)

    assert scan.entries == 5  # a, a_link, b, sym, pipe (directories excluded)
    assert scan.total_bytes == 110  # hardlinked data counted once
    key = inode_key((tmp_path / "a").stat())
    assert sorted(scan.groups[key]) == sorted(
        [tmp_path / "a", tmp_path / "sub" / "a_link"]
    )
    assert len(scan.groups) == 1  # b has a single link


@pytest.mark.spec("LINK-04")
def test_a_group_lists_only_the_links_inside_the_source(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    (src / "inside").write_text("x")
    os.link(src / "inside", tmp_path / "outside")

    scan = scan_source(src)

    key = inode_key((src / "inside").stat())
    assert scan.groups[key] == [src / "inside"]


@pytest.mark.spec("OPER-05")
def test_directory_symlinks_are_not_followed(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    target = tmp_path / "elsewhere"
    target.mkdir()
    for i in range(10):
        (target / f"f{i}").write_bytes(b"z" * 1000)
    os.symlink(target, src / "dir_link")

    scan = scan_source(src)

    assert scan.entries == 1
    assert scan.total_bytes == 0


@pytest.mark.skipif(os.geteuid() == 0, reason="root can read any directory")
@pytest.mark.spec("ENTRY-04")
def test_unreadable_subdirectory_is_skipped_not_fatal(tmp_path):
    (tmp_path / "ok.txt").write_text("ok")
    locked = tmp_path / "locked"
    locked.mkdir()
    (locked / "hidden").write_text("h")
    os.chmod(locked, 0)
    try:
        scan = scan_source(tmp_path)
    finally:
        os.chmod(locked, 0o700)

    assert scan.entries == 1


def test_unreadable_source_raises(tmp_path):
    with pytest.raises(OSError):
        scan_source(tmp_path / "missing")


def test_single_file_source(tmp_path):
    (tmp_path / "f").write_bytes(b"abc")
    os.link(tmp_path / "f", tmp_path / "g")

    scan = scan_source(tmp_path / "f")

    assert scan.entries == 1 and scan.total_bytes == 3
    assert scan.groups == {inode_key((tmp_path / "f").stat()): [tmp_path / "f"]}


def _fail_scandir(monkeypatch, should_fail):
    real = os.scandir

    def scandir(path):
        if should_fail(path):
            raise PermissionError(13, "Permission denied", path)
        return real(path)

    monkeypatch.setattr(scanner.os, "scandir", scandir)


@pytest.mark.spec("ENTRY-04")
def test_a_skipped_directory_does_not_end_the_scan(tmp_path, monkeypatch):
    for name in ("d1", "d2"):
        (tmp_path / name).mkdir()
        (tmp_path / name / "f").write_text("x")
    failed = []

    def first_subdirectory(path):
        if path == str(tmp_path) or failed:
            return False
        failed.append(path)
        return True

    _fail_scandir(monkeypatch, first_subdirectory)

    scan = scan_source(tmp_path)

    assert len(failed) == 1
    assert scan.entries == 1


def test_an_unreadable_source_directory_raises(tmp_path, monkeypatch):
    _fail_scandir(monkeypatch, lambda path: path == str(tmp_path))

    with pytest.raises(PermissionError):
        scan_source(tmp_path)


# --- find output -------------------------------------------------------------


@pytest.mark.spec("LINK-05")
def test_find_records_keep_spaces_in_names_and_skip_malformed_ones():
    records = [
        b"",
        b"",
        b"1 2",  # no path
        b"x 2 /p",  # no device number
        b"1  2 /q",  # fields are separated by exactly one space
        b"3 4 /a b  c",
        b"3 4 /d",
    ]
    output = b"".join(record + b"\0" for record in records)

    assert parse_find_output(output) == {(3, 4): [Path("/a b  c"), Path("/d")]}


def _fake_tool(bin_dir, name, script):
    tool = bin_dir / name
    tool.write_text("#!/bin/sh\n" + script)
    tool.chmod(tool.stat().st_mode | stat.S_IXUSR)


@pytest.fixture
def fake_bin(tmp_path, monkeypatch):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    monkeypatch.setenv("PATH", f"{bin_dir}:/usr/bin:/bin")
    return bin_dir


@pytest.mark.spec("LINK-05")
def test_a_find_that_hangs_times_out(fake_bin, monkeypatch):
    _fake_tool(fake_bin, "find", "exec sleep 5\n")
    monkeypatch.setattr(scanner, "FIND_TIMEOUT_SECONDS", 0.2)

    with pytest.raises(RuntimeError) as error:
        run_find(Path("/mnt"))

    assert str(error.value) == (
        "Scanning /mnt for hardlinks timed out after 0.2 s; "
        "--outside-links=leave needs no scan"
    )


@pytest.mark.spec("LINK-05")
@pytest.mark.parametrize(
    "stderr, detail",
    [(r"find: a\nfind: b\n", "find: a; find: b"), ("", "no error message")],
)
def test_a_failed_find_names_its_errors(fake_bin, stderr, detail):
    _fake_tool(fake_bin, "find", f"printf '{stderr}' >&2\nexit 1\n")

    with pytest.raises(RuntimeError) as error:
        run_find(Path("/mnt"))

    assert str(error.value) == (
        f"Scanning /mnt for hardlinks failed (find exit status 1): {detail}"
    )


# --- mount points and filesystem types ---------------------------------------


def test_a_missing_path_is_on_the_filesystem_of_its_existing_parent(tmp_path):
    missing = tmp_path / "missing" / "deeper"

    assert find_mount_point(missing) == find_mount_point(tmp_path)
    assert find_mount_point("/") == Path("/")


# Each fake prints its answer only when called with the expected arguments
FINDMNT = r"""[ "$#" = 3 ] && [ "$1 $2 $3" = "-no FSTYPE,SOURCE /mnt" ] || exit 2
[ -n "$FAKE_SLEEP" ] && sleep "$FAKE_SLEEP"  # then answer: only the timeout gives ""
printf '%s\n' "$FAKE_FINDMNT"
"""
BLKID = r"""[ "$#" = 5 ] && [ "$1 $2 $3 $4" = "-o value -s TYPE" ] || exit 2
[ "$5" = "$FAKE_DEVICE" ] || exit 2
printf '%s\n' "$FAKE_BLKID"
"""


@pytest.fixture
def probe(fake_bin, monkeypatch):
    _fake_tool(fake_bin, "findmnt", FINDMNT)
    _fake_tool(fake_bin, "blkid", BLKID)

    def detect(findmnt, blkid="ntfs", device=""):
        monkeypatch.setenv("FAKE_FINDMNT", findmnt)
        monkeypatch.setenv("FAKE_BLKID", blkid)
        monkeypatch.setenv("FAKE_DEVICE", device)
        return detect_filesystem_type(Path("/mnt"))

    return detect


@pytest.mark.spec("LINK-05")
def test_filesystem_type_from_findmnt(probe):
    assert probe("ext4 /dev/sda1", device="/dev/sda1") == "ext4"
    assert probe("") == ""


@pytest.mark.spec("LINK-05")
def test_a_fuseblk_type_is_read_from_the_device(probe):
    device = "/dev/disk/by-label/My Disk"

    assert probe(f"fuseblk {device}", device=device) == "ntfs"
    assert probe(f"fuseblk {device}", blkid="", device=device) == "fuseblk"
    assert probe("fuseblk") == "fuseblk"


def test_the_filesystem_type_is_unknown_when_findmnt_cannot_run(fake_bin, monkeypatch):
    monkeypatch.setenv("PATH", str(fake_bin))

    assert detect_filesystem_type(Path("/mnt")) == ""


def test_the_filesystem_type_is_unknown_when_findmnt_hangs(probe, monkeypatch):
    monkeypatch.setattr(scanner, "PROBE_TIMEOUT_SECONDS", 0.2)
    monkeypatch.setenv("FAKE_SLEEP", "2")

    assert probe("ext4 /dev/sda1") == ""
