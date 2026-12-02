"""A path that cannot be looked up is an error, not a missing path, on every
Python version (pathlib stopped raising for it in 3.14)."""

import errno
import os

import pytest
from cli_runner import run_cli

from smartmove.utils import paths

not_as_root = pytest.mark.skipif(
    os.geteuid() == 0, reason="root bypasses directory permissions"
)


def _stat_failing(monkeypatch, code):
    def stat(path, *args, **kwargs):
        raise OSError(code, os.strerror(code), str(path))

    monkeypatch.setattr(paths.os, "stat", stat)
    monkeypatch.setattr(paths.os, "lstat", stat)


CHECKS = [paths.exists, paths.is_dir, paths.lexists]


@pytest.mark.parametrize("check", CHECKS)
@pytest.mark.parametrize("code", [errno.EACCES, errno.EIO, errno.EPERM])
def test_a_failed_lookup_is_raised(tmp_path, monkeypatch, check, code):
    _stat_failing(monkeypatch, code)

    with pytest.raises(OSError) as raised:
        check(tmp_path / "x")

    assert raised.value.errno == code


@pytest.mark.parametrize("check", CHECKS)
@pytest.mark.parametrize(
    "code", [errno.ENOENT, errno.ENOTDIR, errno.EBADF, errno.ELOOP]
)
def test_a_missing_path_is_false(tmp_path, monkeypatch, check, code):
    _stat_failing(monkeypatch, code)

    assert check(tmp_path / "x") is False


def test_what_exists_and_what_is_a_directory(tmp_path):
    (tmp_path / "f").write_text("f")
    os.symlink(tmp_path, tmp_path / "to-dir")

    assert paths.exists(tmp_path) and paths.is_dir(tmp_path)
    assert paths.exists(tmp_path / "f") and not paths.is_dir(tmp_path / "f")
    assert paths.is_dir(tmp_path / "to-dir")  # followed, as pathlib does
    assert not paths.exists(tmp_path / "missing")
    assert not paths.exists(tmp_path / "f" / "below-a-file")
    assert not paths.exists("bad\0name") and not paths.is_dir("bad\0name")


@pytest.fixture
def shut(tmp_path):
    """s/f to move, r/ that cannot be searched"""
    (tmp_path / "s").mkdir()
    (tmp_path / "s" / "f").write_text("f")
    (tmp_path / "r").mkdir()
    os.chmod(tmp_path / "r", 0o444)
    yield tmp_path
    os.chmod(tmp_path / "r", 0o755)


@not_as_root
@pytest.mark.spec("OPER-04")
@pytest.mark.parametrize("parents", [(), ("-p",)])
def test_a_parent_that_cannot_be_searched_is_not_called_missing(shut, parents):
    result = run_cli(
        "--no-progress", *parents, shut / "s" / "f", shut / "r" / "a" / "f"
    )

    assert result.returncode == 1
    assert "Permission denied" in result.stderr
    assert "does not exist" not in result.stderr
    assert (shut / "s" / "f").read_text() == "f"


@not_as_root
@pytest.mark.spec("OPER-06")
def test_a_target_that_cannot_be_searched_is_not_called_missing(shut):
    (shut / "s" / "g").write_text("g")

    result = run_cli(
        "--no-progress", "-t", shut / "r" / "t", shut / "s" / "f", shut / "s" / "g"
    )

    assert result.returncode == 1
    assert "Permission denied" in result.stderr
    assert "does not exist" not in result.stderr
    assert sorted(os.listdir(shut / "s")) == ["f", "g"]


@not_as_root
@pytest.mark.spec("OPER-01")
def test_a_destination_that_cannot_be_looked_up_stops_the_move(shut):
    result = run_cli("--no-progress", shut / "s" / "f", shut / "r" / "f")

    assert result.returncode == 1
    assert "Permission denied" in result.stderr
    assert (shut / "s" / "f").read_text() == "f"


@not_as_root
@pytest.mark.spec("OPER-06")
def test_a_source_that_cannot_be_looked_up_is_not_called_missing(shut):
    result = run_cli("--no-progress", shut / "r" / "f", shut / "s" / "g")

    assert result.returncode == 1
    assert "Permission denied" in result.stderr
    assert "does not exist" not in result.stderr
    assert sorted(os.listdir(shut / "s")) == ["f"]


@not_as_root
@pytest.mark.spec("OPER-06", "OPER-07")
def test_only_the_source_that_cannot_be_looked_up_fails(shut):
    (shut / "t").mkdir()

    result = run_cli("--no-progress", shut / "s" / "f", shut / "r" / "x", shut / "t")

    assert result.returncode == 1
    assert "Permission denied" in result.stderr
    assert "does not exist" not in result.stderr
    assert (shut / "t" / "f").read_text() == "f"


@not_as_root
@pytest.mark.spec("OPER-06")
def test_a_source_that_cannot_be_looked_up_does_not_hide_later_checks(shut):
    (shut / "a").mkdir()
    (shut / "a" / "f").write_text("f")
    (shut / "d" / "t").mkdir(parents=True)

    result = run_cli(
        "--no-progress",
        shut / "r" / "x",
        shut / "a" / "f",
        shut / "d",
        shut / "d" / "t",
    )

    assert result.returncode == 1
    assert "Cannot move a directory into itself" in result.stderr
    assert (shut / "a" / "f").read_text() == "f"
