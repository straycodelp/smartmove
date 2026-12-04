"""What a group taken back, or only partly removed, leaves in the report."""

import errno
import json
import os
import signal

import pytest
from cli_runner import run_cli

from smartmove import cli
from smartmove.core import batches, filesystem, group_commit, mounts

STOPPED = "Not moved, the run stopped before it was flushed; source kept, "


def _linked(src, names="abc"):
    """tree/a, tree/b, ... all links of one file"""
    (src / "tree").mkdir()
    (src / "tree" / names[0]).write_text("linked")
    for name in names[1:]:
        os.link(src / "tree" / names[0], src / "tree" / name)


def _run(*args):
    result = run_cli("--json", "--no-progress", *args)
    return result, json.loads(result.stdout)


@pytest.mark.spec("SAFE-05", "EXIT-04", "OUT-03")
def test_a_group_stopped_while_committed_counts_no_backup(cross_fs, monkeypatch):
    src, dst = cross_fs
    _linked(src, "ab")
    (dst / "tree").mkdir()
    for name in "ab":
        (dst / "tree" / name).write_text("old")
    real_commit, calls = group_commit.commit, []

    def commit(*args, **kwargs):
        calls.append(real_commit(*args, **kwargs))
        if len(calls) == 1:
            os.kill(os.getpid(), signal.SIGINT)  # right after the first backup
        return calls[-1]

    monkeypatch.setattr(group_commit, "commit", commit)

    result, document = _run("-b", src / "tree", dst)

    assert result.returncode == 130
    assert document["backups_created"] == 0
    assert document["failed"] == [
        {
            "path": str(src / "tree" / "a"),
            "reason": STOPPED + "destination rolled back",
        }
    ]
    assert sorted(os.listdir(dst / "tree")) == ["a", "b"]
    assert (dst / "tree" / "a").read_text() == "old"


@pytest.mark.spec("SAFE-05", "EXIT-04")
def test_copies_taken_back_at_a_stop_say_why(cross_fs, monkeypatch):
    src, dst = cross_fs
    (src / "tree").mkdir()
    for name in "abc":
        (src / "tree" / name).write_text(name)
    real_move_entry = filesystem.CrossFilesystemMover.move_entry

    def move_entry(self, source, dest, *args):
        if source.name == "c":
            raise cli.Interrupted(signal.SIGTERM)  # a and b are queued
        real_move_entry(self, source, dest, *args)

    monkeypatch.setattr(filesystem.CrossFilesystemMover, "move_entry", move_entry)

    result, document = _run(src / "tree", dst)

    assert result.returncode == 143
    assert document["failed"] == [
        {
            "path": str(src / "tree" / name),
            "reason": STOPPED + "destination rolled back",
        }
        for name in "ab"
    ]


@pytest.mark.spec("SAFE-05", "CONFL-05", "OUT-03")
def test_a_backup_that_could_not_be_put_back_stays_counted(cross_fs, monkeypatch):
    src, dst = cross_fs
    (src / "f").write_text("new")
    (dst / "f").write_text("old")
    monkeypatch.setattr(batches, "source_unchanged", lambda source, st: False)
    monkeypatch.setattr(batches, "undo_commit", lambda entry: False)

    result, document = _run("-b", src / "f", dst / "f")

    assert result.returncode == 1
    assert document["backups_created"] == 1
    assert document["failed"][0]["reason"].endswith(
        "destination could NOT be fully rolled back (see errors above)"
    )
    assert (dst / "f~").read_text() == "old"


@pytest.mark.spec("SAFE-05")
def test_a_failed_flush_empties_the_batch_it_held(cross_fs, monkeypatch):
    """After the failure the next batch is sized from nothing"""
    src, dst = cross_fs
    (src / "tree").mkdir()
    for name, size in (("a", 5), ("b", 5), ("c", 9), ("d", 1)):
        (src / "tree" / name).write_text("x" * size)
    monkeypatch.setattr(filesystem, "SYNC_BATCH_MAX_BYTES", 10)
    real_sync, flushes = batches.sync_filesystem, []

    def sync(directory, fd):
        flushes.append(directory)
        if len(flushes) == 1:
            raise OSError(errno.EIO, "Input/output error")
        return real_sync(directory, fd)

    monkeypatch.setattr(batches, "sync_filesystem", sync)

    result, document = _run(src / "tree", dst)

    assert result.returncode == 1
    assert len(flushes) == 2  # a+b (failed), then c+d
    assert document["entries_moved"] == 2
    assert sorted(os.listdir(src / "tree")) == ["a", "b"]


@pytest.mark.spec("LINK-07", "METHOD-03")
def test_links_are_kept_without_mount_information(cross_fs, monkeypatch):
    src, dst = cross_fs
    _linked(src, "ab")
    monkeypatch.setattr(mounts, "table", lambda: [])

    result, document = _run(src / "tree", dst)

    assert result.returncode == 0, result.stderr
    assert document["hardlink_groups"] == 1
    a, b = (os.stat(dst / "tree" / name) for name in "ab")
    assert a.st_ino == b.st_ino and a.st_nlink == 2


def _unlink_failing(monkeypatch, directory, removes):
    """The second unlink in directory fails, after removing the entry or not"""
    real_unlink, calls = os.unlink, []

    def unlink(path, *args, **kwargs):
        if os.path.dirname(path) == str(directory):
            calls.append(str(path))
            if len(calls) == 2:
                if removes:
                    real_unlink(path, *args, **kwargs)
                raise OSError(errno.EIO, "Input/output error", str(path))
        return real_unlink(path, *args, **kwargs)

    monkeypatch.setattr(filesystem.os, "unlink", unlink)
    return calls


@pytest.mark.spec("SAFE-05", "OUT-03")
def test_a_source_removed_despite_an_error_counts_as_moved(cross_fs, monkeypatch):
    src, dst = cross_fs
    _linked(src)
    _unlink_failing(monkeypatch, src / "tree", removes=True)

    result, document = _run(src / "tree", dst)

    assert result.returncode == 0, result.stderr
    assert document["entries_moved"] == 3 and document["failed"] == []
    assert not (src / "tree").exists()


@pytest.mark.spec("SAFE-05", "EXIT-03")
def test_a_later_source_that_stays_does_not_stop_the_others(cross_fs, monkeypatch):
    src, dst = cross_fs
    _linked(src)
    calls = _unlink_failing(monkeypatch, src / "tree", removes=False)

    result, document = _run(src / "tree", dst)

    stayed = calls[1]
    assert result.returncode == 1
    assert document["entries_moved"] == 2
    assert document["failed"] == [
        {
            "path": stayed,
            "reason": "Copied but source could not be removed: "
            f"[Errno 5] Input/output error: '{stayed}'",
        }
    ]
    assert os.listdir(src / "tree") == [os.path.basename(stayed)]
    assert sorted(os.listdir(dst / "tree")) == ["a", "b", "c"]


@pytest.mark.spec("LINK-06", "SAFE-05")
def test_a_link_in_another_source_removed_despite_an_error(cross_fs, monkeypatch):
    """That source is then known as moved, not missing"""
    src, dst = cross_fs
    (src / "d").mkdir()
    (src / "d" / "a").write_text("linked")
    os.link(src / "d" / "a", src / "x")
    real_unlink = os.unlink

    def unlink(path, *args, **kwargs):
        real_unlink(path, *args, **kwargs)
        if str(path) == str(src / "x"):
            raise OSError(errno.EIO, "Input/output error", str(path))

    monkeypatch.setattr(filesystem.os, "unlink", unlink)

    result, document = _run(src / "d", src / "x", dst)

    assert result.returncode == 0, result.stderr
    assert document["failed"] == []
    assert os.stat(dst / "d" / "a").st_ino == os.stat(dst / "x").st_ino


@pytest.mark.spec("LINK-01")
def test_a_link_seen_through_two_paths_is_one_link(cross_fs):
    src, _dst = cross_fs
    _linked(src, "ab")
    os.symlink(src / "tree", src / "alias")
    mover = filesystem.CrossFilesystemMover(
        src / "tree", _dst / "tree", quiet=True, show_progress=False
    )
    key = next(iter(mover.source_scan.groups))
    mover.source_scan.groups[key].append(src / "alias" / "b")

    assert mover.find_hardlinks(src / "tree" / "a") == [
        src / "tree" / "a",
        src / "tree" / "b",
    ]
