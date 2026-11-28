"""Unit tests for the single-pass source scan (real files, no mocks)."""

import os

import pytest

from smartmove.core.scanner import inode_key, scan_source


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
    assert scan.is_complete(key)
    assert scan.incomplete_groups == 0


@pytest.mark.spec("LINK-04")
def test_group_with_links_outside_is_incomplete(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    (src / "inside").write_text("x")
    os.link(src / "inside", tmp_path / "outside")

    scan = scan_source(src)

    key = inode_key((src / "inside").stat())
    assert scan.groups[key] == [src / "inside"]
    assert not scan.is_complete(key)
    assert scan.incomplete_groups == 1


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
    assert not scan.is_complete(inode_key((tmp_path / "f").stat()))
