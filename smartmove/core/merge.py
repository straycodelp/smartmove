"""
Same-filesystem moves

Everything on one filesystem is done with rename(2) only: no data is copied,
inodes (and so hardlinks) are unchanged. Moving onto a missing destination is
a single rename, also for a whole directory. Moving a directory onto an
existing directory merges them: a subdirectory missing at the destination is
renamed as a whole, an existing one is merged recursively. Existing files are
handled by the ConflictPolicy; a directory is never replaced.
"""

from __future__ import annotations

import errno
import logging
import os
import stat
from pathlib import Path

from smartmove.core.ledger import RunLedger
from smartmove.core.policy import ConflictPolicy, Decision
from smartmove.core.report import MoveReport
from smartmove.core.transfer import (
    DestinationConflict,
    planned_backup_name,
    rename_no_clobber,
    rename_replacing,
)

logger = logging.getLogger(__name__)


class CrossDeviceRename(Exception):
    """rename(2) of the top-level source refused with EXDEV (e.g. bind mounts)"""


class SameFilesystemMove:
    def __init__(
        self,
        source,
        dest,
        policy: ConflictPolicy,
        dry_run: bool,
        report: MoveReport,
        print_action,
        ledger: RunLedger,
    ):
        # Local import: filesystem imports this package's modules too
        from smartmove.core.filesystem import normalize_path

        self.source = normalize_path(source)
        self.dest = normalize_path(dest)
        self.ledger = ledger
        self.policy = policy
        self.dry_run = dry_run
        self.report = report
        self._print_action = print_action
        self._merged_dirs = []  # source dirs whose contents were merged

    def run(self) -> None:
        source_is_dir = stat.S_ISDIR(os.lstat(self.source).st_mode)
        self._move_entry(self.source, self.dest, source_is_dir)
        if not self.dry_run:
            self._remove_emptied_dirs()

    def _merge_dir(self, src_dir: Path, dst_dir: Path) -> None:
        try:
            with os.scandir(src_dir) as iterator:
                # pragma: no mutate start (follow_symlinks=None is false as well)
                entries = sorted(
                    (e.name, e.is_dir(follow_symlinks=False)) for e in iterator
                )
                # pragma: no mutate end
        except OSError as e:
            self._fail(src_dir, f"Cannot read directory, left in place: {e.strerror}")
            return
        for name, src_is_dir in entries:
            self._move_entry(src_dir / name, dst_dir / name, src_is_dir)
        self._merged_dirs.append(src_dir)

    def _move_entry(self, src: Path, dst: Path, src_is_dir: bool) -> None:
        try:
            dst_st = self.ledger.lstat(dst)  # the dry-run view in a dry run
        except FileNotFoundError:
            self._rename(
                src,
                dst,
                is_dir=src_is_dir,
                replace=False,  # pragma: no mutate (None is False)
            )
            return
        dst_is_dir = stat.S_ISDIR(dst_st.st_mode)
        if src_is_dir and dst_is_dir:
            self._merge_dir(src, dst)
        elif src_is_dir or dst_is_dir:
            self._skip(
                DestinationConflict(
                    dst, "Cannot replace a directory with a file or vice versa"
                )
            )
        else:
            self._resolve_existing_file(src, dst, dst_st)

    def _resolve_existing_file(self, src: Path, dst: Path, dst_st) -> None:
        src_st = os.lstat(src)
        if os.path.samestat(src_st, dst_st):
            # rename(2) onto another link of the same inode silently does nothing
            self._skip(
                DestinationConflict(dst, "Source and destination are the same file")
            )
            return
        if dst in self.ledger:
            self._skip(
                DestinationConflict(
                    dst, "Would overwrite an entry created earlier in this run"
                )
            )
            return
        decision = self.policy.decide(src_st, [(dst, dst_st)])
        if decision is Decision.UP_TO_DATE:
            self.report.up_to_date.append(dst)
            self._print_action(f"Up to date, left in place: {dst}")
        elif decision is Decision.SKIP:
            self._skip(
                DestinationConflict(
                    dst, self.policy.skip_reason, not self.policy.interactive
                )
            )
        else:
            self._rename(
                src,
                dst,
                is_dir=False,  # pragma: no mutate (a file as a tree is one path)
                replace=True,
            )

    def _rename(self, src: Path, dst: Path, *, is_dir: bool, replace: bool) -> None:
        action = f"{src} → {dst}"
        if self.dry_run:
            verb = "Would replace" if replace else "Would move"
            self._print_action(f"{verb}: {action}")
            self._plan(src, dst, is_dir, replace)
            self.report.entries_moved += 1
            return
        try:
            if replace:
                backup = rename_replacing(
                    src, dst, self.policy.backup_suffix, taken=self.ledger
                )
                if backup is not None:
                    self.report.backups_created += 1
                    self.ledger.record(backup)
            else:
                rename_no_clobber(src, dst)
        except FileExistsError:
            self._skip(DestinationConflict(dst, "Destination exists", True))
            return
        except DestinationConflict as conflict:
            self._skip(conflict)
            return
        except OSError as e:
            if e.errno == errno.EXDEV and src == self.source:
                raise CrossDeviceRename() from e
            hint = " (crosses a mount point)" if e.errno == errno.EXDEV else ""
            self._fail(src, f"Move failed{hint}, source kept: {e}")
            return
        if is_dir:
            self.ledger.record_tree(dst)
        else:
            self.ledger.record(dst)
        self.report.entries_moved += 1
        self._print_action(f"✓ Moved: {action}")

    def _plan(self, src: Path, dst: Path, is_dir: bool, replace: bool) -> None:
        """Record what a real run would create, so later checks see it (DRY-02)"""
        if replace and self.policy.backup_suffix:
            backup = planned_backup_name(
                dst, self.policy.backup_suffix, self.ledger, self.ledger
            )
            self.ledger.record(backup, source=dst)
            self.report.backups_created += 1
        if is_dir:
            self.ledger.record_tree(dst, source=src)
        self.ledger.record(dst, source=src)
        self.ledger.moved_sources.add(src)

    def _remove_emptied_dirs(self) -> None:
        """Merged dirs are recorded post-order, so this goes bottom-up"""
        for directory in self._merged_dirs:
            try:
                directory.rmdir()
                self._print_action(f"✓ Removed empty directory: {directory}")
            except OSError:
                pass  # still holds skipped, up-to-date or failed entries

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
