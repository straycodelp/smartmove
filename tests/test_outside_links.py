"""
Outside links (LINK-04/05) and removed scan options (REMOVED-01/02).

Non-root tests use the default --outside-links=leave: in "move" mode outside
links go under the root of the destination filesystem, which without loop
devices would be "/" (the root-only tests in test_e2e_safety.py cover it).
"""

import json
import logging
import os
import subprocess
import sys

import pytest
from fs_spies import FindSpy

from smartmove.core import FileMover


def run_cli(*args):
    return subprocess.run(
        [sys.executable, "-m", "smartmove", *map(str, args)],
        capture_output=True,
        text=True,
        timeout=60,
    )


def _tree_with_outside_link(src_base):
    src = src_base / "tree"
    (src / "sub").mkdir(parents=True)
    (src / "a").write_text("shared")
    os.link(src / "a", src / "sub" / "a2")  # inside link
    os.link(src / "a", src_base / "outside")  # outside link
    (src / "plain").write_text("plain")
    return src


@pytest.mark.spec("LINK-04", "ENV-02")
def test_default_leaves_outside_links_and_reports_them(cross_fs, monkeypatch, caplog):
    src_base, dst_base = cross_fs
    src = _tree_with_outside_link(src_base)
    spy = FindSpy(monkeypatch)

    mover = FileMover(src, dst_base / "tree", show_progress=False)
    with caplog.at_level(logging.WARNING):
        ok = mover.move()

    assert ok is True and mover.report.exit_code == 0
    assert spy.calls == [], "leave mode never scans the filesystem"
    dest = dst_base / "tree"
    assert (dest / "a").read_text() == "shared"
    assert (dest / "a").stat().st_ino == (dest / "sub" / "a2").stat().st_ino
    assert (dest / "a").stat().st_nlink == 2, "inside links stay linked"
    assert (src_base / "outside").read_text() == "shared", "outside link untouched"
    assert (src_base / "outside").stat().st_nlink == 1
    assert not src.exists()
    assert [p.name for p in mover.report.outside_links] == ["a"]
    assert any("--outside-links=move" in r.getMessage() for r in caplog.records)


@pytest.mark.spec("LINK-04", "OUT-04")
def test_json_lists_outside_links(cross_fs):
    src_base, dst_base = cross_fs
    src = _tree_with_outside_link(src_base)

    result = run_cli(src, dst_base / "tree", "--json")

    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout)
    assert report["outside_links"] == [str(src / "a")]


@pytest.mark.spec("LINK-04", "LINK-03")
def test_same_filesystem_reports_nothing(tmp_path):
    src = _tree_with_outside_link(tmp_path / "base")

    mover = FileMover(src, tmp_path / "dst", show_progress=False)

    assert mover.move() is True
    assert mover.report.outside_links == []
    assert (tmp_path / "dst" / "a").stat().st_nlink == 3, "rename keeps the link"


@pytest.mark.spec("LINK-06", "LINK-04")
def test_links_in_another_source_go_with_it_without_scanning(cross_fs, monkeypatch):
    src_base, dst_base = cross_fs
    (src_base / "A").mkdir()
    (src_base / "B").mkdir()
    (src_base / "A" / "f").write_text("shared")
    os.link(src_base / "A" / "f", src_base / "B" / "g")
    spy = FindSpy(monkeypatch)
    from smartmove import cli

    parser = cli.build_parser()
    args = parser.parse_args(
        ["-q", str(src_base / "A"), str(src_base / "B"), str(dst_base)]
    )
    report, _ = cli.run_all(args)

    assert report.exit_code == 0, report.failed
    assert spy.calls == []
    assert (dst_base / "A" / "f").stat().st_ino == (dst_base / "B" / "g").stat().st_ino
    assert report.outside_links == []


@pytest.mark.spec("REMOVED-01", "REMOVED-02", "EXIT-03")
@pytest.mark.parametrize(
    "option", ["--comprehensive", "--source-scope", "--no-hardlink-scan"]
)
def test_removed_options_are_usage_errors(tmp_path, option):
    (tmp_path / "f").write_text("x")

    result = run_cli(option, tmp_path / "f", tmp_path / "g")

    assert result.returncode == 1
    assert "removed" in result.stderr and "--outside-links" in result.stderr
    assert (tmp_path / "f").exists() and not (tmp_path / "g").exists()


@pytest.mark.spec("EXIT-03")
def test_invalid_outside_links_value_is_a_usage_error(tmp_path):
    (tmp_path / "f").write_text("x")

    result = run_cli("--outside-links=copy", tmp_path / "f", tmp_path / "g")

    assert result.returncode == 1
    assert (tmp_path / "f").exists()
