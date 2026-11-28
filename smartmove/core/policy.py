"""
Conflict policy

Decides what happens when a destination file already exists. Structural
conflicts (a directory in the way, a parent that is not a directory) are
never negotiable and are handled before the policy is consulted.

Semantics follow mv(1):
- default:        skip, with a warning suggesting --force
- --force:        replace
- --backup:       rename the existing file to <name><suffix>, then replace
- --update:       replace only if the source is newer; otherwise the entry is
                  "up to date": it stays at the source and is not a conflict
- --interactive:  ask; "no" (or no answer) skips
"""

from __future__ import annotations

import enum
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional


class Decision(enum.Enum):
    PROCEED = "proceed"
    SKIP = "skip"
    UP_TO_DATE = "up_to_date"


@dataclass(frozen=True)
class ConflictPolicy:
    force: bool = False
    backup: bool = False
    update: bool = False
    interactive: bool = False
    suffix: str = "~"
    ask: Optional[Callable[[str], bool]] = None

    def __post_init__(self):
        if self.force and self.interactive:
            raise ValueError("--force and --interactive are mutually exclusive")
        if self.backup and (not self.suffix or "/" in self.suffix):
            raise ValueError(f"Invalid backup suffix: {self.suffix!r}")

    @property
    def backup_suffix(self) -> Optional[str]:
        return self.suffix if self.backup else None

    def backup_path(self, dest: Path) -> Path:
        return dest.with_name(dest.name + self.suffix)

    def decide(
        self, source_st: os.stat_result, existing: list[tuple[Path, os.stat_result]]
    ) -> Decision:
        """Decide for one entry (or one hardlink group) given its existing dests"""
        if not existing:
            return Decision.PROCEED
        if self.update and any(
            dest_st.st_mtime_ns >= source_st.st_mtime_ns for _, dest_st in existing
        ):
            return Decision.UP_TO_DATE
        if self.interactive:
            return Decision.PROCEED if self._confirm(existing) else Decision.SKIP
        if self.force or self.backup or self.update:
            return Decision.PROCEED
        return Decision.SKIP

    def _confirm(self, existing) -> bool:
        if self.ask is None:
            return False
        first = existing[0][0]
        more = len(existing) - 1
        extra = f" (and {more} other hardlinked destination(s))" if more else ""
        return bool(self.ask(f"overwrite '{first}'{extra}"))

    @property
    def skip_reason(self) -> str:
        return "Not confirmed" if self.interactive else "Destination exists"
