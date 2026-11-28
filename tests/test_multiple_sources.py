"""
Several sources, -t/--target-directory and -T/--no-target-directory (real CLI).
"""

import json
import os
import subprocess
import sys

import pytest


def run_cli(*args):
    return subprocess.run(
        [sys.executable, "-m", "smartmove", *map(str, args)],
        capture_output=True,
        text=True,
        timeout=60,
    )


def _sources(base):
    (base / "one").mkdir()
    (base / "one" / "f1").write_text("1")
    (base / "two.txt").write_text("2")
    return base / "one", base / "two.txt"


@pytest.mark.spec("OPER-02", "OUT-04")
def test_several_sources_into_a_directory(cross_fs):
    src_base, dst_base = cross_fs
    one, two = _sources(src_base)

    result = run_cli(one, two, dst_base, "--json")

    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout)
    assert report["status"] == "ok"
    assert len(report["moves"]) == 2
    assert report["entries_moved"] == 2
    assert (dst_base / "one" / "f1").read_text() == "1"
    assert (dst_base / "two.txt").read_text() == "2"
    assert not one.exists() and not two.exists()


@pytest.mark.spec("OPER-02")
def test_target_directory_option(cross_fs):
    src_base, dst_base = cross_fs
    one, two = _sources(src_base)

    result = run_cli("-t", dst_base, one, two, "--no-progress")

    assert result.returncode == 0, result.stderr
    assert (dst_base / "one" / "f1").exists() and (dst_base / "two.txt").exists()


@pytest.mark.spec("OPER-06")
def test_missing_target_directory_touches_nothing(cross_fs):
    src_base, dst_base = cross_fs
    one, two = _sources(src_base)

    result = run_cli(one, two, dst_base / "missing")

    assert result.returncode == 1
    assert "not a directory" in result.stderr or "does not exist" in result.stderr
    assert one.exists() and two.exists()


@pytest.mark.spec("OPER-04")
def test_parents_option_creates_the_target_directory(cross_fs):
    src_base, dst_base = cross_fs
    one, two = _sources(src_base)

    result = run_cli("-p", "-t", dst_base / "new" / "dir", one, two, "-q")

    assert result.returncode == 0, result.stderr
    assert (dst_base / "new" / "dir" / "two.txt").read_text() == "2"


@pytest.mark.spec("OPER-06")
def test_target_that_is_a_file_touches_nothing(cross_fs):
    src_base, dst_base = cross_fs
    one, two = _sources(src_base)
    (dst_base / "file").write_text("x")

    result = run_cli(one, two, dst_base / "file")

    assert result.returncode == 1
    assert one.exists() and two.exists()
    assert (dst_base / "file").read_text() == "x"


@pytest.mark.spec("OPER-06", "OPER-07", "EXIT-03")
def test_one_missing_source_does_not_stop_the_others(cross_fs):
    src_base, dst_base = cross_fs
    one, two = _sources(src_base)

    result = run_cli(one, src_base / "ghost", two, dst_base, "--json")

    assert result.returncode == 1
    report = json.loads(result.stdout)
    assert report["status"] == "failed"
    assert [m["status"] for m in report["moves"]] == ["ok", "error", "ok"]
    assert (dst_base / "two.txt").exists() and (dst_base / "one").exists()


@pytest.mark.spec("OPER-07", "EXIT-02")
def test_conflict_in_one_source_gives_exit_2(cross_fs):
    src_base, dst_base = cross_fs
    one, two = _sources(src_base)
    (dst_base / "two.txt").write_text("existing")

    result = run_cli(one, two, dst_base, "-q")

    assert result.returncode == 2
    assert (dst_base / "two.txt").read_text() == "existing"
    assert (dst_base / "one" / "f1").exists()


@pytest.mark.spec("OPER-06")
def test_duplicate_sources_are_rejected_before_anything_moves(cross_fs):
    src_base, dst_base = cross_fs
    one, two = _sources(src_base)

    result = run_cli(one, two, one, dst_base)

    assert result.returncode == 1
    assert "more than once" in result.stderr
    assert one.exists() and two.exists()


@pytest.mark.spec("OPER-06")
def test_directory_into_itself_is_rejected(tmp_path):
    (tmp_path / "a" / "b").mkdir(parents=True)
    (tmp_path / "a" / "f").write_text("x")

    result = run_cli(tmp_path / "a", tmp_path / "a" / "b")

    assert result.returncode == 1
    assert "into itself" in result.stderr
    assert (tmp_path / "a" / "f").read_text() == "x"


@pytest.mark.spec("OPER-06")
def test_same_file_is_rejected(tmp_path):
    (tmp_path / "f").write_text("x")
    os.link(tmp_path / "f", tmp_path / "g")

    result = run_cli(tmp_path / "f", tmp_path / "g")

    assert result.returncode == 1
    assert "same file" in result.stderr
    assert (tmp_path / "f").exists() and (tmp_path / "g").exists()


@pytest.mark.spec("OPER-03")
def test_no_target_directory_merges_into_the_destination_itself(cross_fs):
    src_base, dst_base = cross_fs
    (src_base / "photos").mkdir()
    (src_base / "photos" / "new.jpg").write_text("new")
    (dst_base / "photos").mkdir()
    (dst_base / "photos" / "old.jpg").write_text("old")

    result = run_cli("-T", src_base / "photos", dst_base / "photos", "-q")

    assert result.returncode == 0, result.stderr
    assert (dst_base / "photos" / "new.jpg").read_text() == "new"
    assert not (dst_base / "photos" / "photos").exists()


@pytest.mark.spec("OPER-03")
def test_no_target_directory_with_several_sources_is_an_error(cross_fs):
    src_base, dst_base = cross_fs
    one, two = _sources(src_base)

    result = run_cli("-T", one, two, dst_base)

    assert result.returncode != 0
    assert one.exists() and two.exists()


@pytest.mark.spec("OUT-04")
def test_single_source_json_shape_is_unchanged(cross_fs):
    src_base, dst_base = cross_fs
    _one, two = _sources(src_base)

    report = json.loads(run_cli(two, dst_base / "two.txt", "--json").stdout)

    assert "moves" not in report
    assert report["source"] == str(two)


@pytest.mark.spec("OPER-06")
def test_source_inside_another_source_is_rejected(cross_fs):
    src_base, dst_base = cross_fs
    one, _two = _sources(src_base)

    result = run_cli(one, one / "f1", dst_base)

    assert result.returncode == 1
    assert "inside" in result.stderr
    assert (one / "f1").read_text() == "1"
