"""A write that fails after the copy must keep its source, also when another
process has already been told about the error."""

import os
import shutil
import subprocess
import uuid

import pytest
from cli_runner import run_cli

from smartmove.core import filesystem as fs_module

pytestmark = pytest.mark.skipif(os.geteuid() != 0, reason="device mapper needs root")

FIRST_BAD_SECTOR = 600  # FAT tables and root directory stay writable below it


def _run(*command):
    return subprocess.run(command, check=True, capture_output=True, text=True).stdout


@pytest.fixture
def failing_disk(tmp_path):
    """(mount point, remount): FAT on a device whose data area fails writes;
    remount() shows what really reached the disk"""
    if not shutil.which("dmsetup") or not shutil.which("mkfs.vfat"):
        if os.environ.get("SMARTMOVE_REQUIRE_FILESYSTEMS"):
            pytest.fail("dmsetup or mkfs.vfat not installed")
        pytest.skip("dmsetup or mkfs.vfat not installed")
    image, mount, name = tmp_path / "disk.img", tmp_path / "mnt", uuid.uuid4().hex
    mount.mkdir()
    with open(image, "wb") as f:
        f.truncate(64 * 1024 * 1024)
    loop = _run("losetup", "-f", "--show", str(image)).strip()
    mapped = False
    try:
        _run("mkfs.vfat", "-F", "16", loop)
        sectors = int(_run("blockdev", "--getsz", loop))
        table = (
            f"0 {FIRST_BAD_SECTOR} linear {loop} 0\n"
            f"{FIRST_BAD_SECTOR} {sectors - FIRST_BAD_SECTOR} error\n"
        )
        subprocess.run(["dmsetup", "create", name], input=table, check=True, text=True)
        mapped = True
        _run("mount", f"/dev/mapper/{name}", str(mount))

        def remount():
            nonlocal mapped
            _run("umount", str(mount))
            _run("dmsetup", "remove", name)
            mapped = False
            _run("mount", "-o", "ro", loop, str(mount))

        yield mount, remount
    finally:
        subprocess.run(["umount", str(mount)], capture_output=True)
        if mapped:
            subprocess.run(["dmsetup", "remove", name], capture_output=True)
        subprocess.run(["losetup", "-d", loop], capture_output=True)


@pytest.mark.spec("SAFE-03", "SAFE-06")
@pytest.mark.parametrize("someone_else_syncs", [False, True])
def test_a_failed_write_never_deletes_its_source(
    cross_fs, failing_disk, monkeypatch, someone_else_syncs
):
    src, _ = cross_fs
    mount, remount = failing_disk
    contents = {f"f{i}": os.urandom(4096) for i in range(100)}
    for name, data in contents.items():
        (src / name).write_bytes(data)
    if someone_else_syncs:  # right after the data of each file is written
        real = fs_module.copy_regular

        def copy_then_another_process_syncs(*args):
            real(*args)
            subprocess.run(["sync", "-f", str(mount)], capture_output=True)

        monkeypatch.setattr(fs_module, "copy_regular", copy_then_another_process_syncs)

    result = run_cli("--no-progress", *(src / n for n in contents), mount)
    remount()

    lost = [
        name
        for name, data in contents.items()
        if not (src / name).exists()
        and not ((mount / name).exists() and (mount / name).read_bytes() == data)
    ]
    assert lost == []
    assert result.returncode == 1
