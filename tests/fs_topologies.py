"""Source and destination roots on filesystems the plain fixtures do not reach:
btrfs and xfs, two btrfs subvolumes, a mergerfs pool, an NFS mount. Needs root;
a topology whose tools are missing is skipped, or fails with
SMARTMOVE_REQUIRE_FILESYSTEMS=1."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

TOPOLOGIES = [
    "btrfs-to-xfs",
    "xfs-to-btrfs",
    "btrfs-subvolumes",
    "to-mergerfs",
    "from-mergerfs",
    "to-nfs",
    "from-nfs",
]
TOOLS = {
    "btrfs": ["mkfs.btrfs", "btrfs"],
    "xfs": ["mkfs.xfs"],
    "mergerfs": ["mergerfs"],
    "nfs": ["exportfs", "mount.nfs"],
}
NFS_VERSION = "vers=4.1"


def _run(*cmd):
    subprocess.run(cmd, check=True, capture_output=True)


class Topologies:
    """make(name, workdir) -> (source root, destination root)"""

    def __init__(self, loopfs):
        self.loopfs = loopfs
        self._undo = []  # commands run in reverse order at cleanup

    def _need(self, *kinds):
        for kind in kinds:
            missing = [tool for tool in TOOLS[kind] if not shutil.which(tool)]
            if missing:
                reason = f"{kind}: {', '.join(missing)} not installed"
                if os.environ.get("SMARTMOVE_REQUIRE_FILESYSTEMS"):
                    pytest.fail(reason)  # CI: a skip would hide the gap
                pytest.skip(reason)

    def make(self, name: str, workdir: Path) -> tuple[Path, Path]:
        if name in ("btrfs-to-xfs", "xfs-to-btrfs"):
            self._need("btrfs", "xfs")
            first, second = name.split("-to-")
            return (
                self.loopfs.mount(workdir / "src", fstype=first),
                self.loopfs.mount(workdir / "dst", fstype=second),
            )
        if name == "btrfs-subvolumes":
            self._need("btrfs")
            fs = self.loopfs.mount(workdir / "fs", fstype="btrfs")
            for sub in ("src", "dst"):
                _run("btrfs", "subvolume", "create", str(fs / sub))
            return fs / "src", fs / "dst"
        if name in ("to-mergerfs", "from-mergerfs"):
            self._need("mergerfs")
            pool, _ = self.mergerfs(workdir)
            other = self.loopfs.mount(workdir / "other")
            return (other, pool) if name == "to-mergerfs" else (pool, other)
        if name in ("to-nfs", "from-nfs"):
            self._need("nfs")
            share = self._nfs(workdir)
            other = self.loopfs.mount(workdir / "other")
            return (other, share) if name == "to-nfs" else (share, other)
        raise ValueError(name)

    def mergerfs(self, workdir: Path, create: str = "mfs") -> tuple[Path, list[Path]]:
        """A pool of two branches and the branches; by default new files go to
        the branch with most space, as in a typical media server"""
        self._need("mergerfs")
        branches = [self.loopfs.mount(workdir / f"branch{n}", 64) for n in (1, 2)]
        pool = workdir / "pool"
        pool.mkdir()
        _run(
            "mergerfs",
            "-o",
            f"allow_other,use_ino,category.create={create},cache.files=off,"
            "minfreespace=0",
            ":".join(map(str, branches)),
            str(pool),
        )
        self._undo.append(["umount", "-l", str(pool)])
        return pool, branches

    def _nfs(self, workdir: Path) -> Path:
        exported = self.loopfs.mount(workdir / "exported", 64)
        target = f"127.0.0.1:{exported}"
        _run("exportfs", "-o", "rw,sync,no_root_squash,no_subtree_check", target)
        self._undo.append(["exportfs", "-u", target])
        share = workdir / "share"
        share.mkdir()
        _run("mount", "-t", "nfs", "-o", NFS_VERSION, target, str(share))
        self._undo.append(["umount", "-f", "-l", str(share)])
        return share

    def cleanup(self):
        for cmd in reversed(self._undo):
            subprocess.run(cmd, capture_output=True)
        self._undo.clear()
