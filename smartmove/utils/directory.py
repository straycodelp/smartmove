"""Parent directories created for -p (OPER-04)"""

import os
from pathlib import Path


class DirectoryManager:
    """Creates directories once, owned by the invoking user"""

    def __init__(self, dry_run=False):
        self.dry_run = dry_run
        self.created_dirs = set()

    def ensure_directory(self, path):
        """Create path and its parents unless done already"""
        path = Path(path)
        if path in self.created_dirs or path.exists():
            return

        if not self.dry_run:
            path.mkdir(parents=True, exist_ok=True)
            # Under sudo: owned by the user who ran sudo, not by root
            try:
                original_uid = int(os.environ.get("SUDO_UID", os.getuid()))
                original_gid = int(os.environ.get("SUDO_GID", os.getgid()))
                os.chown(path, original_uid, original_gid)
            except (ValueError, PermissionError):
                pass

        self.created_dirs.add(path)
