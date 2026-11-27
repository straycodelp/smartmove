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

logger = logging.getLogger(__name__)

# Filesystems that do not support hardlinks by specification
FS_NO_HARDLINKS = {"vfat", "fat", "fat32", "msdos", "exfat"}

# Filesystems that support hardlinks but where full-mount scan is very slow
FS_SLOW_SCAN = {"ntfs", "ntfs-3g", "fuse.ntfs-3g"}

FIND_PRINTF_FORMAT = "%D %i %p\\0"
FIND_TIMEOUT_SECONDS = 300

InodeKey = tuple[int, int]


def inode_key(st: os.stat_result) -> InodeKey:
    return (st.st_dev, st.st_ino)


@dataclass
class SourceScan:
    """Everything learned from one pass over the source tree.

    ``groups`` lists, for every hardlinked regular file, the paths found
    inside the source. Because st_nlink is the exact number of links on the
    filesystem and hardlinks never cross filesystems, a group whose size
    equals st_nlink is provably complete: no filesystem-wide scan is needed.
    """

    entries: int = 0  # non-directory entries, for progress reporting
    total_bytes: int = 0  # regular file data, each inode counted once
    groups: dict[InodeKey, list[Path]] = field(default_factory=dict)
    nlinks: dict[InodeKey, int] = field(default_factory=dict)

    def is_complete(self, key: InodeKey) -> bool:
        return len(self.groups.get(key, ())) >= self.nlinks.get(key, 1)

    @property
    def incomplete_groups(self) -> int:
        return sum(1 for key in self.nlinks if not self.is_complete(key))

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
            self.nlinks[key] = st.st_nlink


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

    pending = [str(source)]
    first = True
    while pending:
        directory = pending.pop()
        try:
            iterator = os.scandir(directory)
        except OSError:
            if first:
                raise
            continue
        first = False
        with iterator:
            for entry in iterator:
                try:
                    if entry.is_dir(follow_symlinks=False):
                        pending.append(entry.path)
                    else:
                        scan._add(
                            Path(entry.path), entry.stat(follow_symlinks=False), seen
                        )
                except OSError as e:
                    logger.debug(f"Cannot stat {entry.path}: {e}")
    return scan


def find_mount_point(path: os.PathLike | str) -> Path:
    """Find mount point for given path, handling non-existent paths"""
    path = Path(path)
    while not path.exists() and path.parent != path:
        path = path.parent

    current = os.path.realpath(str(path))
    while not os.path.ismount(current):
        parent = os.path.dirname(current)
        if parent == current:
            break
        current = parent
    return Path(current)


def detect_filesystem_type(path: Path) -> str:
    """Detect filesystem type using findmnt, with blkid fallback for fuseblk"""
    try:
        result = subprocess.run(
            ["findmnt", "-no", "FSTYPE,SOURCE", str(path)],
            capture_output=True,
            text=True,
            timeout=5,
        )
        parts = result.stdout.strip().split(None, 1)
        if not parts:
            return "unknown"
        fstype = parts[0].lower()
        if fstype == "fuseblk" and len(parts) == 2:
            real_type = _blkid_type(parts[1].strip())
            if real_type:
                return real_type
        return fstype or "unknown"
    except (subprocess.TimeoutExpired, OSError):
        return "unknown"


def _blkid_type(source: str) -> str:
    try:
        result = subprocess.run(
            ["blkid", "-o", "value", "-s", "TYPE", source],
            capture_output=True,
            text=True,
            timeout=5,
        )
        return result.stdout.strip().lower()
    except (subprocess.TimeoutExpired, OSError):
        return ""


def build_find_command(root: Path, cross_mounts: bool) -> list[str]:
    cmd = ["find", str(root)]
    if not cross_mounts:
        cmd.append("-xdev")
    cmd += ["-type", "f", "-links", "+1", "-printf", FIND_PRINTF_FORMAT]
    return cmd


def parse_find_output(output: bytes) -> dict[InodeKey, list[Path]]:
    """Parse NUL-separated ``%D %i %p`` records into an index"""
    index: dict[InodeKey, list[Path]] = {}
    for record in output.split(b"\0"):
        if not record:
            continue
        parts = record.split(b" ", 2)
        if len(parts) != 3:
            logger.debug(f"Ignoring malformed find record: {record!r}")
            continue
        try:
            key = (int(parts[0]), int(parts[1]))
        except ValueError:
            logger.debug(f"Ignoring malformed find record: {record!r}")
            continue
        index.setdefault(key, []).append(Path(os.fsdecode(parts[2])))
    return index


def run_find(root: Path, cross_mounts: bool, scan_type: str):
    """Run find and return the parsed index, raising RuntimeError on failure"""
    cmd = build_find_command(root, cross_mounts)
    try:
        result = subprocess.run(
            cmd, capture_output=True, timeout=FIND_TIMEOUT_SECONDS, check=True
        )
    except subprocess.TimeoutExpired:
        raise RuntimeError(
            f"Hardlink detection timed out ({scan_type} scan). "
            "This can happen on slow or incompatible filesystems (e.g. NTFS). "
            "Retry with --source-scope to limit scan to the source directory, "
            "or --no-hardlink-scan to skip hardlink detection entirely."
        )
    except (subprocess.CalledProcessError, OSError) as e:
        raise RuntimeError(
            f"Hardlink detection failed ({scan_type} scan) - "
            f"tool cannot preserve hardlinks: {e}"
        )
    return parse_find_output(result.stdout)
