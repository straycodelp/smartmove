"""
Same-filesystem merge

Moves a directory into an existing directory on the same filesystem using
rename(2) only: no data is copied, inodes (and so hardlinks) are unchanged.
A subdirectory missing at the destination is renamed as a whole; one that
exists is merged recursively. Conflicts follow the same rules as everywhere
else: skip with a warning, replace files only with ``force``, never replace
a directory.
"""

from __future__ import annotations

import errno
import logging
import os
import stat
from pathlib import Path

from smartmove.core.report import MoveReport
from smartmove.core.transfer import DestinationConflict, rename_no_clobber

logger = logging.getLogger(__name__)


class SameFilesystemMerge:
    def __init__(self, source, dest, force, dry_run, report: MoveReport, print_action):
        self.source = Path(source)
        self.dest = Path(dest)
        self.force = force
        self.dry_run = dry_run
        self.report = report
        self._print_action = print_action
        self._merged_dirs = []  # source dirs whose contents were merged

    def run(self) -> bool:
        self._merge_dir(self.source, self.dest)
        if not self.dry_run:
            self._remove_emptied_dirs()
        return self.report.ok

    def _merge_dir(self, src_dir: Path, dst_dir: Path) -> None:
        try:
            with os.scandir(src_dir) as iterator:
                entries = sorted(
                    (e.name, e.is_dir(follow_symlinks=False)) for e in iterator
                )
        except OSError as e:
            self._fail(src_dir, f"Cannot read directory, left in place: {e.strerror}")
            return
        for name, src_is_dir in entries:
            self._merge_entry(src_dir / name, dst_dir / name, src_is_dir)
        self._merged_dirs.append(src_dir)

    def _merge_entry(self, src: Path, dst: Path, src_is_dir: bool) -> None:
        try:
            dst_st = os.lstat(dst)
        except FileNotFoundError:
            self._rename(src, dst, src_is_dir)
            return
        dst_is_dir = stat.S_ISDIR(dst_st.st_mode)
        if src_is_dir and dst_is_dir:
            self._merge_dir(src, dst)
        elif src_is_dir or dst_is_dir:
            self._skip(
                DestinationConflict(
                    dst, "Cannot replace a directory with a file or vice versa", False
                )
            )
        elif self.force:
            self._rename(src, dst, False, replace=True)
        else:
            self._skip(DestinationConflict(dst, "Destination exists", True))

    def _rename(self, src: Path, dst: Path, is_dir: bool, replace=False) -> None:
        action = f"{src} → {dst}"
        if self.dry_run:
            self._print_action(f"Would move: {action}")
            self.report.entries_moved += 1
            return
        try:
            if replace:
                os.replace(src, dst)
            else:
                rename_no_clobber(src, dst, is_dir)
        except FileExistsError:
            self._skip(DestinationConflict(dst, "Destination exists", True))
            return
        except OSError as e:
            hint = " (crosses a mount point)" if e.errno == errno.EXDEV else ""
            self._fail(src, f"Move failed{hint}, source kept: {e}")
            return
        self.report.entries_moved += 1
        self._print_action(f"✓ Moved: {action}")

    def _remove_emptied_dirs(self) -> None:
        """Merged dirs are recorded post-order, so this goes bottom-up"""
        for directory in self._merged_dirs:
            try:
                directory.rmdir()
                self._print_action(f"✓ Removed empty directory: {directory}")
            except OSError:
                pass  # still holds skipped or failed entries

    def _skip(self, conflict: DestinationConflict) -> None:
        hint = " (use --force to overwrite)" if conflict.forceable else ""
        logger.warning(f"{conflict.reason}, skipped: {conflict.path}{hint}")
        self.report.skip(conflict.path, conflict.reason)
        self._print_action(
            f"{'Would skip' if self.dry_run else 'Skipped'}: {conflict.path}"
        )

    def _fail(self, path: Path, reason: str) -> None:
        logger.error(f"{reason}: {path}")
        self.report.fail(path, reason)
