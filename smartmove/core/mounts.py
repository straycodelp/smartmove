"""Mounts of this process, from /proc/self/mountinfo.

rename(2) works only within one mount, not just within one filesystem: two
bind mounts of the same filesystem share st_dev but not their mount. Without
/proc nothing is known and callers fall back to st_dev.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from functools import cached_property


@dataclass(frozen=True)
class Mount:
    id: int
    device: str  # major:minor of the filesystem
    root: str  # directory of that filesystem shown at point
    point: str
    parent: int = 0  # id of the mount it is attached to
    fstype: str = ""  # as mountinfo names it: ext4, fuse.mergerfs, fuseblk...


_ESCAPE = re.compile(rb"\\([0-7]{3})")  # mountinfo escapes space, tab, \n, \\


def _read() -> bytes:
    with open("/proc/self/mountinfo", "rb") as f:
        return f.read()


def _unescape(field: bytes) -> str:
    return os.fsdecode(_ESCAPE.sub(lambda m: bytes([int(m[1], 8)]), field))


class MountTable(list):
    """The mounts, and the last components of their mount points"""

    @cached_property
    def point_names(self) -> frozenset[str]:
        return frozenset(os.path.basename(mount.point) for mount in self)


def point_names(mounts) -> frozenset[str]:
    """Last components of the mount points: a path whose name is not among
    them is no mount point"""
    if isinstance(mounts, MountTable):
        return mounts.point_names
    return frozenset(os.path.basename(mount.point) for mount in mounts)


def table() -> MountTable:
    try:
        data = _read()
    except OSError:
        return MountTable()
    found = MountTable()
    for line in data.splitlines():
        fields = line.split(b" ")  # pragma: no mutate (mountinfo escapes blanks)
        types = fields.index(b"-", 6) + 1  # after the optional fields
        found.append(
            Mount(
                int(fields[0]),
                fields[2].decode(),
                _unescape(fields[3]),
                _unescape(fields[4]),
                int(fields[1]),
                _unescape(fields[types]),
            )
        )
    return found


def _under(path: str, top: str) -> bool:
    return path == top or path.startswith(top.rstrip("/") + "/")


def containing(path, mounts) -> Mount | None:
    """The mount a real (symlink-free) path lies on, found as the kernel walks
    the path: from the top mount, into the first mount met on the way, and so
    on. A mount attached to one that is covered is not met (hidden)."""
    path, known = str(path), {mount.id for mount in mounts}
    found = None
    level = [m for m in mounts if m.parent not in known or m.parent == m.id]
    while True:
        met = [m for m in level if _under(path, m.point) and m is not found]
        if not met:
            return found
        nearest = min(len(m.point) for m in met)
        found = [m for m in met if len(m.point) == nearest][-1]
        level = [m for m in mounts if m.parent == found.id]


def reachable_from(source, target, mounts=None) -> bool:
    """Whether directory target can also be reached inside source, through a
    mount at or below source that shows target's filesystem"""
    mounts = table() if mounts is None else mounts
    source, target = os.path.realpath(source), os.path.realpath(target)
    home = containing(target, mounts)
    if home is None:
        return False
    inside = home.root
    if target != home.point:
        inside = home.root.rstrip("/") + "/" + os.path.relpath(target, home.point)
    return any(
        mount.device == home.device
        and _under(mount.point, source)
        and _under(inside, mount.root)
        for mount in mounts
    )
