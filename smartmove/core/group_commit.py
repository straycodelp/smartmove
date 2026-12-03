"""A hardlink group committed at the destination: one copy per
filesystem, its links (or reflinked copies) and the plan of a dry run"""

from __future__ import annotations

import dataclasses
import errno
import logging
import os

from smartmove.core import transfer
from smartmove.core.transfer import (
    CANNOT_CLONE,
    check_backup_name,
    commit,
    planned_backup_name,
    remove_quietly,
    signals_deferred,
    temp_path_in,
)
from smartmove.utils import paths

logger = logging.getLogger(__name__)


class _TakenNames:
    """Names a backup must not take: the run's own entries (CONFL-09) and the
    destinations of the group being moved (CONFL-05)"""

    def __init__(self, ledger, pairs):
        self.ledger = ledger
        self.group = {dest for _, dest in pairs}

    def __contains__(self, path) -> bool:
        return path in self.group or path in self.ledger


class GroupCommit:
    """Part of CrossFilesystemMover: gives a materialised copy every name
    of its group (LINK-07, LINK-08); a dry run records the same names"""

    def _by_filesystem(self, pairs):
        """The destinations of a group by the filesystem they land on, with a
        warning when there is more than one (LINK-07)"""
        if len(pairs) == 1:
            return {None: [pairs[0][1]]}  # common case: no stat needed
        by_device = {}
        for _, dest in pairs:  # a link cannot join two mounts either
            parent = paths.nearest_existing(dest.parent)  # a dry run creates nothing
            key = (os.stat(parent).st_dev, self._mount_of(dest.parent))
            by_device.setdefault(key, []).append(dest)
        if len(by_device) > 1:
            logger.warning(
                f"Hardlinks of {pairs[0][0]} span {len(by_device)} destination "
                "filesystems: one copy per filesystem, links kept within each"
            )
        return by_device

    def _materialise_and_commit(self, pairs, st, materialise, committed, replaceable):
        """One copy per destination filesystem; links within each filesystem.

        Returns the source digest when the materialiser computes one (--verify).
        """
        source = pairs[0][0]
        digest = None
        taken = _TakenNames(self.ledger, pairs)
        queue = list(self._by_filesystem(pairs).values())
        while queue:
            dests = queue.pop(0)
            self._watch_writes(dests[0].parent)
            temp = temp_path_in(dests[0].parent)
            self.temp_files.add(temp)
            try:
                digest = materialise(source, temp, st) or digest
                rest = self._commit_all(
                    temp, dests, (replaceable, taken), committed, (source, st)
                )
                if rest:
                    queue.append(rest)
            finally:
                if remove_quietly(temp):  # else retried by _cleanup_temp_files
                    # pragma: no mutate start (only spares a second unlink at cleanup)
                    self.temp_files.discard(temp)
                    # pragma: no mutate end
        return digest

    def _commit_all(self, temp, dests, conflicts, committed, origin):
        """Give temp every name in dests: link it (or, with --reflink, clone
        it), rename it to the last.

        conflicts: (replaceable names, taken names); origin: (source, stat).
        Returns the names still to give when a link is refused with EXDEV
        (e.g. across the branches of a mergerfs pool): they get their own copy
        (LINK-07). The first name sits beside temp, so it is never refused.
        """
        replaceable, taken = conflicts
        for index, dest in enumerate(dests):
            move = index == len(dests) - 1  # rename; link or clone the others
            try:
                if not move and self.reflink:
                    if self._commit_clone(temp, dest, conflicts, committed, origin):
                        continue
                with signals_deferred():  # no commit goes unrecorded
                    committed.append(
                        commit(
                            temp,
                            dest,
                            dest in replaceable,
                            self.policy.backup_suffix,
                            taken=taken,
                            move=move,
                        )
                    )
            except OSError as e:
                if e.errno != errno.EXDEV or index == 0:
                    raise
                logger.warning(
                    f"Cannot link {dest} to {dests[0]} ({e.strerror}): "
                    "one more copy, links kept where possible"
                )
                return dests[index:]
        return []

    def _commit_clone(self, copy, dest, conflicts, committed, origin) -> bool:
        """Commit a reflinked copy of copy as dest (LINK-08); False when the
        filesystem cannot clone and --reflink=auto links instead"""
        replaceable, taken = conflicts
        clone = temp_path_in(dest.parent)
        self.temp_files.add(clone)
        try:
            if not self._clone(copy, clone, origin):
                return False
            with signals_deferred():  # no commit goes unrecorded
                entry = commit(
                    clone,
                    dest,
                    dest in replaceable,
                    self.policy.backup_suffix,
                    taken=taken,
                    move=True,  # pragma: no mutate (a link instead: finally unlinks)
                )
                committed.append(dataclasses.replace(entry, reflinked=True))
            return True
        finally:
            if remove_quietly(clone):  # else retried by _cleanup_temp_files
                # pragma: no mutate start (only spares a second unlink at cleanup)
                self.temp_files.discard(clone)
                # pragma: no mutate end

    def _clone(self, copy, clone, origin) -> bool:
        try:
            transfer.clone_regular(copy, clone, *origin)
        except OSError as e:
            if e.errno not in CANNOT_CLONE:
                raise  # EXDEV included: the caller splits the group
            reason = f"the destination filesystem cannot reflink ({e.strerror})"
            if self.reflink == "always":
                raise OSError(e.errno, reason) from e
            if not self._said_cannot_clone:
                self._said_cannot_clone = True
                logger.warning(f"{copy.parent}: {reason}: hardlinks kept")
            return False
        return True

    def _plan_in_dry_run(self, pairs, replaceable):
        """Record what a real run would create, so later checks see it (DRY-02)"""
        taken = _TakenNames(self.ledger, pairs)
        for _, dest in pairs:  # before anything is recorded
            if dest in replaceable and self.policy.backup_suffix:
                check_backup_name(dest, self.policy.backup_suffix)
        for source, dest in pairs:
            self._plan_parents(source, dest)
            if dest in replaceable and self.policy.backup_suffix:
                backup = planned_backup_name(
                    dest, self.policy.backup_suffix, self.ledger, taken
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
