"""Merges that cross a mount point (METHOD-03), without root: the mount table
is replaced, so a plain directory counts as a mount point."""

import errno
import json
import os
import re
from pathlib import Path

import pytest
from cli_runner import run_cli

from smartmove.core import filesystem, group_commit, mounts, mover, transfer


@pytest.fixture
def mount_at(monkeypatch):
    """mount_at(directory): the table shows a mount there, over the root"""

    def make(point):
        known = [
            mounts.Mount(1, "0:1", "/", "/", 0),
            mounts.Mount(2, "0:1", "/", os.path.realpath(point), 1),
        ]
        monkeypatch.setattr(mounts, "table", lambda: known)

    return make


@pytest.fixture
def trees(tmp_path):
    """A source merged into a destination whose m/ is (said to be) a mount"""
    src, dst = tmp_path / "s" / "tree", tmp_path / "d" / "tree"
    (src / "m" / "new").mkdir(parents=True)
    (src / "m" / "new" / "x").write_text("x")
    (src / "m" / "new" / "y").write_text("y")
    (src / "m" / "f").write_text("new f")
    (src / "top").write_text("top")
    (dst / "m").mkdir(parents=True)
    (dst / "m" / "f").write_text("old f")
    return src, dst


def _report(*args):
    result = run_cli("--json", "--no-progress", *args)
    document = json.loads(result.stdout)
    keys = ("method", "entries_moved", "backups_created", "directories_created")
    counts = {key: document[key] for key in keys}
    counts["skipped"] = document["skipped"]
    counts["failed"] = document["failed"]
    return result.returncode, counts


@pytest.mark.spec("METHOD-03", "DRY-02")
def test_what_crosses_the_mount_is_copied_the_rest_renamed(trees, mount_at):
    src, dst = trees
    mount_at(dst / "m")
    copied, renamed = (src / "m" / "new" / "x").stat(), (src / "top").stat()

    dry = _report("--dry-run", "-b", "-T", src, dst)
    real = _report("-b", "-T", src, dst)

    assert dry == real
    assert real[0] == 0 and real[1]["method"] == "mixed"
    assert (dst / "m" / "new" / "x").stat().st_ino != copied.st_ino
    assert (dst / "top").stat().st_ino == renamed.st_ino
    assert (dst / "m" / "new" / "y").read_text() == "y"
    assert (dst / "m" / "f").read_text() == "new f"
    assert (dst / "m" / "f~").read_text() == "old f"
    assert not src.exists()


@pytest.mark.spec("METHOD-03")
def test_the_copy_keeps_the_settings_of_the_move(trees, mount_at, monkeypatch):
    src, dst = trees
    mount_at(dst / "m")
    calls = []

    class Recorded(filesystem.CrossFilesystemMover):
        def __init__(self, *args, **kwargs):
            calls.append(kwargs)
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(mover, "CrossFilesystemMover", Recorded)

    result = run_cli("-v", "-b", "--verify", "--no-progress", "-T", src, dst)

    assert result.returncode == 0, result.stderr
    assert len(calls) == 2  # m/f and m/new
    for kwargs in calls:
        assert kwargs["quiet"] is False and kwargs["verbose"] is True
        assert kwargs["show_progress"] is False and kwargs["verify"] is True
        assert kwargs["policy"].backup is True
        assert kwargs["ledger"] is not None and kwargs["outside_links"] == "leave"
        assert kwargs["dry_run"] is False and kwargs["report"] is not None
    assert calls[0]["ledger"] is calls[1]["ledger"]


@pytest.mark.spec("METHOD-03", "SAFE-06")
def test_a_failed_copy_across_the_mount_keeps_the_source(trees, mount_at, monkeypatch):
    src, dst = trees
    mount_at(dst / "m")

    def broken(self):
        raise RuntimeError("boom")

    monkeypatch.setattr(filesystem.CrossFilesystemMover, "move_directory", broken)

    code, counts = _report("-T", src, dst)

    assert code == 1
    assert counts["failed"] == [
        {
            "path": str(src / "m" / "new"),
            "reason": "Copy across a mount point failed, source kept: boom",
        }
    ]
    assert (src / "m" / "new" / "x").read_text() == "x"


@pytest.mark.spec("METHOD-03")
def test_without_mount_information_a_merge_renames(trees, monkeypatch):
    src, dst = trees
    monkeypatch.setattr(mounts, "table", lambda: [])
    before = (src / "m" / "new" / "x").stat()

    code, counts = _report("-f", "-T", src, dst)

    assert code == 0 and counts["method"] == "rename"
    assert (dst / "m" / "new" / "x").stat().st_ino == before.st_ino
    assert not src.exists()


@pytest.mark.spec("LINK-07", "METHOD-03", "DRY-02")
def test_links_that_land_on_two_mounts_get_one_copy_each(
    cross_fs, mount_at, monkeypatch
):
    """link(2) cannot join two mounts, even of one filesystem"""
    src, dst = cross_fs
    (src / "tree" / "m").mkdir(parents=True)
    (src / "tree" / "f").write_text("linked")
    os.link(src / "tree" / "f", src / "tree" / "m" / "g")
    (dst / "out" / "m").mkdir(parents=True)
    mount_at(dst / "out" / "m")
    calls = []
    real = group_commit.commit

    def commit(temp, dest, *args, **kwargs):
        calls.append((temp.parent, dest))
        return real(temp, dest, *args, **kwargs)

    monkeypatch.setattr(group_commit, "commit", commit)
    dry = _report("--dry-run", "-T", src / "tree", dst / "out")
    real_run = _report("-T", src / "tree", dst / "out")

    assert dry == real_run and real_run[0] == 0
    assert sorted(temp for temp, _ in calls) == [dst / "out", dst / "out" / "m"]
    assert (dst / "out" / "f").read_text() == "linked"
    assert (dst / "out" / "m" / "g").read_text() == "linked"
    assert not (src / "tree").exists()


@pytest.mark.spec("LINK-05", "METHOD-03", "SAFE-08")
@pytest.mark.parametrize("dry", [(), ("--dry-run",)])
def test_the_copy_across_a_mount_leaves_links_outside_it(tmp_path, monkeypatch, dry):
    """A link the merge renamed into DEST is not moved again"""
    src, dst = tmp_path / "s" / "tree", tmp_path / "d" / "tree"
    (src / "m").mkdir(parents=True)
    (src / "a").write_text("linked")
    os.link(src / "a", src / "m" / "b")
    (dst / "m").mkdir(parents=True)
    known = [
        mounts.Mount(1, "0:1", "/", os.path.realpath(tmp_path), 0),
        mounts.Mount(2, "0:1", "/", os.path.realpath(dst / "m"), 1),
    ]
    monkeypatch.setattr(mounts, "table", lambda: known)

    code, _counts = _report(*dry, "--outside-links=move", "-T", src, dst)

    assert code == 0
    moved = sorted(str(p.relative_to(tmp_path)) for p in tmp_path.rglob("*"))
    if dry:
        assert moved == [
            "d",
            "d/tree",
            "d/tree/m",
            "s",
            "s/tree",
            "s/tree/a",
            "s/tree/m",
            "s/tree/m/b",
        ]
    else:
        assert moved == ["d", "d/tree", "d/tree/a", "d/tree/m", "d/tree/m/b", "s"]
        assert (dst / "a").read_text() == (dst / "m" / "b").read_text() == "linked"


@pytest.mark.spec("CONFL-11", "DRY-02")
@pytest.mark.parametrize("options", [("-f",), ("-b",), ("-u",)])
@pytest.mark.parametrize("topology", ["same-fs", "cross-fs"])
def test_a_destination_file_that_is_a_mount_point_is_skipped(
    tmp_path, mount_at, options, topology, request
):
    if topology == "cross-fs":
        src, dst = request.getfixturevalue("cross_fs")
    else:
        src, dst = tmp_path / "s", tmp_path / "d"
    (src / "tree").mkdir(parents=True)
    (src / "tree" / "f").write_text("new")
    (src / "tree" / "g").write_text("g")
    (dst / "tree").mkdir(parents=True)
    (dst / "tree" / "f").write_text("old")
    os.utime(dst / "tree" / "f", (1, 1))
    mount_at(dst / "tree" / "f")

    dry = _report("--dry-run", *options, "-T", src / "tree", dst / "tree")
    real = _report(*options, "-T", src / "tree", dst / "tree")

    assert dry == real
    assert real[1]["entries_moved"] == 1
    assert [entry["path"] for entry in real[1]["skipped"]] == [str(dst / "tree" / "f")]
    assert "mount point" in real[1]["skipped"][0]["reason"]
    assert (dst / "tree" / "f").read_text() == "old"
    assert (src / "tree" / "f").read_text() == "new"
    assert sorted(p.name for p in (dst / "tree").iterdir()) == ["f", "g"]


@pytest.mark.spec("LINK-07", "DRY-02")
@pytest.mark.parametrize("dry", [(), ("--dry-run",)])
def test_the_split_of_a_group_is_announced(cross_fs, mount_at, dry):
    src, dst = cross_fs
    (src / "tree" / "m").mkdir(parents=True)
    (src / "tree" / "f").write_text("linked")
    os.link(src / "tree" / "f", src / "tree" / "m" / "g")
    (dst / "out" / "m").mkdir(parents=True)
    mount_at(dst / "out" / "m")

    result = run_cli("--json", "--no-progress", *dry, "-T", src / "tree", dst / "out")

    assert result.returncode == 0
    assert "span 2 destination filesystems" in result.stderr


@pytest.mark.spec("LINK-07")
def test_links_on_one_filesystem_are_not_announced_as_split(cross_fs):
    src, dst = cross_fs
    (src / "tree" / "m").mkdir(parents=True)
    (src / "tree" / "f").write_text("linked")
    os.link(src / "tree" / "f", src / "tree" / "m" / "g")

    result = run_cli("--no-progress", "-T", src / "tree", dst / "out")

    assert result.returncode == 0
    assert "span" not in result.stderr
    assert (dst / "out" / "f").stat().st_ino == (dst / "out" / "m" / "g").stat().st_ino


@pytest.mark.spec("CONFL-11")
def test_every_link_that_lands_on_a_mount_point_is_reported(cross_fs, monkeypatch):
    src, dst = cross_fs
    (src / "tree").mkdir()
    (src / "tree" / "f").write_text("new")
    os.link(src / "tree" / "f", src / "tree" / "g")
    (dst / "tree").mkdir()
    for name in ("f", "g"):
        (dst / "tree" / name).write_text("old")
    known = [mounts.Mount(1, "0:1", "/", "/", 0)] + [
        mounts.Mount(n, "0:1", "/", os.path.realpath(dst / "tree" / name), 1)
        for n, name in ((2, "f"), (3, "g"))
    ]
    monkeypatch.setattr(mounts, "table", lambda: known)

    code, counts = _report("-f", "-T", src / "tree", dst / "tree")

    assert sorted(entry["path"] for entry in counts["skipped"]) == [
        str(dst / "tree" / "f"),
        str(dst / "tree" / "g"),
    ]
    assert (src / "tree" / "f").read_text() == "new"


@pytest.fixture
def branch_at(monkeypatch):
    """branch_at(directory): links and renames into or out of it fail with
    EXDEV, as across the branches of a mergerfs pool"""

    def make(branch):
        def guard(real):
            def checked(source, dest, *args, **kwargs):
                if (Path(source).parent == branch) != (Path(dest).parent == branch):
                    raise OSError(errno.EXDEV, os.strerror(errno.EXDEV), str(dest))
                return real(source, dest, *args, **kwargs)

            return checked

        monkeypatch.setattr(transfer, "_hardlink", guard(transfer._hardlink))
        monkeypatch.setattr(
            transfer, "rename_noreplace", guard(transfer.rename_noreplace)
        )

    return make


@pytest.mark.spec("LINK-07", "DRY-02")
@pytest.mark.parametrize("options", [(), ("-f",), ("-b",)])
def test_a_link_refused_across_branches_gets_its_own_copy(cross_fs, branch_at, options):
    src, dst = cross_fs
    (src / "tree" / "m").mkdir(parents=True)
    (src / "tree" / "f").write_text("linked")
    for name in ("m/g", "m/h"):
        os.link(src / "tree" / "f", src / "tree" / name)
    (dst / "out" / "m").mkdir(parents=True)
    if options:
        (dst / "out" / "m" / "g").write_text("old")
    branch_at(dst / "out" / "m")

    dry = _report("--dry-run", *options, "-T", src / "tree", dst / "out")
    result = run_cli(
        "--json", "--no-progress", *options, "-T", src / "tree", dst / "out"
    )
    document = json.loads(result.stdout)

    assert result.returncode == 0, result.stderr
    assert dry[1]["entries_moved"] == document["entries_moved"] == 3
    out = dst / "out"
    assert [(out / n).read_text() for n in ("f", "m/g", "m/h")] == ["linked"] * 3
    assert (out / "m" / "g").stat().st_ino == (out / "m" / "h").stat().st_ino
    assert (out / "f").stat().st_ino != (out / "m" / "g").stat().st_ino
    assert not (src / "tree" / "f").exists()
    refused = re.findall(
        r"Cannot link (\S+) to (\S+) \(Invalid cross-device link\): "
        r"one more copy, links kept where possible\n",
        result.stderr,
    )
    assert len(refused) == 1  # the copy in m/ links the other name there
    assert sorted(Path(name).parent.name for name in refused[0]) == ["m", "out"]
    assert not [p for p in out.rglob(".smartmove-*")]
    if "-b" in options:
        assert (out / "m" / "g~").read_text() == "old"
