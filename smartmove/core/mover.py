"""
File Mover

Main orchestrator for file moving operations.
"""

from __future__ import annotations

import logging
import os
from datetime import datetime
from pathlib import Path

from smartmove.core.filesystem import CrossFilesystemMover, normalize_path
from smartmove.core.ledger import RunLedger
from smartmove.core.merge import CrossDeviceRename, SameFilesystemMove
from smartmove.core.policy import ConflictPolicy
from smartmove.core.report import MoveReport
from smartmove.utils import DirectoryManager

logger = logging.getLogger(__name__)


class FileMover:
    """Main orchestrator for file moving operations"""

    def __init__(
        self,
        source_path,
        dest_path,
        create_parents=False,
        dry_run=False,
        quiet=False,
        show_progress=True,
        outside_links="leave",
        force=False,
        backup=False,
        backup_suffix="~",
        update=False,
        interactive=False,
        ask=None,
        verify=False,
        no_target_directory=False,
        ledger=None,
    ):
        self.source_path = Path(source_path)
        self.dest_path = Path(dest_path)

        # Handle directory destinations (-T: the destination is taken literally)
        if not no_target_directory and (
            str(dest_path).endswith("/")
            or (self.dest_path.exists() and self.dest_path.is_dir())
        ):
            # If destination is a directory, append source filename
            self.dest_path = self.dest_path / self.source_path.name

        self.create_parents = create_parents
        self.dry_run = dry_run
        self.quiet = quiet
        self.dir_manager = DirectoryManager(dry_run)
        self.show_progress = show_progress
        self.outside_links = outside_links
        self.verify = verify
        # Shared by all moves of one CLI call: never overwrite what it created
        self.ledger = ledger if ledger is not None else RunLedger(dry_run=dry_run)
        self.policy = ConflictPolicy(
            force=force,
            backup=backup,
            update=update,
            interactive=interactive,
            suffix=backup_suffix,
            ask=self._dry_run_ask(ask) if dry_run else ask,
        )
        self.report = MoveReport(
            source=str(self.source_path),
            destination=str(self.dest_path),
            dry_run=dry_run,
        )

        # Moved earlier in this call (or, in a dry run, planned to be), as a
        # hardlink of another source (LINK-06)
        self.already_moved = (
            normalize_path(self.source_path) in self.ledger.moved_sources
        )
        if self.already_moved:
            return
        if not os.path.lexists(self.source_path):
            raise ValueError(f"Source does not exist: {source_path}")
        self._check_not_onto_itself()

        if not self.dest_path.parent.exists() and not create_parents:
            raise ValueError(
                f"Destination parent directory does not exist: {self.dest_path.parent}\n"
                f"Use -p to create parent directories"
            )

    def _check_not_onto_itself(self):
        """Refuse moves that would destroy or nest the source in itself"""
        source = normalize_path(self.source_path)
        dest = normalize_path(self.dest_path)
        if self._source_is_directory():
            real_source = Path(os.path.realpath(source))
            if dest == real_source or real_source in dest.parents:
                raise ValueError(
                    f"Cannot move a directory into itself: {self.source_path} "
                    f"-> {self.dest_path}"
                )
        if os.path.lexists(dest) and os.path.samestat(os.lstat(source), os.lstat(dest)):
            raise ValueError(
                f"'{self.source_path}' and '{self.dest_path}' are the same file"
            )

    def _dry_run_ask(self, ask):
        """In a dry run nothing is replaced: show the question, assume yes"""

        def preview(question):
            self._print_action(f"Would ask: {question}?")
            return True

        return preview if ask is not None else None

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

    def _simple_move(self):
        """Same-filesystem move via rename(2): hardlinks stay intact"""
        self.report.method = "rename"
        return SameFilesystemMove(
            self.source_path,
            self.dest_path,
            self.policy,
            self.dry_run,
            self.report,
            self._print_action,
            ledger=self.ledger,
        ).run()

    def _cross_filesystem_move(self):
        cross_mover = CrossFilesystemMover(
            self.source_path,
            self.dest_path,
            self.dry_run,
            self.quiet,
            self.dir_manager,
            self.show_progress,
            outside_links=self.outside_links,
            policy=self.policy,
            report=self.report,
            verify=self.verify,
            ledger=self.ledger,
        )
        if self._source_is_directory():
            return cross_mover.move_directory()
        return cross_mover.move_file()

    def move(self):
        """Execute the move operation"""
        if self.already_moved:
            self._print_action(
                f"Already moved with a hardlink group: {self.source_path}"
            )
            return True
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
            except CrossDeviceRename:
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
        outside = len(self.report.outside_links)
        if outside:
            logger.warning(
                f"{outside} moved hardlinked file(s) also had links outside the "
                "moved sources; those links were left in place and no longer share "
                "data with the moved copies (use --outside-links=move to move them "
                "too)"
            )
