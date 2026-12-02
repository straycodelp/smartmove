"""Mounts of this process, from /proc/self/mountinfo.

rename(2) works only within one mount, not just within one filesystem: two
bind mounts of the same filesystem share st_dev but not their mount. Without
/proc nothing is known and callers fall back to st_dev.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass


@dataclass(frozen=True)
class Mount:
    id: int
    device: str  # major:minor of the filesystem
    root: str  # directory of that filesystem shown at point
    point: str


_ESCAPE = re.compile(rb"\\([0-7]{3})")  # mountinfo escapes space, tab, \n, \\


def _read() -> bytes:
    with open("/proc/self/mountinfo", "rb") as f:
        return f.read()


def _unescape(field: bytes) -> str:
    return os.fsdecode(_ESCAPE.sub(lambda m: bytes([int(m[1], 8)]), field))


def table() -> list[Mount]:
    try:
        data = _read()
    except OSError:
        return []
    found = []
    for line in data.splitlines():
        fields = line.split(b" ")  # pragma: no mutate (mountinfo escapes blanks)
        found.append(
            Mount(
                int(fields[0]),
                fields[2].decode(),
                _unescape(fields[3]),
                _unescape(fields[4]),
            )
        )
    return found


def _under(path: str, top: str) -> bool:
    return path == top or path.startswith(top.rstrip("/") + "/")


def containing(path, mounts) -> Mount | None:
    """The mount a real (symlink-free) path lies on. Mounts are listed in the
    order they were made: a later one on the same point or on a parent hides
    the earlier ones below it."""
    best = None
    for mount in mounts:
        if _under(str(path), mount.point):  # deeper, or hiding the one found
            best = mount
    return best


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
