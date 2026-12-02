"""
Run ledger

Records every destination entry created by the current run (one CLI call,
possibly several sources). Whatever the conflict options, an entry in the
ledger is never replaced and never used as a backup target: replacing it would
destroy data whose source this run is about to delete, or already deleted.
Like mv(1): "will not overwrite just-created".

Paths are compared as given, so callers must use normalized destination paths
(see filesystem.normalize_path); entries derived from them stay normalized.
A destination may answer to several names (letter case or short names on FAT).
In a real run an entry of the run is also recognised under such a name, by
comparing both names on disk at the time of the check: inode numbers are not
stable on FAT, so none is remembered.
"""

from __future__ import annotations

import os
import re
from itertools import takewhile
from pathlib import Path

from smartmove.core import scanner

CREATED_IN_THIS_RUN = "Would overwrite an entry created earlier in this run"
SHORT_NAME = re.compile(r"~[0-9]+(\.|$)")  # LONGFI~1.TXT
SAME_NAME_THERE = (
    "Same name at the destination as an entry of this run (letter case?): "
    "rename it and move it again"
)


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
        self._by_name: dict[str, set] = {}  # case-folded name -> entries, trees
        self._listings: dict[Path, set] = {}  # directory -> names it lists
        # Entries named like a FAT short name may be listed under a long one
        self._short_named: set[Path] = set()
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

    def planned_root(self, dest: Path):
        """Destination of the planned source that dest lies in, else None"""
        for _source, planned in self._plan:
            if dest == planned or planned in dest.parents:
                return planned
        return None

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
        self._index(Path(path))

    def record_tree(self, path: Path, source=None) -> None:
        """A directory created (or renamed in) by this run, with all its content.
        In a dry run, `source` is the directory renamed there (its content will
        appear under path)."""
        self._trees.add(Path(path))
        if source is not None:  # only dry runs pass one
            self._virtual_trees[Path(path)] = Path(source)
        self._index(Path(path))

    def _index(self, path: Path) -> None:
        self._by_name.setdefault(_name_key(path.name), set()).add(path)
        if SHORT_NAME.search(path.name):
            self._short_named.add(path)

    # -- filesystem view ---------------------------------------------------

    def _stands_for(self, path: Path):
        """In a dry run: the real path whose metadata the planned path will have"""
        if path in self._virtual:
            return self._virtual[path]
        for tree in path.parents:  # the innermost renamed tree
            if tree in self._virtual_trees:
                return self._virtual_trees[tree] / path.relative_to(tree)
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
        if self._as_written(path):
            return True
        return not self.dry_run and self._under_another_name(path)

    def conflict_reason(self, path) -> str:
        """Why an entry in the ledger is not replaced"""
        return CREATED_IN_THIS_RUN if self._as_written(Path(path)) else SAME_NAME_THERE

    def _as_written(self, path: Path) -> bool:
        if path in self._entries or path in self._trees:
            return True
        return any(parent in self._trees for parent in path.parents)

    # -- other names -------------------------------------------------------

    def _under_another_name(self, path: Path) -> bool:
        """The existing entry at path is, or lies in, one the run created"""
        if not os.path.lexists(path):
            return False  # nothing there to replace
        # up to "/", which has no name
        for component in takewhile(lambda p: p.name, (path, *path.parents)):
            others = self._candidates(component)
            if component != path:  # above, only a tree makes the content new
                others = [other for other in others if other in self._trees]
            if any(_same_entry(component, other) for other in others):
                return True
        return False

    def _candidates(self, path: Path):
        """Entries of the run that path could be another name of: those whose
        name reads the same (case, trailing dots) or looks like a short name;
        all of them if its directory does not list it"""
        if self._listed(path):
            same_name = self._by_name.get(_name_key(path.name), set())
            return same_name | self._short_named
        return self._entries | self._trees

    def _listed(self, path: Path) -> bool:
        names = self._listings.get(path.parent)
        if names is None or path.name not in names:
            try:
                names = set(os.listdir(path.parent))
            except OSError:
                return True  # cannot list: nothing to compare with
            self._listings[path.parent] = names
        return path.name in names


def _name_key(name: str) -> str:
    """Equal for names FAT, NTFS or SMB read as one; candidates are then
    compared on disk, so matching too much is harmless"""
    return name.rstrip(". ").casefold()  # pragma: no mutate (see above)


def _same_entry(path: Path, other: Path) -> bool:
    try:
        return os.path.samestat(os.lstat(path), os.lstat(other))
    except OSError:
        return False
