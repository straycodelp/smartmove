"""
Conflict policy: --backup, --update, --interactive (real filesystems).

Cross-filesystem tests move into an existing destination directory (merge);
same-filesystem tests cover the rename path. A backup must never be lost:
if anything fails after it was taken, it is put back.
"""

import json
import os
import subprocess
import sys

import pytest

from smartmove.core import FileMover
from smartmove.core import filesystem as fs_module

OLD, NEW = 1_000_000_000, 2_000_000_000  # mtimes (s)


def move(source, dest, **kwargs):
    return FileMover(source, dest, **{"show_progress": False, **kwargs}).move()


def run_cli(*args, stdin=""):
    return subprocess.run(
        [sys.executable, "-m", "smartmove", *map(str, args)],
        capture_output=True,
        text=True,
        input=stdin,
        timeout=60,
    )


def _write(path, content, mtime):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)
    os.utime(path, (mtime, mtime))


@pytest.fixture(params=["cross-fs", "same-fs"])
def layout(request, tmp_path, cross_fs):
    """(src_dir, dest_parent): src_dir moved into dest_parent/<name>, which exists"""
    if request.param == "cross-fs":
        src_base, dst_base = cross_fs
    else:
        src_base, dst_base = tmp_path / "s", tmp_path / "d"
        src_base.mkdir()
        dst_base.mkdir()
    src = src_base / "tree"
    _write(src / "a.txt", "new", NEW)
    _write(src / "b.txt", "b", NEW)
    _write(dst_base / "tree" / "a.txt", "old", OLD)
    return src, dst_base


class TestBackup:
    @pytest.mark.spec("CONFL-05")
    def test_backup_keeps_the_replaced_file(self, layout):
        src, dst = layout

        assert move(src, dst, backup=True) is True

        assert (dst / "tree" / "a.txt").read_text() == "new"
        assert (dst / "tree" / "a.txt~").read_text() == "old"
        assert (dst / "tree" / "b.txt").read_text() == "b"
        assert not src.exists()

    @pytest.mark.spec("CONFL-05")
    def test_custom_suffix_and_existing_backup_is_kept(self, layout):
        """CONFL-05: an existing backup is never overwritten; numbering is used"""
        src, dst = layout
        _write(dst / "tree" / "a.txt.bak", "older", OLD)

        assert move(src, dst, backup=True, backup_suffix=".bak") is True

        assert (dst / "tree" / "a.txt").read_text() == "new"
        assert (dst / "tree" / "a.txt.bak").read_text() == "older"
        assert (dst / "tree" / "a.txt.~1~").read_text() == "old"

    @pytest.mark.spec("CONFL-05")
    def test_backup_name_taken_by_a_directory_uses_the_next_number(self, layout):
        """CONFL-05: whatever takes NAME~, it is left alone"""
        src, dst = layout
        (dst / "tree" / "a.txt~").mkdir()
        (dst / "tree" / "a.txt~" / "keep").write_text("keep")
        _write(dst / "tree" / "a.txt.~1~", "first numbered", OLD)

        assert move(src, dst, backup=True) is True

        assert (dst / "tree" / "a.txt").read_text() == "new"
        assert (dst / "tree" / "a.txt~" / "keep").read_text() == "keep"
        assert (dst / "tree" / "a.txt.~1~").read_text() == "first numbered"
        assert (dst / "tree" / "a.txt.~2~").read_text() == "old"
        assert not src.exists()


class TestUpdate:
    @pytest.mark.spec("CONFL-06", "EXIT-01")
    def test_newer_destination_is_kept_and_not_a_conflict(self, layout):
        src, dst = layout
        os.utime(dst / "tree" / "a.txt", (NEW + 10, NEW + 10))

        mover = FileMover(src, dst, show_progress=False, update=True)
        assert mover.move() is True

        assert (dst / "tree" / "a.txt").read_text() == "old"
        assert (src / "a.txt").read_text() == "new", "source stays, like mv -u"
        assert (dst / "tree" / "b.txt").read_text() == "b"
        assert mover.report.exit_code == 0
        assert mover.report.up_to_date == [dst / "tree" / "a.txt"]

    @pytest.mark.spec("CONFL-06")
    def test_older_destination_is_replaced(self, layout):
        src, dst = layout

        assert move(src, dst, update=True) is True

        assert (dst / "tree" / "a.txt").read_text() == "new"
        assert not src.exists()

    @pytest.mark.spec("CONFL-08")
    def test_update_with_backup(self, layout):
        src, dst = layout

        assert move(src, dst, update=True, backup=True) is True

        assert (dst / "tree" / "a.txt~").read_text() == "old"


class TestInteractive:
    @pytest.mark.parametrize(
        "answer, replaced, code", [("y\n", True, 0), ("n\n", False, 2), ("", False, 2)]
    )
    @pytest.mark.spec("CONFL-07")
    def test_cli_prompts_on_conflict(self, layout, answer, replaced, code):
        src, dst = layout

        result = run_cli(src, dst, "-i", stdin=answer)

        assert result.returncode == code, result.stderr
        assert "overwrite" in result.stderr.lower()
        expected = "new" if replaced else "old"
        assert (dst / "tree" / "a.txt").read_text() == expected
        assert (dst / "tree" / "b.txt").read_text() == "b"

    @pytest.mark.spec("CONFL-07", "EXIT-03")
    def test_force_and_interactive_are_exclusive(self, layout):
        src, dst = layout

        result = run_cli(src, dst, "-i", "-f")

        assert result.returncode != 0
        assert (dst / "tree" / "a.txt").read_text() == "old"


class TestHardlinkGroups:
    def _group(self, cross_fs):
        src_base, dst_base = cross_fs
        src = src_base / "tree"
        _write(src / "h1", "linked", NEW)
        os.link(src / "h1", src / "h2")
        _write(dst_base / "tree" / "h2", "old", OLD)
        return src, dst_base

    @pytest.mark.spec("CONFL-05", "LINK-02")
    def test_backup_in_a_hardlink_group(self, cross_fs):
        src, dst = self._group(cross_fs)

        assert move(src, dst, backup=True) is True

        assert (dst / "tree" / "h2~").read_text() == "old"
        assert (dst / "tree" / "h1").stat().st_ino == (
            dst / "tree" / "h2"
        ).stat().st_ino

    @pytest.mark.spec("CONFL-05", "SAFE-05")
    def test_failed_group_commit_restores_the_backup(self, cross_fs, monkeypatch):
        """Deterministic order: files of a directory are walked before its
        subdirectories, so h2 (whose destination exists) is committed first,
        with a backup, and the failure hits sub/h1 afterwards"""
        src_base, dst = cross_fs
        src = src_base / "tree"
        _write(src / "h2", "linked", NEW)
        (src / "sub").mkdir()
        os.link(src / "h2", src / "sub" / "h1")
        _write(dst / "tree" / "h2", "old", OLD)
        real_commit = fs_module.commit
        calls = []

        def fail_second_commit(*args, **kwargs):
            calls.append(args[1].name)
            if len(calls) == 2:
                raise OSError(5, "Injected failure")
            return real_commit(*args, **kwargs)

        monkeypatch.setattr(fs_module, "commit", fail_second_commit)

        assert move(src, dst, backup=True) is False

        assert calls == ["h2", "h1"], "the backup must be taken before the failure"
        assert (dst / "tree" / "h2").read_text() == "old", "backup restored"
        assert not (dst / "tree" / "h2~").exists()
        assert not (dst / "tree" / "sub" / "h1").exists()
        assert (src / "h2").stat().st_nlink == 2


@pytest.mark.spec("OUT-04", "CONFL-08")
def test_json_reports_backups_and_up_to_date(cross_fs):
    src_base, dst_base = cross_fs
    src = src_base / "tree"
    _write(src / "a.txt", "new", NEW)
    _write(src / "c.txt", "c", OLD)
    _write(dst_base / "tree" / "a.txt", "old", OLD)
    _write(dst_base / "tree" / "c.txt", "newer", NEW)

    result = run_cli(src, dst_base, "-u", "-b", "--json")

    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout)
    assert report["backups_created"] == 1
    assert report["up_to_date"] == [str(dst_base / "tree" / "c.txt")]
