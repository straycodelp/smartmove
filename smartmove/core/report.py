"""
Move report

Collects what was moved and what could not be moved, so the caller can print
a summary, emit JSON and pick an exit status. Anything listed in ``skipped``
or ``failed`` was left untouched at the source.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_SKIPPED = 2


def human_bytes(size: int) -> str:
    value = float(size)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if value < 1024 or unit == "TiB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{size} B"  # pragma: no cover


@dataclass
class MoveReport:
    source: str = ""
    destination: str = ""
    dry_run: bool = False
    method: str = "copy"  # "copy" (cross-filesystem) or "rename"
    entries_moved: int = 0
    bytes_copied: int = 0
    hardlink_groups: int = 0
    directories_created: int = 0
    backups_created: int = 0
    reflinked_files: int = 0  # clones of a group's copy (LINK-08)
    verified_files: int = 0  # destination inodes re-read and hash-checked
    error: str | None = None
    interrupted: int | None = None  # signal number (EXIT-04)
    # Left at the source on purpose (--update and destination not older)
    up_to_date: list[Path] = field(default_factory=list)
    # Moved hardlink groups whose other links stayed outside (LINK-04)
    outside_links: list[Path] = field(default_factory=list)
    skipped: list[tuple[Path, str]] = field(default_factory=list)
    failed: list[tuple[Path, str]] = field(default_factory=list)

    def skip(self, path: Path, reason: str) -> None:
        self.skipped.append((path, reason))

    def fail(self, path: Path, reason: str) -> None:
        self.failed.append((path, reason))

    def record_moved(self, entries: int, size: int, linked: bool) -> None:
        """One materialised inode moved as `entries` directory entries"""
        if entries <= 0:
            return
        self.entries_moved += entries
        self.bytes_copied += size
        self.hardlink_groups += int(linked)

    @property
    def ok(self) -> bool:
        return not self.skipped and not self.failed and self.error is None

    @property
    def exit_code(self) -> int:
        if self.interrupted is not None:
            return 128 + self.interrupted  # shell convention: 129, 130, 143
        if self.failed or self.error is not None:
            return EXIT_FAILED
        if self.skipped:
            return EXIT_SKIPPED
        return EXIT_OK

    @property
    def status(self) -> str:
        if self.interrupted is not None:
            return "interrupted"
        if self.error is not None:
            return "error"
        return {EXIT_OK: "ok", EXIT_SKIPPED: "partial"}.get(self.exit_code, "failed")

    def to_dict(self) -> dict:
        return {
            "status": self.status,
            "exit_code": self.exit_code,
            "source": self.source,
            "destination": self.destination,
            "dry_run": self.dry_run,
            "method": self.method,
            "entries_moved": self.entries_moved,
            "bytes_copied": self.bytes_copied,
            "hardlink_groups": self.hardlink_groups,
            "directories_created": self.directories_created,
            "backups_created": self.backups_created,
            "reflinked_files": self.reflinked_files,
            "verified_files": self.verified_files,
            "up_to_date": [str(p) for p in self.up_to_date],
            "outside_links": [str(p) for p in self.outside_links],
            "skipped": [{"path": str(p), "reason": r} for p, r in self.skipped],
            "failed": [{"path": str(p), "reason": r} for p, r in self.failed],
            "error": self.error,
        }

    @classmethod
    def aggregate(cls, reports: list["MoveReport"], destination: str) -> "MoveReport":
        """Totals of several moves. A move that could not start (error) counts
        as a failure of its source, so the total exit status is the worst one."""
        total = cls(destination=destination)
        methods = {r.method for r in reports}
        total.method = methods.pop() if len(methods) == 1 else "mixed"
        total.dry_run = any(r.dry_run for r in reports)
        for r in reports:
            total.entries_moved += r.entries_moved
            total.bytes_copied += r.bytes_copied
            total.hardlink_groups += r.hardlink_groups
            total.directories_created += r.directories_created
            total.backups_created += r.backups_created
            total.reflinked_files += r.reflinked_files
            total.verified_files += r.verified_files
            total.up_to_date.extend(r.up_to_date)
            total.outside_links.extend(r.outside_links)
            total.skipped.extend(r.skipped)
            total.failed.extend(r.failed)
            if r.error is not None:
                total.failed.append((Path(r.source), r.error))
            if r.interrupted is not None:
                total.interrupted = r.interrupted
        return total

    def summary_line(self) -> str:
        verb = "Would move" if self.dry_run else "Moved"
        groups = self.hardlink_groups
        parts = [
            f"{verb} {self.entries_moved} entries",
            {
                "copy": f"{human_bytes(self.bytes_copied)} copied",
                "mixed": f"{human_bytes(self.bytes_copied)} copied, "
                "the rest renamed in place",
            }.get(self.method, "renamed in place"),
            f"{groups} hardlink group{'' if groups == 1 else 's'}",
        ]
        tail = f"; {len(self.skipped)} skipped, {len(self.failed)} failed"
        if self.up_to_date:
            tail += f", {len(self.up_to_date)} already up to date"
        if self.backups_created:
            tail += f", {self.backups_created} backed up"
        if self.reflinked_files:
            tail += f", {self.reflinked_files} reflinked"
        return ", ".join(parts) + tail
