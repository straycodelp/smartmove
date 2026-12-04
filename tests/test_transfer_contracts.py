"""Contracts of the transfer primitives: error values, rollback, races, syncfs."""

import ctypes
import errno
import hashlib
import logging
import os
import re
import stat
from pathlib import Path

import pytest

from smartmove.core import transfer
from smartmove.core.transfer import (
    Committed,
    DestinationConflict,
    IntegrityError,
    _check_copy,
    apply_ownership,
    check_destination,
    commit,
    copy_special,
    planned_backup_name,
    remove_quietly,
    rename_replacing,
    source_unchanged,
    sync_filesystem,
    take_backup,
    undo_commit,
)

LOGGER = "smartmove.core.transfer"


def _files(directory):
    return sorted(p.name for p in directory.iterdir())


# --- DestinationConflict and check_destination (CONFL-01, CONFL-03) ---------


def _conflict(call):
    with pytest.raises(DestinationConflict) as exc:
        call()
    return exc.value


def test_conflict_carries_path_reason_and_forceable(tmp_path):
    error = DestinationConflict(tmp_path / "x", "Some reason", True)
    assert (error.path, error.reason, error.forceable) == (
        tmp_path / "x",
        "Some reason",
        True,
    )
    assert str(error) == f"Some reason: {tmp_path / 'x'}"


@pytest.mark.spec("CONFL-01")
def test_parent_that_is_a_file_names_the_parent(tmp_path):
    (tmp_path / "file").write_text("x")
    error = _conflict(
        lambda: check_destination(tmp_path / "file" / "sub" / "new", force=True)
    )
    assert error.path == tmp_path / "file"
    assert error.reason == "Destination parent is not a directory"
    assert error.forceable is False


@pytest.mark.spec("CONFL-01")
def test_parent_that_is_a_symlink_loop_is_not_a_directory(tmp_path):
    os.symlink("loop", tmp_path / "loop")
    error = _conflict(lambda: check_destination(tmp_path / "loop" / "new", force=True))
    assert (error.path, error.reason, error.forceable) == (
        tmp_path / "loop",
        "Destination parent is not a directory",
        False,
    )


@pytest.mark.spec("CONFL-01", "SAFE-08")
@pytest.mark.parametrize("deeper", ["", "x", "x/y"])
def test_below_the_root_a_symlink_to_a_directory_is_not_a_parent(tmp_path, deeper):
    (tmp_path / "elsewhere" / "x").mkdir(parents=True)
    (tmp_path / "root").mkdir()
    os.symlink(tmp_path / "elsewhere", tmp_path / "root" / "link")
    dest = tmp_path / "root" / "link" / deeper / "new"
    error = _conflict(
        lambda: check_destination(dest, force=True, root=tmp_path / "root")
    )
    assert (error.path, error.reason) == (
        tmp_path / "root" / "link",
        "Destination parent is not a directory",
    )


@pytest.mark.spec("CONFL-01", "SAFE-08")
def test_a_root_that_is_a_symlink_is_not_a_parent(tmp_path):
    (tmp_path / "elsewhere").mkdir()
    os.symlink(tmp_path / "elsewhere", tmp_path / "root")
    root = tmp_path / "root"
    error = _conflict(lambda: check_destination(root / "new", force=True, root=root))
    assert error.path == root


@pytest.mark.spec("CONFL-01", "LINK-05")
def test_outside_the_root_parents_are_still_checked(tmp_path):
    (tmp_path / "root").mkdir()
    (tmp_path / "file").write_text("x")
    dest = tmp_path / "file" / "new"
    error = _conflict(
        lambda: check_destination(dest, force=True, root=tmp_path / "root")
    )
    assert error.path == tmp_path / "file"


@pytest.mark.spec("CONFL-01", "LINK-05")
def test_outside_the_root_a_symlink_to_a_directory_is_followed(tmp_path):
    (tmp_path / "root").mkdir()
    (tmp_path / "real").mkdir()
    os.symlink(tmp_path / "real", tmp_path / "link")
    check_destination(tmp_path / "link" / "new", force=True, root=tmp_path / "root")


@pytest.mark.spec("OPER-01")
def test_above_the_root_a_symlink_to_a_directory_is_followed(tmp_path):
    (tmp_path / "real" / "root" / "sub").mkdir(parents=True)
    os.symlink(tmp_path / "real", tmp_path / "link")
    root = tmp_path / "link" / "root"
    check_destination(root / "sub" / "missing" / "new", force=True, root=root)
    check_destination(root / "new", force=True, root=root)


@pytest.mark.spec("CONFL-01")
def test_directory_in_the_way_is_never_forceable(tmp_path):
    (tmp_path / "d").mkdir()
    error = _conflict(lambda: check_destination(tmp_path / "d", force=True))
    assert (error.path, error.reason, error.forceable) == (
        tmp_path / "d",
        "Cannot replace a directory",
        False,
    )


@pytest.mark.spec("CONFL-03")
def test_existing_file_is_named_and_forceable(tmp_path):
    (tmp_path / "f").write_text("x")
    error = _conflict(lambda: check_destination(tmp_path / "f", force=False))
    assert (error.path, error.reason, error.forceable) == (
        tmp_path / "f",
        "Destination exists",
        True,
    )


# --- numbered backups (CONFL-05, CONFL-09) ----------------------------------


@pytest.fixture
def three_backup_numbers(monkeypatch):
    monkeypatch.setattr(transfer, "MAX_BACKUP_NUMBER", 3)


@pytest.mark.spec("CONFL-05")
def test_the_last_numbered_backup_is_used(tmp_path, three_backup_numbers):
    dest = tmp_path / "f"
    dest.write_text("current")
    for name in ("f~", "f.~1~", "f.~2~"):
        (tmp_path / name).write_text(name)

    assert take_backup(dest, "~") == tmp_path / "f.~3~"
    assert planned_backup_name(tmp_path / "g", "~", os, set()) == tmp_path / "g~"


@pytest.mark.spec("CONFL-05")
def test_no_free_backup_name_is_a_conflict_and_nothing_moves(
    tmp_path, three_backup_numbers
):
    dest = tmp_path / "f"
    dest.write_text("current")
    for name in ("f~", "f.~1~", "f.~2~", "f.~3~"):
        (tmp_path / name).write_text(name)

    for call in (
        lambda: take_backup(dest, "~"),
        lambda: planned_backup_name(dest, "~", os, set()),
    ):
        error = _conflict(call)
        assert (error.path, error.reason, error.forceable) == (
            dest,
            "No free backup name",
            False,
        )
    assert dest.read_text() == "current"
    assert not (tmp_path / "f.~4~").exists()


@pytest.mark.spec("CONFL-09")
def test_planned_backup_skips_names_taken_on_disk_or_by_the_run(tmp_path):
    dest = tmp_path / "f"
    (tmp_path / "f~").write_text("on disk")
    assert planned_backup_name(dest, "~", os, set()) == tmp_path / "f.~1~"
    assert planned_backup_name(dest, "~", os, {tmp_path / "f.~1~"}) == (
        tmp_path / "f.~2~"
    )
    (tmp_path / "f~").unlink()
    assert planned_backup_name(dest, "~", os, {tmp_path / "f~"}) == (tmp_path / "f.~1~")


@pytest.mark.spec("CONFL-05")
def test_backup_name_claimed_meanwhile_is_skipped(tmp_path, monkeypatch):
    """link(2) loses the race for f~: the next name is used, f~ is untouched"""
    dest = tmp_path / "f"
    dest.write_text("current")
    real_link = os.link

    def racing_link(src, dst, **kwargs):
        if str(dst).endswith("f~"):
            (tmp_path / "f~").write_text("racer")
            raise FileExistsError(errno.EEXIST, "File exists", str(src))
        return real_link(src, dst, **kwargs)

    monkeypatch.setattr(transfer.os, "link", racing_link)

    assert take_backup(dest, "~") == tmp_path / "f.~1~"
    assert (tmp_path / "f~").read_text() == "racer"
    assert (tmp_path / "f.~1~").read_text() == "current"
    assert not dest.exists()


@pytest.mark.spec("CONFL-05")
def test_backup_without_hardlinks_renames_and_still_skips_a_racer(
    tmp_path, monkeypatch
):
    dest = tmp_path / "f"
    dest.write_text("current")

    def no_hardlinks(src, dst, **kwargs):
        if str(dst).endswith("f~"):
            (tmp_path / "f~").write_text("racer")
        raise PermissionError(errno.EPERM, "Operation not permitted")

    monkeypatch.setattr(transfer.os, "link", no_hardlinks)

    assert take_backup(dest, "~") == tmp_path / "f.~1~"
    assert (tmp_path / "f~").read_text() == "racer"
    assert (tmp_path / "f.~1~").read_text() == "current"
    assert not dest.exists()


@pytest.mark.spec("CONFL-05")
def test_backup_of_a_symlink_is_the_symlink_not_its_target(tmp_path):
    target = tmp_path / "target"
    target.write_text("t")
    dest = tmp_path / "link"
    dest.symlink_to(target)

    backup = take_backup(dest, "~")

    assert backup.is_symlink() and os.readlink(backup) == str(target)
    assert target.stat().st_nlink == 1
    assert not os.path.lexists(dest)


# --- commit (SAFE-01, SAFE-05, CONFL-04, CONFL-05) ---------------------------


def _temp_and_final(tmp_path, final_content="old"):
    temp, final = tmp_path / ".temp", tmp_path / "final"
    temp.write_text("new")
    if final_content is not None:
        final.write_text(final_content)
    return temp, final


@pytest.mark.spec("CONFL-03")
def test_commit_without_force_names_a_forceable_conflict(tmp_path):
    temp, final = _temp_and_final(tmp_path)
    error = _conflict(lambda: commit(temp, final, force=False, move=True))
    assert (error.path, error.reason, error.forceable) == (
        final,
        "Destination exists",
        True,
    )
    assert final.read_text() == "old" and temp.read_text() == "new"


@pytest.mark.spec("SAFE-01")
def test_commit_with_move_leaves_no_temporary_name(tmp_path):
    temp, final = _temp_and_final(tmp_path, final_content=None)
    assert commit(temp, final, force=False, move=True) == Committed(final)
    assert _files(tmp_path) == ["final"]


@pytest.mark.spec("CONFL-04")
@pytest.mark.parametrize("move", [True, False])
def test_forced_commit_reports_the_replacement(tmp_path, move):
    temp, final = _temp_and_final(tmp_path)
    result = commit(temp, final, force=True, move=move)
    assert result == Committed(final, replaced=True, backup=None)
    assert final.read_text() == "new"
    assert _files(tmp_path) == ([".temp", "final"] if not move else ["final"])


@pytest.mark.spec("CONFL-05")
def test_commit_with_backup_moves_temp_and_reports_the_backup(tmp_path):
    temp, final = _temp_and_final(tmp_path)
    result = commit(temp, final, force=True, backup_suffix="~", move=True)
    assert result == Committed(final, replaced=True, backup=tmp_path / "final~")
    assert final.read_text() == "new"
    assert (tmp_path / "final~").read_text() == "old"
    assert _files(tmp_path) == ["final", "final~"]


@pytest.mark.spec("CONFL-05")
def test_commit_backup_is_taken_among_names_of_the_run(tmp_path):
    temp, final = _temp_and_final(tmp_path)
    result = commit(
        temp, final, True, backup_suffix="~", taken={tmp_path / "final~"}, move=True
    )
    assert result.backup == tmp_path / "final.~1~"


@pytest.mark.spec("SAFE-05")
def test_failed_replacement_puts_the_backup_back(tmp_path, monkeypatch):
    temp, final = _temp_and_final(tmp_path)
    real_place = transfer._place
    calls = []

    def place_then_fail(t, f, move):
        calls.append(move)
        if len(calls) == 1:
            return real_place(t, f, move)  # FileExistsError: final exists
        raise OSError(errno.EIO, "I/O error")

    monkeypatch.setattr(transfer, "_place", place_then_fail)

    with pytest.raises(OSError) as exc:
        commit(temp, final, force=True, backup_suffix="~", move=True)

    assert exc.value.errno == errno.EIO
    assert calls == [True, True]
    assert final.read_text() == "old"
    assert temp.read_text() == "new"
    assert _files(tmp_path) == [".temp", "final"]


@pytest.mark.spec("SAFE-06")
def test_backup_is_not_put_back_over_an_entry_that_appeared(tmp_path, monkeypatch):
    temp, final = _temp_and_final(tmp_path)
    real_place = transfer._place
    calls = []

    def racer_then_fail(t, f, move):
        calls.append(move)
        if len(calls) == 1:
            return real_place(t, f, move)
        f.write_text("racer")
        raise FileExistsError(errno.EEXIST, "File exists", str(f))

    monkeypatch.setattr(transfer, "_place", racer_then_fail)

    with pytest.raises(FileExistsError):
        commit(temp, final, force=True, backup_suffix="~", move=True)

    assert final.read_text() == "racer"
    assert (tmp_path / "final~").read_text() == "old"  # nothing lost


@pytest.mark.spec("SAFE-07")
def test_failed_forced_link_leaves_no_staged_name(tmp_path, monkeypatch):
    temp, final = _temp_and_final(tmp_path)

    def failing_replace(src, dst):
        raise OSError(errno.EIO, "I/O error")

    monkeypatch.setattr(transfer.os, "replace", failing_replace)

    with pytest.raises(OSError):
        commit(temp, final, force=True, move=False)

    assert _files(tmp_path) == [".temp", "final"]
    assert final.read_text() == "old"


@pytest.mark.spec("SAFE-01")
@pytest.mark.parametrize("existing", [False, True])
def test_linked_names_of_a_symlink_group_stay_symlinks(tmp_path, existing):
    """A hardlinked symlink is linked as the symlink, never as its target"""
    target = tmp_path / "target"
    target.write_text("t")
    temp, final = tmp_path / ".temp", tmp_path / "final"
    temp.symlink_to(target)
    if existing:
        final.write_text("old")

    commit(temp, final, force=True, move=False)

    assert final.is_symlink() and os.readlink(final) == str(target)
    assert os.lstat(final).st_ino == os.lstat(temp).st_ino
    assert target.stat().st_nlink == 1


# --- undo_commit (SAFE-05) ---------------------------------------------------


@pytest.mark.spec("SAFE-05")
def test_undo_of_an_unbacked_replacement_refuses_and_keeps_the_file(tmp_path, caplog):
    final = tmp_path / "final"
    final.write_text("new")
    with caplog.at_level(logging.ERROR, logger=LOGGER):
        assert undo_commit(Committed(final, replaced=True)) is False
    assert final.read_text() == "new"
    assert (
        f"{final} replaced an existing file without a backup and cannot be "
        "restored; it is left in place"
    ) in caplog.text


@pytest.mark.spec("SAFE-05")
def test_undo_that_cannot_remove_the_entry_reports_failure(tmp_path, caplog):
    entry = tmp_path / "entry"
    entry.mkdir()  # unlink(2) fails on a directory
    with caplog.at_level(logging.ERROR, logger=LOGGER):
        assert undo_commit(Committed(entry)) is False
    assert f"Could not remove {entry}: " in caplog.text
    assert entry.is_dir()


@pytest.mark.spec("SAFE-05")
def test_undo_that_cannot_restore_the_backup_reports_failure(
    tmp_path, caplog, monkeypatch
):
    final, backup = tmp_path / "final", tmp_path / "final~"
    final.write_text("new")
    backup.write_text("old")

    def failing_replace(src, dst):
        raise OSError(errno.EIO, "I/O error")

    monkeypatch.setattr(os, "replace", failing_replace)
    with caplog.at_level(logging.ERROR, logger=LOGGER):
        assert undo_commit(Committed(final, replaced=True, backup=backup)) is False
    assert f"Could not restore backup {backup} -> {final}: " in caplog.text


def test_undo_of_an_entry_already_gone_succeeds(tmp_path):
    assert undo_commit(Committed(tmp_path / "gone")) is True


@pytest.mark.spec("SAFE-05")
@pytest.mark.parametrize("move", [True, False])
def test_commit_records_the_entry_it_creates(tmp_path, move):
    temp, final = _temp_and_final(tmp_path, final_content=None)
    committed = commit(temp, final, force=False, move=move)
    st = os.lstat(final)
    assert committed.identity == (st.st_dev, st.st_ino)


@pytest.mark.spec("SAFE-05", "SAFE-06")
def test_a_second_undo_keeps_the_restored_file(tmp_path, caplog):
    temp, final = _temp_and_final(tmp_path)
    committed = commit(temp, final, force=True, backup_suffix="~", move=True)
    assert undo_commit(committed) is True

    with caplog.at_level(logging.ERROR, logger=LOGGER):
        assert undo_commit(committed) is False

    assert final.read_text() == "old"
    assert (
        f"The backup {tmp_path / 'final~'} of {final} is missing; {final} is "
        "left in place"
    ) in caplog.text


@pytest.mark.spec("SAFE-05", "SAFE-06")
@pytest.mark.parametrize("existing", [None, "old"])
def test_undo_keeps_an_entry_the_run_did_not_create(tmp_path, caplog, existing):
    """A new entry, or one that replaced a file kept with -b"""
    temp, final = _temp_and_final(tmp_path, final_content=existing)
    committed = commit(temp, final, force=True, backup_suffix="~", move=True)
    other = tmp_path / "other"
    other.write_text("someone else's")
    os.replace(other, final)  # e.g. an editor saving the file

    with caplog.at_level(logging.ERROR, logger=LOGGER):
        assert undo_commit(committed) is False

    assert final.read_text() == "someone else's"
    if existing:
        assert (tmp_path / "final~").read_text() == "old"
    assert f"{final} is not the entry this run created; it is left in place" in (
        caplog.text
    )


@pytest.mark.spec("SAFE-05")
def test_undo_removes_the_entry_it_created(tmp_path):
    temp, final = _temp_and_final(tmp_path, final_content=None)
    committed = commit(temp, final, force=False)

    assert undo_commit(committed) is True
    assert not final.exists() and temp.read_text() == "new"


# --- rename_replacing (same filesystem, CONFL-05) ----------------------------


@pytest.mark.spec("CONFL-05")
def test_same_fs_replacement_uses_names_of_the_run(tmp_path):
    src, dest = tmp_path / "src", tmp_path / "dest"
    src.write_text("new")
    dest.write_text("old")
    backup = rename_replacing(src, dest, "~", taken={tmp_path / "dest~"})
    assert backup == tmp_path / "dest.~1~"
    assert dest.read_text() == "new" and backup.read_text() == "old"


@pytest.mark.spec("SAFE-05")
def test_same_fs_failed_replacement_puts_the_backup_back(tmp_path, monkeypatch):
    src, dest = tmp_path / "src", tmp_path / "dest"
    src.write_text("new")
    dest.write_text("old")

    def failing_rename(source, target):
        raise OSError(errno.EIO, "I/O error")

    monkeypatch.setattr(transfer, "rename_no_clobber", failing_rename)

    with pytest.raises(OSError):
        rename_replacing(src, dest, "~")

    assert dest.read_text() == "old" and src.read_text() == "new"
    assert _files(tmp_path) == ["dest", "src"]


@pytest.mark.spec("SAFE-06")
def test_same_fs_backup_is_not_put_back_over_an_entry_that_appeared(
    tmp_path, monkeypatch
):
    src, dest = tmp_path / "src", tmp_path / "dest"
    src.write_text("new")
    dest.write_text("old")

    def racer(source, target):
        target.write_text("racer")
        raise FileExistsError(errno.EEXIST, "File exists", str(target))

    monkeypatch.setattr(transfer, "rename_no_clobber", racer)

    with pytest.raises(FileExistsError):
        rename_replacing(src, dest, "~")

    assert dest.read_text() == "racer"
    assert (tmp_path / "dest~").read_text() == "old"


# --- source checks and cleanup (SAFE-02, SAFE-04, SAFE-07) -------------------


@pytest.mark.spec("SAFE-04")
def test_a_source_that_vanished_is_not_unchanged(tmp_path):
    src = tmp_path / "src"
    src.write_text("x")
    st = os.lstat(src)
    src.unlink()
    assert source_unchanged(src, st) is False


@pytest.mark.spec("SAFE-02")
def test_size_mismatch_names_the_source_and_both_sizes(tmp_path):
    src, temp = tmp_path / "src", tmp_path / "temp"
    src.write_text("12345")
    temp.write_text("12")
    with pytest.raises(IntegrityError) as exc:
        _check_copy(src, temp, os.lstat(src))
    assert str(exc.value) == f"Size mismatch for {src}: expected 5, copied 2"


@pytest.mark.spec("SAFE-02")
def test_source_changed_while_copying_is_named(tmp_path):
    src, temp = tmp_path / "src", tmp_path / "temp"
    src.write_text("12345")
    temp.write_text("12345")
    st = os.lstat(src)
    with open(src, "r+") as f:
        f.write("X")  # same size, new mtime/ctime
    os.utime(src, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))
    with pytest.raises(IntegrityError) as exc:
        _check_copy(src, temp, st)
    assert str(exc.value) == f"Source changed during copy: {src}"


@pytest.mark.spec("SAFE-07")
def test_remove_quietly_reports_what_it_could_not_remove(tmp_path, caplog):
    entry = tmp_path / "entry"
    entry.mkdir()
    with caplog.at_level(logging.ERROR, logger=LOGGER):
        assert remove_quietly(entry) is False
    assert f"Could not remove temporary file {entry}: " in caplog.text
    assert remove_quietly(tmp_path / "never-there") is True


# --- durability (SAFE-03) ----------------------------------------------------


class _Libc:
    def __init__(self, result=0, err=0):
        self.result, self.err, self.fds = result, err, []

    def syncfs(self, fd):
        self.fds.append(fd)
        ctypes.set_errno(self.err)
        return self.result


def _forbid_global_sync(monkeypatch):
    def no_global_sync():
        raise AssertionError("os.sync() flushes every filesystem")

    monkeypatch.setattr(transfer.os, "sync", no_global_sync)


@pytest.mark.spec("SAFE-03")
def test_flush_uses_syncfs_on_the_destination_only(tmp_path, monkeypatch):
    libc = _Libc()
    monkeypatch.setattr(transfer, "_LIBC", libc)
    _forbid_global_sync(monkeypatch)
    closed = []
    real_close = os.close
    monkeypatch.setattr(
        transfer.os, "close", lambda fd: (closed.append(fd), real_close(fd))
    )

    sync_filesystem(tmp_path, 7)

    assert libc.fds == [7]
    assert closed == []  # the caller owns the descriptor


@pytest.mark.spec("SAFE-03")
def test_failed_flush_raises_with_the_errno_and_the_path(tmp_path, monkeypatch):
    monkeypatch.setattr(transfer, "_LIBC", _Libc(result=-1, err=errno.EIO))
    _forbid_global_sync(monkeypatch)

    with pytest.raises(OSError) as exc:
        sync_filesystem(tmp_path, 7)

    assert exc.value.errno == errno.EIO
    assert exc.value.strerror == f"syncfs failed: {os.strerror(errno.EIO)}"
    assert exc.value.filename == str(tmp_path)


def test_real_libc_has_syncfs():
    """glibc and musl provide syncfs(2) on every supported Linux"""
    assert getattr(transfer._LIBC, "syncfs", None) is not None


# --- ownership and special files (META-04, ENTRY-02, SAFE-01) ----------------


@pytest.mark.spec("META-04")
@pytest.mark.parametrize(
    "euid, hint", [(1000, " - run with sudo for full preservation"), (0, "")]
)
def test_ownership_warning_suggests_sudo_only_without_root(
    tmp_path, monkeypatch, caplog, euid, hint
):
    def refuse(*args, **kwargs):
        raise PermissionError(errno.EPERM, "Operation not permitted")

    monkeypatch.setattr(transfer.os, "lchown", refuse)
    monkeypatch.setattr(transfer.os, "geteuid", lambda: euid)
    path = tmp_path / "f"
    path.write_text("x")

    with caplog.at_level(logging.WARNING, logger=LOGGER):
        apply_ownership(path, os.lstat(path))

    assert caplog.messages == [f"Could not preserve ownership for {path}{hint}"]


@pytest.mark.spec("SAFE-01")
def test_fifo_is_private_until_its_mode_is_applied(tmp_path, monkeypatch):
    src, temp = tmp_path / "fifo", tmp_path / ".temp"
    os.mkfifo(src, 0o644)
    modes = []
    real_chmod = os.chmod

    def spy_chmod(path, mode, *args, **kwargs):
        modes.append(stat.S_IMODE(os.lstat(path).st_mode))
        return real_chmod(path, mode, *args, **kwargs)

    monkeypatch.setattr(transfer.os, "chmod", spy_chmod)
    old_umask = os.umask(0)
    try:
        copy_special(src, temp, os.lstat(src))
    finally:
        os.umask(old_umask)

    assert modes and all(mode & 0o077 == 0 for mode in modes), modes
    assert stat.S_ISFIFO(os.lstat(temp).st_mode)
    assert stat.S_IMODE(os.lstat(temp).st_mode) == 0o644


@pytest.mark.spec("ENTRY-02")
def test_device_node_is_recreated_or_refused_with_a_clear_error(tmp_path):
    source = "/dev/null"
    source_st = os.lstat(source)
    temp = tmp_path / ".temp"
    if os.geteuid() != 0:
        with pytest.raises(PermissionError) as exc:
            copy_special(source, temp, source_st)
        assert exc.value.errno in (errno.EPERM, errno.EACCES)
        assert exc.value.strerror == "Recreating device nodes requires root"
        assert exc.value.filename == source
        assert not os.path.lexists(temp)
        return
    copy_special(source, temp, source_st)
    st = os.lstat(temp)
    assert stat.S_ISCHR(st.st_mode)
    assert st.st_rdev == source_st.st_rdev
    assert stat.S_IMODE(st.st_mode) == stat.S_IMODE(source_st.st_mode)


# --- temporary names, hashing, metadata messages -----------------------------


@pytest.mark.spec("SAFE-07")
def test_temporary_names_are_short_and_recognisable(tmp_path):
    name = transfer.temp_path_in(tmp_path).name
    pattern = rf"{re.escape(transfer.TEMP_PREFIX)}{os.getpid()}-[0-9a-f]{{12}}\.tmp"
    assert re.fullmatch(pattern, name), name
    first, second = transfer.temp_path_in(tmp_path), transfer.temp_path_in(tmp_path)
    assert first != second


class _ReadRecorder:
    """A binary file whose read() sizes are recorded"""

    def __init__(self, f, sizes):
        self._f, self._sizes = f, sizes

    def read(self, size=-1):
        self._sizes.append(size)
        return self._f.read(size)

    def fileno(self):
        return self._f.fileno()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self._f.close()


@pytest.fixture
def recorded_reads(monkeypatch):
    """Sizes of every read() through open() in transfer, with 4-byte chunks"""
    sizes = []
    monkeypatch.setattr(transfer, "HASH_CHUNK", 4)
    monkeypatch.setattr(
        transfer,
        "open",
        lambda *a, **k: _ReadRecorder(open(*a, **k), sizes),
        raising=False,
    )
    return sizes


@pytest.mark.spec("VERIFY-01")
def test_hashing_copy_reads_in_bounded_chunks(tmp_path, recorded_reads):
    """A file larger than memory must never be read in one piece"""
    src, temp = tmp_path / "src", tmp_path / "temp"
    data = b"0123456789"
    src.write_bytes(data)

    digest = transfer.copy_regular_hashing(src, temp, os.lstat(src))

    assert recorded_reads == [4, 4, 4, 4]  # 4 + 4 + 2 + end of file
    assert temp.read_bytes() == data
    assert digest == hashlib.blake2b(data, digest_size=32).digest()


@pytest.mark.spec("VERIFY-01")
def test_disk_digest_drops_the_cache_and_reads_in_bounded_chunks(
    tmp_path, monkeypatch, recorded_reads
):
    path = tmp_path / "f"
    data = b"0123456789"
    path.write_bytes(data)
    advice = []
    monkeypatch.setattr(
        transfer.os, "posix_fadvise", lambda *args: advice.append(args), raising=False
    )

    digest = transfer.disk_digest(path)

    assert len(advice) == 1
    fd, offset, length, flag = advice[0]
    assert (offset, length, flag) == (0, 0, os.POSIX_FADV_DONTNEED)  # whole file
    assert isinstance(fd, int)
    assert recorded_reads == [4, 4, 4, 4]
    assert digest == hashlib.blake2b(data, digest_size=32).digest()


@pytest.mark.spec("ENTRY-02", "SAFE-01")
def test_device_node_is_created_private_with_the_source_numbers(tmp_path, monkeypatch):
    """Checked without root: mknod(2) is replaced by a recorder"""
    source_st = os.lstat("/dev/null")
    temp = tmp_path / ".temp"
    calls = []

    def fake_mknod(path, mode, device):
        calls.append((path, mode, device))
        Path(path).write_text("")

    monkeypatch.setattr(transfer.os, "mknod", fake_mknod)

    copy_special("/dev/null", temp, source_st)

    assert calls == [(temp, stat.S_IFCHR | 0o600, source_st.st_rdev)]
    assert stat.S_IMODE(os.lstat(temp).st_mode) == stat.S_IMODE(source_st.st_mode)


@pytest.mark.spec("META-03")
def test_timestamps_that_cannot_be_set_are_logged(tmp_path, monkeypatch, caplog):
    path = tmp_path / "f"
    path.write_text("x")

    def refuse(*args, **kwargs):
        raise OSError(errno.EPERM, "Operation not permitted")

    monkeypatch.setattr(transfer.os, "utime", refuse)
    with caplog.at_level(logging.DEBUG, logger=LOGGER):
        transfer._copy_times(path, os.lstat(path))

    assert caplog.messages == [
        f"Could not preserve timestamps for {path}: [Errno 1] Operation not permitted"
    ]


@pytest.mark.spec("META-02")
def test_directory_permissions_that_cannot_be_set_are_a_warning(
    tmp_path, monkeypatch, caplog
):
    path = tmp_path / "d"
    path.mkdir()

    def refuse(*args, **kwargs):
        raise OSError(errno.EPERM, "Operation not permitted")

    monkeypatch.setattr(transfer.os, "chmod", refuse)
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        transfer.apply_directory_metadata(path, os.lstat(path))

    assert caplog.messages == [
        f"Could not preserve permissions for {path}: [Errno 1] Operation not permitted"
    ]
