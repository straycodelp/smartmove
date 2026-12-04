"""Existence checks that report a failed lookup instead of hiding it.

Path.exists() and Path.is_dir() raise for EACCES up to Python 3.13 and return
False from 3.14 on; these behave as the former on every version.
os.path.lexists() returns False for it on every version.
"""

import errno
import os
import stat

_MISSING = frozenset({errno.ENOENT, errno.ENOTDIR, errno.EBADF, errno.ELOOP})


def _stat(path, follow=True):
    """os.stat(path), or os.lstat(path) when not follow; None if the path is
    missing; other errors are raised"""
    try:
        return os.stat(path) if follow else os.lstat(path)
    except OSError as e:
        if e.errno in _MISSING:
            return None
        raise
    except ValueError:  # an unrepresentable name cannot exist
        return None


def exists(path) -> bool:
    """True if path exists (symlinks followed)"""
    return _stat(path) is not None


def lexists(path) -> bool:
    """True if path exists (a symlink itself, even a dangling one)"""
    return _stat(path, follow=False) is not None  # pragma: no mutate (None is false)


def is_dir(path) -> bool:
    """True if path is a directory (symlinks followed)"""
    st = _stat(path)
    return st is not None and stat.S_ISDIR(st.st_mode)


def nearest_existing(path):
    """path, or its nearest ancestor that exists"""
    while not os.path.lexists(path) and path != path.parent:
        path = path.parent
    return path
