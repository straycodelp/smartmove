"""On a FUSE destination syncfs may not ask the server to write anything out:
each copy is fsynced through its final name, then its directory (SAFE-03)."""

from __future__ import annotations

import errno
import os

import pytest

from smartmove.core import batches, mounts, transfer
from smartmove.core.filesystem import CrossFilesystemMover

MOUNTINFO = (
    b"22 1 8:1 / / rw shared:1 - ext4 /dev/sda1 rw\n"
    b"40 22 0:50 / /mnt/pool rw shared:7 master:3 - fuse.mergerfs pool rw\n"
    b"41 22 8:17 / /mnt/ntfs rw - fuseblk /dev/sdb1 rw\n"
)


@pytest.fixture
def table(monkeypatch):
    monkeypatch.setattr(mounts, "_read", lambda: MOUNTINFO)
    return mounts.table()


@pytest.mark.spec("SAFE-03")
def test_the_filesystem_type_is_read_after_the_optional_fields(table):
    assert [m.fstype for m in table] == ["ext4", "fuse.mergerfs", "fuseblk"]


@pytest.mark.spec("SAFE-03")
@pytest.mark.parametrize(
    "directory, fuse",
    [("/mnt/pool/a", True), ("/mnt/ntfs", True), ("/home/a", False)],
)
def test_fuse_destinations_are_recognised(table, directory, fuse):
    assert batches.on_fuse(directory, table) is fuse


@pytest.mark.spec("SAFE-03")
def test_a_destination_whose_mount_is_unknown_counts_as_fuse():
    assert batches.on_fuse("/anywhere", mounts.MountTable()) is True


def _tree(root):
    (root / "sub").mkdir(parents=True)
    (root / "a").write_bytes(b"A" * 100)
    (root / "sub" / "b").write_bytes(b"B" * 100)
    os.symlink("a", root / "link")


def _path_of(fd):
    return os.readlink(f"/proc/self/fd/{fd}")


@pytest.fixture
def journal(monkeypatch, cross_fs):
    """Ordered syncfs, fsync and unlink calls of a run"""
    events = []
    real_sync, real_fsync, real_unlink = (
        batches.sync_filesystem,
        os.fsync,
        os.unlink,
    )

    def sync(directory, fd):
        events.append(("syncfs", str(directory)))
        real_sync(directory, fd)

    def fsync(fd):
        events.append(("fsync", _path_of(fd)))
        real_fsync(fd)

    def unlink(path, *args, **kwargs):
        events.append(("unlink", str(path)))
        real_unlink(path, *args, **kwargs)

    monkeypatch.setattr(batches, "sync_filesystem", sync)
    monkeypatch.setattr(os, "fsync", fsync)
    monkeypatch.setattr(os, "unlink", unlink)
    return events


def _move(cross_fs):
    src_base, dst_base = cross_fs
    _tree(src_base / "tree")
    mover = CrossFilesystemMover(
        src_base / "tree", dst_base / "tree", quiet=True, show_progress=False
    )
    return mover, mover.move_directory(), src_base / "tree", dst_base / "tree"


@pytest.mark.spec("SAFE-03")
def test_on_fuse_every_copy_and_directory_is_fsynced_before_its_source_goes(
    cross_fs, journal, monkeypatch
):
    monkeypatch.setattr(batches, "on_fuse", lambda directory, table: True)
    _mover, ok, src, dst = _move(cross_fs)

    assert ok and not src.exists()
    fsynced = [path for kind, path in journal if kind == "fsync"]
    assert sorted(fsynced) == sorted(
        str(p) for p in (dst / "a", dst / "sub" / "b", dst, dst / "sub", dst.parent)
    )  # the symlink has no data; dst.parent holds the new dst, and existed
    kinds = [kind for kind, _ in journal]
    first_source_unlink = min(
        i
        for i, (kind, p) in enumerate(journal)
        if kind == "unlink" and p.startswith(str(src))
    )
    for index, (kind, path) in enumerate(journal):
        if kind == "fsync":
            assert kinds.index("syncfs") < index < first_source_unlink, path


@pytest.mark.spec("SAFE-03")
def test_elsewhere_syncfs_is_enough(cross_fs, journal):
    _mover, ok, _src, dst = _move(cross_fs)

    assert ok
    assert not [p for kind, p in journal if kind == "fsync" and p.startswith(str(dst))]


@pytest.mark.spec("SAFE-03", "SAFE-06")
def test_a_copy_that_cannot_be_fsynced_keeps_its_source(cross_fs, monkeypatch):
    monkeypatch.setattr(batches, "on_fuse", lambda directory, table: True)
    real_fsync = os.fsync

    def failing(fd):
        if os.path.isfile(_path_of(fd)):
            raise OSError(errno.EIO, "I/O error")
        real_fsync(fd)

    monkeypatch.setattr(os, "fsync", failing)
    mover, ok, src, dst = _move(cross_fs)

    assert not ok
    assert (src / "a").read_bytes() == b"A" * 100
    assert (src / "sub" / "b").read_bytes() == b"B" * 100
    assert not [p for p in dst.rglob("*") if p.is_file() or p.is_symlink()]
    assert all("flush failed" in reason for _path, reason in mover.report.failed)


@pytest.mark.spec("SAFE-03")
@pytest.mark.parametrize("code", [errno.EINVAL, errno.EOPNOTSUPP])
def test_a_directory_fsync_the_server_does_not_support_is_not_an_error(
    cross_fs, monkeypatch, code
):
    monkeypatch.setattr(batches, "on_fuse", lambda directory, table: True)
    real_fsync = os.fsync

    def no_directories(fd):
        if os.path.isdir(_path_of(fd)):
            raise OSError(code, os.strerror(code))
        real_fsync(fd)

    monkeypatch.setattr(os, "fsync", no_directories)
    _mover, ok, src, dst = _move(cross_fs)

    assert ok and not src.exists()
    assert (dst / "sub" / "b").read_bytes() == b"B" * 100


@pytest.mark.spec("SAFE-03", "SAFE-06")
def test_a_directory_fsync_that_fails_keeps_the_sources(cross_fs, monkeypatch):
    monkeypatch.setattr(batches, "on_fuse", lambda directory, table: True)
    real_fsync = os.fsync

    def failing_directories(fd):
        if os.path.isdir(_path_of(fd)):
            raise OSError(errno.EIO, "I/O error")
        real_fsync(fd)

    monkeypatch.setattr(os, "fsync", failing_directories)
    _mover, ok, src, _dst = _move(cross_fs)

    assert not ok
    assert (src / "a").read_bytes() == b"A" * 100


@pytest.mark.spec("SAFE-03")
def test_a_copy_replaced_by_a_symlink_is_not_fsynced_through_it(tmp_path, monkeypatch):
    """the entry checked as a regular file became a symlink before it was
    opened: the copy is not confirmed, whatever the link points to"""
    regular = os.lstat(tmp_path)
    (tmp_path / "target").write_bytes(b"x")
    (tmp_path / "copy").symlink_to("target")
    monkeypatch.setattr(
        os, "lstat", lambda path: os.stat_result((0o100644, *regular[1:]))
    )

    with pytest.raises(OSError) as raised:
        transfer.fsync_entry(tmp_path / "copy")
    assert raised.value.errno == errno.ELOOP


@pytest.mark.spec("SAFE-03")
def test_a_directory_replaced_by_a_file_is_not_fsynced_as_one(tmp_path):
    (tmp_path / "file").write_bytes(b"x")

    with pytest.raises(OSError) as raised:
        transfer.fsync_directory(tmp_path / "file")
    assert raised.value.errno == errno.ENOTDIR


@pytest.mark.spec("SAFE-03", "SAFE-06")
def test_on_fuse_new_directories_are_fsynced_up_to_one_that_existed(
    cross_fs, journal, monkeypatch
):
    """A copy is found again after a power loss only if every new directory
    on its path is recorded in the directory holding it"""
    monkeypatch.setattr(batches, "on_fuse", lambda directory, table: True)
    src_base, dst_base = cross_fs
    (src_base / "tree" / "d1" / "d2").mkdir(parents=True)
    (src_base / "tree" / "d1" / "d2" / "f").write_bytes(b"F")

    mover = CrossFilesystemMover(
        src_base / "tree", dst_base / "tree", quiet=True, show_progress=False
    )
    assert mover.move_directory()

    dst = dst_base / "tree"
    fsynced = [path for kind, path in journal if kind == "fsync"]
    assert sorted(fsynced) == sorted(
        str(p)
        for p in (dst / "d1" / "d2" / "f", dst / "d1" / "d2", dst / "d1", dst, dst_base)
    )
