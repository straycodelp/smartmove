"""
Safe transfer primitives

Every entry is first materialised under a temporary name in the destination
directory, fully written, metadata applied and verified. Only then is it
committed to its final name. Callers delete sources only after the destination
filesystem has been flushed with syncfs(2), which makes file data, metadata and
directory entries of everything committed so far durable in one call.
"""

from __future__ import annotations

import ctypes
import ctypes.util
import errno
import hashlib
import logging
import os
import shutil
import signal
import stat
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from smartmove.core import mounts

logger = logging.getLogger(__name__)

TEMP_PREFIX = ".smartmove-"


class IntegrityError(RuntimeError):
    """Destination does not match the source, or the source changed meanwhile"""


class DestinationConflict(Exception):
    """Destination exists and must not be replaced"""

    def __init__(self, path: Path, reason: str, forceable: bool = False):
        super().__init__(f"{reason}: {path}")
        self.path = path
        self.reason = reason
        self.forceable = forceable


def temp_path_in(directory: Path) -> Path:
    """Short unique temp name (independent of the final name's length)"""
    return directory / f"{TEMP_PREFIX}{os.getpid()}-{uuid.uuid4().hex[:12]}.tmp"


MOUNT_POINT = "Destination is a mount point"
NOT_A_DIRECTORY = "Destination parent is not a directory"


def check_destination(dest: Path, force: bool, view=os, root=None) -> None:
    """Raise DestinationConflict if dest must not be (re)placed.

    `view` provides stat/lstat; a dry run passes its virtual view (DRY-02).
    `root` is the destination of the move: from there down every existing
    parent must be a real directory, as for the walk (SAFE-08).
    """
    _check_parents(dest.parent, view, root)
    try:
        st = view.lstat(dest)
    except FileNotFoundError:
        return
    if stat.S_ISDIR(st.st_mode):
        raise DestinationConflict(dest, "Cannot replace a directory")
    if not force:
        raise DestinationConflict(dest, "Destination exists", True)


def _check_parents(parent: Path, view, root) -> None:
    """Above root symlinks to directories are followed, as by mv; from root
    down they are not: checked top-down, so no lstat crosses one"""
    if root is None or not (parent == root or root in parent.parents):
        _check_nearest_ancestor(parent, view)
        return
    _check_nearest_ancestor(root.parent, view)
    below = len(parent.parts) - len(root.parts)  # components from root to parent
    inner = (parent, *parent.parents)[: below + 1]  # parent up to root
    for component in reversed(inner):
        try:
            st = view.lstat(component)
        except FileNotFoundError:
            return  # created later, under real directories
        if not stat.S_ISDIR(st.st_mode):
            raise DestinationConflict(component, NOT_A_DIRECTORY)


def _check_nearest_ancestor(ancestor: Path, view) -> None:
    """The nearest existing ancestor must be a directory (missing ones are
    created later); one stat in the common case"""
    while True:
        try:
            if stat.S_ISDIR(view.stat(ancestor).st_mode):
                return
            break
        except (FileNotFoundError, NotADirectoryError):
            # a dangling symlink or a file in the way, or nothing up to "/"
            if _lexists(view, ancestor) or ancestor.parent == ancestor:
                break
            ancestor = ancestor.parent
        except OSError as e:
            if e.errno != errno.ELOOP:
                raise
            break  # a symlink loop
    raise DestinationConflict(ancestor, NOT_A_DIRECTORY)


def _lexists(view, path) -> bool:
    try:
        view.lstat(path)
        return True
    except OSError:
        return False


try:
    _LIBC = ctypes.CDLL(ctypes.util.find_library("c") or None, use_errno=True)
except (OSError, TypeError):  # pragma: no mutate (not Linux: no move runs, ENV-01)
    _LIBC = None  # pragma: no mutate


def _libc_syncfs(fd: int) -> int:
    """syncfs(2): flushes only the filesystem holding fd"""
    return _LIBC.syncfs(fd)


def sync_filesystem(path: Path, fd: int) -> None:
    """Flush the whole filesystem holding path to stable storage.

    `fd` is a descriptor on that filesystem opened before the data was written:
    since Linux 5.8 syncfs reports the writeback errors that happened after the
    descriptor was opened, also when another process has already been told.
    """
    if _libc_syncfs(fd) != 0:
        err = ctypes.get_errno()
        raise OSError(err, f"syncfs failed: {os.strerror(err)}", str(path))


def fsync_entry(path: Path) -> None:
    """Write a regular file's data and inode out through a descriptor of its
    own; other entries hold no data. A copy its owner may not read (e.g. mode
    0044, copied through the group) cannot be opened: an error, never a skip."""
    if not stat.S_ISREG(os.lstat(path).st_mode):
        return
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


# fsync of a directory refused by a filesystem that has nothing to do for it
DIRECTORY_FSYNC_UNSUPPORTED = frozenset((errno.EINVAL, errno.EOPNOTSUPP, errno.ENOTSUP))


def fsync_directory(path: Path) -> None:
    """Write a directory's entries out, where the filesystem supports it"""
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    except OSError as e:
        if e.errno not in DIRECTORY_FSYNC_UNSUPPORTED:
            raise
    finally:
        os.close(fd)


def apply_ownership(path: Path, st: os.stat_result) -> bool:
    """Owner and group of st on path itself (never a symlink's target); warn
    and return False when not permitted"""
    try:
        os.lchown(path, st.st_uid, st.st_gid)
    except PermissionError:
        hint = " - run with sudo for full preservation" if os.geteuid() != 0 else ""
        logger.warning(f"Could not preserve ownership for {path}{hint}")
        return False
    return True


def _unprivileged(st: os.stat_result) -> int:
    """st's mode without setuid and setgid: without the owner and group they
    would lend someone else's identity (META-04)"""
    return stat.S_IMODE(st.st_mode) & ~(stat.S_ISUID | stat.S_ISGID)


def _same_content_identity(before: os.stat_result, after: os.stat_result) -> bool:
    """Same inode, not written to since `before` (ctime cannot be set by utime)"""
    return (
        before.st_ino == after.st_ino
        and before.st_dev == after.st_dev
        and before.st_size == after.st_size
        and before.st_mtime_ns == after.st_mtime_ns
        and before.st_ctime_ns == after.st_ctime_ns
    )


def source_unchanged(path: Path, st: os.stat_result) -> bool:
    """True if path is still the entry that was copied, untouched since then"""
    try:
        return _same_content_identity(st, os.lstat(path))
    except OSError:
        return False


def _create_private(temp: Path) -> int:
    """Create temp readable by its owner only; the source mode is applied later"""
    return os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)


def copy_regular(source: Path, temp: Path, source_st: os.stat_result) -> None:
    """Copy a regular file to temp with metadata and verify it.

    chown is applied before chmod/copystat: chown clears setuid/setgid bits.
    Durability is ensured later, per batch, by sync_filesystem().
    """
    os.close(_create_private(temp))
    shutil.copyfile(source, temp)
    _copy_metadata(source, temp, source_st)
    _check_copy(source, temp, source_st)


def _copy_metadata(source: Path, temp: Path, source_st: os.stat_result) -> None:
    owned = apply_ownership(temp, source_st)
    shutil.copystat(source, temp)
    if not owned:
        os.chmod(temp, _unprivileged(source_st))


def _check_copy(source: Path, temp: Path, source_st: os.stat_result) -> None:
    """Size must match and the source must not have changed while copying"""
    copied_size = os.lstat(temp).st_size
    if copied_size != source_st.st_size:
        raise IntegrityError(
            f"Size mismatch for {source}: expected {source_st.st_size}, "
            f"copied {copied_size}"
        )
    if not _same_content_identity(source_st, os.lstat(source)):
        raise IntegrityError(f"Source changed during copy: {source}")


HASH_CHUNK = 1024 * 1024


def _new_hash():
    return hashlib.blake2b(digest_size=32)


def copy_regular_hashing(source: Path, temp: Path, source_st: os.stat_result) -> bytes:
    """Like copy_regular, hashing the source while copying (for --verify).

    Reads the source once; returns the digest to compare with a read-back of
    the destination after it has been flushed to disk.
    """
    digest = _new_hash()
    with open(source, "rb") as src, os.fdopen(_create_private(temp), "wb") as dst:
        while chunk := src.read(HASH_CHUNK):
            digest.update(chunk)
            dst.write(chunk)
    _copy_metadata(source, temp, source_st)
    _check_copy(source, temp, source_st)
    return digest.digest()


def disk_digest(path: Path) -> bytes:
    """Hash a flushed file as stored on disk, not as cached in memory"""
    digest = _new_hash()
    with open(path, "rb") as f:
        if hasattr(os, "posix_fadvise"):
            os.posix_fadvise(f.fileno(), 0, 0, os.POSIX_FADV_DONTNEED)
        while chunk := f.read(HASH_CHUNK):
            digest.update(chunk)
    return digest.digest()


FICLONE = 0x40049409  # _IOW(0x94, 9, int), linux/fs.h
# The filesystem cannot clone at all (ext4, tmpfs, ...); EXDEV is another case
CANNOT_CLONE = frozenset((errno.EOPNOTSUPP, errno.ENOTTY, errno.EINVAL, errno.ENOSYS))


def _ficlone(dst_fd: int, src_fd: int) -> None:
    import fcntl  # Linux only: --help and --version work anywhere (ENV-01)

    fcntl.ioctl(dst_fd, FICLONE, src_fd)


def clone_regular(
    copy: Path, temp: Path, source: Path, source_st: os.stat_result
) -> None:
    """temp: a reflinked copy of copy (on the same filesystem), with the
    metadata of source (LINK-08)"""
    fd = _create_private(temp)
    try:
        with open(copy, "rb") as data:  # pragma: no mutate (only its fd is used)
            _ficlone(fd, data.fileno())
    finally:
        os.close(fd)
    _copy_metadata(source, temp, source_st)


def copy_symlink(source: Path, temp: Path, source_st: os.stat_result) -> None:
    os.symlink(os.readlink(source), temp)
    apply_ownership(temp, source_st)
    _copy_times(temp, source_st)


def copy_special(source: Path, temp: Path, source_st: os.stat_result) -> None:
    """Recreate a FIFO or a character/block device node"""
    if stat.S_ISFIFO(source_st.st_mode):
        os.mkfifo(temp, 0o600)
    else:
        try:
            os.mknod(temp, stat.S_IFMT(source_st.st_mode) | 0o600, source_st.st_rdev)
        except PermissionError as e:
            raise PermissionError(
                e.errno, "Recreating device nodes requires root", str(source)
            ) from e
    owned = apply_ownership(temp, source_st)
    mode = stat.S_IMODE(source_st.st_mode) if owned else _unprivileged(source_st)
    os.chmod(temp, mode)
    _copy_times(temp, source_st)


def _copy_times(path: Path, st: os.stat_result) -> None:
    """Access and modification time of st on path itself, never a symlink target"""
    try:
        os.utime(
            path,
            ns=(st.st_atime_ns, st.st_mtime_ns),
            follow_symlinks=False,  # pragma: no mutate (None is false as well)
        )
    except (NotImplementedError, OSError) as e:
        logger.debug(f"Could not preserve timestamps for {path}: {e}")


@dataclass(frozen=True)
class Committed:
    """A destination entry created by commit(), with what it replaced"""

    path: Path
    replaced: bool = False
    backup: Optional[Path] = None
    reflinked: bool = False  # a clone of the group's copy (LINK-08)
    # (device, inode) of the entry placed at path: undo removes nothing else
    identity: Optional[tuple[int, int]] = field(default=None, compare=False)


MAX_BACKUP_NUMBER = 10_000


def backup_names(dest: Path, suffix: str):
    """NAME<suffix>, then NAME.~1~, NAME.~2~, ... (GNU numbered style)"""
    yield dest.with_name(dest.name + suffix)
    for number in range(1, MAX_BACKUP_NUMBER + 1):
        yield dest.with_name(f"{dest.name}.~{number}~")


NAME_MAX = 255  # bytes in one name, when the filesystem does not say
NAME_TOO_LONG = "Backup name too long"


def _name_max(directory: Path) -> int:
    """Longest name the filesystem accepts, in bytes (FAT counts UTF-16 units,
    so it answers more)"""
    while not os.path.isdir(directory) and directory != directory.parent:
        directory = directory.parent
    try:
        return os.pathconf(directory, "PC_NAME_MAX")
    except (OSError, ValueError):
        return NAME_MAX


def _check_name_length(dest: Path, candidate: Path) -> None:
    """Names are tried in order: none is tried past one that cannot exist"""
    if len(os.fsencode(candidate.name)) > _name_max(dest.parent):
        raise DestinationConflict(dest, NAME_TOO_LONG)


def removal_error(path: Path, mount_table) -> str | None:
    """Why path could not be removed from its directory, if it is known in
    advance; mount_table as read by mounts.table()"""
    parent = path.parent
    if not os.access(parent, os.W_OK | os.X_OK):
        return "no permission in its directory"
    parent_st = os.stat(parent)
    euid = os.geteuid()
    if parent_st.st_mode & stat.S_ISVTX and euid not in (
        0,
        parent_st.st_uid,
        os.lstat(path).st_uid,
    ):
        return "sticky directory, owned by someone else"
    if is_mount_point(path, mount_table):
        return "it is a mount point"
    return None


def is_mount_point(path: Path, mount_table) -> bool:
    """path itself is a visible mount point (a bind-mounted file, say);
    mount_table as read by mounts.table()"""
    if path.name not in mounts.point_names(mount_table):
        return False  # pragma: no mutate (shortcut: no mount point has that name)
    real = os.path.join(os.path.realpath(path.parent), path.name)
    mount = mounts.containing(real, mount_table)
    return mount is not None and mount.point == real  # visible, not covered


def check_backup_name(dest: Path, suffix: str) -> None:
    """Raise DestinationConflict if no backup name of dest can exist"""
    _check_name_length(dest, next(backup_names(dest, suffix)))


def planned_backup_name(dest: Path, suffix: str, view, taken) -> Path:
    """The name take_backup() would choose; used by dry runs (DRY-02)"""
    for candidate in backup_names(dest, suffix):
        _check_name_length(dest, candidate)
        if candidate not in taken and not _lexists(view, candidate):
            return candidate
    raise DestinationConflict(dest, "No free backup name")


def take_backup(dest: Path, suffix: str, taken=None) -> Path:
    """Move dest aside to the first free backup name and return that name.

    Never replaces anything (CONFL-05): link(2) fails atomically if the name
    appeared meanwhile, and the next name is tried. `taken` marks names that
    must not be used although free on disk (entries created in this run are
    never reused; see CONFL-09).
    """
    for candidate in backup_names(dest, suffix):
        _check_name_length(dest, candidate)
        if (taken is not None and candidate in taken) or os.path.lexists(candidate):
            continue
        try:
            _hardlink(dest, candidate)
        except FileExistsError:
            continue
        except OSError as e:
            if e.errno == errno.ENAMETOOLONG:  # the limit said more
                raise DestinationConflict(dest, NAME_TOO_LONG) from e
            if not isinstance(e, PermissionError):
                raise
            # fs.protected_hardlinks may forbid linking files owned by others
            if os.path.lexists(candidate):
                continue
            os.rename(dest, candidate)
            return candidate
        os.unlink(dest)
        return candidate
    raise DestinationConflict(dest, "No free backup name")


def _hardlink(source: Path, dest: Path) -> None:
    """link(2): a new name for source itself, also when source is a symlink"""
    os.link(
        source,
        dest,
        follow_symlinks=False,  # pragma: no mutate (link(2) never follows on Linux)
    )


RENAME_NOREPLACE = 1
AT_FDCWD = -100
_NOREPLACE_UNSUPPORTED = (errno.EINVAL, errno.ENOSYS, errno.EOPNOTSUPP)


def rename_noreplace(source: Path, dest: Path) -> None:
    """rename(2) that fails with FileExistsError if dest exists, atomically.

    Uses renameat2(RENAME_NOREPLACE), which also works on filesystems without
    hardlinks (FAT); falls back to link(2) + unlink(2) where renameat2 or the
    flag is not supported.
    """
    renameat2 = getattr(_LIBC, "renameat2", None)
    if renameat2 is not None:
        result = renameat2(
            AT_FDCWD, os.fsencode(source), AT_FDCWD, os.fsencode(dest), RENAME_NOREPLACE
        )
        if result == 0:
            return
        err = ctypes.get_errno()
        if err == errno.EEXIST:
            raise FileExistsError(err, os.strerror(err), str(dest))
        if err not in _NOREPLACE_UNSUPPORTED:
            raise OSError(err, os.strerror(err), str(dest))
    if stat.S_ISDIR(os.lstat(source).st_mode):
        if os.path.lexists(dest):
            raise _exists_error(dest)
        os.rename(source, dest)  # rename(2) refuses to replace a non-empty dir
        return
    try:
        _hardlink(source, dest)
    except FileExistsError:
        raise _exists_error(dest) from None
    except PermissionError:
        # fs.protected_hardlinks, or no hardlinks: check, then plain rename
        if os.path.lexists(dest):
            raise _exists_error(dest) from None
        os.rename(source, dest)
        return
    os.unlink(source)


def _exists_error(dest: Path) -> FileExistsError:
    """FileExistsError naming dest (link(2) would name the source)"""
    return FileExistsError(errno.EEXIST, os.strerror(errno.EEXIST), str(dest))


def _place(temp: Path, final: Path, move: bool) -> None:
    """Give temp the name final without replacing anything (SAFE-01): move it
    (the last name of a group) or link it (other names of a hardlink group)"""
    if move:
        rename_noreplace(temp, final)
    else:
        _hardlink(temp, final)


def commit(
    temp: Path,
    final: Path,
    force: bool,
    backup_suffix: Optional[str] = None,
    taken=None,
    move: bool = False,
) -> Committed:
    """Give the temp entry its final name.

    The name is claimed atomically (renameat2 NOREPLACE or link(2)), so an
    entry appearing concurrently is never clobbered. With move=True temp is
    renamed (it is the last name of its group), otherwise linked. With a
    backup suffix the existing entry is moved aside first and restored if the
    new name cannot be created.
    """
    st = os.lstat(temp)  # a link or a rename keeps the inode
    identity = (st.st_dev, st.st_ino)
    try:
        _place(temp, final, move)
        return Committed(final, identity=identity)
    except FileExistsError:
        if not force:
            raise DestinationConflict(final, "Destination exists", True)
    check_destination(final, force=True)
    if backup_suffix:
        backup = take_backup(final, backup_suffix, taken)
        try:
            _place(temp, final, move)
        except BaseException:
            if not os.path.lexists(final):
                os.replace(backup, final)
            raise
        return Committed(final, replaced=True, backup=backup, identity=identity)
    if move:
        os.replace(temp, final)
        return Committed(final, replaced=True)  # undo refuses it: no identity
    staged = temp_path_in(final.parent)
    _hardlink(temp, staged)
    try:
        os.replace(staged, final)
    except BaseException:  # also an interrupt: never leave the staged link behind
        remove_quietly(staged)
        raise
    return Committed(final, replaced=True)


@contextmanager
def signals_deferred():
    """SIGINT, SIGTERM and SIGHUP wait until the block ends, then act: undoing
    commits must not stop halfway (SAFE-05)"""
    deferred = {signal.SIGINT, signal.SIGTERM, signal.SIGHUP}
    previous = signal.pthread_sigmask(signal.SIG_BLOCK, deferred)
    try:
        yield
    finally:
        signal.pthread_sigmask(signal.SIG_SETMASK, previous)


def undo_commit(committed: Committed) -> bool:
    """Remove a committed entry and put its backup back if one was taken.

    Returns True only if the destination is back to its previous state.
    """
    if committed.replaced and committed.backup is None:
        logger.error(
            f"{committed.path} replaced an existing file without a backup and "
            "cannot be restored; it is left in place"
        )
        return False
    if committed.backup is not None and not os.path.lexists(committed.backup):
        logger.error(  # e.g. undone already: path holds the restored file
            f"The backup {committed.backup} of {committed.path} is missing; "
            f"{committed.path} is left in place"
        )
        return False
    try:
        st = os.lstat(committed.path)
        if (
            committed.identity is not None
            and (st.st_dev, st.st_ino) != committed.identity
        ):
            logger.error(
                f"{committed.path} is not the entry this run created; it is left "
                "in place"
            )
            return False
        os.unlink(committed.path)
    except FileNotFoundError:
        pass
    except OSError as e:
        logger.error(f"Could not remove {committed.path}: {e}")
        return False
    if committed.backup is not None:
        try:
            os.replace(committed.backup, committed.path)
        except OSError as e:
            logger.error(
                f"Could not restore backup {committed.backup} -> {committed.path}: {e}"
            )
            return False
    return True


def rename_replacing(
    source: Path, dest: Path, backup_suffix: Optional[str], taken=None
):
    """Same-filesystem replace of an existing non-directory; returns backup path"""
    if not backup_suffix:
        os.replace(source, dest)
        return None
    backup = take_backup(dest, backup_suffix, taken)
    try:
        rename_no_clobber(source, dest)
    except BaseException:
        if not os.path.lexists(dest):
            os.replace(backup, dest)
        raise
    return backup


def rename_no_clobber(source: Path, dest: Path) -> None:
    """Move within one filesystem without replacing an existing destination.

    Raises FileExistsError if dest exists (see rename_noreplace).
    """
    rename_noreplace(source, dest)


def remove_quietly(path: Path) -> bool:
    """Remove path; True if it is gone (removed or never there)"""
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass
    except OSError as e:
        logger.error(f"Could not remove temporary file {path}: {e}")
        return False
    return True


def apply_directory_metadata(path: Path, st: os.stat_result) -> None:
    """Apply owner, mode and timestamps of a source directory to path"""
    apply_ownership(path, st)
    try:
        os.chmod(path, stat.S_IMODE(st.st_mode))
    except OSError as e:
        logger.warning(f"Could not preserve permissions for {path}: {e}")
    _copy_times(path, st)
