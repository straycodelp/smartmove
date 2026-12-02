"""Reading /proc/self/mountinfo (no root needed)."""

import os
from pathlib import Path

import pytest

from smartmove.core import mounts, mover, scanner

MOUNTINFO = (
    b"22 1 8:1 / / rw - ext4 /dev/sda1 rw\n"
    b"30 22 8:2 / /data rw - ext4 /dev/sda2 rw\n"
    b"31 22 8:2 /photos /mnt/my\\040photos rw - ext4 /dev/sda2 rw\n"
    b"32 30 0:40 / /data/tmp rw - tmpfs tmpfs rw\n"
    b"33 30 0:41 / /data/tmp rw - tmpfs tmpfs rw\n"
    b"34 22 8:2 /pX /srv/x rw - ext4 /dev/sda2 rw\n"
    b"35 22 0:42 / /srv/X rw - tmpfs tmpfs rw\n"
)


@pytest.fixture
def table(monkeypatch):
    monkeypatch.setattr(mounts, "_read", lambda: MOUNTINFO)
    return mounts.table()


@pytest.mark.spec("METHOD-03")
def test_fields_are_read_and_unescaped(table):
    assert [(m.id, m.device, m.root, m.point) for m in table] == [
        (22, "8:1", "/", "/"),
        (30, "8:2", "/", "/data"),
        (31, "8:2", "/photos", "/mnt/my photos"),
        (32, "0:40", "/", "/data/tmp"),
        (33, "0:41", "/", "/data/tmp"),
        (34, "8:2", "/pX", "/srv/x"),
        (35, "0:42", "/", "/srv/X"),
    ]


@pytest.mark.spec("METHOD-03")
@pytest.mark.parametrize(
    "path, expected",
    [
        ("/data/x", 30),
        ("/data", 30),
        ("/datax", 22),
        ("/data/tmp/y", 33),  # stacked: the last one is on top
        ("/mnt/my photos/a", 31),
        ("/srv/X/a", 35),
    ],
)
def test_the_mount_of_a_path_is_the_longest_mount_point(table, path, expected):
    assert mounts.containing(path, table).id == expected


@pytest.mark.spec("OPER-06")
@pytest.mark.parametrize(
    "source, target, reachable",
    [
        ("/mnt", "/data/photos/2024", True),  # /mnt/my photos shows /photos
        ("/mnt", "/data/other", False),
        ("/mnt/my photos", "/data/photos", True),
        ("/home", "/data/photos", False),
        ("/mnt", "/mnt/my photos", True),  # the mount point itself
        ("/srv", "/srv/x/sub", True),  # through a mount of /pX
        ("/srv", "/data/pX/sub", True),
        ("/srv", "/data/p/sub", False),
    ],
)
def test_a_directory_reachable_through_a_mount_inside_the_source(
    table, monkeypatch, source, target, reachable
):
    monkeypatch.setattr(mounts.os.path, "realpath", lambda p: str(p))
    monkeypatch.setattr(mounts, "_read", lambda: b"")  # the table given counts
    assert mounts.reachable_from(source, target, table) is reachable


@pytest.mark.spec("METHOD-03")
def test_without_proc_nothing_is_known(monkeypatch):
    def missing():
        raise FileNotFoundError(2, "No such file")

    monkeypatch.setattr(mounts, "_read", missing)
    assert mounts.table() == []
    assert mounts.containing("/x", []) is None
    assert mounts.reachable_from("/x", "/y", []) is False


@pytest.mark.spec("METHOD-03")
def test_paths_on_this_machine_have_a_mount(tmp_path):
    assert mounts.containing(os.path.realpath(tmp_path), mounts.table()) is not None


@pytest.mark.spec("METHOD-01", "METHOD-03")
@pytest.mark.parametrize(
    "points, path, other, same",
    [
        (["/", "/b"], "/a", "/a/c", True),
        (["/", "/b"], "/a", "/b/x", False),
        (["/", "/b"], "/b/x", "/b/y", True),
        ([], "/a", "/b/x", True),  # nothing known: st_dev decides
        (["/b"], "/a", "/b/x", True),
        (["/b"], "/b/x", "/a", True),
    ],
)
def test_two_directories_on_one_mount(monkeypatch, points, path, other, same):
    known = [mounts.Mount(n, "8:1", "/", p) for n, p in enumerate(points, 1)]
    monkeypatch.setattr(mounts, "table", lambda: known)
    monkeypatch.setattr(mover.os.path, "realpath", lambda p: str(p))
    assert mover.same_mount(path, other) is same


@pytest.mark.spec("METHOD-01", "METHOD-03")
def test_a_mount_hidden_by_a_later_mount_on_a_parent_does_not_count():
    known = [
        mounts.Mount(1, "8:1", "/", "/"),
        mounts.Mount(2, "8:2", "/", "/data/inner"),
        mounts.Mount(3, "8:3", "/", "/data"),  # covers /data/inner
        mounts.Mount(4, "8:4", "/", "/data/new"),
    ]
    assert mounts.containing("/data/inner/x", known).id == 3
    assert mounts.containing("/data/new/x", known).id == 4
    assert mounts.containing("/other", known).id == 1


@pytest.mark.spec("LINK-05", "CONFL-10")
def test_the_root_of_a_bind_mounted_directory_is_its_mount_point(monkeypatch):
    known = [mounts.Mount(1, "8:1", "/", "/"), mounts.Mount(2, "8:1", "/srv", "/b")]
    monkeypatch.setattr(mounts, "table", lambda: known)
    monkeypatch.setattr(scanner.os.path, "realpath", lambda p: str(p))
    assert scanner.find_mount_point("/b/x/y") == Path("/b")
    assert scanner.find_mount_point("/c") == Path("/")
    monkeypatch.setattr(mounts, "table", lambda: [])
    assert scanner.find_mount_point("/c") == Path("/")
