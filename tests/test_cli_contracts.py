"""smv messages, JSON documents and exit statuses, exactly as printed."""

import argparse
import json
import logging
import re
import signal
import subprocess
import sys
import textwrap
import time

import pytest
from cli_runner import run_cli

from smartmove import cli

ZERO_COUNTS = {
    "method": "copy",
    "entries_moved": 0,
    "bytes_copied": 0,
    "hardlink_groups": 0,
    "directories_created": 0,
    "backups_created": 0,
    "reflinked_files": 0,
    "verified_files": 0,
    "up_to_date": [],
    "outside_links": [],
    "skipped": [],
    "failed": [],
}

HELP = {
    ("PATH",): "SOURCE DEST, SOURCE... DIRECTORY, or with -t: SOURCE...",
    ("-h", "--help"): "show this help message and exit",
    ("-t", "--target-directory"): "Move all SOURCE arguments into DIRECTORY",
    ("-T", "--no-target-directory"): (
        "Treat DEST literally, even if it is an existing directory"
    ),
    ("-p", "--parents"): "Create missing parent directories (or the target directory)",
    ("--dry-run",): "Show what would be done, exactly as a real run, changing nothing",
    ("-v", "--verbose"): (
        "Informational messages and one line per action (no progress bar)"
    ),
    ("--debug",): "Enable debug logging (requires --verbose)",
    ("-q", "--quiet"): "Errors only, no summary",
    ("--no-progress",): "Disable progress display",
    ("--reflink",): (
        "Make the links of a hardlink group reflinked copies at the destination: "
        "always (default; the group fails where the filesystem cannot clone) or "
        "auto (hardlinks there)"
    ),
    ("--verify",): (
        "Re-read every copied file from disk and compare its hash with the source "
        "before deleting the source (slower)"
    ),
    (
        "--json",
    ): "Print only a JSON report on stdout (warnings and errors go to stderr)",
    ("--outside-links",): (
        "Hardlinks outside the sources: leave them in place (default, no filesystem "
        "scan) or move them too, under the destination filesystem's root"
    ),
    ("-f", "--force"): (
        "Overwrite existing destination files (directories are never replaced)"
    ),
    ("-i", "--interactive"): (
        "Ask before overwriting (no answer means no); disables the progress bar"
    ),
    ("-b", "--backup"): (
        "Keep replaced files as NAME~ (or the first free NAME.~N~): a backup never "
        "destroys anything"
    ),
    ("-S", "--suffix"): "Backup suffix for --backup (default: ~)",
    ("-u", "--update"): (
        "Overwrite only if the source is newer; otherwise leave it in place (not "
        "counted as a conflict)"
    ),
    ("--version",): "show program's version number and exit",
}


def _errors(stderr):
    """Messages of the ERROR log records in stderr"""
    return [
        line.split(" - ERROR - ", 1)[1]
        for line in stderr.splitlines()
        if " - ERROR - " in line
    ]


def _json(result):
    document = json.loads(result.stdout)
    assert result.stdout == json.dumps(document, indent=2) + "\n"  # OUT-04 layout
    return document


# --- --help and --version (OUT-05) ------------------------------------------


@pytest.mark.spec("OPER-01")
def test_the_parser_fills_a_given_namespace():
    namespace = argparse.Namespace(extra=1)
    args = cli.build_parser().parse_args(["a", "b"], namespace=namespace)
    assert args is namespace and (args.extra, args.paths) == (1, ["a", "b"])


@pytest.mark.spec("OUT-05")
def test_help_documents_every_option(monkeypatch):
    monkeypatch.setenv("COLUMNS", "1000")  # no wrapping
    parser = cli.build_parser()

    result = run_cli("--help")

    assert parser.prog == "smv"
    assert {
        tuple(a.option_strings) or (a.metavar,): a.help for a in parser._actions
    } == HELP
    text = result.stdout
    assert text.startswith("usage: smv [-h] [-t DIRECTORY | -T] ")
    assert " PATH [PATH ...]" in text.splitlines()[0]
    for help_text in HELP.values():
        assert help_text in text
    assert "--outside-links {leave,move}" in text
    assert "\nMove files like mv, also across filesystems, keeping hardlinks\n" in text
    assert text.endswith(
        "\nExample: smv /mnt/ssd/movie /mnt/hdd/ --dry-run. Exit status: 0 all moved, "
        "1 error, 2 entries skipped, 129/130/143 interrupted. Full behaviour: "
        "https://github.com/straycodelp/smartmove/blob/main/docs/SPEC.md\n"
    )


@pytest.mark.spec("OUT-05")
def test_the_version_comes_from_the_package_metadata(monkeypatch):
    def version(name):
        if name != "smartmove":
            raise cli.metadata.PackageNotFoundError(name)
        return "9.8.7"

    monkeypatch.setattr(cli.metadata, "version", version)

    assert cli.package_version() == "9.8.7"


def test_the_version_of_a_package_that_is_not_installed(monkeypatch):
    def version(name):
        raise cli.metadata.PackageNotFoundError(name)

    monkeypatch.setattr(cli.metadata, "version", version)

    assert cli.package_version() == "unknown (not installed)"


# --- usage and operand errors (OPER-06, EXIT-03) -----------------------------


@pytest.mark.spec("OPER-06", "EXIT-03")
def test_a_usage_error_prints_the_usage_and_exits_1():
    result = run_cli("a", "b", "--debug")

    assert result.returncode == 1
    assert result.stderr.startswith("usage: smv ")
    assert result.stderr.endswith("\nsmv: error: --debug requires --verbose\n")
    assert result.stdout == ""


@pytest.mark.spec("ENV-01", "EXIT-03")
def test_other_systems_get_one_line_and_exit_1(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "platform", "darwin")

    result = run_cli(tmp_path / "f", tmp_path / "g")

    assert (result.returncode, result.stdout) == (1, "")
    assert result.stderr == "smv: SmartMove requires Linux\n"


NOT_LINUX = textwrap.dedent("""
    import ctypes, os, sys
    sys.modules["fcntl"] = None  # no Linux-only module, function or library
    del os.pathconf
    def no_libc(*args, **kwargs):
        raise OSError("no libc")
    ctypes.CDLL = no_libc
    from smartmove.cli import main
    sys.platform = "win32"
    sys.argv = ["smv", *sys.argv[1:]]
    main()
    """)


@pytest.mark.spec("ENV-01", "OUT-05")
@pytest.mark.parametrize(
    "argv, returncode, stdout, stderr",
    [
        (["--version"], 0, "SmartMove ", ""),
        (["--help"], 0, "usage: smv", ""),
        (["a", "b"], 1, "", "smv: SmartMove requires Linux\n"),
    ],
)
def test_on_another_system_help_works_and_a_move_is_refused(
    argv, returncode, stdout, stderr
):
    result = subprocess.run(
        [sys.executable, "-c", NOT_LINUX, *argv], capture_output=True, text=True
    )

    assert result.returncode == returncode, result.stderr
    assert result.stdout.startswith(stdout) and result.stderr == stderr


def test_importing_the_package_leaves_logging_alone():
    code = "import logging, smartmove.cli; print(len(logging.getLogger().handlers))"
    result = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=True
    )
    assert result.stdout == "0\n"


@pytest.mark.spec("OUT-01")
def test_a_log_line_carries_time_level_and_message(monkeypatch, capsys):
    root = logging.getLogger()
    monkeypatch.setattr(root, "handlers", [])
    monkeypatch.setattr(root, "level", root.level)
    cli.configure_logging(cli.build_parser().parse_args(["a", "b"]), None)

    logging.getLogger("smartmove").error("boom")

    line = r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d,\d{3} - ERROR - boom\n"
    assert re.fullmatch(line, capsys.readouterr().err)


def _operand_cases(tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    file, missing, d = tmp_path / "file", tmp_path / "missing", tmp_path / "d"
    return [
        ([a], f"missing destination operand after '{a}'"),
        (["", b], "empty path operand"),
        ([" ", b], "empty path operand"),
        (["-t", "", a], "empty path operand"),
        (["-T", a, b, d], "-T/--no-target-directory accepts a single source"),
        ([a, a, d], f"'{a}' is given more than once"),
        (
            [d, d / "sub", b],
            f"'{d / 'sub'}' is inside '{d}', which is also being moved",
        ),
        ([a, b, file], f"target '{file}' is not a directory"),
        (["-t", file, a], f"target '{file}' is not a directory"),
        (
            [a, b, missing],
            f"target directory '{missing}' does not exist (use -p to create it)",
        ),
    ]


@pytest.mark.spec("OPER-06", "EXIT-03", "OUT-04")
@pytest.mark.parametrize("case", range(10))
def test_an_invalid_call_moves_nothing_and_says_why(tmp_path, case):
    for name in ("a", "b", "file"):
        (tmp_path / name).write_text(name)
    (tmp_path / "d" / "sub").mkdir(parents=True)
    args, message = _operand_cases(tmp_path)[case]
    paths = [str(p) for p in args if p != "-t" and p != "-T"]
    if "-t" in args:
        paths = paths[1:]

    result = run_cli(*args, "--json")

    assert result.returncode == 1
    assert _errors(result.stderr) == [f"Fatal error: {message}", "Operation failed"]
    assert _json(result) == {
        "status": "error",
        "exit_code": 1,
        "source": " ".join(paths),
        "destination": "",
        "dry_run": False,
        **ZERO_COUNTS,
        "error": message,
    }
    assert sorted(p.name for p in tmp_path.iterdir()) == ["a", "b", "d", "file"]


@pytest.mark.spec("OPER-06")
def test_many_sources_are_checked_in_linear_time(tmp_path):
    sources = [str(tmp_path / f"s{n}") for n in range(20_000)]
    started = time.monotonic()

    cli.check_operands(sources, str(tmp_path), True, False)

    assert time.monotonic() - started < 10


@pytest.mark.spec("OPER-06")
def test_a_source_inside_another_names_the_nearest(tmp_path):
    d = tmp_path / "d"
    sources = [str(d / "sub" / "x"), str(d), str(d / "sub")]

    with pytest.raises(cli.OperandError) as raised:
        cli.check_operands(sources, str(tmp_path), True, False)

    assert str(raised.value) == (
        f"'{d / 'sub' / 'x'}' is inside '{d / 'sub'}', which is also being moved"
    )


# --- one move --------------------------------------------------------------


@pytest.mark.spec("OPER-02", "OPER-04")
def test_target_directory_with_one_source(tmp_path):
    (tmp_path / "a").write_text("a")
    (tmp_path / "into").mkdir()

    assert run_cli("-t", tmp_path / "into", tmp_path / "a").returncode == 0
    assert (tmp_path / "into" / "a").read_text() == "a"

    assert (
        run_cli("-p", "-t", tmp_path / "new", tmp_path / "into" / "a").returncode == 0
    )
    assert (tmp_path / "new" / "a").read_text() == "a"


@pytest.mark.spec("OPER-02", "OPER-04")
def test_parents_creates_the_target_directory_of_several_sources(tmp_path):
    for name in ("a", "b"):
        (tmp_path / name).write_text(name)

    result = run_cli("-p", "-t", tmp_path / "new", tmp_path / "a", tmp_path / "b")

    assert result.returncode == 0, result.stderr
    assert sorted(p.name for p in (tmp_path / "new").iterdir()) == ["a", "b"]


@pytest.mark.spec("EXIT-04")
@pytest.mark.parametrize("signum", [signal.SIGINT, signal.SIGTERM])
def test_a_signal_becomes_interrupted_and_handlers_are_restored(signum):
    before = signal.getsignal(signum)

    with pytest.raises(cli.Interrupted) as interrupted:
        with cli.interruptible():
            signal.raise_signal(signum)

    assert interrupted.value.signum == signum
    assert str(interrupted.value) == signal.Signals(signum).name
    assert signal.getsignal(signum) is before


@pytest.mark.spec("OUT-02")
@pytest.mark.parametrize(
    "same_fs, action, summary",
    [
        (True, "✓ Moved: ", "Moved 1 entries, renamed in place, 0 hardlink groups"),
        (False, "✓ Created: ", "Moved 1 entries, 1 B copied, 0 hardlink groups"),
    ],
)
def test_actions_are_printed_only_with_v(cross_fs, same_fs, action, summary):
    src_base, dst_base = cross_fs
    base = src_base if same_fs else dst_base
    for name in ("one", "two"):
        (src_base / name).mkdir()
        (src_base / name / "f").write_text("f")

    plain = run_cli(src_base / "one", base / "one-moved", "--no-progress")
    verbose = run_cli(src_base / "two", base / "two-moved", "-v")

    assert plain.returncode == verbose.returncode == 0
    assert plain.stdout == f"{summary}; 0 skipped, 0 failed\n"
    assert action in verbose.stdout
    assert "Operation completed successfully" in verbose.stdout


@pytest.mark.spec("OUT-02")
@pytest.mark.parametrize(
    "options, shown",
    [
        ((), True),
        (("--no-progress",), False),
        (("-i",), False),
        (("-v",), False),
        (("-q",), False),
        (("--json",), False),
    ],
)
def test_when_the_progress_bar_is_shown(cross_fs, options, shown):
    src_base, dst_base = cross_fs
    (src_base / "tree").mkdir()
    (src_base / "tree" / "f").write_text("f")

    result = run_cli(src_base / "tree", dst_base / "tree", *options)

    assert result.returncode == 0, result.stderr
    assert ("100% 1/1" in result.stdout) is shown


@pytest.mark.spec("OUT-02", "DRY-01")
def test_a_dry_run_says_so_before_anything_else(cross_fs):
    src_base, dst_base = cross_fs
    (src_base / "f").write_text("f")

    result = run_cli(src_base / "f", dst_base / "new" / "f", "-p", "--dry-run")

    assert result.returncode == 0, result.stderr
    first, summary = result.stdout.splitlines()
    assert re.fullmatch(
        r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2},\d{3} - "
        r"DRY RUN - Previewing actions only",
        first,
    )
    assert summary == (
        "Would move 1 entries, 1 B copied, 0 hardlink groups; 0 skipped, 0 failed"
    )


def _fail_on_start(monkeypatch, error):
    def file_mover(*args, **kwargs):
        raise error

    monkeypatch.setattr(cli, "FileMover", file_mover)


@pytest.mark.spec("EXIT-03", "OUT-04")
def test_a_move_that_cannot_start(tmp_path, monkeypatch):
    _fail_on_start(monkeypatch, RuntimeError("cannot start"))

    result = run_cli(tmp_path / "a", tmp_path / "b", "--dry-run", "--json")

    assert result.returncode == 1
    assert _errors(result.stderr) == ["Fatal error: cannot start", "Operation failed"]
    assert _json(result) == {
        "status": "error",
        "exit_code": 1,
        "source": str(tmp_path / "a"),
        "destination": str(tmp_path / "b"),
        "dry_run": True,
        **ZERO_COUNTS,
        "error": "cannot start",
    }


@pytest.mark.spec("EXIT-04", "OUT-04")
def test_an_interruption_before_the_move_starts(tmp_path, monkeypatch):
    _fail_on_start(monkeypatch, cli.Interrupted(signal.SIGINT))

    result = run_cli(tmp_path / "a", tmp_path / "b", "--dry-run", "--json")

    assert result.returncode == 130
    assert _errors(result.stderr) == [
        "Interrupted by SIGINT: stopping; nothing was lost"
    ]
    assert _json(result) == {
        "status": "interrupted",
        "exit_code": 130,
        "source": str(tmp_path / "a"),
        "destination": str(tmp_path / "b"),
        "dry_run": True,
        **ZERO_COUNTS,
        "error": None,
    }


def _interrupt_first_move(monkeypatch):
    started = []

    def move(mover):
        started.append(mover.source_path)
        raise cli.Interrupted(signal.SIGTERM)

    monkeypatch.setattr(cli.FileMover, "move", move)
    return started


@pytest.mark.spec("EXIT-04", "OUT-04")
def test_an_interrupted_move_keeps_its_report(tmp_path, monkeypatch):
    (tmp_path / "a").write_text("a")
    _interrupt_first_move(monkeypatch)

    result = run_cli(tmp_path / "a", tmp_path / "b", "--json")

    assert result.returncode == 143
    assert _errors(result.stderr) == [
        "Interrupted by SIGTERM: stopping; nothing was lost"
    ]
    document = _json(result)
    assert (document["status"], document["destination"]) == (
        "interrupted",
        str(tmp_path / "b"),
    )


# --- several sources (OPER-02) -----------------------------------------------


@pytest.mark.spec("EXIT-04", "OUT-04")
def test_no_source_is_started_after_an_interruption(tmp_path, monkeypatch):
    for name in ("a", "b"):
        (tmp_path / name).write_text(name)
    (tmp_path / "d").mkdir()
    started = _interrupt_first_move(monkeypatch)

    result = run_cli(tmp_path / "a", tmp_path / "b", tmp_path / "d", "--json")

    assert result.returncode == 143
    assert started == [tmp_path / "a"]
    document = _json(result)
    assert (document["status"], document["source"]) == ("interrupted", None)
    assert document["destination"] == str(tmp_path / "d")
    assert [move["source"] for move in document["moves"]] == [str(tmp_path / "a")]


@pytest.mark.spec("OUT-04")
def test_the_json_document_of_several_sources(tmp_path):
    for name in ("a", "b"):
        (tmp_path / name).write_text(name)
    (tmp_path / "d").mkdir()

    result = run_cli(tmp_path / "a", tmp_path / "b", tmp_path / "d", "--json")

    assert result.returncode == 0, result.stderr
    document = _json(result)
    moves = document.pop("moves")
    assert document == {
        "status": "ok",
        "exit_code": 0,
        "source": None,
        "destination": str(tmp_path / "d"),
        "dry_run": False,
        **ZERO_COUNTS,
        "method": "rename",
        "entries_moved": 2,
        "error": None,
    }
    assert [(m["source"], m["destination"]) for m in moves] == [
        (str(tmp_path / "a"), str(tmp_path / "d" / "a")),
        (str(tmp_path / "b"), str(tmp_path / "d" / "b")),
    ]


# --- -i (CONFL-07) ------------------------------------------------------------


@pytest.mark.spec("CONFL-07")
@pytest.mark.parametrize(
    "answer, echo, replaced",
    [("", "\n", False), ("n\n", "", False), ("y\n", "", True), ("YES\n", "", True)],
)
def test_the_question_and_its_answers(tmp_path, answer, echo, replaced):
    (tmp_path / "a").write_text("new")
    (tmp_path / "b").write_text("old")

    result = run_cli(tmp_path / "a", tmp_path / "b", "-i", "-q", stdin=answer)

    assert result.stderr == f"smv: overwrite '{tmp_path / 'b'}'? [y/N] {echo}"
    assert (tmp_path / "b").read_text() == ("new" if replaced else "old")


@pytest.mark.spec("OUT-04", "EXIT-01")
@pytest.mark.parametrize(
    "argv",
    [
        ("-f", "-i", "a", "b"),
        ("--debug", "a", "b"),
        (),
        ("--outside-links=maybe", "a", "b"),
    ],
    ids=["exclusive", "debug", "no-path", "bad-value"],
)
def test_a_usage_error_still_prints_one_json_document(argv):
    result = run_cli("--json", *argv)

    document = _json(result)
    assert result.returncode == 1
    assert document["status"] == "error" and document["exit_code"] == 1
    assert document["error"] and document["error"] in result.stderr


@pytest.mark.spec("OUT-04")
@pytest.mark.parametrize(
    "argv, printed",
    [
        (("--jso", "--bogus", "a", "b"), True),  # an abbreviation argparse takes
        (("-S", "--json", "--bogus", "a"), False),  # the value of -S
        (("--bogus", "--", "--json"), False),  # an operand
    ],
    ids=["abbreviated", "option-value", "operand"],
)
def test_json_on_a_usage_error_follows_the_parser(argv, printed):
    result = run_cli(*argv)

    assert result.returncode == 1
    assert bool(result.stdout.strip()) is printed
