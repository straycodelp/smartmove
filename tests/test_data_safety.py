"""
Data-safety tests on REAL, DIFFERENT filesystems (no root required).

Source lives on an alternate filesystem (tmpfs /dev/shm), destination under
pytest's tmp_path, so the real cross-filesystem code path is exercised.
Every test asserts on actual filesystem state, never on internal calls only.
"""

import ctypes
import errno
import logging
import os
import shutil
import socket
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from smartmove.core import FileMover, transfer

PAST_MTIME_NS = 1_000_000_000 * 10**9  # 2001-09-09


def move(source, dest, **kwargs):
    return FileMover(source, dest, **{"show_progress": False, **kwargs}).move()


def run_cli(*args):
    return subprocess.run(
        [sys.executable, "-m", "smartmove", *map(str, args)],
        capture_output=True,
        text=True,
        timeout=60,
    )


def leftovers(root: Path):
    """Temporary files SmartMove may have left behind under root."""
    return [p for p in root.rglob("*") if ".smartmove" in p.name]


# ---------------------------------------------------------------------------
# Directories
# ---------------------------------------------------------------------------


class TestDirectories:
    @pytest.mark.spec("ENTRY-01", "ENTRY-05")
    def test_empty_directories_are_recreated_not_lost(self, cross_fs):
        src_base, dst_base = cross_fs
        src = src_base / "tree"
        (src / "empty").mkdir(parents=True)
        (src / "a" / "b" / "empty2").mkdir(parents=True)
        (src / "a" / "f.txt").write_text("data")

        assert move(src, dst_base / "tree") is True

        dest = dst_base / "tree"
        assert (dest / "empty").is_dir()
        assert (dest / "a" / "b" / "empty2").is_dir()
        assert (dest / "a" / "f.txt").read_text() == "data"
        assert not src.exists()

    @pytest.mark.spec("ENTRY-01")
    def test_empty_source_directory_is_moved(self, cross_fs):
        src_base, dst_base = cross_fs
        src = src_base / "nothing"
        src.mkdir()

        assert move(src, dst_base / "nothing") is True

        assert (dst_base / "nothing").is_dir()
        assert not src.exists()

    @pytest.mark.spec("META-02")
    def test_metadata_of_directory_created_early_for_a_hardlink(self, cross_fs):
        """A link in a not-yet-walked subdir creates its parent ahead of the walk"""
        src_base, dst_base = cross_fs
        src = src_base / "tree"
        (src / "zsub").mkdir(parents=True)
        (src / "a.txt").write_text("shared")  # processed before zsub/ is walked
        os.link(src / "a.txt", src / "zsub" / "link.txt")
        os.chmod(src / "zsub", 0o750)
        os.utime(src / "zsub", ns=(PAST_MTIME_NS, PAST_MTIME_NS))

        assert move(src, dst_base / "tree") is True

        zsub = (dst_base / "tree" / "zsub").stat()
        assert stat.S_IMODE(zsub.st_mode) == 0o750
        assert zsub.st_mtime_ns == PAST_MTIME_NS

    @pytest.mark.spec("META-02")
    def test_directory_mode_and_mtime_preserved(self, cross_fs):
        src_base, dst_base = cross_fs
        src = src_base / "meta"
        sub = src / "sub"
        sub.mkdir(parents=True)
        (sub / "f.txt").write_text("x")
        os.chmod(sub, 0o750)
        os.chmod(src, 0o751)
        os.utime(sub, ns=(PAST_MTIME_NS, PAST_MTIME_NS))
        os.utime(src, ns=(PAST_MTIME_NS + 10**9, PAST_MTIME_NS + 10**9))

        assert move(src, dst_base / "meta") is True

        dest = dst_base / "meta"
        assert stat.S_IMODE((dest / "sub").stat().st_mode) == 0o750
        assert stat.S_IMODE(dest.stat().st_mode) == 0o751
        assert (dest / "sub").stat().st_mtime_ns == PAST_MTIME_NS
        assert dest.stat().st_mtime_ns == PAST_MTIME_NS + 10**9


# ---------------------------------------------------------------------------
# Symlinks and special files
# ---------------------------------------------------------------------------


class TestSymlinks:
    @pytest.mark.spec("ENTRY-01", "OPER-05")
    def test_symlinks_are_recreated_as_symlinks(self, cross_fs):
        src_base, dst_base = cross_fs
        src = src_base / "links"
        (src / "sub").mkdir(parents=True)
        (src / "target.txt").write_text("target")
        (src / "sub" / "inner.txt").write_text("inner")
        os.symlink("target.txt", src / "rel_link")
        os.symlink(str(src / "target.txt"), src / "abs_link")
        os.symlink("does-not-exist", src / "broken_link")
        os.symlink("sub", src / "dir_link")

        assert move(src, dst_base / "links") is True

        dest = dst_base / "links"
        for name, target in [
            ("rel_link", "target.txt"),
            ("abs_link", str(src / "target.txt")),
            ("broken_link", "does-not-exist"),
            ("dir_link", "sub"),
        ]:
            assert (dest / name).is_symlink(), f"{name} must stay a symlink"
            assert os.readlink(dest / name) == target
        # The directory behind dir_link must not be duplicated through the link
        assert (dest / "sub" / "inner.txt").read_text() == "inner"
        assert not src.exists() and not src.is_symlink()

    @pytest.mark.spec("OPER-05")
    def test_single_symlink_source_moves_the_link(self, cross_fs):
        src_base, dst_base = cross_fs
        (src_base / "real.txt").write_text("real")
        link = src_base / "link"
        os.symlink("real.txt", link)

        assert move(link, dst_base / "link") is True

        assert (dst_base / "link").is_symlink()
        assert os.readlink(dst_base / "link") == "real.txt"
        assert not link.is_symlink()
        assert (src_base / "real.txt").read_text() == "real"

    @pytest.mark.spec("OPER-05", "ENTRY-01")
    def test_single_broken_symlink_source_is_moved(self, cross_fs):
        src_base, dst_base = cross_fs
        link = src_base / "dangling"
        os.symlink("nowhere", link)

        assert move(link, dst_base / "dangling") is True

        assert os.readlink(dst_base / "dangling") == "nowhere"
        assert not link.is_symlink()


class TestSpecialFiles:
    @pytest.mark.spec("ENTRY-02", "META-03")
    def test_fifo_is_recreated(self, cross_fs):
        src_base, dst_base = cross_fs
        src = src_base / "fifo_tree"
        src.mkdir()
        os.mkfifo(src / "pipe", 0o640)
        (src / "f.txt").write_text("x")

        assert move(src, dst_base / "fifo_tree") is True

        dest_pipe = dst_base / "fifo_tree" / "pipe"
        assert stat.S_ISFIFO(dest_pipe.lstat().st_mode)
        assert stat.S_IMODE(dest_pipe.lstat().st_mode) == 0o640
        assert not src.exists()

    @pytest.mark.spec("ENTRY-03")
    def test_socket_is_left_in_place_and_reported(self, cross_fs):
        src_base, dst_base = cross_fs
        src = src_base / "sock_tree"
        src.mkdir()
        (src / "f.txt").write_text("x")
        sock = socket.socket(socket.AF_UNIX)
        try:
            sock.bind(str(src / "sock"))

            assert move(src, dst_base / "sock_tree") is False

            assert stat.S_ISSOCK((src / "sock").lstat().st_mode)
            assert (dst_base / "sock_tree" / "f.txt").read_text() == "x"
            assert not (dst_base / "sock_tree" / "sock").exists()
        finally:
            sock.close()


# ---------------------------------------------------------------------------
# Failure reporting and copy integrity
# ---------------------------------------------------------------------------


class CopyFaultInjector:
    """Wrap shutil.copyfile and apply a fault for one specific source name."""

    def __init__(self, monkeypatch, target_name, fault):
        self.target_name = target_name
        self.fault = fault
        self.triggered = 0
        self._real = shutil.copyfile
        monkeypatch.setattr(shutil, "copyfile", self)

    def __call__(self, src, dst, *args, **kwargs):
        if Path(src).name == self.target_name:
            self.triggered += 1
            return self.fault(self._real, Path(src), Path(dst))
        return self._real(src, dst, *args, **kwargs)


def _fail(real, src, dst):
    raise OSError(5, "Injected I/O error")


def _partial_then_fail(real, src, dst):
    data = src.read_bytes()
    dst.write_bytes(data[: len(data) // 2])
    raise OSError(5, "Injected I/O error after partial write")


def _modify_source_during_copy(real, src, dst):
    result = real(src, dst)
    with open(src, "ab") as f:
        f.write(b"appended while copying")
    return result


def _truncate_destination(real, src, dst):
    result = real(src, dst)
    os.truncate(dst, 1)
    return result


class TestFailureHandling:
    @pytest.mark.spec("SAFE-02", "EXIT-03")
    def test_failed_file_keeps_source_and_operation_fails(self, cross_fs, monkeypatch):
        src_base, dst_base = cross_fs
        src = src_base / "tree"
        src.mkdir()
        (src / "good.txt").write_text("good")
        (src / "bad.txt").write_text("bad")
        injector = CopyFaultInjector(monkeypatch, "bad.txt", _fail)

        assert move(src, dst_base / "tree") is False

        assert injector.triggered
        assert (src / "bad.txt").read_text() == "bad"
        assert (dst_base / "tree" / "good.txt").read_text() == "good"
        assert not (src / "good.txt").exists()
        assert leftovers(dst_base) == []

    @pytest.mark.parametrize(
        "fault",
        [_partial_then_fail, _modify_source_during_copy, _truncate_destination],
        ids=["partial-write", "source-changed", "size-mismatch"],
    )
    @pytest.mark.spec("SAFE-01", "SAFE-02")
    def test_single_file_integrity_faults_keep_source(
        self, cross_fs, monkeypatch, fault
    ):
        src_base, dst_base = cross_fs
        src = src_base / "file.bin"
        src.write_bytes(os.urandom(64 * 1024))
        original = src.read_bytes()
        injector = CopyFaultInjector(monkeypatch, "file.bin", fault)

        assert move(src, dst_base / "file.bin") is False

        assert injector.triggered
        assert src.exists(), "source must never be deleted after a bad copy"
        assert src.read_bytes()[: len(original)] == original
        assert not (dst_base / "file.bin").exists(), "no partial destination"
        assert leftovers(dst_base) == []

    @pytest.mark.spec("LINK-02", "SAFE-02")
    def test_hardlink_group_fault_keeps_all_links(self, cross_fs, monkeypatch):
        src_base, dst_base = cross_fs
        src = src_base / "tree"
        src.mkdir()
        (src / "h1").write_text("linked")
        os.link(src / "h1", src / "h2")
        CopyFaultInjector(monkeypatch, "h1", _modify_source_during_copy)
        CopyFaultInjector(monkeypatch, "h2", _modify_source_during_copy)

        assert move(src, dst_base / "tree") is False

        assert (src / "h1").stat().st_nlink == 2
        assert (src / "h2").exists()
        assert not (dst_base / "tree" / "h1").exists()
        assert not (dst_base / "tree" / "h2").exists()
        assert leftovers(dst_base) == []

    @pytest.mark.skipif(os.geteuid() == 0, reason="root can read any directory")
    @pytest.mark.spec("ENTRY-04")
    def test_unreadable_subdirectory_is_reported_not_ignored(self, cross_fs):
        src_base, dst_base = cross_fs
        src = src_base / "tree"
        locked = src / "locked"
        locked.mkdir(parents=True)
        (locked / "secret.txt").write_text("keep me")
        (src / "good.txt").write_text("good")
        os.chmod(locked, 0o000)
        try:
            assert move(src, dst_base / "tree") is False
        finally:
            os.chmod(locked, 0o700)

        assert (locked / "secret.txt").read_text() == "keep me"
        assert (dst_base / "tree" / "good.txt").read_text() == "good"

    @pytest.mark.spec("LINK-02", "LINK-04")
    def test_inside_links_move_together_without_any_scan(self, cross_fs):
        src_base, dst_base = cross_fs
        src = src_base / "tree"
        src.mkdir()
        (src / "h1").write_text("linked")
        os.link(src / "h1", src / "h2")

        assert move(src, dst_base / "tree") is True

        assert (dst_base / "tree" / "h1").read_text() == "linked"
        assert (dst_base / "tree" / "h2").read_text() == "linked"
        assert not src.exists()

    @pytest.mark.spec("EXIT-03", "ENTRY-03")
    def test_cli_exit_code_nonzero_on_failure(self, cross_fs):
        src_base, dst_base = cross_fs
        src = src_base / "tree"
        src.mkdir()
        (src / "f.txt").write_text("x")
        sock = socket.socket(socket.AF_UNIX)
        try:
            sock.bind(str(src / "sock"))
            result = run_cli(src, dst_base / "tree", "--no-progress")
        finally:
            sock.close()

        assert result.returncode == 1, result.stderr


class SyncSpy:
    """Record commits (link), filesystem syncs and unlinks, in order."""

    def __init__(self, monkeypatch, fail_sync=False):
        self.events = []
        real_link, real_unlink = os.link, os.unlink
        real_syncfs = transfer._libc_syncfs

        def spy_link(src, dst, *args, **kwargs):
            result = real_link(src, dst, *args, **kwargs)
            self.events.append(("link", os.fspath(dst)))
            return result

        def spy_unlink(path, *args, **kwargs):
            self.events.append(("unlink", os.fspath(path)))
            return real_unlink(path, *args, **kwargs)

        def spy_syncfs(fd):
            self.events.append(("sync", os.fstat(fd).st_dev))
            if fail_sync:
                ctypes.set_errno(errno.EIO)
                return -1
            return real_syncfs(fd)

        real_rename_noreplace = transfer.rename_noreplace

        def spy_rename_noreplace(src, dst):
            # the last name of a group is committed by a no-clobber rename
            result = real_rename_noreplace(src, dst)
            self.events.append(("link", os.fspath(dst)))
            return result

        monkeypatch.setattr(os, "link", spy_link)
        monkeypatch.setattr(transfer, "rename_noreplace", spy_rename_noreplace)
        monkeypatch.setattr(os, "unlink", spy_unlink)
        monkeypatch.setattr(transfer, "_libc_syncfs", spy_syncfs)

    @property
    def sync_count(self):
        return sum(1 for kind, _ in self.events if kind == "sync")


class TestDurability:
    @pytest.mark.spec("SAFE-03")
    def test_destination_synced_before_source_unlinked(self, cross_fs, monkeypatch):
        src_base, dst_base = cross_fs
        src = src_base / "tree"
        (src / "d").mkdir(parents=True)
        (src / "d" / "f.txt").write_text("durable")
        (src / "h1").write_text("linked")
        os.link(src / "h1", src / "h2")
        spy = SyncSpy(monkeypatch)

        assert move(src, dst_base / "tree") is True

        dest = dst_base / "tree"
        dest_dev = dest.stat().st_dev
        for rel in ["d/f.txt", "h1", "h2"]:
            committed = spy.events.index(("link", str(dest / rel)))
            unlinked = spy.events.index(("unlink", str(src / rel)))
            between = spy.events[committed:unlinked]
            assert ("sync", dest_dev) in between, rel

    @pytest.mark.spec("SAFE-03")
    def test_sync_is_batched_not_per_file(self, cross_fs, monkeypatch):
        src_base, dst_base = cross_fs
        src = src_base / "many"
        src.mkdir()
        for i in range(200):
            (src / f"f{i}.txt").write_text(str(i))
        spy = SyncSpy(monkeypatch)

        assert move(src, dst_base / "many") is True

        assert 1 <= spy.sync_count <= 2
        assert len(list((dst_base / "many").iterdir())) == 200

    @pytest.mark.spec("SAFE-03", "SAFE-05")
    def test_sync_failure_keeps_sources(self, cross_fs, monkeypatch):
        src_base, dst_base = cross_fs
        src = src_base / "tree"
        src.mkdir()
        (src / "a.txt").write_text("a")
        (src / "b.txt").write_text("b")
        SyncSpy(monkeypatch, fail_sync=True)

        assert move(src, dst_base / "tree") is False

        assert (src / "a.txt").read_text() == "a"
        assert (src / "b.txt").read_text() == "b"


# ---------------------------------------------------------------------------
# Hardlinks with hostile file names
# ---------------------------------------------------------------------------


class TestHardlinkNames:
    @pytest.mark.parametrize(
        "name",
        ["line\nbreak.txt", os.fsdecode(b"caf\xe9-latin1.txt"), "spaces  and\ttab"],
        ids=["newline", "non-utf8", "whitespace"],
    )
    @pytest.mark.spec("ENTRY-06", "LINK-02")
    def test_hardlink_group_with_unusual_names(self, cross_fs, name):
        src_base, dst_base = cross_fs
        src = src_base / "tree"
        src.mkdir()
        (src / name).write_text("shared")
        os.link(src / name, src / "other.txt")

        assert move(src, dst_base / "tree") is True

        a = (dst_base / "tree" / name).stat()
        b = (dst_base / "tree" / "other.txt").stat()
        assert a.st_ino == b.st_ino and a.st_nlink == 2
        assert (dst_base / "tree" / name).read_text() == "shared"
        assert not src.exists()


# ---------------------------------------------------------------------------
# Destination conflicts: never overwrite without --force
# ---------------------------------------------------------------------------


class TestConflictsCrossFilesystem:
    def _tree_with_conflict(self, cross_fs):
        src_base, dst_base = cross_fs
        src = src_base / "tree"
        src.mkdir()
        (src / "a.txt").write_text("new")
        (src / "b.txt").write_text("b")
        dest = dst_base / "tree"
        dest.mkdir()
        (dest / "a.txt").write_text("old")
        return src, dest

    @pytest.mark.spec("CONFL-03", "OUT-01")
    def test_existing_file_is_skipped_with_warning(self, cross_fs, caplog):
        src, dest = self._tree_with_conflict(cross_fs)

        with caplog.at_level(logging.WARNING):
            assert move(src, dest.parent) is False

        assert (dest / "a.txt").read_text() == "old"
        assert (src / "a.txt").read_text() == "new"
        assert (dest / "b.txt").read_text() == "b"
        assert not (src / "b.txt").exists()
        warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert any("--force" in r.getMessage() for r in warnings)

    @pytest.mark.spec("CONFL-04")
    def test_force_overwrites(self, cross_fs):
        src, dest = self._tree_with_conflict(cross_fs)

        assert move(src, dest.parent, force=True) is True

        assert (dest / "a.txt").read_text() == "new"
        assert not src.exists()

    @pytest.mark.spec("DRY-01")
    def test_dry_run_reports_conflict_and_touches_nothing(self, cross_fs, capsys):
        src, dest = self._tree_with_conflict(cross_fs)

        move(src, dest.parent, dry_run=True)

        assert (dest / "a.txt").read_text() == "old"
        assert (src / "a.txt").read_text() == "new"
        assert not (dest / "b.txt").exists()
        out = capsys.readouterr().out
        assert "skip" in out.lower()

    @pytest.mark.spec("CONFL-03", "CONFL-04")
    def test_single_file_conflict(self, cross_fs):
        src_base, dst_base = cross_fs
        (src_base / "f.txt").write_text("new")
        (dst_base / "f.txt").write_text("old")

        assert move(src_base / "f.txt", dst_base / "f.txt") is False
        assert (dst_base / "f.txt").read_text() == "old"
        assert (src_base / "f.txt").read_text() == "new"

        assert move(src_base / "f.txt", dst_base / "f.txt", force=True) is True
        assert (dst_base / "f.txt").read_text() == "new"
        assert not (src_base / "f.txt").exists()

    @pytest.mark.spec("LINK-02", "CONFL-03")
    def test_hardlink_group_conflict_skips_whole_group(self, cross_fs):
        src_base, dst_base = cross_fs
        src = src_base / "tree"
        src.mkdir()
        (src / "h1").write_text("linked")
        os.link(src / "h1", src / "h2")
        dest = dst_base / "tree"
        dest.mkdir()
        (dest / "h2").write_text("old")

        assert move(src, dest.parent) is False

        assert (src / "h1").stat().st_nlink == 2
        assert not (dest / "h1").exists(), "group must not be split"
        assert (dest / "h2").read_text() == "old"
        assert leftovers(dst_base) == []

    @pytest.mark.spec("LINK-02", "CONFL-04")
    def test_hardlink_group_force_overwrites_and_links(self, cross_fs):
        src_base, dst_base = cross_fs
        src = src_base / "tree"
        src.mkdir()
        (src / "h1").write_text("linked")
        os.link(src / "h1", src / "h2")
        dest = dst_base / "tree"
        dest.mkdir()
        (dest / "h2").write_text("old")

        assert move(src, dest.parent, force=True) is True

        assert (dest / "h1").stat().st_ino == (dest / "h2").stat().st_ino
        assert (dest / "h2").read_text() == "linked"

    @pytest.mark.parametrize("force", [False, True])
    @pytest.mark.spec("CONFL-01")
    def test_file_never_replaces_directory(self, cross_fs, force):
        src_base, dst_base = cross_fs
        src = src_base / "tree"
        src.mkdir()
        (src / "a.txt").write_text("file")
        dest = dst_base / "tree"
        (dest / "a.txt").mkdir(parents=True)
        (dest / "a.txt" / "keep").write_text("keep")

        assert move(src, dest.parent, force=force) is False

        assert (dest / "a.txt" / "keep").read_text() == "keep"
        assert (src / "a.txt").read_text() == "file"

    @pytest.mark.spec("CONFL-01")
    def test_directory_never_replaces_file(self, cross_fs):
        src_base, dst_base = cross_fs
        src = src_base / "tree"
        (src / "sub").mkdir(parents=True)
        (src / "sub" / "f.txt").write_text("inner")
        dest = dst_base / "tree"
        dest.mkdir()
        (dest / "sub").write_text("i am a file")

        assert move(src, dest.parent, force=True) is False

        assert (dest / "sub").read_text() == "i am a file"
        assert (src / "sub" / "f.txt").read_text() == "inner"

    @pytest.mark.spec("EXIT-02", "OUT-01", "CONFL-03")
    def test_cli_conflict_warns_on_stderr_and_exits_2(self, cross_fs):
        src, dest = self._tree_with_conflict(cross_fs)

        result = run_cli(src, dest.parent, "--no-progress")

        assert result.returncode == 2, result.stderr
        assert "--force" in result.stderr
        assert (dest / "a.txt").read_text() == "old"

    @pytest.mark.spec("CONFL-04")
    def test_cli_force_flag(self, cross_fs):
        src, dest = self._tree_with_conflict(cross_fs)

        result = run_cli(src, dest.parent, "--no-progress", "--force")

        assert result.returncode == 0, result.stderr
        assert (dest / "a.txt").read_text() == "new"


class TestConflictsSameFilesystem:
    @pytest.mark.spec("CONFL-03", "CONFL-04", "METHOD-01")
    def test_existing_file_skipped_then_forced(self, tmp_path):
        (tmp_path / "src.txt").write_text("new")
        (tmp_path / "dst.txt").write_text("old")

        assert move(tmp_path / "src.txt", tmp_path / "dst.txt") is False
        assert (tmp_path / "dst.txt").read_text() == "old"
        assert (tmp_path / "src.txt").read_text() == "new"

        assert move(tmp_path / "src.txt", tmp_path / "dst.txt", force=True) is True
        assert (tmp_path / "dst.txt").read_text() == "new"
        assert not (tmp_path / "src.txt").exists()

    @pytest.mark.spec("CONFL-02", "OPER-01")
    def test_existing_directory_is_merged_not_nested(self, tmp_path):
        (tmp_path / "src" / "photos").mkdir(parents=True)
        (tmp_path / "src" / "photos" / "p.jpg").write_text("new")
        (tmp_path / "dst" / "photos").mkdir(parents=True)
        (tmp_path / "dst" / "photos" / "old.jpg").write_text("old")

        assert move(tmp_path / "src" / "photos", tmp_path / "dst") is True

        assert not (tmp_path / "dst" / "photos" / "photos").exists()
        assert (tmp_path / "dst" / "photos" / "p.jpg").read_text() == "new"
        assert (tmp_path / "dst" / "photos" / "old.jpg").read_text() == "old"
        assert not (tmp_path / "src" / "photos").exists()


class TestSameFilesystemMerge:
    """Moving into an existing directory on the same filesystem merges by rename"""

    @staticmethod
    def _setup(tmp_path):
        src = tmp_path / "src" / "photos"
        (src / "sub").mkdir(parents=True)
        (src / "fresh" / "deep").mkdir(parents=True)
        (src / "empty").mkdir()
        (src / "new.jpg").write_text("new")
        (src / "sub" / "x.jpg").write_text("x")
        (src / "fresh" / "deep" / "f.jpg").write_text("f")
        os.link(src / "new.jpg", src / "sub" / "new_link.jpg")
        dst = tmp_path / "dst" / "photos"
        (dst / "sub").mkdir(parents=True)
        (dst / "old.jpg").write_text("old")
        (dst / "sub" / "y.jpg").write_text("y")
        return src, dst

    @pytest.mark.spec("CONFL-02", "METHOD-01", "LINK-03")
    def test_merge_keeps_both_trees_and_inodes(self, tmp_path):
        src, dst = self._setup(tmp_path)
        inode = (src / "new.jpg").stat().st_ino

        assert move(src, dst.parent) is True

        assert (dst / "old.jpg").read_text() == "old"
        assert (dst / "sub" / "y.jpg").read_text() == "y"
        assert (dst / "sub" / "x.jpg").read_text() == "x"
        assert (dst / "fresh" / "deep" / "f.jpg").read_text() == "f"
        assert (dst / "empty").is_dir()
        assert (dst / "new.jpg").stat().st_ino == inode, "rename, never copy"
        assert (dst / "sub" / "new_link.jpg").stat().st_ino == inode
        assert (dst / "new.jpg").stat().st_nlink == 2
        assert not src.exists()

    @pytest.mark.spec("CONFL-02", "CONFL-03", "ENTRY-05")
    def test_merge_conflict_is_skipped_and_rest_is_merged(self, tmp_path, caplog):
        src, dst = self._setup(tmp_path)
        (dst / "sub" / "x.jpg").write_text("existing")

        with caplog.at_level(logging.WARNING):
            assert move(src, dst.parent) is False

        assert (dst / "sub" / "x.jpg").read_text() == "existing"
        assert (src / "sub" / "x.jpg").read_text() == "x"
        assert (dst / "new.jpg").read_text() == "new"
        assert any("--force" in r.getMessage() for r in caplog.records)

    @pytest.mark.spec("CONFL-04")
    def test_merge_force_replaces_files(self, tmp_path):
        src, dst = self._setup(tmp_path)
        (dst / "sub" / "x.jpg").write_text("existing")

        assert move(src, dst.parent, force=True) is True

        assert (dst / "sub" / "x.jpg").read_text() == "x"
        assert not src.exists()

    @pytest.mark.parametrize("force", [False, True])
    @pytest.mark.spec("CONFL-01")
    def test_merge_never_replaces_directory_with_file(self, tmp_path, force):
        src, dst = self._setup(tmp_path)
        (dst / "new.jpg").mkdir()

        assert move(src, dst.parent, force=force) is False

        assert (dst / "new.jpg").is_dir()
        assert (src / "new.jpg").read_text() == "new"

    @pytest.mark.spec("ENTRY-01", "METHOD-01")
    def test_merge_moves_symlinks_as_symlinks(self, tmp_path):
        src, dst = self._setup(tmp_path)
        os.symlink("new.jpg", src / "alias")
        os.symlink("nowhere", src / "sub" / "dangling")

        assert move(src, dst.parent) is True

        assert os.readlink(dst / "alias") == "new.jpg"
        assert os.readlink(dst / "sub" / "dangling") == "nowhere"

    @pytest.mark.skipif(os.geteuid() == 0, reason="root can read any directory")
    @pytest.mark.spec("ENTRY-04")
    def test_merge_reports_unreadable_subdirectory(self, tmp_path):
        src, dst = self._setup(tmp_path)
        (src / "sub" / "x.jpg").unlink()
        os.chmod(src / "sub", 0o300)  # writable but not listable
        try:
            assert move(src, dst.parent) is False
        finally:
            os.chmod(src / "sub", 0o700)

        assert (src / "sub" / "new_link.jpg").exists()
        assert (dst / "new.jpg").read_text() == "new"

    @pytest.mark.spec("DRY-01")
    def test_merge_dry_run_touches_nothing(self, tmp_path, capsys):
        src, dst = self._setup(tmp_path)
        before_src = sorted(p.relative_to(src) for p in src.rglob("*"))
        before_dst = sorted(p.relative_to(dst) for p in dst.rglob("*"))

        assert move(src, dst.parent, dry_run=True) is True

        assert sorted(p.relative_to(src) for p in src.rglob("*")) == before_src
        assert sorted(p.relative_to(dst) for p in dst.rglob("*")) == before_dst
        assert "Would move" in capsys.readouterr().out


@pytest.mark.spec("META-05")
def test_sparse_files_are_written_out_in_full(cross_fs):
    """Documented limitation: sparseness is not preserved"""
    src_base, dst_base = cross_fs
    sparse = src_base / "sparse.img"
    with open(sparse, "wb") as f:
        f.truncate(8 * 1024 * 1024)
    if sparse.stat().st_blocks * 512 >= sparse.stat().st_size:
        pytest.skip("source filesystem does not create sparse files")

    assert move(sparse, dst_base / "sparse.img") is True

    st = (dst_base / "sparse.img").stat()
    assert st.st_size == 8 * 1024 * 1024
    assert st.st_blocks * 512 >= st.st_size
