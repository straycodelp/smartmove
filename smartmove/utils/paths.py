"""Existence checks that report a failed lookup instead of hiding it.

Path.exists() and Path.is_dir() raise for EACCES up to Python 3.13 and return
False from 3.14 on; these behave as the former on every version.
"""

import errno
import os
import stat

_MISSING = frozenset({errno.ENOENT, errno.ENOTDIR, errno.EBADF, errno.ELOOP})


def _stat(path):
    """os.stat(path), None if the path is missing; other errors are raised"""
    try:
        return os.stat(path)
    except OSError as e:
        if e.errno in _MISSING:
            return None
        raise
    except ValueError:  # an unrepresentable name cannot exist
        return None


def exists(path) -> bool:
    """True if path exists (symlinks followed)"""
    return _stat(path) is not None


def is_dir(path) -> bool:
    """True if path is a directory (symlinks followed)"""
    st = _stat(path)
    return st is not None and stat.S_ISDIR(st.st_mode)
