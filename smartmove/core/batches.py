"""Committed groups wait in a batch: one syncfs per destination
filesystem, then the sources are deleted; a group that cannot finish is
rolled back (SAFE-03 to SAFE-05)"""

from __future__ import annotations

import logging
import os
import stat

from smartmove.core import mounts, scanner
from smartmove.core.transfer import (
    disk_digest,
    fsync_directory,
    fsync_entry,
    signals_deferred,
    source_unchanged,
    sync_filesystem,
    undo_commit,
)

logger = logging.getLogger(__name__)

STOPPED = "the run stopped before it was flushed"


def on_fuse(directory, mount_table) -> bool:
    """Whether directory is on a FUSE filesystem, where syncfs may not ask the
    server to write anything out; a mount that cannot be found counts as one"""
    mount = mounts.containing(os.path.realpath(directory), mount_table)
    return mount is None or mount.fstype.startswith("fuse")


class DurableBatches:
    """Part of CrossFilesystemMover: flushes committed groups, verifies
    them, removes their sources or takes them back"""

    @staticmethod
    def _data_size(st):
        return st.st_size if stat.S_ISREG(st.st_mode) else 0

    def _queue_removal(self, pairs, st, committed, digest):
        self.report.backups_created += sum(1 for c in committed if c.backup)
        self.report.reflinked_files += sum(1 for c in committed if c.reflinked)
        for entry in committed:
            self.ledger.record(entry.path)
            if entry.backup is not None:
                self.ledger.record(entry.backup)
        self._pending.append((pairs, st, committed, digest))  # last: see _transfer
        if stat.S_ISREG(st.st_mode):
            self._pending_bytes += st.st_size

    def _flush_pending(self):
        """Make committed destinations durable, then delete their sources"""
        if not self._pending:
            return
        batch = list(self._pending)  # stays pending until handled (SAFE-05)
        try:
            for device, directory in self._sync_targets(batch).items():
                sync_filesystem(directory, self._sync_fds[device])
            self._sync_through_fuse(batch)
        except OSError as e:
            self._pending, self._pending_bytes = [], 0
            for pairs, _st, committed, _digest in batch:
                self._abandon(pairs, committed, f"destination flush failed ({e})")
            return
        self._pending_bytes = 0
        for group in batch:
            pairs, st, committed, digest = group
            # re-reading may take long: a signal meanwhile leaves it pending
            bad_copy = digest is not None and not self._verified(committed, digest)
            with signals_deferred():  # the rest of a group is handled whole
                self._pending.remove(group)
                self._finish(pairs, st, committed, bad_copy)

    def _sync_through_fuse(self, batch):
        """On FUSE, fsync each copy through its final name (the server passes
        it on to the file it wrote), then the directories holding them and,
        up to one that existed before the run, those holding a new directory"""
        directories = {}
        for _pairs, _st, committed, _digest in batch:
            for entry in committed:
                parent = entry.path.parent
                if parent not in directories:
                    directories[parent] = on_fuse(parent, self._mounts)
                if directories[parent]:
                    fsync_entry(entry.path)
        created = {path for path, _st in self._created_dirs}
        for directory in list(directories):
            while directories[directory] and directory in created:
                directory = directory.parent
                if directory not in directories:
                    directories[directory] = on_fuse(directory, self._mounts)
        for directory, fuse in directories.items():
            if fuse:
                fsync_directory(directory)

    def _finish(self, pairs, st, committed, bad_copy):
        """A flushed group: checked, then its sources removed"""
        if bad_copy:
            self._abandon(
                pairs, committed, "verification failed: the copy on disk differs"
            )
        elif not all(source_unchanged(source, st) for source, _ in pairs):
            self._abandon(pairs, committed, "the source changed after it was copied")
        else:
            removed = self._remove_sources(pairs, committed)
            self.report.record_moved(removed, self._data_size(st), len(pairs) > 1)
            if removed:
                self._record_outside_links(pairs)

    def _record_outside_links(self, pairs):
        if pairs[0][0] in self._outside_groups:
            self.report.outside_links.append(pairs[0][0])

    def _discard_pending(self):
        """The run stops: committed copies not yet flushed are taken back"""
        with signals_deferred():  # a second signal waits for all of it
            # pragma: no mutate start (the run is over: the size is not read again)
            batch, self._pending, self._pending_bytes = self._pending, [], 0
            # pragma: no mutate end
            for pairs, _st, committed, _digest in batch:
                self._abandon(pairs, committed, STOPPED)

    def _abandon(self, pairs, committed, why, counted=True):
        """Keep the sources of a committed group and undo its destinations;
        counted: its backups were counted already"""
        undone = self._rollback(committed)
        if undone and counted:  # the backups are the destinations again
            self.report.backups_created -= sum(1 for c in committed if c.backup)
            self.report.reflinked_files -= sum(1 for c in committed if c.reflinked)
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

    def _watch_writes(self, directory):
        """Open directory's filesystem for the flush, unless already done"""
        device = os.stat(directory).st_dev
        if device not in self._sync_fds:
            self._sync_fds[device] = os.open(directory, os.O_RDONLY)

    def _close_sync_fds(self):
        while self._sync_fds:
            os.close(self._sync_fds.popitem()[1])

    @staticmethod
    def _sync_targets(batch):
        """One directory per destination device touched by the batch"""
        parents = {dest.parent for pairs, *_ in batch for _, dest in pairs}
        targets = {}
        for parent in parents:
            targets.setdefault(os.stat(parent).st_dev, parent)
        return targets

    def _rollback(self, committed):
        """Undo commits of a failed group; backups are put back.

        Returns True if every destination is back to its previous state.
        """
        with signals_deferred():
            results = [undo_commit(entry) for entry in reversed(committed)]
        return all(results)

    def _remove_sources(self, pairs, committed):
        """Delete sources of a flushed group; returns how many were removed"""
        removed = 0
        for index, (source, dest) in enumerate(pairs):
            try:
                os.unlink(source)
            except OSError as e:
                if not os.path.lexists(source):  # removed despite the error
                    self.ledger.moved_sources.add(source)
                    removed += 1
                    continue
                if not removed:  # no source touched: as if never copied
                    self._abandon(
                        pairs, committed, f"the source could not be removed ({e})"
                    )
                    return 0
                self._fail(source, f"Copied but source could not be removed: {e}")
                continue
            self._print_action(f"✓ {'Linked' if index else 'Created'}: {dest}")
            self.ledger.moved_sources.add(source)
            removed += 1
            self._print_action(f"✓ Removed: {source}")
        return removed
