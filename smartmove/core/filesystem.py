"""
Cross-Filesystem Mover

Handles cross-filesystem moves with hardlink preservation.

Safety rules (never relaxed):
- a source entry is deleted only after its destination is fully written,
  verified and committed, and the destination filesystem has been flushed to
  stable storage (syncfs, once per batch of entries);
- an existing destination file is only replaced when the ConflictPolicy
  allows it (and is backed up first with --backup, restored on failure); a
  directory is never replaced at all;
- anything that cannot be moved is left untouched and recorded in the report.
"""

from __future__ import annotations

import logging
import os
import shutil
import stat
from datetime import datetime
from pathlib import Path

from smartmove.core import scanner
from smartmove.core.ledger import RunLedger
from smartmove.core.policy import ConflictPolicy, Decision
from smartmove.core.report import MoveReport
from smartmove.core.transfer import (
    DestinationConflict,
    apply_directory_metadata,
    check_destination,
    commit,
    copy_regular,
    copy_regular_hashing,
    copy_special,
    copy_symlink,
    disk_digest,
    planned_backup_name,
    remove_quietly,
    source_unchanged,
    sync_filesystem,
    temp_path_in,
    undo_commit,
)
from smartmove.utils import DirectoryManager, ProgressReporter

logger = logging.getLogger(__name__)

# Kept for backwards compatibility with code importing these names
_FS_NO_HARDLINKS = scanner.FS_NO_HARDLINKS
_FS_SLOW_SCAN = scanner.FS_SLOW_SCAN

# Sources are deleted in batches, after one syncfs of the destination. Bounds
# how much is flushed at once and how many duplicates an interruption can leave.
SYNC_BATCH_MAX_ENTRIES = 1000
SYNC_BATCH_MAX_BYTES = 512 * 1024 * 1024

OUTSIDE_LINKS_MODES = ("leave", "move")

CREATED_IN_THIS_RUN = "Would overwrite an entry created earlier in this run"


def normalize_path(path) -> Path:
    """Resolve the parent directory but keep the final component as-is.

    The final component may itself be a symlink that must be moved, not followed.
    """
    path = Path(os.path.abspath(path))
    return Path(os.path.realpath(path.parent)) / path.name


class CrossFilesystemMover:
    """Handles cross-filesystem moves with hardlink preservation"""

    def __init__(
        self,
        source_path,
        dest_path,
        dry_run=False,
        quiet=False,
        dir_manager=None,
        show_progress=True,
        outside_links="leave",
        force=False,
        report=None,
        policy=None,
        verify=False,
        ledger=None,
    ):
        self.source_path = normalize_path(source_path)
        self.dest_path = normalize_path(dest_path)
        self.dry_run = dry_run
        self.quiet = quiet
        self.dir_manager = dir_manager or DirectoryManager(dry_run)
        if outside_links not in OUTSIDE_LINKS_MODES:
            raise ValueError(f"Invalid outside_links mode: {outside_links!r}")
        self.outside_links = outside_links
        self.show_progress = show_progress
        self.policy = policy if policy is not None else ConflictPolicy(force=force)
        self.force = self.policy.force
        self.verify = verify
        self.ledger = ledger if ledger is not None else RunLedger(dry_run=dry_run)
        self.report = report if report is not None else MoveReport()
        self.verbose_mode = logging.getLogger().getEffectiveLevel() <= logging.INFO

        self.handled_paths = set()
        self.inode_link_counts = {}
        self.temp_files = set()
        self._created_dirs = []  # (dest_dir, source_dir_stat), top-down order
        self._dirs_ok = set()  # source dirs whose destination directory is ready
        self._pending = []  # committed (source, dest) groups awaiting syncfs
        self._pending_bytes = 0
        self._outside_groups = set()  # first source path of groups with links left

        self.source_root = self._find_mount_point(self.source_path)
        self.dest_root = self._find_mount_point(self.dest_path)
        self.hardlink_index = None
        self._scanned_devices = set()
        self._index_covers_all_devices = False

        self._validate_permissions()
        self.source_scan = self._scan_source()
        self._validate_space()

        logger.debug(
            f"Source mount point: {self.source_root}, Dest mount point: "
            f"{self.dest_root}, scan mode: {self._scan_type()}"
        )

    # ------------------------------------------------------------------
    # Setup and validation
    # ------------------------------------------------------------------

    def _scan_type(self):
        return f"outside-links={self.outside_links}"

    def _cleanup_temp_files(self):
        """Last attempt at removing temporaries left by a failed or interrupted
        removal (SAFE-07); one that still cannot be removed is a failure"""
        for temp_file in list(self.temp_files):
            if remove_quietly(temp_file):
                logger.debug(f"Cleaned up temp file: {temp_file}")
            else:
                self._fail(temp_file, "Temporary file could not be removed")
            self.temp_files.discard(temp_file)

    def _track_temp_file(self, temp_file):
        self.temp_files.add(temp_file)

    def _untrack_temp_file(self, temp_file):
        self.temp_files.discard(temp_file)

    def _validate_permissions(self):
        """Check read/write permissions before operation"""
        if not os.access(self.source_path, os.R_OK, follow_symlinks=False):
            raise PermissionError(f"Cannot read source: {self.source_path}")

        dest_check = self.dest_path.parent
        while not dest_check.exists() and dest_check.parent != dest_check:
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
            )

    def _validate_space(self):
        """Check available disk space; hardlinked data is counted once"""
        source_size = self.source_scan.total_bytes
        try:
            dest_free = shutil.disk_usage(self.dest_root).free
        except OSError as e:
            raise RuntimeError(f"Cannot check destination space: {e}")
        if source_size > dest_free * 0.9:  # 10% buffer
            raise ValueError(
                f"Insufficient space: need {source_size:,} bytes, "
                f"have {dest_free:,} available"
            )

    def _print_action(self, message):
        """Print action with timestamp unless quiet mode"""
        # Log actions when verbose or progress disabled to avoid output conflicts
        if not self.quiet and (self.verbose_mode or not self.show_progress):
            timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S,%f")[:-3]
            print(f"{timestamp} - {message}")

    def _find_mount_point(self, path):
        return scanner.find_mount_point(path)

    def _detect_filesystem_type(self, path: Path) -> str:
        return scanner.detect_filesystem_type(path)

    # ------------------------------------------------------------------
    # Hardlink index
    # ------------------------------------------------------------------

    def _build_hardlink_index(self):
        """Build the filesystem-wide hardlink index (--outside-links=move only)"""
        if self.hardlink_index is not None:
            return
        self.hardlink_index = {}

        if self.outside_links == "leave":
            self._index_covers_all_devices = True  # LINK-04: never scan
            return

        if not self._filesystem_supports_scan(self.source_root):
            self._index_covers_all_devices = True
            return

        self._scanned_devices.add(os.stat(self.source_root).st_dev)
        self.hardlink_index.update(
            scanner.run_find(self.source_root, False, self._scan_type())
        )
        total = sum(len(paths) for paths in self.hardlink_index.values())
        logger.debug(
            f"Indexed {len(self.hardlink_index)} hardlink groups ({total} files)"
        )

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

    def _ensure_device_indexed(self, path, st):
        """Index the filesystem holding path (e.g. a mount nested in the source)"""
        self._build_hardlink_index()
        if self._index_covers_all_devices or st.st_dev in self._scanned_devices:
            return
        self._scanned_devices.add(st.st_dev)
        mount_point = self._find_mount_point(path)
        if self._filesystem_supports_scan(mount_point):
            logger.debug(f"Indexing nested filesystem {mount_point}")
            self.hardlink_index.update(
                scanner.run_find(mount_point, False, "nested-filesystem")
            )

    def find_hardlinks(self, file_path):
        """Return all verified paths sharing file_path's (device, inode)"""
        file_path = Path(file_path)
        try:
            st = os.lstat(file_path)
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
            self._ensure_device_indexed(file_path, st)
            candidates += self.hardlink_index.get(key, [])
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
        if len(verified) > 1:
            logger.debug(f"Found {len(verified)} hardlinks for inode {key}")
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
        """Map hardlink destination path, handling cross-scope hardlinks"""
        try:
            rel_path = source_hardlink.relative_to(self.source_path)
            return self.dest_path / rel_path
        except ValueError:
            pass
        # Inside another source of the same call: that source's destination
        planned = self.ledger.planned_destination(source_hardlink)
        if planned is not None:
            return planned
        # Cross-scope: preserve original directory structure
        source_relative = source_hardlink.relative_to(self.source_root)
        return self.dest_root / source_relative

    # ------------------------------------------------------------------
    # Moving entries
    # ------------------------------------------------------------------

    def move_entry(self, source, dest):
        """Move one non-directory entry (file, symlink, fifo, device)"""
        source, dest = Path(source), Path(dest)
        if source in self.handled_paths:
            return True
        try:
            st = os.lstat(source)
        except OSError as e:
            return self._fail(source, f"Cannot read source: {e}")

        mode = st.st_mode
        if stat.S_ISREG(mode):
            return self.move_hardlink_group(source, dest)
        self.handled_paths.add(source)
        if stat.S_ISLNK(mode):
            return self._transfer([(source, dest)], st, copy_symlink)
        if stat.S_ISFIFO(mode) or stat.S_ISCHR(mode) or stat.S_ISBLK(mode):
            return self._transfer([(source, dest)], st, copy_special)
        return self._fail(source, "Unsupported file type (socket), left in place")

    def move_hardlink_group(self, source_file, dest_file):
        """Move a regular file together with all its known hardlinks"""
        source_file, dest_file = Path(source_file), Path(dest_file)
        if source_file in self.handled_paths:
            logger.debug(f"Skipping already processed file {source_file}")
            return True
        try:
            st = os.lstat(source_file)
        except OSError as e:
            return self._fail(source_file, f"Cannot read source: {e}")

        logger.debug(
            f"{'Would process' if self.dry_run else 'Processing'}: {source_file}"
        )
        links = self.find_hardlinks(source_file)
        pairs = [(source_file, dest_file)]
        try:
            for link in links[1:]:
                pairs.append((link, self.map_hardlink_destination(link)))
        except ValueError as e:
            self.handled_paths.update(links)
            return self._fail(source_file, f"Cannot map hardlink destination: {e}")

        self.handled_paths.update(src for src, _ in pairs)
        if len(pairs) > 1:
            self.inode_link_counts[scanner.inode_key(st)] = len(pairs)
        if len(pairs) < st.st_nlink:
            # Links left outside: after the copy they no longer share data (LINK-04)
            self._outside_groups.add(source_file)
        copier = copy_regular_hashing if self.verify else copy_regular
        return self._transfer(pairs, st, copier)

    def _transfer(self, pairs, st, materialise):
        """Materialise, commit to every destination, queue sources for deletion"""
        replaceable = self._preflight(pairs, st)
        if replaceable is None:
            return False
        if self.dry_run:
            self._plan_in_dry_run(pairs, replaceable)
            self._print_planned(pairs)
            self.report.record_moved(len(pairs), self._data_size(st), len(pairs) > 1)
            self._record_outside_links(pairs)
            return True

        committed = []
        try:
            for source, dest in pairs:
                self._ensure_parent(source, dest)
            digest = self._materialise_and_commit(
                pairs, st, materialise, committed, replaceable
            )
        except DestinationConflict as conflict:
            self._rollback(committed)
            return self._skip(conflict)
        except Exception as e:
            self._rollback(committed)
            return self._fail(pairs[0][0], f"Copy failed, source kept: {e}")

        self.report.backups_created += sum(1 for c in committed if c.backup)
        for entry in committed:
            self.ledger.record(entry.path)
            if entry.backup is not None:
                self.ledger.record(entry.backup)
        self._queue_removal(pairs, st, committed, digest)
        return True

    def _materialise_and_commit(self, pairs, st, materialise, committed, replaceable):
        """One copy per destination filesystem; links within each filesystem.

        Returns the source digest when the materialiser computes one (--verify).
        """
        source = pairs[0][0]
        digest = None
        if len(pairs) == 1:
            by_device = {None: [pairs[0][1]]}  # common case: no stat needed
        else:
            by_device = {}
            for _, dest in pairs:
                by_device.setdefault(os.stat(dest.parent).st_dev, []).append(dest)
        if len(by_device) > 1:
            logger.warning(
                f"Hardlinks of {source} span {len(by_device)} destination "
                "filesystems: one copy per filesystem, links kept within each"
            )
        for dests in by_device.values():
            temp = temp_path_in(dests[0].parent)
            self._track_temp_file(temp)
            try:
                digest = materialise(source, temp, st) or digest
                for index, dest in enumerate(dests):
                    allowed = dest in replaceable
                    suffix = self.policy.backup_suffix if allowed else None
                    last = index == len(dests) - 1  # rename it; link the others
                    committed.append(
                        commit(
                            temp, dest, allowed, suffix, taken=self.ledger, move=last
                        )
                    )
            finally:
                if remove_quietly(temp):  # else retried by _cleanup_temp_files
                    self._untrack_temp_file(temp)
        return digest

    def _plan_in_dry_run(self, pairs, replaceable):
        """Record what a real run would create, so later checks see it (DRY-02)"""
        for source, dest in pairs:
            self._plan_parents(source, dest)
            if dest in replaceable and self.policy.backup_suffix:
                backup = planned_backup_name(
                    dest, self.policy.backup_suffix, self.ledger, self.ledger
                )
                self.ledger.record(backup, source=dest)
                self.report.backups_created += 1
            self.ledger.record(dest, source=source)
            self.ledger.moved_sources.add(source)

    def _plan_parents(self, source, dest):
        """Dry-run counterpart of _mirror_parents"""
        missing = []
        source_dir, dest_dir = source.parent, dest.parent
        while not self.ledger.lexists(dest_dir) and dest_dir != dest_dir.parent:
            missing.append((source_dir, dest_dir))
            source_dir, dest_dir = source_dir.parent, dest_dir.parent
        for source_dir, dest_dir in reversed(missing):
            self.ledger.record(dest_dir, source=source_dir)
            self.ledger.record_tree(dest_dir)
            self.report.directories_created += 1

    @staticmethod
    def _data_size(st):
        return st.st_size if stat.S_ISREG(st.st_mode) else 0

    def _queue_removal(self, pairs, st, committed, digest):
        self._pending.append((pairs, st, committed, digest))
        if stat.S_ISREG(st.st_mode):
            self._pending_bytes += st.st_size
        if (
            len(self._pending) >= SYNC_BATCH_MAX_ENTRIES
            or self._pending_bytes >= SYNC_BATCH_MAX_BYTES
        ):
            self._flush_pending()

    def _flush_pending(self):
        """Make committed destinations durable, then delete their sources"""
        if not self._pending:
            return
        batch, self._pending, self._pending_bytes = self._pending, [], 0
        try:
            for directory in self._sync_targets(batch):
                sync_filesystem(directory)
        except OSError as e:
            for pairs, _st, committed, _digest in batch:
                self._abandon(pairs, committed, f"destination flush failed ({e})")
            return
        for pairs, st, committed, digest in batch:
            if digest is not None and not self._verified(committed, digest):
                self._abandon(
                    pairs, committed, "verification failed: the copy on disk differs"
                )
            elif not all(source_unchanged(source, st) for source, _ in pairs):
                self._abandon(
                    pairs, committed, "the source changed after it was copied"
                )
            else:
                removed = self._remove_sources(pairs)
                self.report.record_moved(removed, self._data_size(st), len(pairs) > 1)
                if removed:
                    self._record_outside_links(pairs)

    def _record_outside_links(self, pairs):
        if pairs[0][0] in self._outside_groups:
            self.report.outside_links.append(pairs[0][0])

    def _abandon(self, pairs, committed, why):
        """Keep the sources of a committed group and undo its destinations"""
        undone = self._rollback(committed)
        state = (
            "destination rolled back"
            if undone
            else "destination could NOT be fully rolled back (see errors above)"
        )
        self._fail(pairs[0][0], f"Not moved, {why}; source kept, {state}")

    def _verified(self, committed, digest):
        """Re-read every distinct destination inode from disk and compare"""
        inodes = set()
        try:
            for entry in committed:
                key = scanner.inode_key(os.stat(entry.path))
                if key not in inodes:
                    inodes.add(key)
                    if disk_digest(entry.path) != digest:
                        return False
        except OSError as e:
            logger.error(f"Cannot read back {entry.path} for verification: {e}")
            return False
        self.report.verified_files += len(inodes)
        return True

    @staticmethod
    def _sync_targets(batch):
        """One directory per destination device touched by the batch"""
        parents = {dest.parent for pairs, *_ in batch for _, dest in pairs}
        targets = {}
        for parent in parents:
            targets.setdefault(os.stat(parent).st_dev, parent)
        return list(targets.values())

    def _preflight(self, pairs, st):
        """Check every destination of a group before touching anything.

        Returns the destinations the policy allows to replace, or None when the
        group must not be moved (conflict, declined, or already up to date).
        """
        conflicts, existing = [], []
        for _, dest in pairs:
            try:
                # structural conflicts only; the ledger is the dry-run view
                check_destination(dest, force=True, view=self.ledger)
                dest_st = self.ledger.lstat(dest)
            except DestinationConflict as conflict:
                conflicts.append(conflict)
                continue
            except FileNotFoundError:
                continue
            if dest in self.ledger:
                conflicts.append(DestinationConflict(dest, CREATED_IN_THIS_RUN, False))
                continue
            existing.append((dest, dest_st))
        for conflict in conflicts:
            self._skip(conflict)
        if conflicts:
            return None
        return self._apply_policy(pairs, st, existing)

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
        if not dest.parent.is_dir():
            self._mirror_parents(source.parent, dest.parent)

    def _mirror_parents(self, source_dir, dest_dir):
        """Create dest_dir and missing ancestors with the source dirs' metadata"""
        missing = []
        while not os.path.lexists(dest_dir) and dest_dir != dest_dir.parent:
            missing.append((source_dir, dest_dir))
            source_dir, dest_dir = source_dir.parent, dest_dir.parent
        for source_dir, dest_dir in reversed(missing):
            source_st = os.lstat(source_dir)
            os.mkdir(dest_dir, 0o700)
            self._created_dirs.append((dest_dir, source_st))
            self.ledger.record_tree(dest_dir)
            self.report.directories_created += 1

    def _rollback(self, committed):
        """Undo commits of a failed group; backups are put back.

        Returns True if every destination is back to its previous state.
        """
        results = [undo_commit(entry) for entry in reversed(committed)]
        return all(results)

    def _remove_sources(self, pairs):
        """Delete sources of a flushed group; returns how many were removed"""
        removed = 0
        first_dest = pairs[0][1]
        for index, (source, dest) in enumerate(pairs):
            verb = "Created" if index == 0 else "Linked"
            self._print_action(f"✓ {verb}: {dest if index else first_dest}")
            try:
                os.unlink(source)
            except OSError as e:
                self._fail(source, f"Copied but source could not be removed: {e}")
                continue
            self.ledger.moved_sources.add(source)
            removed += 1
            self._print_action(f"✓ Removed: {source}")
        return removed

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
            if not self.dry_run:
                self._flush_pending()
        finally:
            self._cleanup_temp_files()
            # Flushed (and possibly rolled back) first: a read-only directory
            # mode must not block removing a bad copy
            if not self.dry_run:
                self._apply_directory_metadata()
        return self.report.ok

    # ------------------------------------------------------------------
    # Directories
    # ------------------------------------------------------------------

    def move_directory(self):
        """Move directory structure with hardlink preservation and progress"""
        logger.info(
            f"Moving directory ({self._scan_type()} scan): "
            f"{self.source_path} → {self.dest_path}"
        )
        total_files = (
            self._get_total_file_count() if self.show_progress and not self.quiet else 0
        )
        show_progress_actual = self.show_progress and not self.verbose_mode
        progress = ProgressReporter(total_files, self.quiet, show_progress_actual)

        try:
            files_processed = self._walk_and_move(progress)
            if not self.dry_run:
                self._flush_pending()
        finally:
            self._cleanup_temp_files()
            # After the flush (a read-only mode must not block a rollback), and
            # also on interruption (created directories must not stay 0700)
            if not self.dry_run:
                self._apply_directory_metadata()

        if not self.dry_run:
            self._remove_empty_dirs()

        self._log_directory_completion(files_processed)
        return self.report.ok

    def _walk_and_move(self, progress: ProgressReporter) -> int:
        """Walk source top-down, recreating directories and moving entries"""
        files_processed = 0
        for root, dirs, files in os.walk(self.source_path, onerror=self._walk_error):
            root_path = Path(root)
            if not self._prepare_dest_dir(root_path):
                dirs[:] = []
                continue
            real_dirs = [d for d in dirs if not (root_path / d).is_symlink()]
            entries = files + [d for d in dirs if d not in real_dirs]
            dirs[:] = real_dirs
            dest_dir = self.dest_path / root_path.relative_to(self.source_path)
            for name in entries:
                source = root_path / name
                if (
                    source in self.handled_paths
                    or source in self.ledger.moved_sources  # with another source
                    or not os.path.lexists(source)
                ):
                    continue
                dest = dest_dir / name
                if self.move_entry(source, dest):
                    files_processed += 1
                progress.update()
        return files_processed

    def _walk_error(self, error: OSError):
        """os.walk silently skips unreadable directories unless told otherwise"""
        self._fail(
            Path(error.filename or self.source_path),
            f"Cannot read directory, its contents were left in place: {error.strerror}",
        )

    def _prepare_dest_dir(self, source_dir):
        """Make sure the destination directory exists; False means skip subtree"""
        dest_dir = self.dest_path / source_dir.relative_to(self.source_path)
        try:
            dest_st = self.ledger.lstat(dest_dir)
        except FileNotFoundError:
            dest_st = None

        if dest_st is not None:
            if stat.S_ISDIR(dest_st.st_mode):
                self._dirs_ok.add(source_dir)
                return True
            return self._skip(
                DestinationConflict(
                    dest_dir, "Cannot replace a non-directory with a directory", False
                )
            )

        if self.dry_run:
            self._print_action(f"Would create directory: {dest_dir}")
            self._dirs_ok.add(source_dir)
            self.ledger.record(dest_dir, source=source_dir)
            self.ledger.record_tree(dest_dir)
            self.report.directories_created += 1
            return True
        try:
            source_st = os.lstat(source_dir)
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

    def _log_directory_completion(self, files_processed: int) -> None:
        hardlink_groups = sum(
            1 for count in self.inode_link_counts.values() if count > 1
        )
        message = "Directory completed" if not self.dry_run else "Preview completed"
        if hardlink_groups > 0:
            logger.info(
                f"{message}: {files_processed} files, "
                f"{hardlink_groups} hardlink groups preserved"
            )
        else:
            logger.info(f"{message}: {files_processed} files processed")

    def _remove_empty_dirs(self):
        """Remove emptied source directories whose destination exists"""
        for root, _dirs, _files in os.walk(self.source_path, topdown=False):
            root_path = Path(root)
            if root_path not in self._dirs_ok:
                continue
            try:
                if not any(root_path.iterdir()):
                    root_path.rmdir()
                    self._print_action(f"✓ Removed empty directory: {root_path}")
            except OSError as e:
                logger.debug(f"Directory cleanup issue: {e}")

    def _get_total_file_count(self):
        """Non-directory entries, counted during the initial source scan"""
        return self.source_scan.entries
