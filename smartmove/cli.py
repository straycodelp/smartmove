#!/usr/bin/env python3
"""
Cross-Filesystem File Mover with Hardlink Preservation

Moves files/directories between filesystems while preserving hardlink relationships.
Uses mv-like interface with automatic cross-filesystem detection.

Usage:
    sudo smv SOURCE DEST [options]
    sudo smv "/mnt/ssd/movie" "/mnt/hdd/movie" --dry-run
    sudo smv "/mnt/ssd/movie" "/mnt/hdd/movie" -p --outside-links=move
"""

import argparse
import json
import logging
import signal
import sys
from contextlib import contextmanager
from importlib import metadata
from pathlib import Path

from smartmove.core import FileMover
from smartmove.core.filesystem import normalize_path
from smartmove.core.ledger import RunLedger
from smartmove.core.report import EXIT_FAILED, MoveReport

# Configure logging (stderr; stdout is reserved for actions, summary or JSON)
logging.basicConfig(
    level=logging.WARNING, format="%(asctime)s - %(levelname)s - %(message)s"
)
logger = logging.getLogger(__name__)


def package_version() -> str:
    """Single source of truth: the installed package metadata (pyproject.toml)"""
    try:
        return metadata.version("smartmove")
    except metadata.PackageNotFoundError:
        return "unknown (not installed)"


class SmvArgumentParser(argparse.ArgumentParser):
    """Usage errors exit 1 (like mv): exit status 2 means skipped conflicts"""

    def error(self, message):
        self.print_usage(sys.stderr)
        self.exit(EXIT_FAILED, f"{self.prog}: error: {message}\n")


REMOVED_OPTIONS = {
    "--comprehensive": (
        "hardlinks are identified per filesystem, so a scan across mounts can "
        "never find more; use --outside-links=move to also move links outside "
        "the sources"
    ),
    "--source-scope": (
        "the default --outside-links=leave never scans and never touches links "
        "outside the sources"
    ),
    "--no-hardlink-scan": (
        "the default --outside-links=leave never scans and never touches links "
        "outside the sources"
    ),
}


class RemovedOption(argparse.Action):
    """An option removed in 0.4.0: using it is a usage error that says why"""

    removed = True
    reasons: dict = {}

    def __call__(self, parser, namespace, values, option_string=None):
        parser.error(
            f"{option_string} was removed in 0.4.0: {self.reasons[option_string]}"
        )


def build_parser() -> argparse.ArgumentParser:
    parser = SmvArgumentParser(
        prog="smv",
        description="Cross-filesystem file mover with hardlink preservation",
        epilog=(
            "Example: smv /mnt/ssd/movie /mnt/hdd/ --dry-run. Exit status: 0 all "
            "moved, 1 error, 2 entries skipped, 130/143 interrupted. Full "
            "behaviour: docs/SPEC.md"
        ),
    )
    parser.add_argument(
        "paths",
        nargs="+",
        metavar="PATH",
        help="SOURCE DEST, SOURCE... DIRECTORY, or with -t: SOURCE...",
    )
    target = parser.add_mutually_exclusive_group()
    target.add_argument(
        "-t",
        "--target-directory",
        metavar="DIRECTORY",
        help="Move all SOURCE arguments into DIRECTORY",
    )
    target.add_argument(
        "-T",
        "--no-target-directory",
        action="store_true",
        help="Treat DEST literally, even if it is an existing directory",
    )
    parser.add_argument(
        "-p",
        "--parents",
        action="store_true",
        help="Create missing parent directories (or the target directory)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Show what would be done, exactly as a real run, changing nothing",
    )
    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="Informational messages and one line per action (no progress bar)",
    )
    parser.add_argument(
        "--debug", action="store_true", help="Enable debug logging (requires --verbose)"
    )
    parser.add_argument(
        "-q", "--quiet", action="store_true", help="Errors only, no summary"
    )
    parser.add_argument(
        "--no-progress", action="store_true", help="Disable progress display"
    )
    parser.add_argument(
        "--verify",
        action="store_true",
        help=(
            "Re-read every copied file from disk and compare its hash with the "
            "source before deleting the source (slower)"
        ),
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Print only a JSON report on stdout (warnings and errors go to stderr)",
    )
    parser.add_argument(
        "--outside-links",
        choices=("leave", "move"),
        default="leave",
        help=(
            "Hardlinks outside the sources: leave them in place (default, no "
            "filesystem scan) or move them too, under the destination "
            "filesystem's root"
        ),
    )
    for option, reason in REMOVED_OPTIONS.items():
        parser.add_argument(
            option, action=RemovedOption, nargs=0, help=argparse.SUPPRESS
        )
        RemovedOption.reasons[option] = reason
    overwrite = parser.add_mutually_exclusive_group()
    overwrite.add_argument(
        "-f",
        "--force",
        action="store_true",
        help="Overwrite existing destination files (directories are never replaced)",
    )
    overwrite.add_argument(
        "-i",
        "--interactive",
        action="store_true",
        help="Ask before overwriting (no answer means no); disables the progress bar",
    )
    parser.add_argument(
        "-b",
        "--backup",
        action="store_true",
        help=(
            "Keep replaced files as NAME~ (or the first free NAME.~N~): a "
            "backup never destroys anything"
        ),
    )
    parser.add_argument(
        "-S",
        "--suffix",
        default="~",
        help="Backup suffix for --backup (default: ~)",
    )
    parser.add_argument(
        "-u",
        "--update",
        action="store_true",
        help=(
            "Overwrite only if the source is newer; otherwise leave it in place "
            "(not counted as a conflict)"
        ),
    )
    parser.add_argument(
        "--version", action="version", version=f"SmartMove {package_version()}"
    )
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


class Interrupted(BaseException):
    """SIGINT/SIGTERM: a BaseException, so no `except Exception` swallows it and
    every `finally` cleans up on the way out (EXIT-04, SAFE-06, SAFE-07)"""

    def __init__(self, signum: int):
        super().__init__(signal.Signals(signum).name)
        self.signum = signum


def _raise_interrupted(signum, frame):
    raise Interrupted(signum)


@contextmanager
def interruptible():
    previous = {
        sig: signal.signal(sig, _raise_interrupted)
        for sig in (signal.SIGINT, signal.SIGTERM)
    }
    try:
        yield
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


def ask_on_terminal(question: str) -> bool:
    """Prompt on stderr, answer from stdin; end of input means no (like mv -i)"""
    sys.stderr.write(f"smv: {question}? [y/N] ")
    sys.stderr.flush()
    answer = sys.stdin.readline()
    if not answer:
        sys.stderr.write("\n")
    return answer.strip().lower() in ("y", "yes")


class OperandError(ValueError):
    """Invalid combination of sources and destination; nothing was touched"""


def resolve_operands(args):
    """Return (sources, destination, into_directory) following mv(1) rules"""
    operands = list(args.paths)
    if args.target_directory is not None:
        operands.append(args.target_directory)
    if any(not operand.strip() for operand in operands):
        # "" + "/" would silently become the root directory
        raise OperandError("empty path operand")
    if args.target_directory is not None:
        return args.paths, args.target_directory, True
    if len(args.paths) < 2:
        raise OperandError(f"missing destination operand after '{args.paths[0]}'")
    sources, dest = args.paths[:-1], args.paths[-1]
    if len(sources) > 1 and args.no_target_directory:
        raise OperandError("-T/--no-target-directory accepts a single source")
    return sources, dest, len(sources) > 1


def check_operands(sources, dest, into_directory, create_parents):
    """Validate everything up front so that an invalid call moves nothing"""
    seen = {}
    for source in sources:
        key = normalize_path(source)
        if key in seen:
            raise OperandError(f"'{source}' is given more than once")
        seen[key] = source
    for key, source in seen.items():
        for other_key, other in seen.items():
            if other_key in key.parents:
                raise OperandError(
                    f"'{source}' is inside '{other}', which is also being moved"
                )
    if into_directory:
        target = Path(dest)
        if target.exists() and not target.is_dir():
            raise OperandError(f"target '{dest}' is not a directory")
        if not target.exists() and not create_parents:
            raise OperandError(
                f"target directory '{dest}' does not exist (use -p to create it)"
            )


def run(args, source, dest, no_target_directory=False, ledger=None):
    """Run one move and return its report; fatal errors are recorded in it"""
    mover = None
    try:
        mover = FileMover(
            source,
            dest,
            args.parents,
            args.dry_run,
            args.quiet or args.json,
            show_progress=not (args.no_progress or args.json or args.interactive),
            outside_links=args.outside_links,
            force=args.force,
            backup=args.backup,
            backup_suffix=args.suffix,
            update=args.update,
            interactive=args.interactive,
            ask=ask_on_terminal if args.interactive else None,
            verify=args.verify,
            no_target_directory=no_target_directory,
            ledger=ledger,
        )
        if not mover.move() and not mover.report.exit_code:
            mover.report.error = "Operation failed"
        return mover.report
    except Interrupted as e:
        logger.error(f"Interrupted by {e}: stopping; nothing was lost")
        report = (
            mover.report
            if mover is not None
            else MoveReport(source=source, destination=dest, dry_run=args.dry_run)
        )
        report.interrupted = e.signum
        return report
    except Exception as e:
        logger.error(f"Fatal error: {e}")
        report = (
            mover.report
            if mover is not None
            else MoveReport(source=source, destination=dest, dry_run=args.dry_run)
        )
        report.error = str(e)
        return report


def run_all(args):
    """Returns (report, json_document)"""
    sources, dest, into_directory = resolve_operands(args)
    check_operands(sources, dest, into_directory, args.parents)
    ledger = RunLedger(dry_run=args.dry_run)
    inside_dest = into_directory or (
        Path(dest).is_dir() and not args.no_target_directory
    )
    for source in sources:
        planned = Path(dest) / Path(source).name if inside_dest else Path(dest)
        ledger.plan_move(normalize_path(source), normalize_path(planned))
    if len(sources) == 1:
        target = dest.rstrip("/") + "/" if into_directory else dest
        report = run(args, sources[0], target, args.no_target_directory, ledger)
        return report, report.to_dict()
    target = dest.rstrip("/") + "/"
    reports = []
    for source in sources:
        reports.append(run(args, source, target, ledger=ledger))
        if reports[-1].interrupted is not None:
            break  # EXIT-04: no further source is started
    total = MoveReport.aggregate(reports, destination=dest)
    document = total.to_dict()
    document["source"] = None
    document["moves"] = [r.to_dict() for r in reports]
    return total, document


def main():
    parser = build_parser()
    args = parser.parse_args()
    configure_logging(args, parser)

    try:
        with interruptible():
            report, document = run_all(args)
    except OperandError as e:
        logger.error(f"Fatal error: {e}")
        report = MoveReport(source=" ".join(args.paths), destination="", error=str(e))
        document = report.to_dict()

    if args.json:
        print(json.dumps(document, indent=2))
    elif not args.quiet:
        print(report.summary_line())

    exit_code = report.exit_code
    if exit_code == EXIT_FAILED:
        logger.error("Operation failed")
    if exit_code:
        sys.exit(exit_code)


if __name__ == "__main__":
    main()
