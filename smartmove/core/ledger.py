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
