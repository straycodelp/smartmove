"""
Performance guarantees that must not silently regress (real filesystems).

A filesystem-wide ``find`` can take minutes on large disks with a cold cache,
so it must only run when it can find something: when a hardlinked file has
links that are not inside the moved directory (st_nlink is the exact number
of links on that filesystem, and hardlinks never cross filesystems).
"""

import os
import shutil
import subprocess

import pytest

from smartmove.core import FileMover


class FindSpy:
    """Record every external `find` invocation (findmnt/blkid are ignored)."""

    def __init__(self, monkeypatch):
        self.calls = []
        real_run = subprocess.run

        def spy(cmd, *args, **kwargs):
            if cmd and os.path.basename(str(cmd[0])) == "find":
                self.calls.append(list(map(str, cmd)))
            return real_run(cmd, *args, **kwargs)

        monkeypatch.setattr(subprocess, "run", spy)


def _tree_with_internal_hardlinks(src):
    for group in range(3):
        first = src / "a" / f"g{group}"
        first.parent.mkdir(parents=True, exist_ok=True)
        first.write_text(f"group {group}")
        for copy in range(2):
            link = src / f"b{copy}" / f"g{group}"
            link.parent.mkdir(parents=True, exist_ok=True)
            os.link(first, link)


@pytest.mark.spec("LINK-05", "ENV-02")
def test_no_find_when_all_hardlinks_are_inside_source(cross_fs, monkeypatch):
    src_base, dst_base = cross_fs
    src = src_base / "tree"
    _tree_with_internal_hardlinks(src)
    spy = FindSpy(monkeypatch)

    assert FileMover(src, dst_base / "tree", quiet=True).move() is True

    assert spy.calls == []
    dest = dst_base / "tree"
    for group in range(3):
        inodes = {(dest / d / f"g{group}").stat().st_ino for d in ("a", "b0", "b1")}
        assert len(inodes) == 1, "hardlink group must be preserved"
        assert (dest / "a" / f"g{group}").stat().st_nlink == 3


@pytest.mark.spec("OUT-02")
def test_progress_bar_needs_no_extra_traversal(cross_fs, monkeypatch, capsys):
    src_base, dst_base = cross_fs
    src = src_base / "plain"
    src.mkdir()
    for i in range(25):
        (src / f"f{i}").write_text(str(i))
    os.symlink("f0", src / "link")
    spy = FindSpy(monkeypatch)

    assert FileMover(src, dst_base / "plain", show_progress=True).move() is True

    assert spy.calls == []
    assert "100%" in capsys.readouterr().out, "progress total must match entries"


@pytest.mark.spec("LINK-04", "REMOVED-02")
def test_source_scope_never_runs_find(cross_fs, monkeypatch):
    src_base, dst_base = cross_fs
    src = src_base / "tree"
    src.mkdir()
    (src / "inside").write_text("x")
    outside = src_base / "outside"
    os.link(src / "inside", outside)  # incomplete group, outside the source
    spy = FindSpy(monkeypatch)

    mover = FileMover(src, dst_base / "tree", quiet=True, source_scope=True)
    assert mover.move() is True

    assert spy.calls == []
    assert outside.read_text() == "x"
    assert (dst_base / "tree" / "inside").read_text() == "x"


@pytest.mark.spec("SAFE-09")
def test_space_check_counts_hardlinked_data_once(cross_fs, monkeypatch):
    src_base, dst_base = cross_fs
    src = src_base / "tree"
    src.mkdir()
    (src / "big").write_bytes(b"\0" * (4 * 1024 * 1024))
    for i in range(9):
        os.link(src / "big", src / f"link{i}")
    # 6 MiB free: enough for one 4 MiB inode, not for ten separate copies
    free = shutil._ntuple_diskusage(10**10, 0, 6 * 1024 * 1024)
    monkeypatch.setattr(shutil, "disk_usage", lambda path: free)

    assert FileMover(src, dst_base / "tree", quiet=True).move() is True

    assert (dst_base / "tree" / "big").stat().st_nlink == 10
