"""Mount topologies: bind mounts, nested mounts, a destination reachable from
inside the source. Needs root (loop devices, mount --bind)."""

import json
import os
import subprocess

import pytest
from cli_runner import run_cli

from smartmove.core import mounts

pytestmark = pytest.mark.skipif(os.geteuid() != 0, reason="mounts need root")


@pytest.fixture
def bind(loopfs):
    """bind(source, target): a bind mount, removed at the end"""
    targets = []

    def make(source, target):
        target.mkdir(parents=True, exist_ok=True)
        subprocess.run(["mount", "--bind", str(source), str(target)], check=True)
        targets.append(target)
        return target

    yield make
    for target in reversed(targets):
        subprocess.run(["umount", "-l", str(target)], capture_output=True)


def _report(*args):
    result = run_cli("--json", "--no-progress", *args)
    document = json.loads(result.stdout)
    counts = {
        key: document[key]
        for key in ("status", "entries_moved", "backups_created", "hardlink_groups")
    }
    counts["skipped"] = len(document["skipped"])
    counts["failed"] = len(document["failed"])
    return result.returncode, counts, document


def _files(root):
    return {
        str(p.relative_to(root)): p.read_text()
        for p in sorted(root.rglob("*"))
        if p.is_file() and not p.is_symlink()
    }


# --- the destination inside the source through a mount (OPER-06d) -----------


@pytest.fixture
def mounted_inside(tmp_path, loopfs, bind):
    """A source holding a mount of the destination's filesystem"""
    fs = loopfs.mount(tmp_path / "fs")
    (fs / "dst").mkdir()
    src = tmp_path / "src"
    (src / "d").mkdir(parents=True)
    (src / "a").write_text("a")
    (src / "d" / "b").write_text("b")
    bind(fs, src / "mnt")
    return src, fs


@pytest.mark.spec("OPER-06")
@pytest.mark.parametrize("dry", [(), ("--dry-run",)])
def test_a_source_holding_a_mount_of_the_destination_is_refused(mounted_inside, dry):
    src, fs = mounted_inside

    result = run_cli(*dry, "--no-progress", src, f"{fs}/dst/")

    assert result.returncode == 1
    assert "into itself" in result.stderr
    assert os.listdir(fs / "dst") == []
    assert _files(src) == {"a": "a", "d/b": "b"}


@pytest.mark.spec("OPER-06", "SAFE-06")
def test_the_walk_never_enters_the_destination(mounted_inside, monkeypatch):
    """Should a mount escape the check before the run, the walk stops there"""
    src, fs = mounted_inside
    monkeypatch.setattr(mounts, "reachable_from", lambda source, target: False)

    code, counts, document = _report(src, f"{fs}/dst/")

    assert code == 1
    assert counts["entries_moved"] == 2
    assert document["failed"] == [
        {
            "path": str(src / "mnt" / "dst"),
            "reason": "Cannot move a directory into itself, left in place",
        }
    ]
    assert _files(fs / "dst") == {"src/a": "a", "src/d/b": "b"}


# --- merges across mount boundaries (METHOD-02, METHOD-03, DRY-02) -----------


@pytest.mark.spec("METHOD-03", "CONFL-02", "DRY-02")
def test_a_merge_through_two_binds_of_one_filesystem(tmp_path, loopfs, bind):
    fs = loopfs.mount(tmp_path / "fs")
    (fs / "real").mkdir()
    one, two = bind(fs / "real", tmp_path / "v1"), bind(fs / "real", tmp_path / "v2")
    (one / "s" / "proj" / "sub").mkdir(parents=True)
    (one / "s" / "proj" / "a").write_text("1")
    (one / "s" / "proj" / "sub" / "b").write_text("2")
    (two / "d" / "proj" / "sub").mkdir(parents=True)
    (two / "d" / "proj" / "sub" / "b").write_text("old")

    dry_code, dry, _ = _report("--dry-run", one / "s" / "proj", f"{two / 'd'}/")
    code, real, _ = _report(one / "s" / "proj", f"{two / 'd'}/")

    assert (dry_code, dry) == (code, real)
    assert code == 2 and real["entries_moved"] == 1 and real["skipped"] == 1
    assert _files(two / "d" / "proj") == {"a": "1", "sub/b": "old"}
    assert _files(one / "s") == {"proj/sub/b": "2"}


@pytest.mark.spec("METHOD-03", "OPER-03", "DRY-02")
def test_t_onto_a_mount_point(tmp_path, loopfs):
    base = tmp_path / "base"
    (base / "src" / "sub").mkdir(parents=True)
    (base / "src" / "a").write_text("a")
    (base / "src" / "sub" / "b").write_text("b")
    point = loopfs.mount(base / "mp")

    dry_code, dry, _ = _report("--dry-run", "-T", base / "src", point)
    code, real, _ = _report("-T", base / "src", point)

    assert (dry_code, dry) == (code, real)
    assert code == 0 and real["entries_moved"] == 2
    assert _files(point) == {"a": "a", "sub/b": "b"}
    assert not (base / "src").exists()


@pytest.mark.spec("METHOD-03", "CONFL-02", "DRY-02")
def test_a_merge_into_a_tree_holding_a_mount_point(tmp_path, loopfs):
    src, dst = tmp_path / "src" / "tree", tmp_path / "dst" / "tree"
    (src / "sub").mkdir(parents=True)
    (src / "a").write_text("a")
    (src / "sub" / "b").write_text("b")
    dst.mkdir(parents=True)
    loopfs.mount(dst / "sub")

    dry_code, dry, _ = _report("--dry-run", "-T", src, dst)
    code, real, document = _report("-T", src, dst)

    assert (dry_code, dry) == (code, real)
    assert code == 0 and real["entries_moved"] == 2
    assert document["method"] == "mixed"
    assert _files(dst) == {"a": "a", "sub/b": "b"}
    assert not src.exists()


@pytest.mark.spec("CONFL-11", "DRY-02")
def test_a_bind_mounted_destination_file_is_skipped(tmp_path):
    src, dst = tmp_path / "src" / "tree", tmp_path / "dst" / "tree"
    src.mkdir(parents=True)
    dst.mkdir(parents=True)
    (src / "conf").write_text("new")
    (tmp_path / "real").write_text("old")
    (dst / "conf").write_text("")
    subprocess.run(
        ["mount", "--bind", str(tmp_path / "real"), str(dst / "conf")], check=True
    )
    try:
        dry_code, dry, _ = _report("--dry-run", "-f", "-T", src, dst)
        code, real, document = _report("-f", "-T", src, dst)
        mounted = (dst / "conf").read_text()
    finally:
        subprocess.run(["umount", "-l", str(dst / "conf")], capture_output=True)

    assert (dry_code, dry) == (code, real)
    assert real["skipped"] == 1 and real["failed"] == 0
    assert "mount point" in document["skipped"][0]["reason"]
    assert mounted == "old"
    assert (src / "conf").read_text() == "new"


@pytest.mark.spec("LINK-07", "DRY-02")
def test_links_across_mergerfs_branches_get_one_copy_each(topologies, loopfs, tmp_path):
    """epmfs creates each file on the branch holding its directory: a link
    between directories on two branches fails with EXDEV"""
    pool, branches = topologies.mergerfs(tmp_path / "fs", create="epmfs")
    for branch, name in zip(branches, ("A", "B")):
        (branch / "media" / name).mkdir(parents=True)
    src = loopfs.mount(tmp_path / "src") / "tree"
    for name in ("A", "B"):
        (src / name).mkdir(parents=True)
    (src / "A" / "f").write_text("data")
    os.link(src / "A" / "f", src / "B" / "g")
    os.link(src / "A" / "f", src / "B" / "h")

    dry = _report("--dry-run", "-T", src, pool / "media")
    real = _report("-T", src, pool / "media")

    assert dry[:2] == real[:2]
    assert real[:2] == (0, {**real[1], "status": "ok", "entries_moved": 3})
    on_b = [branches[1] / "media" / "B" / name for name in ("g", "h")]
    assert [path.read_text() for path in on_b] == ["data", "data"]
    assert on_b[0].stat().st_ino == on_b[1].stat().st_ino
    assert (branches[0] / "media" / "A" / "f").read_text() == "data"
    assert not (src / "A").exists() and not (src / "B").exists()
