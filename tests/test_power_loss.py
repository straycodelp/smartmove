"""Power loss right after a source was deleted (SAFE-03, SAFE-06).

The destination sits on device-mapper: at the crash point the source's
deletions are made durable, the destination starts dropping every write
(dm-flakey drop_writes), and the run is killed. After a remount only what
reached the destination disk is there: every file must still be at the
source or at the destination. A control run without the flush must lose
data, or the harness proves nothing.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import textwrap
import uuid

import pytest

pytestmark = pytest.mark.skipif(os.geteuid() != 0, reason="device mapper needs root")

SIZE = 64 * 1024 * 1024

DRIVER = textwrap.dedent("""
    import os, signal, subprocess, sys
    from smartmove.core import batches, filesystem

    src_mount, dst_name, drop_table, at, skip_flush, src, dst = sys.argv[1:8]
    filesystem.SYNC_BATCH_MAX_ENTRIES = 5
    if skip_flush == "1":
        batches.sync_filesystem = lambda path, fd: None
    real_unlink, deleted = os.unlink, []

    def unlink(path, *args, **kwargs):
        real_unlink(path, *args, **kwargs)
        if str(path).startswith(src_mount) and ".smartmove" not in str(path):
            deleted.append(path)
            if len(deleted) == int(at):  # the power goes now
                subprocess.run(["sync", "-f", src_mount], check=True)
                for args in (
                    ["suspend", "--noflush", dst_name],
                    ["load", dst_name, "--table", drop_table],
                    ["resume", dst_name],
                ):
                    subprocess.run(["dmsetup", *args], check=True)
                os.kill(os.getpid(), signal.SIGKILL)

    os.unlink = unlink
    from smartmove.cli import main
    sys.argv = ["smv", "-q", "--no-progress", src, dst]
    main()
    """)


def _run(*command, **kwargs):
    return subprocess.run(command, check=True, capture_output=True, text=True, **kwargs)


class Disk:
    """An ext4 filesystem on a loop device behind device-mapper"""

    def __init__(self, root):
        self.image, self.mount = root / "disk.img", root / "mnt"
        self.name = f"smv-{uuid.uuid4().hex[:12]}"
        self.mount.mkdir()
        with open(self.image, "wb") as f:
            f.truncate(SIZE)
        self.loop = _run("losetup", "-f", "--show", str(self.image)).stdout.strip()
        self.sectors = int(_run("blockdev", "--getsz", self.loop).stdout)
        _run("dmsetup", "create", self.name, input=self.table("linear"))
        self.device = f"/dev/mapper/{self.name}"
        _run("mkfs.ext4", "-q", self.device)
        _run("mount", self.device, str(self.mount))

    def table(self, kind):
        if kind == "linear":
            return f"0 {self.sectors} linear {self.loop} 0"
        # always "down": every write is dropped, reads still work
        return f"0 {self.sectors} flakey {self.loop} 0 0 1 1 drop_writes"

    def power_back(self):
        """Unmount (its writes are dropped), restore the device, forget every
        cached block, mount again: only what reached the disk is left"""
        _run("umount", str(self.mount))
        _run("dmsetup", "suspend", self.name)
        _run("dmsetup", "load", self.name, "--table", self.table("linear"))
        _run("dmsetup", "resume", self.name)
        _run("blockdev", "--flushbufs", self.device)
        with open("/proc/sys/vm/drop_caches", "w") as f:
            f.write("3")
        _run("mount", self.device, str(self.mount))

    def remove(self):
        subprocess.run(["umount", str(self.mount)], capture_output=True)
        subprocess.run(["dmsetup", "remove", self.name], capture_output=True)
        subprocess.run(["losetup", "-d", self.loop], capture_output=True)


@pytest.fixture
def disks(tmp_path):
    for tool in ("dmsetup", "mkfs.ext4", "losetup"):
        if not shutil.which(tool):
            pytest.skip(f"{tool} not installed")
    if "flakey" not in _run("dmsetup", "targets").stdout:
        subprocess.run(["modprobe", "dm-flakey"], capture_output=True)
        if "flakey" not in _run("dmsetup", "targets").stdout:
            pytest.skip("dm-flakey not available")
    made = []
    try:
        for name in ("src", "dst"):
            (tmp_path / name).mkdir()
            made.append(Disk(tmp_path / name))
        yield made
    finally:
        for disk in made:
            disk.remove()


def _crash(disks, tmp_path, at, skip_flush):
    src_disk, dst_disk = disks
    tree = src_disk.mount / "tree"
    tree.mkdir()
    contents = {f"f{i:02d}": os.urandom(64 * 1024) for i in range(20)}
    for name, data in contents.items():
        (tree / name).write_bytes(data)
    _run("sync", "-f", str(src_disk.mount))
    driver = tmp_path / "driver.py"
    driver.write_text(DRIVER)
    result = subprocess.run(
        [
            sys.executable,
            str(driver),
            str(src_disk.mount),
            dst_disk.name,
            dst_disk.table("drop"),
            str(at),
            "1" if skip_flush else "0",
            str(tree),
            str(dst_disk.mount),
        ],
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == -9, result.stderr  # killed at the crash point
    dst_disk.power_back()
    found = {}
    for root in (tree, dst_disk.mount / "tree"):
        if root.is_dir():
            for path in root.iterdir():
                if path.is_file():
                    found.setdefault(path.read_bytes(), path)
    return [name for name, data in contents.items() if data not in found]


@pytest.mark.spec("SAFE-03", "SAFE-06")
@pytest.mark.parametrize("at", [1, 5, 6, 12])
def test_power_lost_after_a_source_was_deleted_loses_nothing(disks, tmp_path, at):
    assert _crash(disks, tmp_path, at, skip_flush=False) == []


@pytest.mark.spec("SAFE-03")
def test_the_harness_sees_the_loss_when_the_flush_is_skipped(disks, tmp_path):
    assert _crash(disks, tmp_path, 1, skip_flush=True) != []
