"""
Run ledger

Records every destination entry created by the current run (one CLI call,
possibly several sources). Whatever the conflict options, an entry in the
ledger is never replaced and never used as a backup target: replacing it would
destroy data whose source this run is about to delete, or already deleted.
Like mv(1): "will not overwrite just-created".

Paths are compared as given, so callers must use normalized destination paths
(see filesystem.normalize_path); entries derived from them stay normalized.
In a real run an entry is also known by its identity on disk, so another name
of it (a name differing only in case on FAT, a hardlink) is never replaced.
"""

from __future__ import annotations

import os
from pathlib import Path

from smartmove.core import scanner


class RunLedger:
    """Also the filesystem view of a dry run (DRY-02).

    In a dry run nothing is created, so every planned step is recorded here
    with the path that stands for it (`source`), and lstat()/stat() answer as
    the filesystem would look after those steps. In a real run they are plain
    os.lstat()/os.stat().
    """

    def __init__(self, *, dry_run: bool):
        self.dry_run = dry_run
        self._virtual: dict[Path, Path] = {}  # planned entry -> what it will be
        self._virtual_trees: dict[Path, Path] = {}  # renamed dir -> source dir
        self._entries: set[Path] = set()
        self._trees: set[Path] = set()  # directories whose whole content is new
        self._entry_ids: set = set()  # (st_dev, st_ino) of entries, real runs only
        self._tree_ids: set = set()
        # Planned (source, destination) of every source of the CLI call, so a
        # hardlink living inside another source goes to that source's place
        self._plan: list[tuple[Path, Path]] = []
        self.moved_sources: set[Path] = set()
        self._scans: dict[Path, scanner.SourceScan] = {}

    def plan_move(self, source: Path, dest: Path) -> None:
        self._plan.append((Path(source), Path(dest)))

    def links_in_other_sources(self, key, own_source: Path) -> list:
        """Paths with inode key inside the other sources of the run (LINK-06).

        The other sources are scanned once, lazily, only when a hardlink group
        of one source is incomplete: no filesystem-wide scan is needed.
        """
        links = []
        for source, _dest in self._plan:
            if source == own_source:
                continue
            if source not in self._scans:
                try:
                    self._scans[source] = scanner.scan_source(source)
                except OSError:
                    self._scans[source] = scanner.SourceScan()
            links.extend(self._scans[source].groups.get(key, []))
        return links

    def planned_destination(self, path: Path):
        """Destination of path if it lies inside a planned source, else None"""
        path = Path(path)
        for source, dest in self._plan:
            if path == source:
                return dest
            if source in path.parents:
                return dest / path.relative_to(source)
        return None

    def record(self, path: Path, source=None) -> None:
        """An entry created by this run; in a dry run, `source` is what it will be"""
        self._entries.add(Path(path))
        if source is not None:  # only dry runs pass one
            self._virtual[Path(path)] = Path(source)
        self._remember_identity(path, self._entry_ids)

    def record_tree(self, path: Path, source=None) -> None:
        """A directory created (or renamed in) by this run, with all its content.
        In a dry run, `source` is the directory renamed there (its content will
        appear under path)."""
        self._trees.add(Path(path))
        if source is not None:  # only dry runs pass one
            self._virtual_trees[Path(path)] = Path(source)
        self._remember_identity(path, self._tree_ids)

    def _remember_identity(self, path, ids: set) -> None:
        if self.dry_run:
            return  # nothing exists yet
        try:
            st = os.lstat(path)
        except OSError:
            return  # the path is still recorded
        ids.add((st.st_dev, st.st_ino))

    # -- filesystem view ---------------------------------------------------

    def _stands_for(self, path: Path):
        """In a dry run: the real path whose metadata the planned path will have"""
        if path in self._virtual:
            return self._virtual[path]
        for tree, source in self._virtual_trees.items():
            if tree in path.parents:
                return source / path.relative_to(tree)
        if path in self.moved_sources:
            raise FileNotFoundError(2, "moved earlier in this (dry) run", str(path))
        return path

    def lstat(self, path) -> os.stat_result:
        path = Path(path)
        # pragma: no mutate start (a real run's moved sources are gone anyway)
        return os.lstat(self._stands_for(path) if self.dry_run else path)
        # pragma: no mutate end

    def stat(self, path) -> os.stat_result:
        path = Path(path)
        # pragma: no mutate start (a real run's moved sources are gone anyway)
        return os.stat(self._stands_for(path) if self.dry_run else path)
        # pragma: no mutate end

    def lexists(self, path) -> bool:
        try:
            self.lstat(path)
            return True
        except OSError:
            return False

    def __contains__(self, path) -> bool:
        path = Path(path)
        if path in self._entries or path in self._trees:
            return True
        if any(parent in self._trees for parent in path.parents):
            return True
        return not self.dry_run and self._known_on_disk(path)

    def _known_on_disk(self, path: Path) -> bool:
        """The entry at path, or a directory holding it, was created by this run"""
        try:
            st = os.lstat(path)
        except OSError:
            return False  # nothing there to replace
        identity = (st.st_dev, st.st_ino)
        if identity in self._entry_ids or identity in self._tree_ids:
            return True
        for parent in path.parents:
            try:
                st = os.stat(parent)
            except OSError:
                return False  # pragma: no mutate (race only: lstat resolved them)
            if (st.st_dev, st.st_ino) in self._tree_ids:
                return True
        return False
