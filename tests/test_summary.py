"""End-of-run summary and --json output, on real filesystems."""

import json
import os
import subprocess
import sys

import pytest
from cli_runner import run_cli


def _tree(src):
    (src / "sub").mkdir(parents=True)
    (src / "a.txt").write_bytes(b"a" * 100)
    (src / "sub" / "b.txt").write_bytes(b"b" * 50)
    os.link(src / "a.txt", src / "sub" / "a_link.txt")
    os.symlink("a.txt", src / "sym")


@pytest.mark.spec("OUT-04", "EXIT-01")
def test_json_reports_a_successful_cross_filesystem_move(cross_fs):
    src_base, dst_base = cross_fs
    src = src_base / "tree"
    _tree(src)

    result = run_cli(src, dst_base / "tree", "--json")

    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout)  # stdout holds only the JSON document
    assert report["status"] == "ok"
    assert report["exit_code"] == 0
    assert report["dry_run"] is False
    assert report["method"] == "copy"
    assert report["entries_moved"] == 4  # a.txt, a_link.txt, b.txt, sym
    assert report["bytes_copied"] == 150  # hardlinked data counted once
    assert report["hardlink_groups"] == 1
    assert report["directories_created"] == 2
    assert report["skipped"] == [] and report["failed"] == []
    assert report["source"] == str(src)
    assert report["destination"] == str(dst_base / "tree")


@pytest.mark.spec("OUT-04", "EXIT-02")
def test_json_lists_skipped_conflicts(cross_fs):
    src_base, dst_base = cross_fs
    src = src_base / "tree"
    _tree(src)
    (dst_base / "tree").mkdir()
    (dst_base / "tree" / "sub").mkdir()
    (dst_base / "tree" / "sub" / "b.txt").write_text("old")

    result = run_cli(src, dst_base, "--json")

    assert result.returncode == 2
    report = json.loads(result.stdout)
    assert report["status"] == "partial"
    assert report["exit_code"] == 2
    assert report["skipped"] == [
        {
            "path": str(dst_base / "tree" / "sub" / "b.txt"),
            "reason": "Destination exists",
        }
    ]
    assert report["entries_moved"] == 3


@pytest.mark.spec("OUT-04", "DRY-01")
def test_json_dry_run_counts_planned_work_and_touches_nothing(cross_fs):
    src_base, dst_base = cross_fs
    src = src_base / "tree"
    _tree(src)

    result = run_cli(src, dst_base / "tree", "--json", "--dry-run")

    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout)
    assert report["dry_run"] is True
    assert report["entries_moved"] == 4
    assert not (dst_base / "tree").exists()
    assert (src / "a.txt").exists()


@pytest.mark.spec("OUT-04", "METHOD-01")
def test_json_same_filesystem_rename(tmp_path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "f").write_text("x")

    result = run_cli(tmp_path / "src", tmp_path / "dst", "--json")

    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout)
    assert report["method"] == "rename"
    assert report["status"] == "ok"


@pytest.mark.spec("OUT-04", "EXIT-03")
def test_json_fatal_error_is_still_json(tmp_path):
    result = run_cli(tmp_path / "missing", tmp_path / "dst", "--json")

    assert result.returncode == 1
    report = json.loads(result.stdout)
    assert report["status"] == "error"
    assert "does not exist" in report["error"]


@pytest.mark.spec("OUT-03")
def test_human_summary_line(cross_fs):
    src_base, dst_base = cross_fs
    src = src_base / "tree"
    _tree(src)

    result = run_cli(src, dst_base / "tree", "--no-progress")

    assert result.returncode == 0, result.stderr
    last = result.stdout.strip().splitlines()[-1]
    assert "Moved 4 entries" in last
    assert "1 hardlink group" in last
    assert "0 skipped, 0 failed" in last


@pytest.mark.spec("OUT-02")
def test_quiet_prints_nothing_on_success(cross_fs):
    src_base, dst_base = cross_fs
    src = src_base / "tree"
    _tree(src)

    result = run_cli(src, dst_base / "tree", "-q")

    assert result.returncode == 0
    assert result.stdout == ""


@pytest.mark.spec("OUT-04", "EXIT-01")
def test_python_m_smartmove_runs_as_a_command(cross_fs):
    """The other tests call the CLI in-process; this one runs the command"""
    src_base, dst_base = cross_fs
    (src_base / "f").write_text("x")

    result = subprocess.run(
        [sys.executable, "-m", "smartmove", "--json", src_base / "f", dst_base / "f"],
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["entries_moved"] == 1
    assert (dst_base / "f").read_text() == "x" and not (src_base / "f").exists()
