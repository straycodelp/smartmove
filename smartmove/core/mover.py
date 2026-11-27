"""
File Mover

Main orchestrator for file moving operations.
"""

from __future__ import annotations

import errno
import logging
import os
import stat
from datetime import datetime
from pathlib import Path

from smartmove.core.filesystem import CrossFilesystemMover
from smartmove.core.report import MoveReport
from smartmove.core.transfer import DestinationConflict
from smartmove.utils import DirectoryManager

logger = logging.getLogger(__name__)


class _NeedsCrossFilesystemMove(Exception):
    """rename(2) refused with EXDEV (e.g. bind mounts of the same device)"""


class FileMover:
    """Main orchestrator for file moving operations"""

    def __init__(
        self,
        source_path,
        dest_path,
        create_parents=False,
        dry_run=False,
        quiet=False,
        comprehensive_scan=False,
        show_progress=True,
        no_hardlink_scan=False,
        source_scope=False,
        force=False,
    ):
        self.source_path = Path(source_path)
        self.dest_path = Path(dest_path)

        # Handle directory destinations
        if str(dest_path).endswith("/") or (
            self.dest_path.exists() and self.dest_path.is_dir()
        ):
            # If destination is a directory, append source filename
            self.dest_path = self.dest_path / self.source_path.name

        self.create_parents = create_parents
        self.dry_run = dry_run
        self.quiet = quiet
        self.dir_manager = DirectoryManager(dry_run)
        self.comprehensive_scan = comprehensive_scan
        self.show_progress = show_progress
        self.no_hardlink_scan = no_hardlink_scan
        self.source_scope = source_scope
        self.force = force
        self.report = MoveReport(
            source=str(self.source_path),
            destination=str(self.dest_path),
            dry_run=dry_run,
        )

        if not os.path.lexists(self.source_path):
            raise ValueError(f"Source does not exist: {source_path}")

        if not self.dest_path.parent.exists() and not create_parents:
            raise ValueError(
                f"Destination parent directory does not exist: {self.dest_path.parent}\n"
                f"Use -p to create parent directories"
            )

    def _print_action(self, message):
        """Print action with timestamp unless quiet mode"""
        if not self.quiet:
            timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S,%f")[:-3]
            print(f"{timestamp} - {message}")

    def _source_is_directory(self):
        return self.source_path.is_dir() and not self.source_path.is_symlink()

    def _detect_same_filesystem(self):
        """Check if source and destination are on same filesystem"""
        try:
            source_dev = os.lstat(self.source_path).st_dev

            dest_check = self.dest_path.parent
            while not dest_check.exists() and dest_check.parent != dest_check:
                dest_check = dest_check.parent

            dest_dev = dest_check.stat().st_dev
            logger.debug(f"Source dev: {source_dev}, Dest dev: {dest_dev}")

            return source_dev == dest_dev

        except OSError as e:
            logger.debug(f"Could not detect filesystem devices: {e}")
            return False

    def _skip(self, conflict):
        hint = " (use --force to overwrite)" if conflict.forceable else ""
        logger.warning(f"{conflict.reason}, skipped: {conflict.path}{hint}")
        self.report.skip(conflict.path, conflict.reason)
        self._print_action(
            f"{'Would skip' if self.dry_run else 'Skipped'}: {conflict.path}"
        )
        return False

    def _same_fs_conflict(self):
        """Return a DestinationConflict for the same-filesystem case, or None"""
        try:
            dest_st = os.lstat(self.dest_path)
        except FileNotFoundError:
            return None
        if self._source_is_directory() and stat.S_ISDIR(dest_st.st_mode):
            return DestinationConflict(
                self.dest_path,
                "Destination directory exists (merging on the same filesystem "
                "is not supported yet)",
                False,
            )
        if self._source_is_directory() or stat.S_ISDIR(dest_st.st_mode):
            return DestinationConflict(
                self.dest_path,
                "Cannot replace a directory with a file or vice versa",
                False,
            )
        if not self.force:
            return DestinationConflict(self.dest_path, "Destination exists", True)
        return None

    def _simple_move(self):
        """Same-filesystem move via rename(2): hardlinks stay intact"""
        conflict = self._same_fs_conflict()
        if conflict is not None:
            return self._skip(conflict)

        action = f"{self.source_path} → {self.dest_path}"
        self.report.method = "rename"
        if self.dry_run:
            self._print_action(f"Would move: {action}")
            self.report.entries_moved = 1
            return True
        try:
            self._rename_no_clobber()
        except FileExistsError:
            return self._skip(
                DestinationConflict(self.dest_path, "Destination exists", True)
            )
        except OSError as e:
            if e.errno == errno.EXDEV:
                raise _NeedsCrossFilesystemMove() from e
            logger.error(f"Move failed: {action}: {e}")
            self.report.fail(self.source_path, str(e))
            return False
        self._print_action(f"✓ Moved: {action}")
        self.report.entries_moved = 1
        return True

    def _rename_no_clobber(self):
        if self.force and os.path.lexists(self.dest_path):
            os.replace(self.source_path, self.dest_path)
        elif self._source_is_directory():
            # rename(2) refuses to replace a non-empty directory
            os.rename(self.source_path, self.dest_path)
        else:
            # link(2) fails atomically if the destination appeared meanwhile
            try:
                os.link(self.source_path, self.dest_path, follow_symlinks=False)
            except PermissionError:
                if os.path.lexists(self.dest_path):
                    raise FileExistsError(self.dest_path)
                os.rename(self.source_path, self.dest_path)
                return
            os.unlink(self.source_path)

    def _cross_filesystem_move(self):
        cross_mover = CrossFilesystemMover(
            self.source_path,
            self.dest_path,
            self.dry_run,
            self.quiet,
            self.dir_manager,
            self.comprehensive_scan,
            self.show_progress,
            no_hardlink_scan=self.no_hardlink_scan,
            source_scope=self.source_scope,
            force=self.force,
            report=self.report,
        )
        if self._source_is_directory():
            return cross_mover.move_directory()
        return cross_mover.move_file()

    def move(self):
        """Execute the move operation"""
        if self.dry_run:
            self._print_action("DRY RUN - Previewing actions only")

        # Create parent directory if needed
        if self.create_parents and not self.dest_path.parent.exists():
            self.dir_manager.ensure_directory(self.dest_path.parent)
            if not self.dry_run:
                action = "✓ Created parent directory"
            else:
                action = "Would create parent directory"
            self._print_action(f"{action}: {self.dest_path.parent}")

        if self._detect_same_filesystem():
            logger.debug("Using simple move for same filesystem")
            try:
                success = self._simple_move()
            except _NeedsCrossFilesystemMove:
                logger.info("rename refused across mounts, copying instead")
                self.report.method = "copy"
                success = self._cross_filesystem_move()
        else:
            logger.info("Cross-filesystem operation detected")
            success = self._cross_filesystem_move()

        success = bool(success) and self.report.ok
        self._log_summary()
        if success:
            action = (
                "Would complete operation"
                if self.dry_run
                else "Operation completed successfully"
            )
            self._print_action(action)

        return success

    def _log_summary(self):
        skipped, failed = len(self.report.skipped), len(self.report.failed)
        if skipped:
            logger.warning(
                f"{skipped} item(s) skipped and left at the source because of "
                "conflicts at the destination (see warnings above)"
            )
        if failed:
            logger.error(f"{failed} item(s) could not be moved and were left in place")
