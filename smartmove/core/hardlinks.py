"""The hardlinks of a file being moved, and where each one goes"""

from __future__ import annotations

import logging
import os
import stat
from pathlib import Path

from smartmove.core import scanner

logger = logging.getLogger(__name__)


class HardlinkLookup:
    """Part of CrossFilesystemMover: finds the links of a file (LINK-01 to
    LINK-06) and maps each to its destination"""

    def _find_mount_point(self, path):
        return scanner.find_mount_point(path)

    def _detect_filesystem_type(self, path: Path) -> str:
        return scanner.detect_filesystem_type(path)

    def _build_hardlink_index(self):
        """Index the hardlinks of the source filesystem, once (--outside-links=move)"""
        if self.hardlink_index is not None:
            return
        self.hardlink_index = {}

        if self.outside_links == "leave":
            return  # LINK-04: never scan
        # Only the source filesystem: a filesystem mounted inside a source lies
        # wholly inside it, so its links are already known from the source scan
        if self._filesystem_supports_scan(self.source_root):
            self.hardlink_index.update(scanner.run_find(self.source_root))

    def _filesystem_supports_scan(self, mount_point):
        fstype = self._detect_filesystem_type(mount_point)
        if fstype in scanner.FS_NO_HARDLINKS:
            logger.info(
                f"Source filesystem ({fstype}) does not support hardlinks — "
                "skipping scan"
            )
            return False
        if fstype in scanner.FS_SLOW_SCAN:
            logger.warning(
                f"Source filesystem ({fstype}) supports hardlinks but full-mount "
                "scan may be very slow; --outside-links=leave (the default) "
                "needs no scan."
            )
        return True

    def find_hardlinks(self, file_path, st=None):
        """Return all verified paths sharing file_path's (device, inode);
        st: its lstat, if just taken"""
        file_path = Path(file_path)
        try:
            st = st or os.lstat(file_path)
        except OSError as e:
            logger.debug(f"Hardlink detection failed for {file_path}: {e}")
            return [file_path]
        if st.st_nlink <= 1 or not stat.S_ISREG(st.st_mode):
            return [file_path]

        key = scanner.inode_key(st)
        candidates = list(self.source_scan.groups.get(key, []))
        if len(candidates) < st.st_nlink:
            # Links in the other sources of this run go with them (LINK-06)
            candidates += self.ledger.links_in_other_sources(key, self.source_path)
        if len(candidates) < st.st_nlink and self.outside_links == "move":
            # Links outside every source: only a filesystem scan finds them
            self._build_hardlink_index()
            # pragma: no mutate start (the index also holds the inside links)
            candidates += self.hardlink_index.get(key, [])
            # pragma: no mutate end
        verified = [file_path]
        dirents = {self._dirent_identity(file_path)}
        for candidate in candidates:
            if candidate in verified or not self._is_same_file(candidate, st):
                continue
            dirent = self._dirent_identity(candidate)
            if dirent is None or dirent in dirents:
                continue  # unreadable, or an alias (bind mount) of a known entry
            dirents.add(dirent)
            verified.append(candidate)
        return verified

    @staticmethod
    def _is_same_file(path, st):
        """Same (dev, ino) and, as a sanity check for filesystems whose inode
        numbers are not unique (FUSE, overlays), the same size, mtime and mode"""
        try:
            other = os.lstat(path)
        except OSError:
            return False
        return (
            scanner.inode_key(other) == scanner.inode_key(st)
            and other.st_size == st.st_size
            and other.st_mtime_ns == st.st_mtime_ns
            and other.st_mode == st.st_mode
        )

    @staticmethod
    def _dirent_identity(path):
        """(device, inode of the parent directory, name): equal for two paths
        that reach the same directory entry, e.g. through a bind mount"""
        try:
            parent = os.stat(path.parent)
        except OSError:
            return None
        return (parent.st_dev, parent.st_ino, path.name)

    def map_hardlink_destination(self, source_hardlink):
        """Destination of a link of the file being moved"""
        try:
            rel_path = source_hardlink.relative_to(self.source_path)
            return self.dest_path / rel_path
        except ValueError:
            pass
        # Inside another source of the same call: that source's destination
        planned = self.ledger.planned_destination(source_hardlink)
        if planned is not None:
            return planned
        # Outside link (LINK-05): same path relative to the filesystem root
        source_relative = source_hardlink.relative_to(self.source_root)
        return self.dest_root / source_relative
