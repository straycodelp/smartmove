"""Parent directories created for -p (OPER-04)"""

import logging
import os
from itertools import takewhile
from pathlib import Path

from smartmove.utils import paths

logger = logging.getLogger(__name__)


def _sudo_user():
    """(uid, gid) of the user who ran sudo; None without a usable SUDO_UID/SUDO_GID"""
    try:
        return int(os.environ["SUDO_UID"]), int(os.environ["SUDO_GID"])
    except (KeyError, ValueError):
        return None


class DirectoryManager:
    """Creates missing directories, owned by the invoking user"""

    def __init__(self, dry_run: bool):
        self.dry_run = dry_run

    def ensure_directory(self, path) -> None:
        """Create path and its missing parents; under sudo, give each of them to
        the user who ran sudo, not to root. Nothing in a dry run."""
        if self.dry_run:
            return
        path = Path(path)
        missing = list(takewhile(lambda p: not paths.exists(p), (path, *path.parents)))
        path.mkdir(parents=True, exist_ok=True)  # pragma: no mutate (race only)
        owner = _sudo_user()
        if owner is None:
            return
        for created in missing:
            try:
                os.chown(created, *owner)
            except OSError as e:
                logger.warning(
                    f"Cannot give {created} to the invoking user (uid {owner[0]}): {e}"
                )
                return
