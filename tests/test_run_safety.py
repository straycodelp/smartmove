"""
Regressions found by the independent review (real filesystems).

Invariant checked throughout: after the run, every source file's original content
still exists somewhere (at the source or at the destination).
"""

import os
import stat
import subprocess
import sys

import pytest

from smartmove.core import FileMover
from smartmove.core import filesystem as fs_module


def run_cli(*args):
    return subprocess.run(
        [sys.executable, "-m", "smartmove", *map(str, args)],
        capture_output=True,
        text=True,
        timeout=60,
    )


def all_contents(*roots):
    found = []
    for root in roots:
        for dirpath, _dirs, files in os.walk(root):
            for name in files:
                path = os.path.join(dirpath, name)
                if not os.path.islink(path):
                    found.append(open(path).read())
    return found


class TestBackupNeverClobbersThisRun:
    """Review #1: with --backup, x's backup must not overwrite a just-moved x~"""

    def _tree_where_backup_name_comes_first(self, src):
        for order in (("x", "x~"), ("x~", "x")):
            src.mkdir()
            for name in order:
                (src / name).write_text(f"content of {name}")
            names = [e.name for e in os.scandir(src)]
            if names.index("x~") < names.index("x"):
                return
            for name in order:
                (src / name).unlink()
            src.rmdir()
        pytest.skip("cannot get x~ listed before x on this filesystem")

    def test_cross_filesystem(self, cross_fs):
        src_base, dst_base = cross_fs
        src = src_base / "tree"
        self._tree_where_backup_name_comes_first(src)
        (dst_base / "tree").mkdir()
        (dst_base / "tree" / "x").write_text("old x at destination")

        FileMover(src, dst_base, show_progress=False, backup=True).move()

        contents = all_contents(src, dst_base / "tree")
        assert "content of x~" in contents, "data lost: x~ was overwritten"
        assert "content of x" in contents
        assert "old x at destination" in contents


class TestSourceChangedBeforeDeletion:
    """Review #2: a source modified after its copy must not be deleted"""

    def test_append_after_copy(self, cross_fs, monkeypatch):
        src_base, dst_base = cross_fs
        src = src_base / "tree"
        src.mkdir()
        (src / "log.txt").write_text("v1")
        real_sync = fs_module.sync_filesystem

        def writer_appends_before_flush(directory):
            with open(src / "log.txt", "a") as f:
                f.write(" + v2 written after the copy")
            return real_sync(directory)

        monkeypatch.setattr(fs_module, "sync_filesystem", writer_appends_before_flush)

        ok = FileMover(src, dst_base / "tree", show_progress=False).move()

        assert ok is False
        assert (src / "log.txt").read_text() == "v1 + v2 written after the copy"
        assert not (dst_base / "tree" / "log.txt").exists(), "stale copy removed"

    def test_replaced_by_rename_after_copy(self, cross_fs, monkeypatch):
        src_base, dst_base = cross_fs
        src = src_base / "tree"
        src.mkdir()
        (src / "doc.txt").write_text("old version")
        real_sync = fs_module.sync_filesystem

        def editor_saves_atomically(directory):
            (src / ".doc.tmp").write_text("new version")
            os.replace(src / ".doc.tmp", src / "doc.txt")
            return real_sync(directory)

        monkeypatch.setattr(fs_module, "sync_filesystem", editor_saves_atomically)

        FileMover(src, dst_base / "tree", show_progress=False).move()

        assert (src / "doc.txt").read_text() == "new version"


class TestNeverOverwriteWhatThisRunMoved:
    """Review #3: like mv, never overwrite a file created earlier in the same run"""

    @pytest.mark.parametrize("flag", ["-f", "-u", "-b"])
    def test_two_sources_with_the_same_name(self, cross_fs, flag):
        src_base, dst_base = cross_fs
        for d, text in (("d1", "first"), ("d2", "second")):
            (src_base / d).mkdir()
            (src_base / d / "x").write_text(text)
        os.utime(src_base / "d2" / "x", (2_000_000_000, 2_000_000_000))

        result = run_cli(
            flag, src_base / "d1" / "x", src_base / "d2" / "x", dst_base, "-q"
        )

        assert result.returncode != 0
        contents = all_contents(src_base, dst_base)
        assert "first" in contents and "second" in contents, "data lost"

    def test_same_filesystem(self, tmp_path):
        for d, text in (("d1", "first"), ("d2", "second")):
            (tmp_path / d).mkdir()
            (tmp_path / d / "x").write_text(text)
        (tmp_path / "dst").mkdir()

        result = run_cli(
            "-f", tmp_path / "d1" / "x", tmp_path / "d2" / "x", tmp_path / "dst", "-q"
        )

        assert result.returncode != 0
        contents = all_contents(tmp_path)
        assert "first" in contents and "second" in contents, "data lost"


def test_single_file_update_up_to_date_exits_0(cross_fs):
    """Review #4"""
    src_base, dst_base = cross_fs
    (src_base / "f").write_text("source")
    os.utime(src_base / "f", (1_000_000_000, 1_000_000_000))
    (dst_base / "f").write_text("newer destination")

    result = run_cli("-u", src_base / "f", dst_base / "f", "-q")

    assert result.returncode == 0, result.stderr
    assert (src_base / "f").read_text() == "source"
    assert (dst_base / "f").read_text() == "newer destination"


def test_temporary_copy_is_never_readable_by_others(cross_fs, monkeypatch):
    """Review #6: a 0600 file must not be world-readable while being copied"""
    src_base, dst_base = cross_fs
    src = src_base / "tree"
    src.mkdir()
    (src / "secret").write_text("key")
    os.chmod(src / "secret", 0o600)
    seen_modes = []
    real_copyfile = fs_module.copy_regular.__globals__["shutil"].copyfile

    def spy_copyfile(source, dest, *args, **kwargs):
        result = real_copyfile(source, dest, *args, **kwargs)
        seen_modes.append(stat.S_IMODE(os.stat(dest).st_mode))
        return result

    monkeypatch.setattr("shutil.copyfile", spy_copyfile)
    old_umask = os.umask(0o022)
    try:
        assert FileMover(src, dst_base / "tree", show_progress=False).move()
    finally:
        os.umask(old_umask)

    assert seen_modes and all(mode & 0o077 == 0 for mode in seen_modes), seen_modes
    assert stat.S_IMODE((dst_base / "tree" / "secret").stat().st_mode) == 0o600


def test_merge_onto_another_link_of_the_same_file(tmp_path):
    """Review (low): rename onto the same inode is a silent no-op"""
    (tmp_path / "src").mkdir()
    (tmp_path / "dst" / "src").mkdir(parents=True)
    (tmp_path / "src" / "x").write_text("x")
    os.link(tmp_path / "src" / "x", tmp_path / "dst" / "src" / "x")

    mover = FileMover(
        tmp_path / "src", tmp_path / "dst", show_progress=False, force=True
    )
    ok = mover.move()

    assert ok is False, "must not report success while the source is still there"
    assert mover.report.entries_moved == 0


@pytest.mark.parametrize("operands", [("-t", "", "{f}"), ("{f}", ""), ("", "{d}")])
def test_empty_operand_is_rejected(tmp_path, operands):
    """As root, `-t ''` used to become `/` and moved the file to the root dir"""
    name = f"smartmove-empty-operand-{os.getpid()}"
    (tmp_path / name).write_text("x")
    args = [a.format(f=tmp_path / name, d=tmp_path) for a in operands]

    result = run_cli(*args)

    assert result.returncode == 1
    assert "empty path" in result.stderr
    assert (tmp_path / name).exists()
    assert not os.path.lexists(f"/{name}")


class TestRollbackAfterFlushProblems:
    """Review #7: what happens when something fails after the copy was committed"""

    @pytest.mark.skipif(os.geteuid() == 0, reason="root ignores directory permissions")
    def test_read_only_source_directory_does_not_block_rollback(
        self, cross_fs, monkeypatch
    ):
        src_base, dst_base = cross_fs
        src = src_base / "tree"
        (src / "ro").mkdir(parents=True)
        (src / "ro" / "f.bin").write_bytes(b"data" * 1000)
        os.chmod(src / "ro", 0o555)
        real_sync = fs_module.sync_filesystem

        def corrupt_then_sync(directory):
            target = dst_base / "tree" / "ro" / "f.bin"
            if target.exists():
                with open(target, "r+b") as f:
                    f.write(b"X")
            return real_sync(directory)

        monkeypatch.setattr(fs_module, "sync_filesystem", corrupt_then_sync)
        try:
            ok = FileMover(
                src, dst_base / "tree", show_progress=False, verify=True
            ).move()
        finally:
            os.chmod(src / "ro", 0o755)
            if (dst_base / "tree" / "ro").exists():
                os.chmod(dst_base / "tree" / "ro", 0o755)

        assert ok is False
        assert (src / "ro" / "f.bin").read_bytes() == b"data" * 1000
        assert not (dst_base / "tree" / "ro" / "f.bin").exists(), "bad copy removed"

    def test_sync_failure_restores_backup(self, cross_fs, monkeypatch):
        src_base, dst_base = cross_fs
        src = src_base / "tree"
        src.mkdir()
        (src / "a.txt").write_text("new")
        (dst_base / "tree").mkdir()
        (dst_base / "tree" / "a.txt").write_text("old")

        def failing_sync(directory):
            raise OSError(5, "Injected syncfs failure")

        monkeypatch.setattr(fs_module, "sync_filesystem", failing_sync)

        ok = FileMover(src, dst_base, show_progress=False, backup=True).move()

        assert ok is False
        assert (src / "a.txt").read_text() == "new"
        assert (dst_base / "tree" / "a.txt").read_text() == "old", "backup restored"
        assert not (dst_base / "tree" / "a.txt~").exists()
