"""
Hardlink scanner

Builds an in-memory index of hardlinked files keyed by (st_dev, st_ino).

Inode numbers are only unique within one filesystem, so the device number is
always part of the key. Output of ``find`` is NUL-separated and read as bytes,
so file names containing newlines or non-UTF-8 bytes are handled correctly.
"""

from __future__ import annotations

import logging
import os
import stat
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from smartmove.core import mounts

logger = logging.getLogger(__name__)

# Filesystems without hardlinks: no scan needed
FS_NO_HARDLINKS = {"vfat", "fat", "fat32", "msdos", "exfat"}

# Filesystems with hardlinks where a full scan is very slow
FS_SLOW_SCAN = {"ntfs", "ntfs-3g", "fuse.ntfs-3g"}

FIND_PRINTF_FORMAT = "%D %i %p\\0"
FIND_TIMEOUT_SECONDS = 300
PROBE_TIMEOUT_SECONDS = 5  # findmnt, blkid

InodeKey = tuple[int, int]


def inode_key(st: os.stat_result) -> InodeKey:
    return (st.st_dev, st.st_ino)


@dataclass
class SourceScan:
    """Everything learned from one pass over the source tree.

    ``groups`` lists, for every hardlinked regular file, the paths found
    inside the source.
    """

    entries: int = 0  # non-directory entries, for progress reporting
    total_bytes: int = 0  # regular file data, each inode counted once
    groups: dict[InodeKey, list[Path]] = field(default_factory=dict)

    def _add(self, path: Path, st: os.stat_result, seen: set) -> None:
        self.entries += 1
        if not stat.S_ISREG(st.st_mode):
            return
        key = inode_key(st)
        if key not in seen:
            seen.add(key)
            self.total_bytes += st.st_size
        if st.st_nlink > 1:
            self.groups.setdefault(key, []).append(path)


def scan_source(source: Path) -> SourceScan:
    """Single lstat-based pass over source (symlinks are never followed).

    An unreadable source raises OSError; unreadable subdirectories are skipped
    here and reported by the move itself.
    """
    scan = SourceScan()
    seen: set = set()
    st = os.lstat(source)
    if not stat.S_ISDIR(st.st_mode):
        scan._add(source, st, seen)
        return scan

    root = str(source)
    pending = [root]
    while pending:
        directory = pending.pop()
        try:
            iterator = os.scandir(directory)
        except OSError:
            if directory == root:
                raise
            continue
        with iterator:
            for entry in iterator:
                try:
                    if entry.is_dir(
                        follow_symlinks=False,  # pragma: no mutate (None is False)
                    ):
                        pending.append(entry.path)
                    else:
                        st = entry.stat(
                            follow_symlinks=False,  # pragma: no mutate (None is False)
                        )
                        scan._add(Path(entry.path), st, seen)
                except OSError as e:
                    logger.debug(f"Cannot stat {entry.path}: {e}")
    return scan


def find_mount_point(path: os.PathLike | str) -> Path:
    """Mount point of the filesystem holding path, or that would hold it"""
    current = os.path.realpath(path)
    mount = mounts.containing(current, mounts.table())
    if mount is not None:  # also a bind mount of a directory (CONFL-10)
        return Path(mount.point)
    while not os.path.ismount(current):  # "/" always is one
        current = os.path.dirname(current)
    return Path(current)


def _probe(command: list[str]) -> str:
    """Stripped stdout of a quick system query; "" if it cannot run"""
    try:
        result = subprocess.run(
            command, capture_output=True, text=True, timeout=PROBE_TIMEOUT_SECONDS
        )
    except (subprocess.TimeoutExpired, OSError):
        return ""
    return result.stdout.strip()


def detect_filesystem_type(path: Path) -> str:
    """Type of the filesystem mounted at path, "" if unknown. For fuseblk,
    the type blkid reads from the device."""
    fields = _probe(["findmnt", "-no", "FSTYPE,SOURCE", str(path)]).split(None, 1)
    if not fields:
        return ""
    if fields[0] == "fuseblk" and len(fields) == 2:
        return _probe(["blkid", "-o", "value", "-s", "TYPE", fields[1]]) or "fuseblk"
    return fields[0]


def build_find_command(root: Path) -> list[str]:
    """Hardlinked regular files on the filesystem of root (-xdev)"""
    return [
        "find",
        str(root),
        "-xdev",
        "-type",
        "f",
        "-links",
        "+1",
        "-printf",
        FIND_PRINTF_FORMAT,
    ]


def parse_find_output(output: bytes) -> dict[InodeKey, list[Path]]:
    """Parse NUL-separated ``%D %i %p`` records into an index"""
    index: dict[InodeKey, list[Path]] = {}
    for record in filter(None, output.split(b"\0")):
        try:
            device, inode, path = record.split(b" ", 2)
            key = (int(device), int(inode))
        except ValueError:
            logger.debug(f"Ignoring malformed find record: {record!r}")
            continue
        index.setdefault(key, []).append(Path(os.fsdecode(path)))
    return index


def run_find(root: Path) -> dict[InodeKey, list[Path]]:
    """Index the hardlinks on the filesystem of root.

    Directories find cannot read are skipped with one warning: links in them
    are not found and stay in place (LINK-05). Any other failure raises
    RuntimeError.
    """
    try:
        result = subprocess.run(
            build_find_command(root),
            capture_output=True,
            timeout=FIND_TIMEOUT_SECONDS,
            env={**os.environ, "LC_ALL": "C"},  # find's messages in English
        )
    except subprocess.TimeoutExpired:
        raise RuntimeError(
            f"Scanning {root} for hardlinks timed out after "
            f"{FIND_TIMEOUT_SECONDS} s; --outside-links=leave needs no scan"
        ) from None
    except OSError as e:
        raise RuntimeError(f"Scanning {root} for hardlinks failed: {e}") from e
    if result.returncode != 0:
        _check_find_errors(root, result)
    return parse_find_output(result.stdout)


def _check_find_errors(root: Path, result: subprocess.CompletedProcess) -> None:
    lines = os.fsdecode(result.stderr).splitlines()
    denied = [line for line in lines if line.endswith(": Permission denied")]
    vanished = [line for line in lines if line.endswith(": No such file or directory")]
    others = [line for line in lines if line not in denied and line not in vanished]
    if others or not lines:
        detail = "; ".join(others) or "no error message"
        raise RuntimeError(
            f"Scanning {root} for hardlinks failed "
            f"(find exit status {result.returncode}): {detail}"
        )
    if denied:
        logger.warning(
            f"Scanning {root} for hardlinks: skipped {len(denied)} unreadable "
            "directories; links in them stay in place"
        )
    if vanished:  # removed by someone else meanwhile: nothing left to move
        logger.warning(
            f"Scanning {root} for hardlinks: {len(vanished)} entries vanished "
            "during the scan"
        )
