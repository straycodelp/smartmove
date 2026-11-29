"""Run `smv` in the test process, with the result of a subprocess.

In-process runs are fast and visible to coverage and mutation testing. Tests
that need a separate process (signals, a broken interpreter state) still use
subprocess.run.
"""

from __future__ import annotations

import io
import logging
import sys
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import dataclass
from unittest import mock

from smartmove import cli

LOG_FORMAT = "%(asctime)s - %(levelname)s - %(message)s"


@dataclass(frozen=True)
class CliResult:
    returncode: int
    stdout: str
    stderr: str


def _exit_status(code) -> int:
    if code is None:
        return 0
    if isinstance(code, int):
        return code
    return 1  # sys.exit("message") prints the message and exits 1


def run_cli(*args, stdin: str = "") -> CliResult:
    """smv ARGS with stdin; stdout and stderr (including log records) captured"""
    out, err = io.StringIO(), io.StringIO()
    root = logging.getLogger()
    handler = logging.StreamHandler(err)
    handler.setFormatter(logging.Formatter(LOG_FORMAT))
    saved_level = root.level
    root.addHandler(handler)
    argv = ["smv", *map(str, args)]
    try:
        with (
            mock.patch.object(sys, "argv", argv),
            mock.patch.object(sys, "stdin", io.StringIO(stdin)),
            redirect_stdout(out),
            redirect_stderr(err),
        ):
            try:
                cli.main()
                code = 0
            except SystemExit as e:
                if isinstance(e.code, str):
                    err.write(e.code + "\n")
                code = _exit_status(e.code)
    finally:
        root.removeHandler(handler)
        root.setLevel(saved_level)
    return CliResult(code, out.getvalue(), err.getvalue())
