"""Contracts of cross-filesystem moves: report entries, batches, space,
durability per filesystem, directory privacy and the -v transcript."""

from __future__ import annotations

import errno
import logging
import os
import re
import signal
import socket
import stat
import subprocess
from pathlib import Path

import pytest
from cli_runner import run_cli

from smartmove.core import batches, group_commit
from smartmove.core import filesystem as fs_module
from smartmove.core.filesystem import CrossFilesystemMover
from smartmove.core.ledger import CREATED_IN_THIS_RUN, RunLedger
from smartmove.core.policy import ConflictPolicy

EIO = OSError(errno.EIO, "I/O error")


def _mover(src, dst, **kwargs):
    kwargs.setdefault("quiet", True)
    kwargs.setdefault("show_progress", False)
    return CrossFilesystemMover(src, dst, **kwargs)


def _tree(root, files):
    """files: {relative path: content}"""
    for rel, content in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)


@pytest.fixture
def tree(cross_fs):
    src_base, dst_base = cross_fs
    src = src_base / "tree"
    _tree(src, {"a": "A", "sub/b": "B"})
    return src, dst_base / "tree"


# --- free space (SAFE-09) ---------------------------------------------------


@pytest.mark.spec("SAFE-09")
@pytest.mark.parametrize("free, accepted", [(110, True), (109, False)])
def test_free_space_must_exceed_the_data_by_ten_percent(
    cross_fs, monkeypatch, free, accepted
):
    src_base, dst_base = cross_fs
    (src_base / "f").write_bytes(b"x" * 100)
    monkeypatch.setattr(
        fs_module.shutil,
        "disk_usage",
        lambda path: type("Usage", (), {"free": free})(),
    )
    if accepted:
        _mover(src_base / "f", dst_base / "f")
        return
    with pytest.raises(ValueError) as exc:
        _mover(src_base / "f", dst_base / "f")
    assert (
        str(exc.value) == f"Insufficient space: need 100 bytes, have {free} available"
    )


# --- batches (SAFE-03) ------------------------------------------------------


def _flushes(src_base, dst_base, monkeypatch, count, size):
    """Number of source files still present at each syncfs of the move"""
    src = src_base / "batch"
    _tree(src, {f"f{i:02d}": "x" * size for i in range(count)})
    remaining = []
    real_sync = batches.sync_filesystem

    def spy(directory, fd):
        remaining.append(sum(1 for _ in src.iterdir()))
        real_sync(directory, fd)

    monkeypatch.setattr(batches, "sync_filesystem", spy)
    mover = _mover(src, dst_base / "batch")
    assert mover.move_directory()
    assert not src.exists()
    return remaining


@pytest.mark.spec("SAFE-03")
def test_a_batch_is_flushed_when_it_reaches_the_entry_limit(cross_fs, monkeypatch):
    monkeypatch.setattr(fs_module, "SYNC_BATCH_MAX_ENTRIES", 2)
    assert _flushes(*cross_fs, monkeypatch, count=5, size=0) == [5, 3, 1]


@pytest.mark.spec("SAFE-03")
def test_a_batch_is_flushed_when_it_reaches_the_byte_limit(cross_fs, monkeypatch):
    monkeypatch.setattr(fs_module, "SYNC_BATCH_MAX_BYTES", 10)
    assert _flushes(*cross_fs, monkeypatch, count=5, size=5) == [5, 3, 1]


@pytest.mark.spec("SAFE-03")
def test_the_byte_count_restarts_after_each_flush(cross_fs, monkeypatch):
    monkeypatch.setattr(fs_module, "SYNC_BATCH_MAX_BYTES", 10)
    # 3 + 3 + 3 + 3 = 12 >= 10, twice; nothing left for a third flush
    assert _flushes(*cross_fs, monkeypatch, count=8, size=3) == [8, 4]


@pytest.mark.spec("SAFE-03")
def test_every_destination_filesystem_of_a_batch_is_flushed(cross_fs, tmp_path):
    src_base, dst_base = cross_fs
    on_a = dst_base / "a" / "f"
    on_b = src_base / "b" / "f"  # cross_fs: another filesystem
    also_on_a = dst_base / "c" / "g"
    for path in (on_a, on_b, also_on_a):
        path.parent.mkdir(parents=True)
    batch = [
        ([(tmp_path / "s1", on_a), (tmp_path / "s2", on_b)],),
        ([(tmp_path / "s3", also_on_a)],),
    ]

    targets = CrossFilesystemMover._sync_targets(batch)

    devices = sorted(os.stat(t).st_dev for t in targets.values())
    assert devices == sorted(targets)
    assert len(targets) == 2
    assert devices == sorted({os.stat(on_a.parent).st_dev, os.stat(on_b.parent).st_dev})


# --- report entries: what failed or was skipped, and why --------------------


def _failed(mover):
    return [(path, reason) for path, reason in mover.report.failed]


@pytest.mark.spec("ENTRY-03")
def test_a_socket_fails_and_stays(cross_fs):
    src_base, dst_base = cross_fs
    path = src_base / "sock"
    server = socket.socket(socket.AF_UNIX)
    server.bind(str(path))
    try:
        mover = _mover(path, dst_base / "sock")
        mover.move_file()
    finally:
        server.close()
    assert _failed(mover) == [(path, "Unsupported file type (socket), left in place")]
    assert path.exists()


@pytest.mark.spec("SAFE-05")
def test_a_failed_copy_names_the_source(tree, monkeypatch):
    src, dst = tree

    def fail(*args):
        raise EIO

    monkeypatch.setattr(fs_module, "copy_regular", fail)
    mover = _mover(src / "a", dst / "a")
    mover.move_file()

    assert _failed(mover) == [
        (src / "a", "Copy failed, source kept: [Errno 5] I/O error")
    ]
    assert (src / "a").read_text() == "A" and not (dst / "a").exists()


@pytest.mark.spec("SAFE-03", "SAFE-05")
def test_a_failed_flush_keeps_the_sources_and_says_so(tree, monkeypatch):
    src, dst = tree

    def fail(directory, fd):
        raise EIO

    monkeypatch.setattr(batches, "sync_filesystem", fail)
    mover = _mover(src / "a", dst.parent / "a")
    mover.move_file()

    assert _failed(mover) == [
        (
            src / "a",
            "Not moved, destination flush failed ([Errno 5] I/O error); "
            "source kept, destination rolled back",
        )
    ]
    assert (src / "a").exists() and not (dst.parent / "a").exists()


@pytest.mark.spec("SAFE-04")
def test_a_source_changed_after_its_copy_is_kept_and_reported(tree, monkeypatch):
    src, dst = tree
    real_sync = batches.sync_filesystem

    def change_then_sync(directory, fd):
        with open(src / "a", "a") as f:
            f.write("more")
        real_sync(directory, fd)

    monkeypatch.setattr(batches, "sync_filesystem", change_then_sync)
    mover = _mover(src / "a", dst.parent / "a")
    mover.move_file()

    assert _failed(mover) == [
        (
            src / "a",
            "Not moved, the source changed after it was copied; "
            "source kept, destination rolled back",
        )
    ]


@pytest.mark.spec("VERIFY-01")
def test_a_copy_that_differs_on_disk_is_reported(tree, monkeypatch):
    src, dst = tree
    monkeypatch.setattr(batches, "disk_digest", lambda path: b"different")
    mover = _mover(src / "a", dst.parent / "a", verify=True)
    mover.move_file()

    assert _failed(mover) == [
        (
            src / "a",
            "Not moved, verification failed: the copy on disk differs; "
            "source kept, destination rolled back",
        )
    ]


@pytest.mark.spec("VERIFY-01")
def test_a_copy_that_cannot_be_read_back_is_not_verified(tree, monkeypatch, caplog):
    src, dst = tree

    def unreadable(path):
        raise EIO

    monkeypatch.setattr(batches, "disk_digest", unreadable)
    mover = _mover(src / "a", dst.parent / "a", verify=True)
    with caplog.at_level(logging.ERROR):
        mover.move_file()

    assert (src / "a").exists()
    assert mover.report.verified_files == 0
    assert (
        f"Cannot read back {dst.parent / 'a'} for verification: [Errno 5] I/O error"
        in caplog.text
    )


@pytest.mark.spec("SAFE-05")
def test_a_rollback_that_fails_is_reported(tree, monkeypatch):
    src, dst = tree

    def fail(directory, fd):
        raise EIO

    monkeypatch.setattr(batches, "sync_filesystem", fail)
    monkeypatch.setattr(batches, "undo_commit", lambda committed: False)
    mover = _mover(src / "a", dst.parent / "a")
    mover.move_file()

    ((path, reason),) = _failed(mover)
    assert path == src / "a"
    assert reason.endswith(
        "source kept, destination could NOT be fully rolled back (see errors above)"
    )


@pytest.mark.spec("SAFE-06")
def test_a_group_whose_first_source_cannot_be_removed_is_taken_back(
    cross_fs, monkeypatch
):
    src_base, dst_base = cross_fs
    src = src_base / "tree"
    _tree(src, {"a": "A"})
    os.link(src / "a", src / "b")
    real_unlink = os.unlink
    refused = []

    def unlink(path, *args, **kwargs):
        if not refused and os.path.dirname(path) == str(src):
            refused.append(path)  # the first source of the group, whichever it is
            raise PermissionError(errno.EACCES, "Permission denied")
        return real_unlink(path, *args, **kwargs)

    monkeypatch.setattr(fs_module.os, "unlink", unlink)
    mover = _mover(src, dst_base / "tree")
    mover.move_directory()

    assert [path for path, _ in _failed(mover)] == [src / "a"]
    assert _failed(mover)[0][1].startswith(
        "Not moved, the source could not be removed ([Errno 13] Permission denied)"
    )
    assert (src / "a").exists() and (src / "b").exists()
    assert not (dst_base / "tree" / "a").exists()
    assert mover.report.entries_moved == 0


@pytest.mark.spec("SAFE-06")
def test_a_later_source_that_cannot_be_removed_keeps_the_copy(cross_fs, monkeypatch):
    """Once one link is gone, the copy is the data: it stays"""
    src_base, dst_base = cross_fs
    src = src_base / "tree"
    _tree(src, {"a": "A"})
    os.link(src / "a", src / "b")
    real_unlink = os.unlink
    removed = []

    def unlink(path, *args, **kwargs):
        if os.path.dirname(path) == str(src):
            if removed:
                raise PermissionError(errno.EACCES, "Permission denied")
            removed.append(path)
        return real_unlink(path, *args, **kwargs)

    monkeypatch.setattr(fs_module.os, "unlink", unlink)
    mover = _mover(src, dst_base / "tree")
    mover.move_directory()

    kept = src / ("b" if removed[0].name == "a" else "a")
    assert _failed(mover) == [
        (kept, "Copied but source could not be removed: [Errno 13] Permission denied")
    ]
    assert (dst_base / "tree" / "a").read_text() == "A"
    assert mover.report.entries_moved == 1


@pytest.mark.spec("ENTRY-04")
def test_an_unreadable_directory_is_reported_by_path(cross_fs):
    if os.geteuid() == 0:
        pytest.skip("root reads every directory")
    src_base, dst_base = cross_fs
    src = src_base / "tree"
    _tree(src, {"locked/f": "x", "ok": "y"})
    os.chmod(src / "locked", 0)
    try:
        mover = _mover(src, dst_base / "tree")
        mover.move_directory()
    finally:
        os.chmod(src / "locked", 0o755)

    assert (
        src / "locked",
        "Cannot read directory, its contents were left in place: Permission denied",
    ) in _failed(mover)


@pytest.mark.spec("ENTRY-04")
def test_a_destination_directory_that_cannot_be_created_is_reported(tree, monkeypatch):
    src, dst = tree
    real_mkdir = os.mkdir

    def mkdir(path, *args, **kwargs):
        if str(path) == str(dst / "sub"):
            raise PermissionError(errno.EACCES, "Permission denied")
        return real_mkdir(path, *args, **kwargs)

    monkeypatch.setattr(fs_module.os, "mkdir", mkdir)
    mover = _mover(src, dst)
    mover.move_directory()

    assert _failed(mover) == [
        (
            src / "sub",
            "Cannot create destination directory: [Errno 13] Permission denied",
        )
    ]
    assert (src / "sub" / "b").exists()


@pytest.mark.spec("META-02")
def test_directory_metadata_is_retried_once_after_an_error(tree, monkeypatch):
    src, dst = tree
    (src / "sub").chmod(0o751)
    real_apply = fs_module.apply_directory_metadata
    failed = []

    def fail_first(path, st):
        if path not in failed:
            failed.append(path)
            raise EIO
        real_apply(path, st)

    monkeypatch.setattr(fs_module, "apply_directory_metadata", fail_first)
    mover = _mover(src, dst)
    mover.move_directory()

    assert sorted(failed) == sorted([dst, dst / "sub"])
    assert _failed(mover) == []
    assert stat.S_IMODE(os.stat(dst / "sub").st_mode) == 0o751


@pytest.mark.spec("META-02")
def test_directory_metadata_that_cannot_be_applied_is_reported(tree, monkeypatch):
    src, dst = tree

    def fail(path, st):
        raise EIO

    monkeypatch.setattr(fs_module, "apply_directory_metadata", fail)
    mover = _mover(src, dst)
    mover.move_directory()

    assert sorted(_failed(mover)) == sorted(
        [
            (dst, "Could not apply directory metadata: [Errno 5] I/O error"),
            (dst / "sub", "Could not apply directory metadata: [Errno 5] I/O error"),
        ]
    )


@pytest.mark.spec("META-02", "EXIT-04")
def test_an_interruption_while_applying_metadata_finishes_every_directory(
    tree, monkeypatch
):
    src, dst = tree
    real_apply = fs_module.apply_directory_metadata
    applied, interrupted = [], []

    def interrupt_once(path, st):
        if not interrupted:
            interrupted.append(path)
            os.kill(os.getpid(), signal.SIGINT)  # a real Ctrl-C, mid-step
        applied.append(path)
        real_apply(path, st)

    monkeypatch.setattr(fs_module, "apply_directory_metadata", interrupt_once)
    mover = _mover(src, dst)
    with pytest.raises(KeyboardInterrupt):
        mover.move_directory()

    assert interrupted
    assert sorted(applied) == sorted([dst, dst / "sub"])  # every one, then the signal
    assert stat.S_IMODE(os.stat(dst / "sub").st_mode) != 0o700
    assert stat.S_IMODE(os.stat(dst).st_mode) != 0o700


@pytest.mark.spec("META-02", "EXIT-04")
@pytest.mark.parametrize(
    "layout, nth",
    [
        ({"a": "A", "sub/b": "B"}, 1),  # the walk creates the top directory
        ({"a": "A", "sub/b": "B"}, 2),  # and then sub
        ({"h1": "L", "sub/h2": None}, 2),  # sub created for h1's group's link
    ],
)
def test_a_signal_right_after_creating_a_directory_still_gives_it_its_metadata(
    cross_fs, monkeypatch, layout, nth
):
    src_base, dst_base = cross_fs
    src, dst = src_base / "tree", dst_base / "tree"
    _tree(src, {k: v for k, v in layout.items() if v is not None})
    for rel, content in layout.items():
        if content is None:  # a hardlink of the file before it
            (src / rel).parent.mkdir(parents=True, exist_ok=True)
            os.link(src / "h1", src / rel)
    os.chmod(src / "sub", 0o755)
    real_mkdir, made = os.mkdir, []

    def mkdir_then_signal(path, *args, **kwargs):
        real_mkdir(path, *args, **kwargs)
        if str(path).startswith(str(dst)):
            made.append(path)
            if len(made) == nth:
                os.kill(os.getpid(), signal.SIGINT)  # handled right after mkdir

    monkeypatch.setattr(os, "mkdir", mkdir_then_signal)
    with pytest.raises(KeyboardInterrupt):
        _mover(src, dst).move_directory()

    assert len(made) >= nth
    for path in made:
        assert stat.S_IMODE(os.stat(path).st_mode) != 0o700, path


@pytest.mark.spec("SAFE-07")
def test_a_temporary_file_that_cannot_be_removed_is_a_failure(tree, monkeypatch):
    src, dst = tree
    monkeypatch.setattr(group_commit, "remove_quietly", lambda path: False)
    monkeypatch.setattr(fs_module, "remove_quietly", lambda path: False)
    mover = _mover(src / "a", dst.parent / "a")
    mover.move_file()

    temps = [
        p
        for p, reason in _failed(mover)
        if reason == "Temporary file could not be removed"
    ]
    assert len(temps) == 1 and temps[0].parent == dst.parent


@pytest.mark.spec("SAFE-07")
def test_no_temporary_file_stays_tracked_after_a_move(tree):
    src, dst = tree
    mover = _mover(src, dst)
    assert mover.move_directory()
    assert mover.temp_files == set()


# --- conflicts of a hardlink group (CONFL-01, CONFL-09) ---------------------


@pytest.mark.spec("CONFL-01", "LINK-02")
def test_every_conflict_of_a_group_is_reported(cross_fs):
    src_base, dst_base = cross_fs
    src, dst = src_base / "tree", dst_base / "tree"
    _tree(src, {"a": "A"})
    os.link(src / "a", src / "b")
    (dst / "a").mkdir(parents=True)
    (dst / "b").mkdir()

    mover = _mover(src, dst)
    mover.move_directory()

    assert sorted(mover.report.skipped) == [
        (dst / "a", "Cannot replace a directory"),
        (dst / "b", "Cannot replace a directory"),
    ]
    assert (src / "a").exists() and (src / "b").exists()


@pytest.mark.spec("CONFL-01", "LINK-02")
def test_a_group_member_under_a_symlink_loop_is_a_conflict(cross_fs):
    src_base, dst_base = cross_fs
    src, dst = src_base / "tree", dst_base / "tree"
    _tree(src, {"b/f": "group", "c/d/.keep": "", "plain": "p"})
    os.link(src / "b" / "f", src / "c" / "d" / "f")
    (dst / "c").mkdir(parents=True)
    os.symlink("d", dst / "c" / "d")  # resolving it loops

    mover = _mover(src, dst)
    assert mover.move_directory() is False

    reason = "Destination parent is not a directory"
    non_dir = "Cannot replace a non-directory with a directory"
    assert sorted(mover.report.skipped) == [
        (dst / "c" / "d", non_dir),
        (dst / "c" / "d", reason),
    ]
    assert mover.report.failed == []
    assert (src / "b" / "f").exists() and (src / "c" / "d" / "f").exists()
    assert (dst / "plain").read_text() == "p" and not (src / "plain").exists()


@pytest.mark.spec("CONFL-01", "LINK-02", "SAFE-08")
def test_a_group_is_never_written_through_a_destination_symlink(cross_fs):
    src_base, dst_base = cross_fs
    src, dst = src_base / "tree", dst_base / "tree"
    _tree(src, {"g": "group", "b/a/.keep": ""})
    os.link(src / "g", src / "b" / "a" / "f")
    (dst / "b").mkdir(parents=True)
    (dst_base / "elsewhere").mkdir()
    os.symlink(dst_base / "elsewhere", dst / "b" / "a")

    mover = _mover(src, dst)
    mover.move_directory()

    assert (dst / "b" / "a", "Destination parent is not a directory") in (
        mover.report.skipped
    )
    assert list((dst_base / "elsewhere").iterdir()) == []
    assert (src / "g").exists() and (src / "b" / "a" / "f").exists()


@pytest.mark.spec("CONFL-05", "CONFL-09")
@pytest.mark.parametrize("created", [("a", "a~"), ("a~", "a")])
def test_entries_are_moved_in_name_order_whatever_the_directory_order(
    cross_fs, created
):
    src_base, dst_base = cross_fs
    src, dst = src_base / "tree", dst_base / "tree"
    src.mkdir()
    for name in created:
        (src / name).write_text(f"new {name}")
    _tree(dst, {"a": "old"})

    mover = _mover(src, dst, policy=ConflictPolicy(backup=True))
    mover.move_directory()

    assert mover.report.skipped == [(dst / "a~", CREATED_IN_THIS_RUN)]
    assert (dst / "a").read_text() == "new a"
    assert (dst / "a~").read_text() == "old"


@pytest.mark.spec("CONFL-05", "LINK-02", "DRY-02")
@pytest.mark.parametrize("dry_run", [False, True])
def test_a_backup_never_takes_the_name_of_a_link_of_the_same_group(cross_fs, dry_run):
    src_base, dst_base = cross_fs
    src, dst = src_base / "tree", dst_base / "tree"
    _tree(src, {"a": "new"})
    os.link(src / "a", src / "a~")
    _tree(dst, {"a": "old"})

    mover = _mover(src, dst, dry_run=dry_run, policy=ConflictPolicy(backup=True))
    mover.move_directory()

    report = mover.report
    assert (report.skipped, report.entries_moved, report.backups_created) == (
        [],
        2,
        1,
    )
    if not dry_run:
        assert (dst / "a.~1~").read_text() == "old"
        assert os.path.samefile(dst / "a", dst / "a~")
        assert (dst / "a").read_text() == "new"


@pytest.mark.spec("CONFL-09")
def test_entries_created_by_this_run_are_never_replaced(cross_fs, caplog):
    src_base, dst_base = cross_fs
    src, dst = src_base / "tree", dst_base / "tree"
    _tree(src, {"a": "new"})
    os.link(src / "a", src / "b")
    _tree(dst, {"a": "moved earlier", "b": "moved earlier"})
    ledger = RunLedger(dry_run=False)
    ledger.record(dst / "a")
    ledger.record(dst / "b")

    mover = _mover(src, dst, ledger=ledger, policy=ConflictPolicy(force=True))
    with caplog.at_level(logging.WARNING):
        mover.move_directory()

    reason = "Would overwrite an entry created earlier in this run"
    assert sorted(mover.report.skipped) == [(dst / "a", reason), (dst / "b", reason)]
    assert sorted(caplog.messages) == [  # not forceable: no --force hint
        f"{reason}, skipped: {dst / 'a'}",
        f"{reason}, skipped: {dst / 'b'}",
    ]
    assert (dst / "a").read_text() == (dst / "b").read_text() == "moved earlier"


@pytest.mark.spec("CONFL-01")
def test_a_file_where_a_directory_goes_is_reported(tree):
    src, dst = tree
    dst.mkdir(parents=True)
    (dst / "sub").write_text("a file")

    mover = _mover(src, dst)
    mover.move_directory()

    assert mover.report.skipped == [
        (dst / "sub", "Cannot replace a non-directory with a directory")
    ]
    assert (src / "sub" / "b").exists()


# --- counters (OUT-04, DRY-02) ----------------------------------------------


@pytest.mark.spec("OUT-04", "DRY-02")
@pytest.mark.parametrize("dry_run", [False, True])
def test_every_created_directory_is_counted(cross_fs, dry_run):
    src_base, dst_base = cross_fs
    src = src_base / "tree"
    _tree(src, {"a/b/c/f": "x", "d/g": "y"})
    mover = _mover(src, dst_base / "tree", dry_run=dry_run)
    mover.move_directory()
    assert mover.report.directories_created == 5  # tree, a, a/b, a/b/c, d


@pytest.mark.spec("CONFL-05", "DRY-02")
def test_a_dry_run_counts_every_planned_backup(cross_fs):
    src_base, dst_base = cross_fs
    src, dst = src_base / "tree", dst_base / "tree"
    _tree(src, {"a": "new", "b": "new"})
    _tree(dst, {"a": "old", "b": "old"})
    mover = _mover(src, dst, dry_run=True, policy=ConflictPolicy(backup=True))
    mover.move_directory()
    assert mover.report.backups_created == 2


# --- directory privacy while moving (SAFE-01) -------------------------------


@pytest.mark.spec("SAFE-01", "META-02")
def test_created_directories_are_private_until_the_end(cross_fs, monkeypatch):
    src_base, dst_base = cross_fs
    src, dst = src_base / "tree", dst_base / "tree"
    _tree(src, {"one/f": "x", "two/g": "y"})
    os.link(src / "one" / "f", src / "two" / "f-link")  # second link: _mirror_parents
    for d in (src, src / "one", src / "two"):
        os.chmod(d, 0o755)
    modes = []
    real_commit = group_commit.commit

    def spy(temp, final, *args, **kwargs):
        modes.append(stat.S_IMODE(os.stat(final.parent).st_mode))
        return real_commit(temp, final, *args, **kwargs)

    monkeypatch.setattr(group_commit, "commit", spy)
    old_umask = os.umask(0o022)
    try:
        assert _mover(src, dst).move_directory()
    finally:
        os.umask(old_umask)

    assert modes and all(mode == 0o700 for mode in modes), modes
    assert stat.S_IMODE(os.stat(dst / "two").st_mode) == 0o755


# --- the -v transcript (OUT-02) ---------------------------------------------

TIMESTAMP = r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2},\d{3} - "


def _transcript(capsys, mover):
    lines = capsys.readouterr().out.splitlines()
    for line in lines:
        assert re.match(TIMESTAMP, line), line
    return [re.sub(TIMESTAMP, "", line) for line in lines]


@pytest.mark.spec("OUT-02")
def test_verbose_transcript_of_a_move(cross_fs, capsys):
    src_base, dst_base = cross_fs
    src, dst = src_base / "tree", dst_base / "tree"
    _tree(src, {"a": "A"})
    os.link(src / "a", src / "b")
    mover = _mover(src, dst, quiet=False, verbose=True)
    capsys.readouterr()
    assert mover.move_directory()

    lines = _transcript(capsys, mover)
    first = "a" if lines[0] == f"✓ Created: {dst / 'a'}" else "b"
    second = "b" if first == "a" else "a"
    assert lines == [
        f"✓ Created: {dst / first}",
        f"✓ Removed: {src / first}",
        f"✓ Linked: {dst / second}",
        f"✓ Removed: {src / second}",
        f"✓ Removed empty directory: {src}",
    ]


@pytest.mark.spec("OUT-02", "DRY-01")
def test_verbose_transcript_of_a_dry_run(cross_fs, capsys):
    src_base, dst_base = cross_fs
    src, dst = src_base / "tree", dst_base / "tree"
    _tree(src, {"a": "A", "sub/c": "C"})
    os.link(src / "a", src / "b")
    _tree(dst, {"sub/c": "existing"})
    mover = _mover(src, dst, quiet=False, verbose=True, dry_run=True)
    capsys.readouterr()
    mover.move_directory()

    lines = _transcript(capsys, mover)
    created = [line for line in lines if line.startswith("Would create: ")]
    linked = [line for line in lines if line.startswith("Would link: ")]
    assert len(created) == 1 and len(linked) == 1
    assert {created[0][len("Would create: ") :], linked[0][len("Would link: ") :]} == {
        str(dst / "a"),
        str(dst / "b"),
    }
    assert f"Would remove: {src / 'a'}" in lines
    assert f"Would remove: {src / 'b'}" in lines
    assert f"Would skip: {dst / 'sub' / 'c'}" in lines
    assert not any(line.startswith(("✓", "Skipped")) for line in lines)


# --- construction, races, the run's names, dry-run view ---------------------


def test_an_unknown_outside_links_mode_is_refused(tree):
    src, dst = tree
    with pytest.raises(ValueError) as exc:
        _mover(src, dst, outside_links="copy")
    assert str(exc.value) == "Invalid outside_links mode: 'copy'"


@pytest.mark.spec("SAFE-01", "SAFE-05", "LINK-02")
def test_a_name_taken_during_the_commit_rolls_the_group_back(cross_fs, monkeypatch):
    src_base, dst_base = cross_fs
    src, dst = src_base / "tree", dst_base / "tree"
    _tree(src, {"a": "A"})
    os.link(src / "a", src / "b")
    real_commit = group_commit.commit
    finals = []

    def taken_on_second(temp, final, *args, **kwargs):
        finals.append(final)
        if len(finals) == 2:
            raise fs_module.DestinationConflict(final, "Destination exists", True)
        return real_commit(temp, final, *args, **kwargs)

    monkeypatch.setattr(group_commit, "commit", taken_on_second)
    mover = _mover(src, dst)
    mover.move_directory()

    assert mover.report.skipped == [(finals[1], "Destination exists")]
    assert not finals[0].exists()  # the first name was rolled back
    assert (src / "a").exists() and (src / "b").exists()


@pytest.mark.spec("CONFL-05", "CONFL-09")
def test_a_backup_never_takes_a_name_of_this_run(cross_fs):
    src_base, dst_base = cross_fs
    (src_base / "f").write_text("new")
    (dst_base / "f").write_text("old")
    ledger = RunLedger(dry_run=False)
    ledger.record(dst_base / "f~")  # planned by this run, not on disk yet

    mover = _mover(
        src_base / "f",
        dst_base / "f",
        ledger=ledger,
        policy=ConflictPolicy(backup=True),
    )
    mover.move_file()

    assert (dst_base / "f.~1~").read_text() == "old"
    assert not (dst_base / "f~").exists()
    assert (dst_base / "f").read_text() == "new"


@pytest.mark.spec("DRY-02", "CONFL-01")
def test_a_dry_run_sees_planned_files_as_parents(cross_fs):
    src_base, dst_base = cross_fs
    (src_base / "x").write_text("a file planned at dst/x")
    (src_base / "y").write_text("y")
    ledger = RunLedger(dry_run=True)
    ledger.record(dst_base / "x", source=src_base / "x")

    mover = _mover(src_base / "y", dst_base / "x" / "y", dry_run=True, ledger=ledger)
    mover.move_file()

    assert mover.report.skipped == [
        (dst_base / "x", "Destination parent is not a directory")
    ]


@pytest.mark.spec("ENTRY-01")
def test_a_source_that_vanished_before_its_move_is_reported(tree, monkeypatch):
    src, dst = tree
    mover = _mover(src / "a", dst.parent / "a")
    real_lstat = os.lstat

    def lstat(path, *args, **kwargs):
        if str(path) == str(src / "a"):
            raise FileNotFoundError(errno.ENOENT, "No such file or directory")
        return real_lstat(path, *args, **kwargs)

    monkeypatch.setattr(fs_module.os, "lstat", lstat)
    mover.move_file()

    assert _failed(mover) == [
        (src / "a", "Cannot read source: [Errno 2] No such file or directory")
    ]


@pytest.mark.spec("LINK-02")
def test_a_group_whose_destinations_cannot_be_mapped_fails_once(cross_fs, monkeypatch):
    src_base, dst_base = cross_fs
    src = src_base / "tree"
    _tree(src, {"a": "A"})
    os.link(src / "a", src / "b")
    mover = _mover(src, dst_base / "tree")

    def unmappable(path):
        raise ValueError("outside every known root")

    monkeypatch.setattr(mover, "map_hardlink_destination", unmappable)
    mover.move_directory()

    ((path, reason),) = _failed(mover)
    assert path in (src / "a", src / "b")
    assert reason == "Cannot map hardlink destination: outside every known root"
    assert (src / "a").exists() and (src / "b").exists()


@pytest.mark.spec("LINK-04")
def test_a_link_moved_away_after_the_scan_stays_an_outside_link(cross_fs):
    src_base, dst_base = cross_fs
    src = src_base / "tree"
    _tree(src, {"a": "A"})
    os.link(src / "a", src / "b")
    mover = _mover(src, dst_base / "tree")
    (src_base / "elsewhere").mkdir()
    os.rename(src / "b", src_base / "elsewhere" / "b")  # still a link, not in src

    mover.move_directory()

    assert _failed(mover) == []
    assert sorted(p.name for p in (dst_base / "tree").iterdir()) == ["a"]
    assert mover.report.outside_links == [src / "a"]


# --- hardlinks in other sources and outside links (LINK-05, LINK-06) --------


@pytest.mark.spec("LINK-06")
def test_only_the_other_sources_are_scanned_for_links(cross_fs, monkeypatch):
    src_base, dst_base = cross_fs
    a, b = src_base / "A", src_base / "B"
    _tree(a, {"f": "x"})
    b.mkdir()
    os.link(a / "f", b / "g")
    ledger = RunLedger(dry_run=True)
    ledger.plan_move(a, dst_base / "A")
    ledger.plan_move(b, dst_base / "B")
    mover = _mover(a, dst_base / "A", dry_run=True, ledger=ledger)
    scanned = []
    real_scan = fs_module.scanner.scan_source

    def spy(path):
        scanned.append(path)
        return real_scan(path)

    monkeypatch.setattr(fs_module.scanner, "scan_source", spy)

    assert mover.find_hardlinks(a / "f") == [a / "f", b / "g"]
    assert scanned == [b]


@pytest.mark.spec("LINK-06")
def test_a_complete_group_scans_no_other_source(cross_fs, monkeypatch):
    src_base, dst_base = cross_fs
    a = src_base / "A"
    _tree(a, {"f": "x"})
    os.link(a / "f", a / "g")
    ledger = RunLedger(dry_run=True)
    ledger.plan_move(a, dst_base / "A")
    ledger.plan_move(src_base / "B", dst_base / "B")
    mover = _mover(a, dst_base / "A", dry_run=True, ledger=ledger)

    def needless(*args):
        pytest.fail("the group is complete: no other source needs a scan")

    monkeypatch.setattr(ledger, "links_in_other_sources", needless)

    assert sorted(mover.find_hardlinks(a / "f")) == [a / "f", a / "g"]


@pytest.mark.spec("LINK-05")
def test_move_mode_finds_links_outside_the_source(cross_fs):
    src_base, dst_base = cross_fs
    src = src_base / "tree"
    _tree(src, {"a": "A"})
    (src_base / "outside").mkdir()
    os.link(src / "a", src_base / "outside" / "a2")
    mover = _mover(src, dst_base / "tree", dry_run=True, outside_links="move")

    assert mover.find_hardlinks(src / "a") == [src / "a", src_base / "outside" / "a2"]


@pytest.mark.spec("LINK-05")
def test_an_alias_of_a_found_link_does_not_hide_the_next_one(cross_fs):
    src_base, dst_base = cross_fs
    src = src_base / "tree"
    _tree(src, {"a": "A"})
    (src_base / "outside").mkdir()
    os.link(src / "a", src_base / "outside" / "a2")
    os.symlink(src, src_base / "view")  # src_base/view/a is the entry src/a
    mover = _mover(src, dst_base / "tree", dry_run=True, outside_links="move")
    key = fs_module.scanner.inode_key((src / "a").stat())
    mover.hardlink_index = {key: [src_base / "view" / "a", src_base / "outside" / "a2"]}

    assert mover.find_hardlinks(src / "a") == [src / "a", src_base / "outside" / "a2"]


@pytest.mark.spec("LINK-05")
def test_a_stale_index_entry_that_only_looks_alike_is_not_a_link(cross_fs):
    src_base, dst_base = cross_fs
    src = src_base / "tree"
    _tree(src, {"a": "A"})
    os.link(src / "a", src_base / "a2")
    (src_base / "twin").write_text("A")  # another inode, same size
    st = (src / "a").stat()
    os.chmod(src_base / "twin", stat.S_IMODE(st.st_mode))
    os.utime(src_base / "twin", ns=(st.st_atime_ns, st.st_mtime_ns))
    mover = _mover(src, dst_base / "tree", dry_run=True, outside_links="move")
    key = fs_module.scanner.inode_key(st)
    mover.hardlink_index = {key: [src_base / "twin", src_base / "a2"]}

    assert mover.find_hardlinks(src / "a") == [src / "a", src_base / "a2"]


# --- what the user sees (OUT-02)---------------------------------------------


@pytest.mark.spec("OUT-02")
def test_quiet_prints_nothing_even_with_a_progress_bar(cross_fs, capsys):
    src_base, dst_base = cross_fs
    src = src_base / "tree"
    _tree(src, {f"f{i}": "x" for i in range(12)})
    mover = _mover(src, dst_base / "tree", quiet=True, show_progress=True)
    capsys.readouterr()
    assert mover.move_directory()
    assert capsys.readouterr().out == ""


@pytest.mark.spec("OUT-02")
def test_verbose_replaces_the_progress_bar_with_one_line_per_action(cross_fs, capsys):
    src_base, dst_base = cross_fs
    src = src_base / "tree"
    _tree(src, {f"f{i}": "x" for i in range(12)})
    mover = _mover(
        src, dst_base / "tree", quiet=False, verbose=True, show_progress=True
    )
    capsys.readouterr()
    assert mover.move_directory()

    lines = _transcript(capsys, mover)  # every line is a timestamped action
    assert len([line for line in lines if line.startswith("✓ Created: ")]) == 12


@pytest.mark.spec("CONFL-03", "OUT-01")
def test_warnings_and_errors_name_the_path_and_the_reason(cross_fs, caplog):
    src_base, dst_base = cross_fs
    (src_base / "f").write_text("new")
    (dst_base / "f").write_text("old")
    path = src_base / "sock"
    server = socket.socket(socket.AF_UNIX)
    server.bind(str(path))
    try:
        with caplog.at_level(logging.WARNING):
            _mover(src_base / "f", dst_base / "f").move_file()
            _mover(path, dst_base / "sock").move_file()
    finally:
        server.close()

    assert caplog.messages == [
        f"Destination exists, skipped: {dst_base / 'f'} (use --force to overwrite)",
        f"Unsupported file type (socket), left in place: {path}",
    ]


@pytest.mark.spec("CONFL-01")
def test_a_structural_conflict_does_not_suggest_force(tree, caplog):
    src, dst = tree
    dst.mkdir(parents=True)
    (dst / "sub").write_text("a file")
    with caplog.at_level(logging.WARNING):
        _mover(src, dst).move_directory()
    assert caplog.messages == [
        f"Cannot replace a non-directory with a directory, skipped: {dst / 'sub'}"
    ]


@pytest.mark.spec("CONFL-06", "OUT-02")
def test_verbose_transcript_of_an_up_to_date_file(cross_fs, capsys):
    src_base, dst_base = cross_fs
    (src_base / "f").write_text("older source")
    os.utime(src_base / "f", (1_000_000_000, 1_000_000_000))
    (dst_base / "f").write_text("newer destination")
    mover = _mover(
        src_base / "f",
        dst_base / "f",
        quiet=False,
        verbose=True,
        policy=ConflictPolicy(update=True),
    )
    capsys.readouterr()
    mover.move_file()
    assert _transcript(capsys, mover) == [
        f"Up to date, left in place: {dst_base / 'f'}"
    ]


@pytest.mark.spec("OUT-02", "DRY-01")
def test_verbose_dry_run_names_the_directories_it_would_create(cross_fs, capsys):
    src_base, dst_base = cross_fs
    src, dst = src_base / "tree", dst_base / "tree"
    _tree(src, {"sub/f": "x"})
    mover = _mover(src, dst, quiet=False, verbose=True, dry_run=True)
    capsys.readouterr()
    mover.move_directory()
    lines = _transcript(capsys, mover)
    assert lines[:2] == [
        f"Would create directory: {dst}",
        f"Would create directory: {dst / 'sub'}",
    ]
    assert not dst.exists()


@pytest.mark.spec("OUT-02")
def test_verbose_real_run_reports_skips_as_skipped(cross_fs, capsys):
    src_base, dst_base = cross_fs
    (src_base / "f").write_text("new")
    (dst_base / "f").write_text("old")
    mover = _mover(src_base / "f", dst_base / "f", quiet=False, verbose=True)
    capsys.readouterr()
    mover.move_file()
    assert _transcript(capsys, mover) == [f"Skipped: {dst_base / 'f'}"]


@pytest.mark.spec("OUT-02")
def test_without_v_no_action_is_printed(tree, capsys):
    src, dst = tree
    mover = _mover(src, dst, quiet=False)  # no progress bar either
    capsys.readouterr()
    assert mover.move_directory()
    assert capsys.readouterr().out == ""


# --- filesystem index with --outside-links=move (LINK-05, ENV-02) ----------


def _outside_link_tree(src_base, names):
    """Files in src_base/tree, each with a second link in src_base/outside"""
    src = src_base / "tree"
    _tree(src, {name: name for name in names})
    (src_base / "outside").mkdir()
    for name in names:
        os.link(src / name, src_base / "outside" / name)
    return src


@pytest.mark.spec("LINK-05")
def test_a_filesystem_is_indexed_once(cross_fs, monkeypatch):
    src_base, dst_base = cross_fs
    src = _outside_link_tree(src_base, ["a", "b"])
    mover = _mover(src, dst_base / "tree", dry_run=True, outside_links="move")
    finds = []
    real_find = fs_module.scanner.run_find

    def spy(root):
        finds.append(root)
        return real_find(root)

    monkeypatch.setattr(fs_module.scanner, "run_find", spy)
    mover.move_directory()

    assert finds == [mover.source_root]
    assert mover.report.entries_moved == 4


@pytest.mark.spec("LINK-05", "ENV-02")
def test_a_source_filesystem_without_hardlinks_is_never_scanned(cross_fs, monkeypatch):
    src_base, dst_base = cross_fs
    src = _outside_link_tree(src_base, ["a"])
    mover = _mover(src, dst_base / "tree", dry_run=True, outside_links="move")
    root = mover.source_root
    monkeypatch.setattr(
        fs_module.scanner,
        "detect_filesystem_type",
        lambda path: "vfat" if path == root else "ext4",
    )

    def no_scan(path):
        pytest.fail("a filesystem without hardlinks needs no scan")

    monkeypatch.setattr(fs_module.scanner, "run_find", no_scan)
    mover.move_directory()


@pytest.mark.spec("LINK-05")
def test_a_slow_filesystem_is_scanned_with_a_warning(cross_fs, monkeypatch, caplog):
    src_base, dst_base = cross_fs
    src = _outside_link_tree(src_base, ["a"])
    mover = _mover(src, dst_base / "tree", dry_run=True, outside_links="move")
    root = mover.source_root
    monkeypatch.setattr(
        fs_module.scanner,
        "detect_filesystem_type",
        lambda path: "ntfs" if path == root else "ext4",
    )
    monkeypatch.setattr(fs_module.scanner, "run_find", lambda path: {})
    with caplog.at_level(logging.WARNING):
        mover.move_directory()

    assert caplog.messages == [
        "Source filesystem (ntfs) supports hardlinks but full-mount scan may be "
        "very slow; --outside-links=leave (the default) needs no scan."
    ]


# --- emptied source directories (ENTRY-05) ----------------------------------


@pytest.mark.spec("ENTRY-05", "CONFL-02")
def test_a_source_directory_merged_into_an_existing_one_is_removed(cross_fs):
    src_base, dst_base = cross_fs
    src, dst = src_base / "tree", dst_base / "tree"
    _tree(src, {"sub/f": "x"})
    (dst / "sub").mkdir(parents=True)

    assert _mover(src, dst).move_directory()

    assert (dst / "sub" / "f").read_text() == "x"
    assert not src.exists()


# --- the filesystem scan with unreadable directories (LINK-05) ---------------


def _find_result(returncode, stdout=b"", stderr=b""):
    return subprocess.CompletedProcess(["find"], returncode, stdout, stderr)


@pytest.mark.spec("LINK-05")
def test_unreadable_directories_are_skipped_with_one_warning(monkeypatch, caplog):
    records = b"1 2 /fs/a\x001 2 /fs/b\x00"
    denied = (
        b"find: '/fs/private': Permission denied\n"
        b"find: '/fs/other/secret': Permission denied\n"
    )
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(kwargs.get("env", {}).get("LC_ALL"))
        return _find_result(1, records, denied)

    monkeypatch.setattr(fs_module.scanner.subprocess, "run", fake_run)
    with caplog.at_level(logging.WARNING):
        index = fs_module.scanner.run_find(Path("/fs"))

    assert index == {(1, 2): [Path("/fs/a"), Path("/fs/b")]}
    assert calls == ["C"]  # messages in English, whatever the locale
    assert caplog.messages == [
        "Scanning /fs for hardlinks: skipped 2 unreadable directories; "
        "links in them stay in place"
    ]


@pytest.mark.spec("LINK-05")
def test_entries_that_vanish_during_the_scan_are_skipped(monkeypatch, caplog):
    stderr = (
        b"find: '/fs/tmp/x': No such file or directory\n"
        b"find: '/fs/private': Permission denied\n"
        b"find: '/fs/tmp/y': No such file or directory\n"
    )

    def fake_run(cmd, **kwargs):
        return _find_result(1, b"1 2 /fs/a\x00", stderr)

    monkeypatch.setattr(fs_module.scanner.subprocess, "run", fake_run)
    with caplog.at_level(logging.WARNING):
        index = fs_module.scanner.run_find(Path("/fs"))

    assert index == {(1, 2): [Path("/fs/a")]}
    assert caplog.messages == [
        "Scanning /fs for hardlinks: skipped 1 unreadable directories; "
        "links in them stay in place",
        "Scanning /fs for hardlinks: 2 entries vanished during the scan",
    ]


@pytest.mark.spec("LINK-05")
def test_only_vanished_entries_give_no_unreadable_warning(monkeypatch, caplog):
    def fake_run(cmd, **kwargs):
        return _find_result(1, b"", b"find: '/fs/x': No such file or directory\n")

    monkeypatch.setattr(fs_module.scanner.subprocess, "run", fake_run)
    with caplog.at_level(logging.WARNING):
        assert fs_module.scanner.run_find(Path("/fs")) == {}

    assert caplog.messages == [
        "Scanning /fs for hardlinks: 1 entries vanished during the scan"
    ]


@pytest.mark.spec("LINK-05")
def test_any_other_scan_failure_stops_the_move(monkeypatch):
    def fake_run(cmd, **kwargs):
        return _find_result(
            1, b"", b"find: '/fs/x': Permission denied\nfind: I/O error\n"
        )

    monkeypatch.setattr(fs_module.scanner.subprocess, "run", fake_run)
    with pytest.raises(RuntimeError) as exc:
        fs_module.scanner.run_find(Path("/fs"))
    assert str(exc.value) == (
        "Scanning /fs for hardlinks failed (find exit status 1): find: I/O error"
    )


@pytest.mark.spec("LINK-05")
def test_move_mode_works_next_to_an_unreadable_directory(cross_fs):
    if os.geteuid() == 0:
        pytest.skip("root reads every directory")
    src_base, dst_base = cross_fs
    src = src_base / "tree"
    _tree(src, {"a": "A"})
    (src_base / "outside").mkdir()
    os.link(src / "a", src_base / "outside" / "a2")
    (src_base / "private").mkdir()
    os.chmod(src_base / "private", 0)
    try:
        mover = _mover(src, dst_base / "tree", dry_run=True, outside_links="move")
        assert mover.find_hardlinks(src / "a") == [
            src / "a",
            src_base / "outside" / "a2",
        ]
    finally:
        os.chmod(src_base / "private", 0o755)


@pytest.mark.spec("SAFE-03")
def test_each_destination_filesystem_is_opened_before_it_is_written(tree, monkeypatch):
    src, dst = tree
    events = []
    real_open, real_mkdir = os.open, os.mkdir

    def spy_open(path, flags, *args):
        if flags == os.O_RDONLY and Path(path) == dst.parent:
            events.append("open")
        return real_open(path, flags, *args)

    def spy_mkdir(path, *args):
        events.append("write")
        return real_mkdir(path, *args)

    monkeypatch.setattr(fs_module.os, "open", spy_open)
    monkeypatch.setattr(fs_module.os, "mkdir", spy_mkdir)
    mover = _mover(src, dst)
    assert mover.move_directory()

    assert events[:2] == ["open", "write"] and events.count("open") == 1
    assert mover._sync_fds == {}  # closed


@pytest.mark.spec("CONFL-01", "SAFE-08", "LINK-06")
@pytest.mark.parametrize("link", ["b", "b/sub"])
def test_a_link_in_another_source_never_goes_through_a_destination_symlink(
    cross_fs, link
):
    src, dst = cross_fs
    (src / "a").mkdir()
    (src / "a" / "f").write_text("linked")
    inside = src / "b" / ("sub" if "/" in link else "")
    inside.mkdir(parents=True)
    os.link(src / "a" / "f", inside / "g")
    (dst / "dst" / link).parent.mkdir(parents=True)
    (dst / "elsewhere").mkdir()
    (dst / "elsewhere" / "g").write_text("precious")
    os.symlink(dst / "elsewhere", dst / "dst" / link)

    result = run_cli("-f", src / "a", src / "b", dst / "dst")

    assert (dst / "elsewhere" / "g").read_text() == "precious"
    assert (inside / "g").read_text() == "linked"
    assert result.returncode == 2


@pytest.mark.spec("CONFL-01", "LINK-05")
def test_an_outside_link_is_checked_from_the_root_of_the_destination_filesystem(
    tree,
):
    src, dst = tree
    mover = _mover(src, dst)
    assert mover._root_of(dst / "sub" / "f") == dst
    assert mover._root_of(dst.parent / "elsewhere" / "f") == mover.dest_root
