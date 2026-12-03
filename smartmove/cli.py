#!/usr/bin/env python3
"""smv command line: operands, options, summary or JSON report, exit status"""

import argparse
import json
import logging
import os
import signal
import sys
from contextlib import contextmanager
from importlib import metadata
from pathlib import Path

from smartmove.core import FileMover
from smartmove.core.filesystem import normalize_path
from smartmove.core.ledger import RunLedger
from smartmove.core.mover import onto_itself_error
from smartmove.core.report import EXIT_FAILED, MoveReport
from smartmove.utils import paths

# Logging goes to stderr; stdout carries actions, the summary or the JSON report
logging.basicConfig(
    level=logging.WARNING, format="%(asctime)s - %(levelname)s - %(message)s"
)
logger = logging.getLogger(__name__)


def package_version() -> str:
    """Version from the installed package metadata"""
    try:
        return metadata.version("smartmove")
    except metadata.PackageNotFoundError:
        return "unknown (not installed)"


class SmvHelpFormatter(argparse.HelpFormatter):
    """An optional value is written after "=": --reflink[=WHEN]"""

    def _format_action_invocation(self, action):
        invocation = super()._format_action_invocation(action)
        return invocation.replace(f" [{action.metavar}]", f"[={action.metavar}]")


class SmvArgumentParser(argparse.ArgumentParser):
    """Usage errors exit 1 (like mv): exit status 2 means skipped conflicts"""

    def parse_known_args(self, args=None, namespace=None):
        args = sys.argv[1:] if args is None else list(args)
        return super().parse_known_args(self._attach_optional_values(args), namespace)

    def _attach_optional_values(self, args):
        """An option whose value is optional (--reflink) takes it only after
        "=", as in cp: alone, it gets its default and the next argument stays
        an operand"""
        long_options = [s for s in self._option_string_actions if s.startswith("--")]
        attached = []
        for index, arg in enumerate(args):
            if arg == "--":
                return attached + args[index:]
            names = [s for s in long_options if s == arg] or [
                s for s in long_options if s.startswith(arg) and arg.startswith("--")
            ]
            action = self._option_string_actions.get(names[0]) if names else None
            if len(names) == 1 and action.nargs == "?":
                arg = f"{names[0]}={action.const}"
            attached.append(arg)
        return attached

    def error(self, message):
        self.print_usage(sys.stderr)
        if self._asks_for_json():  # OUT-04, also before the run starts
            print(json.dumps(MoveReport(error=message).to_dict(), indent=2))
        sys.exit(f"{self.prog}: error: {message}")  # exit status 1

    def _asks_for_json(self) -> bool:
        """--json in sys.argv as this parser reads it (abbreviated, not an
        option's value), from a parser that knows the same options and accepts
        anything else"""
        probe = _Probe(add_help=False)  # pragma: no mutate (None is False)
        for action in self._actions:
            if not action.option_strings:
                continue
            if action.nargs == 0:
                probe.add_argument(*action.option_strings, action="store_true")
            else:
                # pragma: no mutate start (every option with a value takes one)
                probe.add_argument(*action.option_strings, nargs=action.nargs)
                # pragma: no mutate end
        try:
            known, _rest = probe.parse_known_args()
        except _ProbeError:
            return False
        return bool(known.json)


class _ProbeError(Exception):
    pass


class _Probe(argparse.ArgumentParser):
    def error(self, message):
        raise _ProbeError


def build_parser() -> argparse.ArgumentParser:
    parser = SmvArgumentParser(
        prog="smv",
        formatter_class=SmvHelpFormatter,
        description="Move files like mv, also across filesystems, keeping hardlinks",
        epilog=(
            "Example: smv /mnt/ssd/movie /mnt/hdd/ --dry-run. Exit status: 0 all "
            "moved, 1 error, 2 entries skipped, 129/130/143 interrupted. Full "
            "behaviour: https://github.com/straycodelp/smartmove/blob/main/docs/SPEC.md"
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
        "--reflink",
        nargs="?",
        const="always",
        choices=("always", "auto"),
        metavar="WHEN",
        help=(
            "Make the links of a hardlink group reflinked copies at the "
            "destination: always (default; the group fails where the filesystem "
            "cannot clone) or auto (hardlinks there)"
        ),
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
    """SIGINT/SIGTERM/SIGHUP: a BaseException, so no `except Exception` swallows it and
    every `finally` cleans up on the way out (EXIT-04, SAFE-06, SAFE-07)"""

    def __init__(self, signum: int):
        super().__init__(signal.Signals(signum).name)
        self.signum = signum


def _raise_interrupted(signum, frame):
    raise Interrupted(signum)


@contextmanager
def interruptible():
    signals = [signal.SIGINT, signal.SIGTERM]
    if signal.getsignal(signal.SIGHUP) != signal.SIG_IGN:  # nohup goes on
        signals.append(signal.SIGHUP)
    previous = {sig: signal.signal(sig, _raise_interrupted) for sig in signals}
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
    for source in sources:
        # "." or ".." would move the content into DEST itself, or above it
        if source.rstrip("/").split("/")[-1] in ("", ".", ".."):
            raise OperandError(f"'{source}' cannot be moved: name it from its parent")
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
        try:
            found, is_dir = paths.exists(dest), paths.is_dir(dest)
        except OSError as e:
            raise OperandError(f"cannot access target '{dest}': {e.strerror}") from e
        if found and not is_dir:
            raise OperandError(f"target '{dest}' is not a directory")
        if not found and not create_parents:
            raise OperandError(
                f"target directory '{dest}' does not exist (use -p to create it)"
            )
    if len(sources) > 1:  # a single source is checked before it moves anything
        for source in sources:
            try:
                if not paths.lexists(source):
                    continue  # only that source fails (OPER-06b)
            except OSError:
                continue  # the same
            error = onto_itself_error(source, Path(dest) / Path(source).name)
            if error:
                raise OperandError(error)


def run(args, source, dest, no_target_directory=False, ledger=None):
    """Run one move and return its report; fatal errors are recorded in it"""
    report = MoveReport(source=source, destination=dest, dry_run=args.dry_run)
    try:
        mover = FileMover(
            source,
            dest,
            args.parents,
            args.dry_run,
            args.quiet or args.json,
            verbose=args.verbose,
            show_progress=not (args.no_progress or args.interactive),
            outside_links=args.outside_links,
            force=args.force,
            backup=args.backup,
            backup_suffix=args.suffix,
            update=args.update,
            interactive=args.interactive,
            ask=ask_on_terminal,  # used with -i only
            verify=args.verify,
            reflink=args.reflink,
            no_target_directory=no_target_directory,
            ledger=ledger,
        )
        report = mover.report
        mover.move()
    except Interrupted as e:
        logger.error(f"Interrupted by {e}: stopping; nothing was lost")
        report.interrupted = e.signum
    except Exception as e:
        logger.error(f"Fatal error: {e}")
        report.error = str(e)
    return report


def run_all(args):
    """Returns (report, json_document)"""
    sources, dest, into_directory = resolve_operands(args)
    check_operands(sources, dest, into_directory, args.parents)
    if len(sources) == 1:
        target = os.path.join(dest, "") if into_directory else dest
        report = run(args, sources[0], target, args.no_target_directory)
        return report, report.to_dict()
    # LINK-06: a hardlink inside another source goes where that source goes
    ledger = RunLedger(dry_run=args.dry_run)
    for source in sources:
        planned = Path(dest) / Path(source).name
        ledger.plan_move(normalize_path(source), normalize_path(planned))
    target = os.path.join(dest, "")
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
    if not sys.platform.startswith("linux"):
        sys.exit("smv: SmartMove requires Linux")  # ENV-01, exit status 1
    configure_logging(args, parser)

    try:
        with interruptible():
            report, document = run_all(args)
    except OperandError as e:
        logger.error(f"Fatal error: {e}")
        report = MoveReport(source=" ".join(args.paths), error=str(e))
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
