"""
Move report

Collects what could not be moved so the caller can report it and pick an
exit status. Anything listed here was left untouched at the source.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_SKIPPED = 2


@dataclass
class MoveReport:
    skipped: list[tuple[Path, str]] = field(default_factory=list)
    failed: list[tuple[Path, str]] = field(default_factory=list)

    def skip(self, path: Path, reason: str) -> None:
        self.skipped.append((path, reason))

    def fail(self, path: Path, reason: str) -> None:
        self.failed.append((path, reason))

    @property
    def ok(self) -> bool:
        return not self.skipped and not self.failed

    @property
    def exit_code(self) -> int:
        if self.failed:
            return EXIT_FAILED
        if self.skipped:
            return EXIT_SKIPPED
        return EXIT_OK
