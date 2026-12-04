"""
Shared fixtures for real-filesystem tests.

These fixtures intentionally avoid mocking the filesystem: SmartMove deletes
source data, so its safety guarantees are verified against real devices.
"""

import os
import shutil
import subprocess
import tempfile
import uuid
from pathlib import Path

import pytest


def pytest_configure(config):
    config.addinivalue_line(
        "markers",
        "spec(*rule_ids): rules of docs/SPEC.md verified by this test "
        "(checked by tests/test_spec_coverage.py)",
    )


# Candidate base directories that commonly live on a different device than /tmp
_ALT_FS_CANDIDATES = ("/dev/shm", f"/run/user/{os.getuid()}", "/var/tmp")


def _writable_dir_on_other_device(reference: Path):
    ref_dev = reference.stat().st_dev
    for candidate in _ALT_FS_CANDIDATES:
        path = Path(candidate)
        try:
            if path.is_dir() and os.access(path, os.W_OK):
                if path.stat().st_dev != ref_dev:
                    return path
        except OSError:
            continue
    return None


@pytest.fixture
def cross_fs(tmp_path):
    """Return (source_base, dest_base) located on two different filesystems.

    The source lives on the alternate filesystem (usually tmpfs /dev/shm) so the
    default hardlink scan stays small; the destination lives under tmp_path.
    Skips when no second writable filesystem is available.
    """
    alt = _writable_dir_on_other_device(tmp_path)
    if alt is None:
        pytest.skip("No writable directory on a second filesystem available")

    source_base = alt / f"smartmove-test-{uuid.uuid4().hex}"
    source_base.mkdir()
    dest_base = tmp_path / "dest"
    dest_base.mkdir()
    try:
        yield source_base, dest_base
    finally:
        _force_rmtree(source_base)


def _force_rmtree(path: Path):
    """Remove a tree even if tests left read-only directories behind."""
    if not path.exists() and not path.is_symlink():
        return
    for root, dirs, _files in os.walk(path):
        for d in dirs:
            try:
                os.chmod(os.path.join(root, d), 0o700, follow_symlinks=False)
            except (OSError, NotImplementedError):
                pass
    shutil.rmtree(path, ignore_errors=True)


class LoopFilesystems:
    """Create and mount small ext4 filesystems backed by loop devices."""

    def __init__(self):
        self.workdir = Path(tempfile.mkdtemp(prefix="smartmove_loop_"))
        self._mounted = []  # mount points, in mount order
        self._loops = []

    MKFS = {
        "ext4": ["mkfs.ext4", "-F", "-q"],
        "btrfs": ["mkfs.btrfs", "-f", "-q"],
        "xfs": ["mkfs.xfs", "-f", "-q"],
        "vfat": ["mkfs.vfat"],
        "ntfs": ["mkfs.ntfs", "-F", "-Q", "-q"],
    }
    MIN_SIZE_MB = {"btrfs": 120, "xfs": 300}
    # the kernel's FAT charset default may be ascii (WSL): names with é fail
    MOUNT_OPTIONS = {"vfat": ["-o", "utf8"]}

    def mount(self, mount_point: Path, size_mb: int = 32, fstype: str = "ext4") -> Path:
        size_mb = max(size_mb, self.MIN_SIZE_MB.get(fstype, 0))
        image = self.workdir / f"{uuid.uuid4().hex}.img"
        with open(image, "wb") as f:
            f.truncate(size_mb * 1024 * 1024)
        loop = subprocess.run(
            ["losetup", "--find", "--show", str(image)],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        self._loops.append(loop)
        subprocess.run([*self.MKFS[fstype], loop], check=True, capture_output=True)
        mount_point.mkdir(parents=True, exist_ok=True)
        mount = ["mount", "-t", "ntfs-3g"] if fstype == "ntfs" else ["mount"]
        options = self.MOUNT_OPTIONS.get(fstype, [])
        subprocess.run([*mount, *options, loop, str(mount_point)], check=True)
        self._mounted.append(mount_point)
        return mount_point

    def cleanup(self):
        for mount_point in reversed(self._mounted):
            subprocess.run(["umount", "-l", str(mount_point)], capture_output=True)
        for loop in self._loops:
            subprocess.run(["losetup", "-d", loop], capture_output=True)
        shutil.rmtree(self.workdir, ignore_errors=True)


@pytest.fixture
def loopfs():
    """Factory fixture for real ext4 loop filesystems (requires root)."""
    if os.geteuid() != 0:
        pytest.skip("Loop filesystem tests require root")
    if not shutil.which("losetup") or not shutil.which("mkfs.ext4"):
        pytest.skip("losetup/mkfs.ext4 not available")
    fs = LoopFilesystems()
    try:
        yield fs
    finally:
        fs.cleanup()


@pytest.fixture
def topologies(loopfs):
    """Factory: topologies.make(name, workdir) -> (source root, destination
    root) on btrfs, xfs, mergerfs or NFS (see fs_topologies)"""
    from fs_topologies import Topologies

    made = Topologies(loopfs)
    try:
        yield made
    finally:
        made.cleanup()
