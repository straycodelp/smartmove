"""
Cross-Filesystem Mover

Handles cross-filesystem moves with hardlink preservation.

Safety rules (never relaxed):
- a source entry is deleted only after its destination is fully written,
  verified and committed, and the destination filesystem has been flushed to
  stable storage (syncfs, once per batch of entries);
- an existing destination file is replaced only when the ConflictPolicy
  allows it; a directory is never replaced;
- anything that cannot be moved is left untouched and recorded in the report.
"""

from __future__ import annotations

import logging
import os
import shutil
import stat
from pathlib import Path

from smartmove.core import mounts, scanner
from smartmove.core.batches import STOPPED, DurableBatches
from smartmove.core.group_commit import GroupCommit
from smartmove.core.hardlinks import HardlinkLookup
from smartmove.core.ledger import RunLedger
from smartmove.core.policy import ConflictPolicy, Decision
from smartmove.core.report import MoveReport
from smartmove.core.transfer import (
    MOUNT_POINT,
    DestinationConflict,
    apply_directory_metadata,
    check_destination,
    copy_regular,
    copy_regular_hashing,
    copy_special,
    copy_symlink,
    is_mount_point,
    removal_error,
    remove_quietly,
    signals_deferred,
    temp_path_in,
)
from smartmove.utils import ProgressReporter, paths
from smartmove.utils.output import print_stamped

logger = logging.getLogger(__name__)

# Sources are deleted in batches, after one syncfs of the destination. Bounds
# how much is flushed at once and how many duplicates an interruption can leave.
SYNC_BATCH_MAX_ENTRIES = 1000
SYNC_BATCH_MAX_BYTES = 512 * 1024 * 1024

OUTSIDE_LINKS_MODES = ("leave", "move")


CANNOT_READ = "Cannot read directory, its contents were left in place"
INTO_ITSELF = "Cannot move a directory into itself"


try:
    PATH_MAX = os.pathconf("/", "PC_PATH_MAX")
except AttributeError:  # pragma: no mutate (not Linux: no move runs, ENV-01)
    PATH_MAX = 4096  # pragma: no mutate


def _lstat_or_none(path):
    """lstat of path, or None if it cannot be read"""
    try:
        return os.lstat(path)
    except OSError:
        return None


def _too_long(path) -> bool:
    """The kernel refuses it (with the terminating NUL, PATH_MAX bytes)"""
    return len(os.fsencode(path)) >= PATH_MAX


def normalize_path(path) -> Path:
    """Resolve the parent directory but keep the final component as-is.

    The final component may itself be a symlink that must be moved, not followed.
    ".." is applied after the symlinks before it, as the kernel does.
    """
    path = Path(path).absolute()  # keeps "..", unlike os.path.abspath
    if path.name == "..":
        return Path(os.path.realpath(path))
    return Path(os.path.realpath(path.parent)) / path.name


class CrossFilesystemMover(HardlinkLookup, GroupCommit, DurableBatches):
    """Handles cross-filesystem moves with hardlink preservation"""

    def __init__(
        self,
        source_path,
        dest_path,
        *,
        dry_run=False,
        quiet,
        verbose=False,
        show_progress,
        outside_links="leave",
        report=None,
        policy=None,
        verify=False,
        reflink=None,
        ledger=None,
    ):
        self.source_path = normalize_path(source_path)
        self.dest_path = normalize_path(dest_path)
        self.dry_run = dry_run
        self.quiet = quiet
        if outside_links not in OUTSIDE_LINKS_MODES:
            raise ValueError(f"Invalid outside_links mode: {outside_links!r}")
        self.outside_links = outside_links
        self.show_progress = show_progress
        self.policy = policy if policy is not None else ConflictPolicy()
        self.verify = verify
        self.reflink = reflink  # None, "always" or "auto" (LINK-08)
        self._said_cannot_clone = False
        self.ledger = ledger if ledger is not None else RunLedger(dry_run=dry_run)
        self.report = report if report is not None else MoveReport()
        self.verbose = verbose

        self.handled_paths = set()
        self.temp_files = set()
        self._created_dirs = []  # (dest_dir, source_dir_stat), top-down order
        self._dirs_ok = set()  # source dirs whose destination directory is ready
        self._pending = []  # committed (source, dest) groups awaiting syncfs
        # One descriptor per destination filesystem, opened before writing to it
        self._sync_fds: dict[int, int] = {}
        self._pending_bytes = 0
        self._outside_groups = set()  # first source path of groups with links left

        self.source_root = self._find_mount_point(self.source_path)
        self.dest_root = self._find_mount_point(self.dest_path)
        # The walk never enters these: they hold the destination (OPER-06d)
        self._dest_ids = set()
        self._mounts = mounts.table()
        self._remember_dest(paths.nearest_existing(self.dest_path))
        self.hardlink_index = None

        self._validate_permissions()
        self.source_scan = self._scan_source()
        self._validate_space()

        logger.debug(
            f"Source mount point: {self.source_root}, Dest mount point: "
            f"{self.dest_root}, outside links: {self.outside_links}"
        )

    # ------------------------------------------------------------------
    # Setup and validation
    # ------------------------------------------------------------------

    def _cleanup_temp_files(self):
        """Last attempt at removing temporaries left by a failed or interrupted
        removal (SAFE-07); one that still cannot be removed is a failure"""
        for temp_file in sorted(self.temp_files):
            if not remove_quietly(temp_file):
                self._fail(temp_file, "Temporary file could not be removed")
        self.temp_files.clear()

    def _validate_permissions(self):
        """Check read/write permissions before operation"""
        # pragma: no mutate start (follow_symlinks=None is false as well)
        if not os.access(self.source_path, os.R_OK, follow_symlinks=False):
            # pragma: no mutate end
            raise PermissionError(f"Cannot read source: {self.source_path}")

        dest_check = self.dest_path.parent
        while not paths.exists(dest_check) and dest_check.parent != dest_check:
            dest_check = dest_check.parent

        if not os.access(dest_check, os.W_OK):
            raise PermissionError(f"Cannot write to destination: {dest_check}")

    def _scan_source(self):
        """One pass over the source: size, entry count and inner hardlinks"""
        try:
            return scanner.scan_source(self.source_path)
        except OSError as e:
            raise RuntimeError(
                f"Cannot calculate source size for space validation: {e}"
            ) from e

    def _validate_space(self):
        """Check available disk space; hardlinked data is counted once"""
        source_size = self.source_scan.total_bytes
        try:
            dest_free = shutil.disk_usage(self.dest_root).free
        except OSError as e:
            raise RuntimeError(f"Cannot check destination space: {e}") from e
        if source_size * 11 > dest_free * 10:  # SAFE-09: free >= data + 10%
            raise ValueError(
                f"Insufficient space: need {source_size:,} bytes, "
                f"have {dest_free:,} available"
            )

    def _print_action(self, message):
        """One line per action, with -v only (OUT-02)"""
        if self.verbose and not self.quiet:
            print_stamped(message)

    # ------------------------------------------------------------------
    # Moving entries
    # ------------------------------------------------------------------

    def move_entry(self, source, dest, st=None) -> None:
        """Move one non-directory entry (file, symlink, fifo, device); the
        outcome is recorded in the report. st: its lstat, if just taken"""
        source, dest = Path(source), Path(dest)
        if source in self.handled_paths:
            return  # moved with its hardlink group
        try:
            st = st or os.lstat(source)
        except OSError as e:
            self._fail(source, f"Cannot read source: {e}")
            return
        mode = st.st_mode
        if stat.S_ISREG(mode):
            self._move_hardlink_group(source, dest, st)
        elif stat.S_ISLNK(mode):
            self._transfer([(source, dest)], st, copy_symlink)
        elif stat.S_ISFIFO(mode) or stat.S_ISCHR(mode) or stat.S_ISBLK(mode):
            self._transfer([(source, dest)], st, copy_special)
        else:
            self._fail(source, "Unsupported file type (socket), left in place")

    def _move_hardlink_group(self, source_file, dest_file, st) -> None:
        """Move a regular file together with all its known hardlinks"""
        links = self.find_hardlinks(source_file, st)  # pragma: no mutate (equivalent)
        pairs = [(source_file, dest_file)]
        try:
            for link in links[1:]:
                pairs.append((link, self.map_hardlink_destination(link)))
        except ValueError as e:
            self.handled_paths.update(links)
            self._fail(source_file, f"Cannot map hardlink destination: {e}")
            return

        self.handled_paths.update(src for src, _ in pairs)
        if len(pairs) < st.st_nlink:
            # Links left outside: after the copy they no longer share data (LINK-04)
            self._outside_groups.add(source_file)
        copier = copy_regular_hashing if self.verify else copy_regular
        self._transfer(pairs, st, copier)

    def _transfer(self, pairs, st, materialise) -> None:
        """Materialise, commit to every destination, queue sources for deletion"""
        replaceable = self._preflight(pairs, st)
        if replaceable is None:
            return
        if self.dry_run:
            try:
                self._plan_in_dry_run(pairs, replaceable)
            except DestinationConflict as conflict:  # as the real run would
                self._skip(conflict)
                return
            copies = len(self._by_filesystem(pairs))  # and its warning
            if self.reflink:
                self.report.reflinked_files += len(pairs) - copies
            self._print_planned(pairs)
            self.report.record_moved(len(pairs), self._data_size(st), len(pairs) > 1)
            self._record_outside_links(pairs)
            return

        committed = []
        try:
            for source, dest in pairs:
                self._ensure_parent(source, dest)
            digest = self._materialise_and_commit(
                pairs, st, materialise, committed, replaceable
            )
            with signals_deferred():  # committed is queued, or taken back above
                self._queue_removal(pairs, st, committed, digest)
        except DestinationConflict as conflict:
            self._rollback(committed)
            self._skip(conflict)
            return
        except Exception as e:
            self._rollback(committed)
            self._fail(pairs[0][0], f"Copy failed, source kept: {e}")
            return
        except BaseException:  # a signal: the group in progress is taken back
            # pragma: no mutate start (None is False)
            self._abandon(pairs, committed, STOPPED, counted=False)
            # pragma: no mutate end
            raise
        if (
            len(self._pending) >= SYNC_BATCH_MAX_ENTRIES
            or self._pending_bytes >= SYNC_BATCH_MAX_BYTES
        ):
            self._flush_pending()

    def _preflight(self, pairs, st):
        """Check every destination of a group before touching anything.

        Returns the destinations the policy allows to replace, or None when the
        group must not be moved (conflict, declined, or already up to date).
        """
        seen = set()
        for _, dest in pairs:
            if dest in seen:  # one name would swallow the other
                self._skip(
                    DestinationConflict(dest, "Two links would get the same name")
                )
                return None
            seen.add(dest)
        for _, dest in pairs:
            if any(parent in seen for parent in dest.parents):  # file and dir
                self._skip(
                    DestinationConflict(
                        dest, "A link would be placed inside another link of its group"
                    )
                )
                return None
        for _, dest in pairs:
            # the copy is written under a temporary name first, often longer
            if _too_long(dest) or _too_long(temp_path_in(dest.parent)):
                self._fail(pairs[0][0], f"Cannot place {dest}: path too long")
                return None
        conflicts, existing = [], []
        for _, dest in pairs:
            try:
                # structural conflicts only; the ledger is the dry-run view
                check_destination(
                    dest, force=True, view=self.ledger, root=self._root_of(dest)
                )
                dest_st = self.ledger.lstat(dest)
            except DestinationConflict as conflict:
                conflicts.append(conflict)
                continue
            except FileNotFoundError:
                continue
            except OSError as e:  # e.g. longer than PATH_MAX
                self._fail(pairs[0][0], f"Cannot check the destination {dest}: {e}")
                return None
            if dest in self.ledger:
                reason = self.ledger.conflict_reason(dest)
                conflicts.append(DestinationConflict(dest, reason))
                continue
            if is_mount_point(dest, self._mounts):  # rename(2) cannot replace it
                conflicts.append(DestinationConflict(dest, MOUNT_POINT))
                continue
            existing.append((dest, dest_st))
        for conflict in conflicts:
            self._skip(conflict)
        if conflicts:
            return None
        replaceable = self._apply_policy(pairs, st, existing)
        if replaceable is None:  # skipped or up to date: it stays anyway
            return None
        for source, _ in pairs:
            why = self._removal_error(source)
            if why is not None:
                self._fail(source, f"Source cannot be removed ({why}), left in place")
                return None
        return replaceable

    def _removal_error(self, source):
        try:
            return removal_error(source, self._mounts)
        except OSError as e:
            return e.strerror

    def _mount_of(self, directory):
        """Mount id of the directory, or of where it will be created"""
        mount = mounts.containing(
            os.path.realpath(paths.nearest_existing(directory)), self._mounts
        )
        return None if mount is None else mount.id

    def _root_of(self, dest):
        """From here down to dest no symlink is followed: this move's
        destination, that of the other source dest lies in (LINK-06), or for an
        outside link the destination filesystem's root (LINK-05)"""
        # pragma: no mutate start (a normalized DEST has no symlink above it)
        if dest == self.dest_path or self.dest_path in dest.parents:
            return self.dest_path
        # pragma: no mutate end
        return self.ledger.planned_root(dest) or self.dest_root

    def _apply_policy(self, pairs, st, existing):
        decision = self.policy.decide(st, existing)
        if decision is Decision.UP_TO_DATE:
            self.handled_paths.update(source for source, _ in pairs)
            for dest, _ in existing:
                self.report.up_to_date.append(dest)
                self._print_action(f"Up to date, left in place: {dest}")
            return None
        if decision is Decision.SKIP:
            for dest, _ in existing:
                self._skip(
                    DestinationConflict(
                        dest, self.policy.skip_reason, not self.policy.interactive
                    )
                )
            return None
        return {dest for dest, _ in existing}

    def _ensure_parent(self, source, dest):
        """Create missing destination parents with the source dirs' metadata.

        Happens for links outside the source, and for links in subdirectories
        the walk has not reached yet. Source and destination parents align in
        both cases because destinations are derived from relative paths.
        """
        if not paths.is_dir(dest.parent):
            self._mirror_parents(source.parent, dest.parent)

    def _mirror_parents(self, source_dir, dest_dir):
        """Create dest_dir and missing ancestors with the source dirs' metadata"""
        missing = []
        while not os.path.lexists(dest_dir) and dest_dir != dest_dir.parent:
            missing.append((source_dir, dest_dir))
            source_dir, dest_dir = source_dir.parent, dest_dir.parent
        for source_dir, dest_dir in reversed(missing):
            source_st = os.lstat(source_dir)
            self._watch_writes(dest_dir.parent)
            os.mkdir(dest_dir, 0o700)
            self._created_dirs.append((dest_dir, source_st))
            self.ledger.record_tree(dest_dir)
            self.report.directories_created += 1

    def _print_planned(self, pairs):
        for index, (source, dest) in enumerate(pairs):
            self._print_action(
                f"{'Would create' if index == 0 else 'Would link'}: {dest}"
            )
        for source, _ in pairs:
            self._print_action(f"Would remove: {source}")

    def _skip(self, conflict):
        hint = " (use --force to overwrite)" if conflict.forceable else ""
        message = f"{conflict.reason}, skipped: {conflict.path}{hint}"
        logger.warning(message)
        self.report.skip(conflict.path, conflict.reason)
        self._print_action(
            f"{'Would skip' if self.dry_run else 'Skipped'}: {conflict.path}"
        )
        return False

    def _fail(self, path, reason):
        logger.error(f"{reason}: {path}")
        self.report.fail(path, reason)
        return False

    def move_file(self):
        """Move a single non-directory source"""
        try:
            self.move_entry(self.source_path, self.dest_path)
            self._flush_pending()
        except BaseException:
            self._discard_pending()
            raise
        finally:
            self._close_sync_fds()
            self._cleanup_temp_files()
            # Flushed (and possibly rolled back) first: a read-only directory
            # mode must not block removing a bad copy
            self._apply_directory_metadata()
        return self.report.ok

    # ------------------------------------------------------------------
    # Directories
    # ------------------------------------------------------------------

    def move_directory(self):
        """Move directory structure with hardlink preservation and progress"""
        logger.info(f"Moving directory: {self.source_path} → {self.dest_path}")
        progress = ProgressReporter(
            self.source_scan.entries,
            quiet=self.quiet,
            show_progress=self.show_progress and not self.verbose,  # OUT-02
        )

        try:
            self._walk_and_move(progress)
            if not self.dry_run:
                self._flush_pending()
        except BaseException:  # an error, a signal, a broken output
            self._discard_pending()
            raise
        finally:
            self._close_sync_fds()
            self._cleanup_temp_files()
            # After the flush (a read-only mode must not block a rollback), and
            # also on interruption (created directories must not stay 0700)
            self._apply_directory_metadata()

        if not self.dry_run:
            self._remove_empty_dirs()

        return self.report.ok

    def _walk_and_move(self, progress: ProgressReporter) -> None:
        """Walk source top-down, recreating directories and moving entries"""
        for root, dirs, files in os.walk(self.source_path, onerror=self._walk_error):
            root_path = Path(root)
            if not self._prepare_dest_dir(root_path):
                dirs[:] = []
                continue
            real_dirs, dir_links = self._sort_dirs(root_path, dirs)
            # name order, as on the same filesystem: the outcome of name
            # clashes (backups, CONFL-09) must not depend on readdir order
            entries = sorted(files + dir_links)
            dirs[:] = real_dirs
            dest_dir = self.dest_path / root_path.relative_to(self.source_path)
            for name in entries:
                source = root_path / name
                if (
                    source in self.handled_paths
                    or source in self.ledger.moved_sources  # with another source
                    or (st := _lstat_or_none(source)) is None  # gone since the listing
                ):
                    continue
                dest = dest_dir / name
                self.move_entry(source, dest, st)  # pragma: no mutate (equivalent)
                progress.update()

    def _sort_dirs(self, root_path, dirs):
        """(directories to walk, symlinks to directories); a directory that
        cannot be examined or holds the destination fails alone"""
        real_dirs, links = [], []
        for name in sorted(dirs):
            path = root_path / name
            try:
                st = os.lstat(path)
            except OSError as e:  # e.g. deeper than PATH_MAX
                self._fail(path, f"{CANNOT_READ}: {e.strerror}")
                continue
            if stat.S_ISLNK(st.st_mode):
                links.append(name)
            elif (st.st_dev, st.st_ino) in self._dest_ids:
                self._fail(path, f"{INTO_ITSELF}, left in place")
            else:
                real_dirs.append(name)
        return real_dirs, links

    def _remember_dest(self, path):
        try:
            st = os.stat(path)
        except OSError:
            return
        self._dest_ids.add((st.st_dev, st.st_ino))

    def _walk_error(self, error: OSError):
        """os.walk silently skips unreadable directories unless told otherwise"""
        self._fail(
            Path(error.filename or self.source_path),
            f"{CANNOT_READ}: {error.strerror}",
        )

    def _prepare_dest_dir(self, source_dir):
        """Make sure the destination directory exists; False means skip subtree"""
        dest_dir = self.dest_path / source_dir.relative_to(self.source_path)
        if _too_long(dest_dir):  # a dry run does not create it, so test first
            return self._fail(
                source_dir, "Cannot create destination directory: path too long"
            )
        try:
            dest_st = self.ledger.lstat(dest_dir)
        except FileNotFoundError:
            dest_st = None
        except OSError as e:  # e.g. deeper than PATH_MAX
            return self._fail(source_dir, f"Cannot create destination directory: {e}")

        if dest_st is not None:
            if stat.S_ISDIR(dest_st.st_mode):
                self._dirs_ok.add(source_dir)
                return True
            return self._skip(
                DestinationConflict(
                    dest_dir, "Cannot replace a non-directory with a directory"
                )
            )

        if self.dry_run:
            self._print_action(f"Would create directory: {dest_dir}")
            self.ledger.record(dest_dir, source=source_dir)
            self.ledger.record_tree(dest_dir)
            self.report.directories_created += 1
            return True
        try:
            source_st = os.lstat(source_dir)
            self._watch_writes(dest_dir.parent)
            os.mkdir(dest_dir, 0o700)
            self.ledger.record_tree(dest_dir)
        except OSError as e:
            return self._fail(source_dir, f"Cannot create destination directory: {e}")
        self._created_dirs.append((dest_dir, source_st))
        self.report.directories_created += 1
        self._dirs_ok.add(source_dir)
        return True

    def _apply_directory_metadata(self):
        """Apply source directory metadata bottom-up, after all content exists.

        Every directory is handled on its own (META-02): an error or an
        interruption on one is retried once and never stops the others; an
        interruption is re-raised once all of them are done.
        """
        interruption = None
        for dest_dir, source_st in reversed(self._created_dirs):
            try:
                apply_directory_metadata(dest_dir, source_st)
                continue
            except OSError:
                pass
            except BaseException as exc:  # e.g. Interrupted: finish first
                interruption = interruption or exc
            try:
                apply_directory_metadata(dest_dir, source_st)
            except OSError as e:
                self._fail(dest_dir, f"Could not apply directory metadata: {e}")
        if interruption is not None:
            raise interruption

    def _remove_empty_dirs(self):
        """Remove emptied source directories whose destination exists"""
        # pragma: no mutate start (topdown=None is false as well)
        for root, _dirs, _files in os.walk(self.source_path, topdown=False):
            # pragma: no mutate end
            root_path = Path(root)
            if root_path not in self._dirs_ok:
                continue
            try:
                if not any(root_path.iterdir()):
                    root_path.rmdir()
                    self._print_action(f"✓ Removed empty directory: {root_path}")
            except OSError as e:
                logger.debug(f"Directory cleanup issue: {e}")
