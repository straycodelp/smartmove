#!/usr/bin/env python3
"""
Cross-Filesystem File Mover with Hardlink Preservation

Moves files/directories between filesystems while preserving hardlink relationships.
Uses mv-like interface with automatic cross-filesystem detection.

Usage:
    sudo python3 smartmove.py SOURCE DEST [options]
    sudo python3 smartmove.py "/mnt/ssd/movie" "/mnt/hdd/movie" --dry-run
    sudo python3 smartmove.py "/mnt/ssd/movie" "/mnt/hdd/movie" -p --comprehensive
"""

import argparse
import logging
import sys

from smartmove.core import FileMover
from smartmove.core.report import EXIT_FAILED

# Configure logging
logging.basicConfig(
    level=logging.WARNING, format="%(asctime)s - %(levelname)s - %(message)s"
)
logger = logging.getLogger(__name__)


def main():
    parser = argparse.ArgumentParser(
        description="Cross-filesystem file mover with hardlink preservation",
        epilog="Example: smartmove.py '/mnt/ssd/movie' '/mnt/hdd/movie' --dry-run",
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

    args = parser.parse_args()

    # Set logging levels: warnings (e.g. skipped conflicts) are shown by default
    if args.debug:
        if not args.verbose:
            parser.error("--debug requires --verbose")
        logging.getLogger().setLevel(logging.DEBUG)
    elif args.verbose:
        logging.getLogger().setLevel(logging.INFO)
    elif args.quiet:
        logging.getLogger().setLevel(logging.ERROR)
    else:
        logging.getLogger().setLevel(logging.WARNING)

    try:
        mover = FileMover(
            args.source,
            args.dest,
            args.parents,
            args.dry_run,
            args.quiet,
            args.comprehensive,
            show_progress=not args.no_progress,
            no_hardlink_scan=args.no_hardlink_scan,
            source_scope=args.source_scope,
            force=args.force,
        )
        success = mover.move()

        if not success:
            exit_code = mover.report.exit_code or EXIT_FAILED
            if exit_code == EXIT_FAILED:
                logger.error("Operation failed")
            sys.exit(exit_code)

    except Exception as e:
        logger.error(f"Fatal error: {e}")
        sys.exit(1)


if __name__ == "__main__":
    main()
