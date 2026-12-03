"""FileMover: validates one move and runs it as rename or copy"""

from __future__ import annotations

import logging
import os
import stat
from pathlib import Path

from smartmove.core import mounts
from smartmove.core.filesystem import (
    INTO_ITSELF,
    CrossFilesystemMover,
    _nearest_existing,
    normalize_path,
)
from smartmove.core.ledger import RunLedger
from smartmove.core.merge import CrossDeviceRename, SameFilesystemMove
from smartmove.core.policy import ConflictPolicy
from smartmove.core.report import MoveReport
from smartmove.utils import DirectoryManager, paths
from smartmove.utils.output import print_stamped

logger = logging.getLogger(__name__)


def onto_itself_error(source, dest):
    """Why moving source to dest would destroy or nest it in itself, or None.

    Directories are compared by identity, so a bind mount hides nothing; a
    mount inside the source that shows the destination counts too.
    """
    real_source, real_dest = normalize_path(source), normalize_path(dest)
    source_st = os.lstat(real_source)
    if stat.S_ISDIR(source_st.st_mode):
        for path in (real_dest, *real_dest.parents):
            try:
                st = os.lstat(path)
            except OSError:
                continue  # created by the move
            if os.path.samestat(st, source_st):
                return f"{INTO_ITSELF}: {source} -> {dest}"
        if mounts.reachable_from(real_source, _nearest_existing(real_dest)):
            return f"{INTO_ITSELF} (mounted inside it): {source} -> {dest}"
    if os.path.lexists(real_dest) and os.path.samestat(source_st, os.lstat(real_dest)):
        return f"'{source}' and '{dest}' are the same file"
    return None


def same_mount(path, other) -> bool:
    """Whether two existing directories are on one mount; without mount
    information, assume they are (st_dev was compared already)"""
    table = mounts.table()
    here = mounts.containing(os.path.realpath(path), table)
    there = mounts.containing(os.path.realpath(other), table)
    return here is None or there is None or here.id == there.id


class FileMover:
    """One source moved to one destination (same or other filesystem)"""

    def __init__(
        self,
        source_path,
        dest_path,
        create_parents=False,
        dry_run=False,
        quiet=False,
        verbose=False,
        show_progress=True,
        outside_links="leave",
        force=False,
        backup=False,
        backup_suffix="~",
        update=False,
        interactive=False,
        ask=None,
        verify=False,
        reflink=None,
        no_target_directory=False,
        ledger=None,
    ):
        self.source_path = Path(source_path)
        self.dest_path = Path(dest_path)

        # OPER-01: into an existing directory, unless -T (OPER-03)
        if not no_target_directory and (
            str(dest_path).endswith("/") or paths.is_dir(self.dest_path)
        ):
            self.dest_path = self.dest_path / self.source_path.name

        self.create_parents = create_parents
        self.dry_run = dry_run
        self.quiet = quiet
        self.verbose = verbose
        self.dir_manager = DirectoryManager(dry_run)
        self.show_progress = show_progress
        self.outside_links = outside_links
        self.verify = verify
        self.reflink = reflink  # LINK-08
        # Shared by all moves of one CLI call: never overwrite what it created
        self.ledger = ledger if ledger is not None else RunLedger(dry_run=dry_run)
        self.policy = ConflictPolicy(
            force=force,
            backup=backup,
            update=update,
            interactive=interactive,
            suffix=backup_suffix,
            ask=self._dry_run_question if dry_run else ask,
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
        try:
            found = paths.lexists(self.source_path)
        except OSError as e:
            raise ValueError(f"Cannot access source {source_path}: {e.strerror}") from e
        if not found:
            raise ValueError(f"Source does not exist: {source_path}")
        error = onto_itself_error(self.source_path, self.dest_path)
        if error:
            raise ValueError(error)

        if not paths.exists(self.dest_path.parent) and not create_parents:
            raise ValueError(
                f"Destination parent directory does not exist: {self.dest_path.parent}\n"
                f"Use -p to create parent directories"
            )

    def _dry_run_question(self, question: str) -> bool:
        """In a dry run nothing is replaced: show the question, assume yes (DRY-03)"""
        self._print_action(f"Would ask: {question}?")
        return True

    def _print_line(self, message):
        if not self.quiet:
            print_stamped(message)

    def _print_action(self, message):
        """One line per action, with -v only (OUT-02)"""
        if self.verbose:
            self._print_line(message)

    def _source_is_directory(self):
        return paths.is_dir(self.source_path) and not self.source_path.is_symlink()

    def _detect_same_filesystem(self):
        """Whether rename(2) can move the source: same mount, not only the same
        filesystem (two bind mounts of one filesystem are not, METHOD-03)"""
        try:
            source_dev = os.lstat(self.source_path).st_dev
            dest_check = _nearest_existing(self.dest_path.parent)
            dest_dev = dest_check.stat().st_dev
        except OSError as e:
            logger.debug(f"Could not detect filesystem devices: {e}")
            return False
        logger.debug(f"Source dev: {source_dev}, Dest dev: {dest_dev}")
        if source_dev != dest_dev:
            return False
        return same_mount(self.source_path.parent, dest_check)

    def _simple_move(self):
        """Same-filesystem move via rename(2): hardlinks stay intact"""
        self.report.method = "rename"
        SameFilesystemMove(
            self.source_path,
            self.dest_path,
            self.policy,
            self.dry_run,
            self.report,
            self._print_action,
            ledger=self.ledger,
            copy=self._copy_across_mounts,
        ).run()

    def _copy_across_mounts(self, source, dest):
        """Part of a merge that crosses a mount point is copied (METHOD-03)"""
        self.report.method = "mixed"
        mover = CrossFilesystemMover(
            source,
            dest,
            dry_run=self.dry_run,
            quiet=self.quiet,
            verbose=self.verbose,
            show_progress=False,
            # links outside the part copied are on this filesystem: some were
            # renamed by the merge, none is moved again (LINK-03)
            outside_links="leave",
            policy=self.policy,
            report=self.report,
            verify=self.verify,
            reflink=self.reflink,
            ledger=self.ledger,
        )
        if os.path.isdir(source) and not os.path.islink(source):
            mover.move_directory()
        else:
            mover.move_file()

    def _cross_filesystem_move(self):
        cross_mover = CrossFilesystemMover(
            self.source_path,
            self.dest_path,
            dry_run=self.dry_run,
            quiet=self.quiet,
            verbose=self.verbose,
            show_progress=self.show_progress,
            outside_links=self.outside_links,
            policy=self.policy,
            report=self.report,
            verify=self.verify,
            reflink=self.reflink,
            ledger=self.ledger,
        )
        if self._source_is_directory():
            cross_mover.move_directory()
        else:
            cross_mover.move_file()

    def move(self):
        """Move; False if anything failed (details in self.report)"""
        if self.already_moved:
            self._print_action(
                f"Already moved with a hardlink group: {self.source_path}"
            )
            return True
        if self.dry_run:
            self._print_line("DRY RUN - Previewing actions only")  # also without -v

        if self.create_parents and not paths.exists(self.dest_path.parent):
            self.dir_manager.ensure_directory(self.dest_path.parent)
            if not self.dry_run:
                action = "✓ Created parent directory"
            else:
                action = "Would create parent directory"
            self._print_action(f"{action}: {self.dest_path.parent}")

        if self._detect_same_filesystem():
            logger.debug("Using simple move for same filesystem")
            try:
                self._simple_move()
            except CrossDeviceRename:
                logger.info("rename refused across mounts, copying instead")
                self.report.method = "copy"
                self._cross_filesystem_move()
        else:
            logger.info("Cross-filesystem operation detected")
            self._cross_filesystem_move()

        success = self.report.ok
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
