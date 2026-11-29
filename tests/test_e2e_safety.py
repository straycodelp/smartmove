"""
Root-only data-safety tests on real ext4 loop filesystems.

Covers scenarios that need several real filesystems or real ownership changes:
inode-number collisions between filesystems and ownership/setuid preservation.
"""

import logging
import os
import stat
import subprocess
from pathlib import Path

import pytest

from smartmove.core import FileMover

PAST_MTIME_NS = 1_000_000_000 * 10**9  # 2001-09-09


def create_file_with_inode(directory: Path, target_inode: int, limit: int = 5000):
    """Create files in directory until one gets target_inode; delete the others.

    Fresh ext4 filesystems allocate inodes sequentially, which lets tests build
    a real inode-number collision between two different filesystems.
    Returns the matching path or None.
    """
    created = []
    match = None
    for i in range(limit):
        candidate = directory / f"filler_{i}"
        candidate.write_bytes(b"")
        ino = candidate.stat().st_ino
        if ino == target_inode:
            match = candidate
            break
        created.append(candidate)
        if ino > target_inode + 64:
            break
    for path in created:
        path.unlink()
    return match


def move(source, dest, **kwargs):
    return FileMover(source, dest, **{"show_progress": False, **kwargs}).move()


@pytest.fixture
def three_filesystems(loopfs):
    """Source fs A, a second fs B (mounted by the test), destination fs C."""
    a = loopfs.mount(loopfs.workdir / "a")
    c = loopfs.mount(loopfs.workdir / "c")
    return loopfs, a, c


def _hardlinked_pair(directory, name, content):
    first = directory / name
    first.write_text(content)
    os.link(first, directory / f"{name}.link")
    return first


class TestCrossScopeReadmeExample:
    """Exactly the scenario documented in README 'Problem 1'"""

    def _setup(self, ssd):
        (ssd / "data" / "downloads").mkdir(parents=True)
        (ssd / "data" / "media").mkdir(parents=True)
        original = ssd / "data" / "downloads" / "file.txt"
        original.write_text("content")
        os.link(original, ssd / "data" / "media" / "hardlink.txt")
        return original

    @pytest.mark.spec("LINK-05")
    def test_move_mode_moves_and_relinks_outside_link(self, three_filesystems):
        _, ssd, hdd = three_filesystems
        original = self._setup(ssd)

        assert move(
            ssd / "data" / "media",
            hdd / "data" / "media",
            create_parents=True,
            outside_links="move",
        )

        moved_outside = hdd / "data" / "downloads" / "file.txt"
        moved_inside = hdd / "data" / "media" / "hardlink.txt"
        assert moved_outside.read_text() == "content"
        assert moved_outside.stat().st_nlink == 2
        assert moved_outside.stat().st_ino == moved_inside.stat().st_ino
        assert not original.exists()
        assert not (ssd / "data" / "media").exists()

    @pytest.mark.spec("LINK-04")
    def test_default_leaves_outside_link_in_place(self, three_filesystems):
        _, ssd, hdd = three_filesystems
        original = self._setup(ssd)

        assert move(
            ssd / "data" / "media",
            hdd / "data" / "media",
            create_parents=True,
        )

        assert original.read_text() == "content"
        assert original.stat().st_nlink == 1
        assert (hdd / "data" / "media" / "hardlink.txt").read_text() == "content"
        assert not (hdd / "data" / "downloads").exists()

    @pytest.mark.spec("LINK-05", "META-02")
    def test_outside_link_parent_directories_keep_metadata(self, three_filesystems):
        _, ssd, hdd = three_filesystems
        self._setup(ssd)
        downloads = ssd / "data" / "downloads"
        os.chown(downloads, 1234, 2345)
        os.chmod(downloads, 0o750)
        os.utime(downloads, ns=(PAST_MTIME_NS, PAST_MTIME_NS))

        assert move(
            ssd / "data" / "media",
            hdd / "data" / "media",
            create_parents=True,
            outside_links="move",
        )

        st = (hdd / "data" / "downloads").stat()
        assert (st.st_uid, st.st_gid) == (1234, 2345)
        assert stat.S_IMODE(st.st_mode) == 0o750
        assert st.st_mtime_ns == PAST_MTIME_NS


class TestDeviceNodes:
    @pytest.mark.spec("ENTRY-02", "META-03")
    def test_char_and_block_devices_are_recreated(self, three_filesystems):
        _, a, c = three_filesystems
        src = a / "devs"
        src.mkdir()
        os.mknod(src / "char", stat.S_IFCHR | 0o620, os.makedev(1, 3))
        os.mknod(src / "block", stat.S_IFBLK | 0o660, os.makedev(7, 200))
        os.chmod(src / "char", 0o620)  # mknod applies the umask
        os.chmod(src / "block", 0o660)
        os.chown(src / "char", 1234, 2345)

        assert move(src, c / "devs") is True

        char = (c / "devs" / "char").lstat()
        block = (c / "devs" / "block").lstat()
        assert stat.S_ISCHR(char.st_mode) and char.st_rdev == os.makedev(1, 3)
        assert stat.S_ISBLK(block.st_mode) and block.st_rdev == os.makedev(7, 200)
        assert stat.S_IMODE(char.st_mode) == 0o620
        assert stat.S_IMODE(block.st_mode) == 0o660
        assert (char.st_uid, char.st_gid) == (1234, 2345)
        assert not src.exists()


class TestNestedMountInDestination:
    @pytest.mark.spec("LINK-07")
    def test_hardlinks_split_across_destination_filesystems(
        self, three_filesystems, caplog
    ):
        loopfs, a, c = three_filesystems
        src = a / "src"
        (src / "nested").mkdir(parents=True)
        (src / "h1").write_text("shared")
        os.link(src / "h1", src / "nested" / "h2")
        os.link(src / "h1", src / "nested" / "h3")
        dest = c / "src"
        (dest / "nested").mkdir(parents=True)
        loopfs.mount(dest / "nested")  # a different filesystem inside the destination

        with caplog.at_level(logging.WARNING):
            assert move(src, c) is True

        h1, h2, h3 = dest / "h1", dest / "nested" / "h2", dest / "nested" / "h3"
        for path in (h1, h2, h3):
            assert path.read_text() == "shared"
        assert h2.stat().st_ino == h3.stat().st_ino and h2.stat().st_nlink == 2
        assert h1.stat().st_nlink == 1
        assert h1.stat().st_dev != h2.stat().st_dev
        assert (
            f"Hardlinks of {src / 'h1'} span 2 destination filesystems: "
            "one copy per filesystem, links kept within each"
        ) in caplog.messages
        assert not src.exists()

    @pytest.mark.spec("LINK-07", "VERIFY-01")
    def test_every_copy_of_a_split_group_is_verified(self, three_filesystems):
        loopfs, a, c = three_filesystems
        src = a / "src"
        (src / "nested").mkdir(parents=True)
        (src / "h1").write_text("shared")
        os.link(src / "h1", src / "nested" / "h2")
        dest = c / "src"
        (dest / "nested").mkdir(parents=True)
        loopfs.mount(dest / "nested")

        mover = FileMover(src, c, show_progress=False, quiet=True, verify=True)
        assert mover.move() is True

        assert mover.report.verified_files == 2  # one inode per filesystem


class TestBindMountAliases:
    @pytest.mark.spec("LINK-01")
    def test_same_device_bind_mount_does_not_duplicate_links(self, three_filesystems):
        """A bind mount on the same device exposes one directory entry under two
        paths; find returns both, and each entry must be moved exactly once"""
        _, a, c = three_filesystems
        (a / "real" / "src").mkdir(parents=True)
        (a / "view").mkdir()
        (a / "real" / "src" / "h").write_text("shared")
        os.link(a / "real" / "src" / "h", a / "real" / "out")  # forces the scan
        subprocess.run(
            ["mount", "--bind", str(a / "real"), str(a / "view")], check=True
        )
        try:
            mover = FileMover(
                a / "view" / "src",
                c / "src",
                show_progress=False,
                outside_links="move",  # the scan is what returns the alias paths
            )
            ok = mover.move()
        finally:
            subprocess.run(["umount", str(a / "view")], check=False)

        assert ok is True, mover.report.failed
        moved = c / "src" / "h"
        assert moved.read_text() == "shared"
        outs = list(c.rglob("out"))
        assert len(outs) == 1, outs
        assert outs[0].stat().st_ino == moved.stat().st_ino
        assert not (c / "real" / "src").exists(), "alias of the source duplicated"
        assert not (a / "real" / "src" / "h").exists()
        assert not (a / "real" / "out").exists()


class TestInodeCollisions:
    @pytest.mark.spec("LINK-01")
    def test_nested_mount_inside_source_default_scan(self, three_filesystems):
        loopfs, a, c = three_filesystems
        src = a / "src"
        src.mkdir()
        x = _hardlinked_pair(src, "x", "content of x on A")

        nested = loopfs.mount(src / "nested")
        y = create_file_with_inode(nested, x.stat().st_ino)
        if y is None:
            pytest.skip("could not reproduce an inode collision")
        y.write_text("content of y on B")
        os.link(y, nested / "y.link")
        assert y.stat().st_ino == x.stat().st_ino
        assert y.stat().st_dev != x.stat().st_dev

        result = move(src, c / "src")

        dest = c / "src"
        assert (dest / "x").read_text() == "content of x on A"
        assert (dest / "x.link").read_text() == "content of x on A"
        assert (dest / "nested" / y.name).read_text() == "content of y on B"
        assert (dest / "nested" / "y.link").read_text() == "content of y on B"
        assert (dest / "x").stat().st_ino == (dest / "x.link").stat().st_ino
        assert (dest / "x").stat().st_ino != (dest / "nested" / y.name).stat().st_ino
        assert result is True

    @pytest.mark.spec("LINK-01", "LINK-05", "SAFE-08")
    def test_move_mode_scan_does_not_touch_other_filesystem(self, three_filesystems):
        loopfs, a, c = three_filesystems
        src = a / "src"
        src.mkdir()
        x = _hardlinked_pair(src, "x", "content of x on A")

        other = loopfs.mount(a / "other")  # under A's mount, outside src
        z = create_file_with_inode(other, x.stat().st_ino)
        if z is None:
            pytest.skip("could not reproduce an inode collision")
        z.write_text("innocent bystander on B")
        os.link(z, other / "z.link")
        assert z.stat().st_ino == x.stat().st_ino

        assert move(src, c / "src", outside_links="move") is True

        assert z.read_text() == "innocent bystander on B"
        assert (other / "z.link").read_text() == "innocent bystander on B"
        assert z.stat().st_nlink == 2
        assert not (c / "other").exists()
        assert (c / "src" / "x").read_text() == "content of x on A"
        assert (c / "src" / "x").stat().st_ino == (c / "src" / "x.link").stat().st_ino


class TestOwnership:
    @pytest.mark.spec("META-01")
    def test_setuid_and_owner_preserved_on_files(self, three_filesystems):
        _, a, c = three_filesystems
        src = a / "suid"
        src.write_text("#!/bin/sh\n")
        os.chown(src, 1234, 2345)
        os.chmod(src, 0o4755)

        assert move(src, c / "suid") is True

        st = (c / "suid").stat()
        assert (st.st_uid, st.st_gid) == (1234, 2345)
        assert stat.S_IMODE(st.st_mode) == 0o4755

    @pytest.mark.spec("META-02")
    def test_directory_owner_and_setgid_preserved(self, three_filesystems):
        _, a, c = three_filesystems
        src = a / "shared"
        (src / "team").mkdir(parents=True)
        (src / "team" / "doc.txt").write_text("doc")
        os.chown(src / "team", 1234, 2345)
        os.chmod(src / "team", 0o2770)
        os.chown(src, 4321, 5432)

        assert move(src, c / "shared") is True

        team = (c / "shared" / "team").stat()
        assert (team.st_uid, team.st_gid) == (1234, 2345)
        assert stat.S_IMODE(team.st_mode) == 0o2770
        root = (c / "shared").stat()
        assert (root.st_uid, root.st_gid) == (4321, 5432)

    @pytest.mark.spec("META-03")
    def test_symlink_owner_preserved(self, three_filesystems):
        _, a, c = three_filesystems
        src = a / "tree"
        src.mkdir()
        os.symlink("target", src / "link")
        os.lchown(src / "link", 1234, 2345)

        assert move(src, c / "tree") is True

        st = (c / "tree" / "link").lstat()
        assert (st.st_uid, st.st_gid) == (1234, 2345)


class TestCrossDeviceRenameFallback:
    @pytest.mark.spec("METHOD-03")
    def test_rename_refused_between_bind_mounts_falls_back_to_copy(self, loopfs):
        """Two mounts of one filesystem share st_dev, but rename(2) between
        them fails with EXDEV: the move must fall back to copying"""
        a = loopfs.mount(loopfs.workdir / "a")
        (a / "src").mkdir()
        (a / "src" / "f.txt").write_text("payload")
        (a / "other").mkdir()
        view = loopfs.workdir / "view"
        view.mkdir()
        subprocess.run(["mount", "--bind", str(a / "other"), str(view)], check=True)
        try:
            assert os.stat(a / "src").st_dev == os.stat(view).st_dev
            mover = FileMover(a / "src", view / "src", show_progress=False)
            ok = mover.move()
            moved = (view / "src" / "f.txt").read_text()
        finally:
            subprocess.run(["umount", str(view)], check=False)

        assert ok is True, mover.report.failed
        assert moved == "payload"
        assert mover.report.method == "copy"
        assert not (a / "src").exists()
        assert (a / "other" / "src" / "f.txt").read_text() == "payload"
