"""
--verify: destinations are re-read from disk after the flush and compared
with a hash of the source computed while copying. Corruption is simulated
by really overwriting a byte of the destination file before the flush.
"""

import json
import os
import subprocess
import sys

import pytest

from smartmove.core import FileMover
from smartmove.core import filesystem as fs_module


def move(source, dest, **kwargs):
    mover = FileMover(source, dest, **{"show_progress": False, **kwargs})
    return mover.move(), mover.report


def _tree(src):
    (src / "sub").mkdir(parents=True)
    (src / "big.bin").write_bytes(os.urandom(3 * 1024 * 1024 + 17))
    (src / "sub" / "small.txt").write_text("small")
    os.link(src / "big.bin", src / "sub" / "big_link.bin")
    os.symlink("big.bin", src / "sym")


def _corrupt_before_flush(monkeypatch, dest_root, name):
    """Flip one byte of the destination file `name` right before syncfs"""
    real_sync = fs_module.sync_filesystem
    corrupted = []

    def corrupting_sync(directory):
        for root, _dirs, files in os.walk(dest_root):
            if name in files and not corrupted:
                path = os.path.join(root, name)
                with open(path, "r+b") as f:
                    first = f.read(1)
                    f.seek(0)
                    f.write(bytes([first[0] ^ 0xFF]))
                corrupted.append(path)
        return real_sync(directory)

    monkeypatch.setattr(fs_module, "sync_filesystem", corrupting_sync)
    return corrupted


@pytest.mark.spec("VERIFY-01")
def test_verify_success_reports_verified_files(cross_fs):
    src_base, dst_base = cross_fs
    src = src_base / "tree"
    _tree(src)
    original = (src / "big.bin").read_bytes()

    ok, report = move(src, dst_base / "tree", verify=True)

    assert ok is True
    assert report.verified_files == 2  # two inodes: big.bin (2 links), small.txt
    assert (dst_base / "tree" / "big.bin").read_bytes() == original
    assert not src.exists()


@pytest.mark.spec("VERIFY-01", "SAFE-05")
def test_corruption_is_detected_and_source_kept(cross_fs, monkeypatch):
    src_base, dst_base = cross_fs
    src = src_base / "tree"
    _tree(src)
    original = (src / "big.bin").read_bytes()
    corrupted = _corrupt_before_flush(monkeypatch, dst_base, "big.bin")

    ok, report = move(src, dst_base / "tree", verify=True)

    assert corrupted, "the test must actually corrupt the destination"
    assert ok is False
    assert (src / "big.bin").read_bytes() == original
    assert (src / "sub" / "big_link.bin").stat().st_nlink == 2
    assert not (dst_base / "tree" / "big.bin").exists(), "corrupt copy removed"
    assert not (dst_base / "tree" / "sub" / "big_link.bin").exists()
    assert (dst_base / "tree" / "sub" / "small.txt").read_text() == "small"
    assert any("verif" in reason.lower() for _, reason in report.failed)


@pytest.mark.spec("VERIFY-01")
def test_without_verify_the_same_corruption_goes_unnoticed(cross_fs, monkeypatch):
    """Documents the trade-off: verification is what catches this"""
    src_base, dst_base = cross_fs
    src = src_base / "tree"
    _tree(src)
    corrupted = _corrupt_before_flush(monkeypatch, dst_base, "big.bin")

    ok, _ = move(src, dst_base / "tree")

    assert corrupted and ok is True
    assert not src.exists()


@pytest.mark.spec("VERIFY-01", "SAFE-05", "CONFL-05")
def test_failed_verification_restores_backup(cross_fs, monkeypatch):
    src_base, dst_base = cross_fs
    src = src_base / "tree"
    _tree(src)
    dest = dst_base / "tree"
    dest.mkdir()
    (dest / "big.bin").write_text("old")
    os.utime(dest / "big.bin", (1, 1))
    _corrupt_before_flush(monkeypatch, dst_base, "big.bin")

    ok, _ = move(src, dst_base, verify=True, backup=True)

    assert ok is False
    assert (dest / "big.bin").read_text() == "old"
    assert not (dest / "big.bin~").exists()
    assert (src / "big.bin").exists()


@pytest.mark.spec("VERIFY-01", "OUT-04")
def test_cli_verify_json(cross_fs):
    src_base, dst_base = cross_fs
    src = src_base / "tree"
    _tree(src)

    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "smartmove",
            str(src),
            str(dst_base / "tree"),
            "--verify",
            "--json",
        ],
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["verified_files"] == 2


@pytest.mark.spec("VERIFY-02")
def test_verify_is_harmless_on_same_filesystem(tmp_path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "f").write_text("x")

    ok, report = move(tmp_path / "src", tmp_path / "dst", verify=True)

    assert ok is True and report.method == "rename"
    assert (tmp_path / "dst" / "f").read_text() == "x"
