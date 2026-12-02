"""Trees deeper than PATH_MAX: what cannot be reached fails alone (ENTRY-04)."""

import json
import os
import shutil

import pytest
from cli_runner import run_cli

LEVELS = 260  # 260 * 20 characters > PATH_MAX (4096)


def _build_deep(root):
    """root/d000.../d001.../...: one leaf file per level, built through
    directory descriptors"""
    root.mkdir()
    (root / "top").write_text("top")
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        for level in range(LEVELS):
            name = f"d{level:018d}"
            os.mkdir(name, dir_fd=fd)
            child = os.open(name, os.O_RDONLY | os.O_DIRECTORY, dir_fd=fd)
            os.close(fd)
            fd = child
            leaf = os.open(f"leaf{level}", os.O_WRONLY | os.O_CREAT, 0o644, dir_fd=fd)
            os.write(leaf, f"LEAF{level}".encode())
            os.close(leaf)
    finally:
        os.close(fd)


def _contents(root):
    """Contents of every file under root, also beyond PATH_MAX"""
    found = []

    def walk(fd):
        for entry in os.scandir(fd):
            if entry.is_dir(follow_symlinks=False):
                child = os.open(entry.name, os.O_RDONLY | os.O_DIRECTORY, dir_fd=fd)
                try:
                    walk(child)
                finally:
                    os.close(child)
            elif entry.is_file(follow_symlinks=False):
                file = os.open(entry.name, os.O_RDONLY, dir_fd=fd)
                try:
                    found.append(os.read(file, 64).decode())
                finally:
                    os.close(file)

    if root.exists():
        top = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
        try:
            walk(top)
        finally:
            os.close(top)
    return sorted(found)


@pytest.fixture
def deep(cross_fs):
    src, dst = cross_fs
    _build_deep(src / "t")
    yield src / "t", dst / "out"
    for root in (src / "t", dst / "out"):
        shutil.rmtree(root, ignore_errors=True)


@pytest.mark.spec("ENTRY-04", "SAFE-06", "EXIT-03")
def test_a_tree_deeper_than_path_max_moves_what_it_can(deep):
    src, dst = deep
    before = _contents(src)

    result = run_cli("--no-progress", src, dst)

    assert "Fatal error" not in result.stderr
    assert result.returncode == 1
    assert sorted(_contents(src) + _contents(dst)) == before  # nothing lost
    assert "top" in _contents(dst) and "LEAF0" in _contents(dst)
    assert not [n for n in os.listdir(dst) if n.startswith(".smartmove")]


def _counts(*args):
    result = run_cli("--json", *args)
    document = json.loads(result.stdout)
    return result.returncode, {
        "entries_moved": document["entries_moved"],
        "skipped": len(document["skipped"]),
        "failed": len(document["failed"]),
        "directories_created": document["directories_created"],
    }


@pytest.mark.spec("ENTRY-04", "DRY-02")
def test_a_dry_run_of_a_too_deep_tree_reports_what_the_real_run_does(deep):
    src, dst = deep

    dry = _counts("--dry-run", src, dst)
    assert not dst.exists()
    real = _counts(src, dst)

    assert dry == real
    assert real[0] == 1 and real[1]["failed"] >= 1
