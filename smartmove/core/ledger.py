"""
Run ledger

Records every destination entry created by the current run (one CLI call,
possibly several sources). Whatever the conflict options, an entry in the
ledger is never replaced and never used as a backup target: replacing it would
destroy data whose source this run is about to delete, or already deleted.
Like mv(1): "will not overwrite just-created".

Paths are compared as given, so callers must use normalized destination paths
(see filesystem.normalize_path); entries derived from them stay normalized.
"""

from __future__ import annotations

from pathlib import Path


class RunLedger:
    def __init__(self):
        self._entries: set[Path] = set()
        self._trees: set[Path] = set()  # directories whose whole content is new
        # Planned (source, destination) of every source of the CLI call, so a
        # hardlink living inside another source goes to that source's place
        self._plan: list[tuple[Path, Path]] = []
        self.moved_sources: set[Path] = set()

    def plan_move(self, source: Path, dest: Path) -> None:
        self._plan.append((Path(source), Path(dest)))

    def planned_destination(self, path: Path):
        """Destination of path if it lies inside a planned source, else None"""
        path = Path(path)
        for source, dest in self._plan:
            if path == source:
                return dest
            if source in path.parents:
                return dest / path.relative_to(source)
        return None

    def record(self, path: Path) -> None:
        self._entries.add(Path(path))

    def record_tree(self, path: Path) -> None:
        """A directory created (or renamed in) by this run, with all its content"""
        self._trees.add(Path(path))

    def __contains__(self, path) -> bool:
        path = Path(path)
        if path in self._entries or path in self._trees:
            return True
        return any(parent in self._trees for parent in path.parents)
