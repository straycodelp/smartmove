#!/usr/bin/env python3
"""
Cross-Filesystem File Mover with Hardlink Preservation

Moves files/directories between filesystems while preserving hardlink relationships.
Uses mv-like interface with automatic cross-filesystem detection.

Usage:
    sudo smv SOURCE DEST [options]
    sudo smv "/mnt/ssd/movie" "/mnt/hdd/movie" --dry-run
    sudo smv "/mnt/ssd/movie" "/mnt/hdd/movie" -p --comprehensive
"""

import argparse
import json
import logging
import sys

from smartmove.core import FileMover
from smartmove.core.report import EXIT_FAILED, MoveReport

# Configure logging (stderr; stdout is reserved for actions, summary or JSON)
logging.basicConfig(
    level=logging.WARNING, format="%(asctime)s - %(levelname)s - %(message)s"
)
logger = logging.getLogger(__name__)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Cross-filesystem file mover with hardlink preservation",
        epilog="Example: smv '/mnt/ssd/movie' '/mnt/hdd/movie' --dry-run",
    )
    parser.add_argument("source", help="Source file or directory path")
    parser.add_argument("dest", help="Destination file or directory path")
    parser.add_argument(
        "-p",
        "--parents",
        action="store_true",
        help="Create parent directories as needed",
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="Preview actions without executing moves"
    )
    parser.add_argument(
        "--comprehensive",
        action="store_true",
        help="Scan all mounted filesystems for hardlinks (slower, for complex storage setups)",
    )
    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="Enable verbose logging (show process information)",
    )
    parser.add_argument(
        "--debug", action="store_true", help="Enable debug logging (requires --verbose)"
    )
    parser.add_argument(
        "-q", "--quiet", action="store_true", help="Suppress output except errors"
    )
    parser.add_argument(
        "--no-progress", action="store_true", help="Disable progress display"
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Print only a JSON report on stdout (warnings and errors go to stderr)",
    )
    parser.add_argument(
        "--no-hardlink-scan",
        action="store_true",
        help=(
            "Never scan the filesystem for hardlinks outside the source (use on "
            "slow filesystems like NTFS); links inside the source are kept"
        ),
    )
    parser.add_argument(
        "--source-scope",
        action="store_true",
        help=(
            "Only consider hardlinks inside the source directory "
            "(links elsewhere stay in place)"
        ),
    )
    parser.add_argument(
        "-f",
        "--force",
        action="store_true",
        help="Overwrite existing destination files (directories are never replaced)",
    )
    parser.add_argument("--version", action="version", version="SmartMove 0.3.0")
    return parser


def configure_logging(args, parser) -> None:
    """Warnings (e.g. skipped conflicts) are shown by default"""
    if args.debug:
        if not args.verbose:
            parser.error("--debug requires --verbose")
        level = logging.DEBUG
    elif args.verbose:
        level = logging.INFO
    elif args.quiet:
        level = logging.ERROR
    else:
        level = logging.WARNING
    logging.getLogger().setLevel(level)


def run(args) -> MoveReport:
    """Run the move and return its report; fatal errors are recorded in it"""
    mover = None
    try:
        mover = FileMover(
            args.source,
            args.dest,
            args.parents,
            args.dry_run,
            args.quiet or args.json,
            args.comprehensive,
            show_progress=not (args.no_progress or args.json),
            no_hardlink_scan=args.no_hardlink_scan,
            source_scope=args.source_scope,
            force=args.force,
        )
        if not mover.move() and not mover.report.exit_code:
            mover.report.error = "Operation failed"
        return mover.report
    except Exception as e:
        logger.error(f"Fatal error: {e}")
        report = (
            mover.report
            if mover is not None
            else MoveReport(
                source=args.source, destination=args.dest, dry_run=args.dry_run
            )
        )
        report.error = str(e)
        return report


def main():
    parser = build_parser()
    args = parser.parse_args()
    configure_logging(args, parser)

    report = run(args)

    if args.json:
        print(json.dumps(report.to_dict(), indent=2))
    elif not args.quiet:
        print(report.summary_line())

    exit_code = report.exit_code
    if exit_code == EXIT_FAILED:
        logger.error("Operation failed")
    if exit_code:
        sys.exit(exit_code)


if __name__ == "__main__":
    main()
