"""--reflink (LINK-08): the links of a group become reflinked copies.

Without root the filesystems at hand (tmpfs, ext4) cannot clone: the failure
and the fallback are tested on them, and cloning itself through a stand-in
for the FICLONE ioctl. As root, real btrfs and xfs clone.
"""

import errno
import json
import os
import subprocess
from pathlib import Path

import pytest
from cli_runner import run_cli

from smartmove.core import transfer


def _group(src_base):
    """A tree with a hardlink group of three names and a plain file"""
    src = src_base / "tree"
    (src / "sub").mkdir(parents=True)
    (src / "f").write_text("linked")
    os.chmod(src / "f", 0o640)
    os.utime(src / "f", (1_000_000, 1_000_000))
    for name in ("g", "sub/h"):
        os.link(src / "f", src / name)
    (src / "plain").write_text("plain")
    return src


def _json(*args):
    result = run_cli("--json", "--no-progress", *args)
    return result, json.loads(result.stdout)


@pytest.fixture
def can_clone(monkeypatch):
    """The destination clones: FICLONE is replaced by a plain copy of the data"""

    def ficlone(dst_fd, src_fd):
        os.lseek(src_fd, 0, os.SEEK_SET)
        while chunk := os.read(src_fd, 1 << 16):
            os.write(dst_fd, chunk)

    monkeypatch.setattr(transfer, "_ficlone", ficlone)


@pytest.mark.spec("LINK-08", "META-01", "OUT-04", "DRY-02")
@pytest.mark.parametrize("option", ["--reflink", "--reflink=always", "--reflink=auto"])
def test_the_links_of_a_group_become_separate_files(cross_fs, can_clone, option):
    src = _group(cross_fs[0])
    out = cross_fs[1] / "out"

    _, dry = _json("--dry-run", option, "-T", src, out)
    result, real = _json(option, "-T", src, out)

    assert result.returncode == 0, result.stderr
    names = [out / "f", out / "g", out / "sub" / "h"]
    assert [p.read_text() for p in names] == ["linked"] * 3
    stats = [p.stat() for p in names]
    assert len({s.st_ino for s in stats}) == 3
    assert {(s.st_nlink, s.st_mode & 0o7777, s.st_mtime) for s in stats} == {
        (1, 0o640, 1_000_000)
    }
    assert real["reflinked_files"] == dry["reflinked_files"] == 2
    assert real["hardlink_groups"] == 1 and real["entries_moved"] == 4
    assert not src.exists()
    assert not list(out.rglob(".smartmove-*"))


@pytest.mark.spec("LINK-08", "OUT-03")
def test_the_summary_counts_the_clones(cross_fs, can_clone):
    src = _group(cross_fs[0])

    result = run_cli("--no-progress", "--reflink", "-T", src, cross_fs[1] / "out")

    assert result.stdout.strip().endswith("; 0 skipped, 0 failed, 2 reflinked")


@pytest.mark.spec("LINK-08", "VERIFY-01")
def test_verify_rereads_every_clone(cross_fs, can_clone):
    src = _group(cross_fs[0])

    _, real = _json("--verify", "--reflink", "-T", src, cross_fs[1] / "out")

    assert real["verified_files"] == 4  # three clones of the group, one plain file


@pytest.mark.spec("LINK-08", "CONFL-05")
def test_a_replaced_name_keeps_its_backup(cross_fs, can_clone):
    src = _group(cross_fs[0])
    out = cross_fs[1] / "out"
    (out / "sub").mkdir(parents=True)
    (out / "sub" / "h").write_text("old")

    result, real = _json("-b", "--reflink", "-T", src, out)

    assert result.returncode == 0, result.stderr
    assert (out / "sub" / "h").read_text() == "linked"
    assert (out / "sub" / "h~").read_text() == "old"
    assert real["reflinked_files"] == 2 and real["backups_created"] == 1


@pytest.mark.spec("LINK-08", "CONFL-05")
def test_a_cloned_name_keeps_its_backup(cross_fs, can_clone):
    src = _group(cross_fs[0])
    out = cross_fs[1] / "out"
    out.mkdir()
    (out / "f").write_text("old")

    result, real = _json("-b", "--reflink", "-T", src, out)

    assert result.returncode == 0, result.stderr
    assert (out / "f").read_text() == "linked"
    assert (out / "f~").read_text() == "old"
    assert real["reflinked_files"] == 2 and real["backups_created"] == 1


@pytest.mark.spec("LINK-08", "CONFL-04")
def test_a_cloned_name_replaces_with_force(cross_fs, can_clone):
    src = _group(cross_fs[0])
    out = cross_fs[1] / "out"
    out.mkdir()
    (out / "f").write_text("old")

    result, real = _json("-f", "--reflink", "-T", src, out)

    assert result.returncode == 0, result.stderr
    assert (out / "f").read_text() == "linked"
    assert real["reflinked_files"] == 2 and real["backups_created"] == 0


@pytest.mark.spec("LINK-08", "CONFL-05", "CONFL-09")
def test_a_backup_of_a_cloned_name_avoids_the_names_of_its_group(cross_fs, can_clone):
    src = _group(cross_fs[0])
    os.link(src / "f", src / "f~")
    out = cross_fs[1] / "out"
    out.mkdir()
    (out / "f").write_text("old")

    result, real = _json("-b", "--reflink", "-T", src, out)

    assert result.returncode == 0, result.stderr
    assert [(out / n).read_text() for n in ("f", "f~")] == ["linked"] * 2
    backups = [p for p in out.iterdir() if p.is_file() and p.read_text() == "old"]
    assert len(backups) == 1 and backups[0].name not in ("f", "f~")
    assert real["reflinked_files"] == 3 and real["backups_created"] == 1


@pytest.mark.spec("LINK-08", "SAFE-04", "SAFE-05")
def test_clones_of_a_group_whose_source_changes_are_taken_back(cross_fs, monkeypatch):
    src = _group(cross_fs[0])
    out = cross_fs[1] / "out"

    def ficlone(dst_fd, src_fd):  # clones, and the source changes meanwhile
        os.lseek(src_fd, 0, os.SEEK_SET)
        while chunk := os.read(src_fd, 1 << 16):
            os.write(dst_fd, chunk)
        with open(src / "f", "a") as source:
            source.write("+")

    monkeypatch.setattr(transfer, "_ficlone", ficlone)

    result, real = _json("--reflink", "-T", src, out)

    assert result.returncode == 1
    assert [Path(f["path"]).name for f in real["failed"]] == ["f"]
    assert "source changed" in real["failed"][0]["reason"]
    assert real["reflinked_files"] == 0
    assert not [p for p in out.rglob("*") if p.name in ("f", "g", "h")]


@pytest.mark.spec("LINK-08", "SAFE-06")
def test_always_fails_the_group_where_the_destination_cannot_clone(cross_fs):
    src = _group(cross_fs[0])
    out = cross_fs[1] / "out"

    result, real = _json("--reflink", "-T", src, out)

    assert result.returncode == 1
    assert [Path(f["path"]).name for f in real["failed"]] == ["f"]
    assert (
        f"[Errno {errno.EOPNOTSUPP}] the destination filesystem cannot reflink "
        f"({os.strerror(errno.EOPNOTSUPP)})"
    ) in real["failed"][0]["reason"]
    assert all((src / n).read_text() == "linked" for n in ("f", "g", "sub/h"))
    assert (src / "f").stat().st_nlink == 3
    assert (out / "plain").read_text() == "plain"
    assert not [p for p in out.rglob("*") if p.name in ("f", "g", "h")]
    assert not list(out.rglob(".smartmove-*"))


@pytest.mark.spec("LINK-08")
def test_auto_keeps_hardlinks_where_the_destination_cannot_clone(cross_fs):
    src = _group(cross_fs[0])
    out = cross_fs[1] / "out"

    result, real = _json("--reflink=auto", "-T", src, out)

    assert result.returncode == 0, result.stderr
    assert len({(out / n).stat().st_ino for n in ("f", "g", "sub/h")}) == 1
    assert real["reflinked_files"] == 0
    assert result.stderr.count("cannot reflink") == 1
    assert "hardlinks kept" in result.stderr


@pytest.mark.spec("LINK-08")
def test_a_clone_refused_across_branches_gets_its_own_copy(
    cross_fs, can_clone, monkeypatch
):
    """EXDEV, as between two branches of a mergerfs pool: one more copy (LINK-07)"""
    src = _group(cross_fs[0])
    os.link(src / "f", src / "sub" / "i")  # after sub/h: sub/h is cloned
    out = cross_fs[1] / "out"
    (out / "sub").mkdir(parents=True)
    real_clone = transfer.clone_regular

    def clone(copy, temp, source, source_st):
        if (copy.parent.name == "sub") != (temp.parent.name == "sub"):
            raise OSError(errno.EXDEV, os.strerror(errno.EXDEV), str(temp))
        return real_clone(copy, temp, source, source_st)

    monkeypatch.setattr(transfer, "clone_regular", clone)

    result, real = _json("--reflink", "-T", src, out)

    assert result.returncode == 0, result.stderr
    assert (out / "sub" / "h").read_text() == "linked"
    names = [out / "f", out / "g", out / "sub" / "h", out / "sub" / "i"]
    assert len({p.stat().st_ino for p in names}) == 4
    assert real["reflinked_files"] == 3  # two copies (one per branch), three clones
    assert "one more copy" in result.stderr


@pytest.mark.spec("LINK-08")
def test_reflink_has_no_effect_in_a_same_mount_move(tmp_path):
    src = _group(tmp_path / "s")
    out = tmp_path / "d" / "out"
    out.parent.mkdir()

    result, real = _json("--reflink", "-T", src, out)

    assert result.returncode == 0, result.stderr
    assert len({(out / n).stat().st_ino for n in ("f", "g", "sub/h")}) == 1
    assert real["reflinked_files"] == 0 and real["method"] == "rename"


@pytest.mark.spec("LINK-08")
def test_an_unknown_reflink_mode_is_a_usage_error(tmp_path):
    result = run_cli("--reflink=never", tmp_path / "a", tmp_path / "b")

    assert result.returncode == 1
    assert "invalid choice: 'never'" in result.stderr


@pytest.mark.spec("LINK-08")
@pytest.mark.parametrize("option", ["--reflink", "--refl"])
def test_a_bare_reflink_never_takes_the_next_argument(cross_fs, can_clone, option):
    """As in cp: WHEN only after "=", so SOURCE stays an operand"""
    src = _group(cross_fs[0])

    result, real = _json(option, src, cross_fs[1] / "out")

    assert result.returncode == 0, result.stderr
    assert real["reflinked_files"] == 2


@pytest.mark.spec("LINK-08", "OPER-01")
def test_after_a_double_dash_reflink_is_an_operand(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "--reflink").write_text("x")

    result, real = _json("-T", "--", "--reflink", "moved")

    assert result.returncode == 0, result.stderr
    assert (tmp_path / "moved").read_text() == "x"
    assert real["reflinked_files"] == 0


@pytest.mark.spec("LINK-08", "OUT-05")
def test_help_writes_the_value_after_an_equals_sign():
    lines = run_cli("--help").stdout.splitlines()

    assert any(line.strip().startswith("--reflink[=WHEN]") for line in lines)


def _shared_extents(path):
    """FIEMAP reports the data of path as shared with another file"""
    report = subprocess.run(
        ["filefrag", "-v", str(path)], capture_output=True, text=True, check=True
    ).stdout
    return "shared" in report


@pytest.mark.spec("LINK-08")
@pytest.mark.parametrize("fstype", ["btrfs", "xfs"])
def test_real_reflinks_share_their_data(loopfs, tmp_path, fstype):
    src = _group(loopfs.mount(tmp_path / "src"))
    out = loopfs.mount(tmp_path / "dst", fstype=fstype) / "out"
    (src / "big").write_bytes(os.urandom(1 << 20))
    for name in ("big2", "sub/big3"):
        os.link(src / "big", src / name)

    result, real = _json("--reflink", "--verify", "-T", src, out)

    assert result.returncode == 0, result.stderr
    names = [out / "big", out / "big2", out / "sub" / "big3"]
    assert len({p.stat().st_ino for p in names}) == 3
    assert len({p.read_bytes() for p in names}) == 1
    assert all(_shared_extents(p) for p in names)
    assert real["reflinked_files"] == 4


@pytest.mark.spec("LINK-08", "LINK-05")
def test_outside_links_moved_with_the_group_are_clones_too(loopfs, tmp_path):
    source_fs = loopfs.mount(tmp_path / "src")
    dest_fs = loopfs.mount(tmp_path / "dst", fstype="btrfs")
    src = _group(source_fs / "data")
    os.link(src / "f", source_fs / "data" / "outside")

    result, real = _json(
        "--reflink", "--outside-links=move", "-pT", src, dest_fs / "data" / "tree"
    )

    assert result.returncode == 0, result.stderr
    names = [
        dest_fs / "data" / n for n in ("tree/f", "tree/g", "tree/sub/h", "outside")
    ]
    assert len({p.stat().st_ino for p in names}) == 4
    assert not (source_fs / "data" / "outside").exists()
    assert real["reflinked_files"] == 3
