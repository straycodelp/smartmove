"""Operands that must be read as the kernel reads them, or refused before
anything is touched."""

import os
import subprocess

import pytest
from cli_runner import run_cli

from smartmove.core.filesystem import normalize_path


def _snapshot(*roots):
    return {
        str(p): None if p.is_dir() else p.read_text()
        for root in roots
        for p in sorted(root.rglob("*"))
        if not p.is_symlink()
    }


@pytest.fixture
def trees(cross_fs):
    src, dst = cross_fs
    (src / "proj" / "sub").mkdir(parents=True)
    (src / "proj" / "notes").write_text("mine")
    (dst / "outer" / "dest").mkdir(parents=True)
    (dst / "outer" / "notes").write_text("someone else's")
    (dst / "outer" / "dest" / "notes").write_text("someone else's")
    return src, dst


@pytest.mark.spec("OPER-06", "SAFE-08")
@pytest.mark.parametrize(
    "source", [".", "..", "./", "../", "sub/..", "sub/.", "sub/../.", "/", "//"]
)
def test_a_source_without_a_name_of_its_own_is_refused(trees, monkeypatch, source):
    src, dst = trees
    monkeypatch.chdir(src / "proj")
    before = _snapshot(src, dst)

    result = run_cli("-f", source, dst / "outer" / "dest")

    assert result.returncode == 1
    assert f"'{source}' cannot be moved: name it from its parent" in result.stderr
    assert _snapshot(src, dst) == before


@pytest.mark.spec("OPER-01", "SAFE-08")
def test_dot_dot_after_a_symlink_names_what_the_kernel_names(cross_fs, monkeypatch):
    src, dst = cross_fs
    (src / "real" / "inner").mkdir(parents=True)
    (src / "work").mkdir()
    os.symlink(src / "real" / "inner", src / "work" / "link")
    (src / "real" / "data").write_text("named")
    (src / "work" / "data").write_text("unrelated")
    monkeypatch.chdir(src / "work")

    result = run_cli("link/../data", dst / "out")

    assert result.returncode == 0, result.stderr
    assert (dst / "out").read_text() == "named"
    assert not (src / "real" / "data").exists()
    assert (src / "work" / "data").read_text() == "unrelated"


@pytest.mark.spec("OPER-01", "SAFE-08")
def test_dot_dot_after_a_symlink_in_the_destination(cross_fs, monkeypatch):
    src, dst = cross_fs
    (dst / "real" / "inner").mkdir(parents=True)
    (dst / "work").mkdir()
    os.symlink(dst / "real" / "inner", dst / "work" / "link")
    (src / "f").write_text("f")
    monkeypatch.chdir(dst / "work")

    result = run_cli(src / "f", "link/../g")

    assert result.returncode == 0, result.stderr
    assert (dst / "real" / "g").read_text() == "f"
    assert not (dst / "work" / "g").exists()


@pytest.mark.spec("OPER-06", "OPER-02", "SAFE-06")
@pytest.mark.parametrize("same_fs", [False, True])
@pytest.mark.parametrize("option", ["-f", "-u"])
def test_a_later_source_that_is_its_own_destination_refuses_the_run(
    cross_fs, same_fs, option
):
    src, dst = cross_fs
    base = src if same_fs else dst
    (src / "in").mkdir()
    (base / "keep").mkdir()
    (base / "keep" / "f").write_text("only copy")
    (src / "in" / "f").write_text("new")
    os.utime(base / "keep" / "f", (1_000_000_000, 1_000_000_000))

    result = run_cli(option, src / "in" / "f", base / "keep" / "f", base / "keep")

    assert result.returncode == 1
    assert "are the same file" in result.stderr
    assert (base / "keep" / "f").read_text() == "only copy"
    assert (src / "in" / "f").read_text() == "new"


@pytest.mark.spec("OPER-06", "OPER-02", "SAFE-06")
def test_a_later_directory_that_would_move_into_itself_refuses_the_run(cross_fs):
    src, dst = cross_fs
    for base, content in ((src / "new", "new"), (dst / "lib", "original")):
        (base / "photos").mkdir(parents=True)
        (base / "photos" / "a").write_text(content)

    result = run_cli("-f", src / "new" / "photos", dst / "lib" / "photos", dst / "lib")

    assert result.returncode == 1
    assert "into itself" in result.stderr
    assert (dst / "lib" / "photos" / "a").read_text() == "original"
    assert (src / "new" / "photos" / "a").read_text() == "new"


@pytest.mark.spec("OPER-06")
@pytest.mark.skipif(os.geteuid() != 0, reason="bind mounts need root")
def test_a_directory_reaching_itself_through_a_bind_mount_is_refused(tmp_path):
    (tmp_path / "fs" / "d" / "sub").mkdir(parents=True)
    (tmp_path / "fs" / "d" / "f").write_text("f")
    (tmp_path / "view").mkdir()
    subprocess.run(
        ["mount", "--bind", str(tmp_path / "fs"), str(tmp_path / "view")], check=True
    )
    try:
        result = run_cli(tmp_path / "fs" / "d", f"{tmp_path}/view/d/sub/")
        assert result.returncode == 1
        assert "into itself" in result.stderr
        assert sorted(os.listdir(tmp_path / "fs" / "d" / "sub")) == []
    finally:
        subprocess.run(["umount", str(tmp_path / "view")], check=True)


@pytest.mark.spec("OPER-01", "OPER-06")
@pytest.mark.parametrize("name", ["X", "boxX", "dir.", "..."])
def test_a_name_with_a_trailing_slash_is_an_ordinary_source(
    cross_fs, monkeypatch, name
):
    src, dst = cross_fs
    (src / name).mkdir()
    (src / name / "f").write_text("f")
    monkeypatch.chdir(src)

    result = run_cli(f"{name}/", dst / "moved")

    assert result.returncode == 0, result.stderr
    assert (dst / "moved" / "f").read_text() == "f"


@pytest.mark.spec("OPER-03")
def test_t_merges_a_subdirectory_into_its_parent(tmp_path):
    (tmp_path / "d" / "sub").mkdir(parents=True)
    (tmp_path / "d" / "sub" / "f").write_text("f")

    result = run_cli("-T", tmp_path / "d" / "sub", tmp_path / "d")

    assert result.returncode == 0, result.stderr
    assert (tmp_path / "d" / "f").read_text() == "f"


@pytest.mark.spec("OPER-06", "SAFE-06")
def test_a_missing_source_does_not_stop_the_checks_of_the_next(cross_fs):
    src, dst = cross_fs
    (src / "in").mkdir()
    (src / "in" / "f").write_text("new")
    (dst / "keep").write_text("only copy")
    (dst / "dir").mkdir()
    (dst / "dir" / "keep").write_text("old")

    result = run_cli(
        "-f", src / "in" / "f", src / "missing", dst / "dir" / "keep", dst / "dir"
    )

    assert result.returncode == 1
    assert "are the same file" in result.stderr
    assert (src / "in" / "f").exists()


@pytest.mark.spec("OPER-01")
def test_normalize_path_applies_dot_dot_after_symlinks(tmp_path):
    (tmp_path / "real" / "inner").mkdir(parents=True)
    (tmp_path / "work").mkdir()
    os.symlink(tmp_path / "real" / "inner", tmp_path / "work" / "link")
    real = tmp_path.resolve() / "real"

    assert normalize_path(tmp_path / "work" / "link" / "..") == real
    assert normalize_path(tmp_path / "work" / "link" / ".." / "x") == real / "x"
