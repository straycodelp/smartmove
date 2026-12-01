"""Privilege bits, printing, signals and clashing links."""

import io
import json
import os
import signal
import stat
import sys

import pytest
from cli_runner import run_cli

from smartmove import cli
from smartmove.core import transfer

SPECIAL_BITS = stat.S_ISUID | stat.S_ISGID


def _deny_chown(monkeypatch):
    def deny(path, uid, gid):
        raise PermissionError(1, "Operation not permitted", str(path))

    monkeypatch.setattr(transfer.os, "lchown", deny)


@pytest.mark.spec("META-04", "SAFE-06")
@pytest.mark.parametrize("options", [(), ("--verify",)])
@pytest.mark.parametrize("owned", [True, False])
def test_setuid_and_setgid_only_survive_with_the_owner(
    cross_fs, monkeypatch, options, owned
):
    src, dst = cross_fs
    (src / "f").write_text("x")
    os.chmod(src / "f", 0o6755)
    if not owned:
        _deny_chown(monkeypatch)

    result = run_cli(*options, src / "f", dst / "f")

    assert result.returncode == 0, result.stderr
    mode = stat.S_IMODE((dst / "f").stat().st_mode)
    assert mode == (0o6755 if owned else 0o755)


@pytest.mark.spec("ENTRY-06", "OUT-02")
@pytest.mark.parametrize("same_fs", [False, True])
@pytest.mark.parametrize("dry", [(), ("--dry-run",)])
def test_v_prints_a_name_the_output_cannot_encode(cross_fs, monkeypatch, same_fs, dry):
    src, dst = cross_fs
    name = os.fsdecode(b"a\xff")
    (src / "tree").mkdir()
    (src / "tree" / name).write_text("x")
    out = io.TextIOWrapper(io.BytesIO(), encoding="utf-8", errors="strict")
    monkeypatch.setattr(sys, "stdout", out)
    parser = cli.build_parser()
    target = (src if same_fs else dst) / "moved"
    target.mkdir()  # merged, so every entry is named
    args = parser.parse_args(["-v", "-T", *dry, str(src / "tree"), str(target)])

    report, _ = cli.run_all(args)
    out.flush()

    assert report.exit_code == 0
    assert b"a\\udcff" in out.buffer.getvalue()


@pytest.mark.spec("EXIT-04")
def test_sighup_interrupts_like_sigterm():
    before = signal.signal(signal.SIGHUP, signal.SIG_DFL)
    try:
        with pytest.raises(cli.Interrupted) as interrupted:
            with cli.interruptible():
                signal.raise_signal(signal.SIGHUP)
        assert interrupted.value.signum == signal.SIGHUP
        assert signal.getsignal(signal.SIGHUP) == signal.SIG_DFL
    finally:
        signal.signal(signal.SIGHUP, before)


@pytest.mark.spec("EXIT-04")
def test_an_ignored_sighup_stays_ignored():
    """nohup smv ... goes on when the terminal closes"""
    before = signal.signal(signal.SIGHUP, signal.SIG_IGN)
    try:
        with cli.interruptible():
            signal.raise_signal(signal.SIGHUP)
            assert signal.getsignal(signal.SIGHUP) == signal.SIG_IGN
    finally:
        signal.signal(signal.SIGHUP, before)


@pytest.mark.spec("LINK-02", "CONFL-09")
@pytest.mark.parametrize("dry", [(), ("--dry-run",)])
def test_two_links_that_would_get_one_name_are_not_merged(cross_fs, dry):
    src, dst = cross_fs
    (src / "x").mkdir()
    (src / "y").mkdir()
    (src / "x" / "f").write_text("linked")
    os.link(src / "x" / "f", src / "y" / "f")
    (dst / "f").write_text("old")

    result = run_cli("-f", *dry, src / "x" / "f", src / "y" / "f", dst)

    assert result.returncode == 2
    assert "Two links would get the same name" in result.stderr
    assert (src / "x" / "f").exists() and (src / "y" / "f").exists()
    assert (dst / "f").read_text() == "old"


@pytest.mark.spec("META-04")
@pytest.mark.parametrize("owned", [True, False])
def test_a_fifo_keeps_setuid_only_with_its_owner(cross_fs, monkeypatch, owned):
    src, dst = cross_fs
    os.mkfifo(src / "pipe")
    os.chmod(src / "pipe", 0o6750)
    if not owned:
        _deny_chown(monkeypatch)

    result = run_cli(src / "pipe", dst / "pipe")

    assert result.returncode == 0, result.stderr
    mode = stat.S_IMODE(os.lstat(dst / "pipe").st_mode)
    assert mode == (0o6750 if owned else 0o750)


@pytest.mark.spec("LINK-02", "CONFL-09")
def test_the_clashing_name_is_reported(cross_fs):
    src, dst = cross_fs
    (src / "x").mkdir()
    (src / "y").mkdir()
    (src / "x" / "f").write_text("linked")
    os.link(src / "x" / "f", src / "y" / "f")

    result = run_cli("--json", src / "x" / "f", src / "y" / "f", dst)

    assert json.loads(result.stdout)["moves"][0]["skipped"] == [
        {"path": str(dst / "f"), "reason": "Two links would get the same name"}
    ]


@pytest.mark.spec("SAFE-03")
def test_a_failed_flush_names_the_directory(cross_fs, monkeypatch):
    src, dst = cross_fs
    (src / "f").write_text("x")
    monkeypatch.setattr(transfer, "_libc_syncfs", lambda fd: -1)

    result = run_cli(src / "f", dst / "f")

    assert result.returncode == 1
    assert f"'{dst}'" in result.stderr
    assert (src / "f").exists()
