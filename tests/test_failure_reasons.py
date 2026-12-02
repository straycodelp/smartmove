"""What fails alone is reported with its source and the reason (EXIT-03)."""

import errno
import json
import os

import pytest
from cli_runner import run_cli

from smartmove.core import filesystem
from smartmove.core.filesystem import CANNOT_READ

not_root = pytest.mark.skipif(os.geteuid() == 0, reason="root ignores permissions")


def _failed(*args):
    result = run_cli("--json", "--no-progress", *args)
    return result.returncode, json.loads(result.stdout)["failed"]


@pytest.mark.spec("ENTRY-04")
def test_a_path_of_path_max_bytes_is_too_long():
    assert filesystem._too_long("a" * filesystem.PATH_MAX)
    assert not filesystem._too_long("a" * (filesystem.PATH_MAX - 1))


@pytest.mark.spec("ENTRY-04", "DRY-02", "EXIT-03")
@pytest.mark.parametrize("dry", [(), ("--dry-run",)])
def test_names_too_long_for_the_destination_fail_alone(cross_fs, monkeypatch, dry):
    src, dst = cross_fs
    src, dst = src / "tree", dst / "out"
    long_dir, long_file = src / ("d" * 60), src / ("f" * 60)
    long_dir.mkdir(parents=True)
    (long_dir / "inner").write_text("inner")
    long_file.write_text("long")
    (src / "a").write_text("a")
    monkeypatch.setattr(filesystem, "PATH_MAX", len(os.fsencode(dst)) + 60)

    code, failed = _failed(*dry, src, dst)

    assert code == 1
    assert failed == [
        {
            "path": str(long_file),
            "reason": f"Cannot place {dst / long_file.name}: path too long",
        },
        {
            "path": str(long_dir),
            "reason": "Cannot create destination directory: path too long",
        },
    ]
    assert (long_file.read_text(), (long_dir / "inner").read_text()) == (
        "long",
        "inner",
    )
    assert dry or (dst / "a").read_text() == "a"


@pytest.fixture
def locked(cross_fs):
    """A destination directory, chmod'ed by the test, restored afterwards"""
    src, dst = cross_fs
    (src / "tree" / "sub").mkdir(parents=True)
    (src / "tree" / "sub" / "b").write_text("b")
    (dst / "out").mkdir()
    yield src / "tree", dst / "out"
    os.chmod(dst / "out", 0o755)


@not_root
@pytest.mark.spec("EXIT-03", "SAFE-06")
def test_a_destination_that_cannot_be_searched(locked):
    src, dst = locked
    (src / "a").write_text("a")
    os.chmod(dst, 0o600)

    code, failed = _failed("-T", src, dst)

    assert code == 1
    assert [f["path"] for f in failed] == [str(src / "a"), str(src / "sub")]
    assert failed[0]["reason"].startswith(
        f"Cannot check the destination {dst / 'a'}: [Errno 13]"
    )
    assert failed[1]["reason"].startswith(
        "Cannot create destination directory: [Errno 13]"
    )
    assert (src / "a").exists() and (src / "sub" / "b").exists()


@not_root
@pytest.mark.spec("EXIT-03", "SAFE-06")
def test_a_destination_directory_that_cannot_be_created(locked):
    src, dst = locked
    os.chmod(dst, 0o500)

    code, failed = _failed("-T", src, dst)

    assert code == 1
    assert [f["path"] for f in failed] == [str(src / "sub")]
    assert failed[0]["reason"].startswith(
        "Cannot create destination directory: [Errno 13]"
    )
    assert (src / "sub" / "b").read_text() == "b"


@pytest.mark.spec("ENTRY-04", "EXIT-03")
def test_a_directory_that_cannot_be_examined_fails_alone(cross_fs, monkeypatch):
    src, dst = cross_fs
    src, dst = src / "tree", dst / "out"
    for name in ("a_bad", "b_good", "c_bad", "d_good"):
        (src / name).mkdir(parents=True)
        (src / name / "f").write_text(name)
    real_lstat = os.lstat

    def lstat(path, *args, **kwargs):
        if os.path.basename(path).endswith("_bad") and str(path).startswith(str(src)):
            raise OSError(errno.ENAMETOOLONG, "File name too long", str(path))
        return real_lstat(path, *args, **kwargs)

    monkeypatch.setattr(filesystem.os, "lstat", lstat)

    code, failed = _failed(src, dst)

    assert code == 1
    assert failed == [
        {"path": str(src / name), "reason": f"{CANNOT_READ}: File name too long"}
        for name in ("a_bad", "c_bad")
    ]
    assert sorted(os.listdir(dst)) == ["b_good", "d_good"]
    assert (dst / "d_good" / "f").read_text() == "d_good"


SOURCE_STAYS = "Source cannot be removed ({}), left in place"


@not_root
@pytest.mark.spec("SAFE-05", "DRY-02", "EXIT-03")
@pytest.mark.parametrize("dry", [(), ("--dry-run",)])
@pytest.mark.parametrize("same_fs", [False, True], ids=["cross-fs", "same-fs"])
def test_a_source_in_a_read_only_directory_is_not_copied(
    cross_fs, tmp_path, same_fs, dry
):
    src, dst = (tmp_path / "s", tmp_path / "d") if same_fs else cross_fs
    (src / "ro").mkdir(parents=True)
    (src / "ro" / "f").write_text("data")
    (src / "ro" / "sub").mkdir()
    (dst / "out" / "ro").mkdir(parents=True)
    os.chmod(src / "ro", 0o555)
    try:
        code, failed = _failed(*dry, "-T", src, dst / "out")
    finally:
        os.chmod(src / "ro", 0o755)

    # a directory is recreated across filesystems, renamed on the same one
    names = ("f", "sub") if same_fs else ("f",)
    assert code == 1
    assert failed == [
        {
            "path": str(src / "ro" / name),
            "reason": SOURCE_STAYS.format("no permission in its directory"),
        }
        for name in names
    ]
    assert (src / "ro" / "f").read_text() == "data"
    assert not (dst / "out" / "ro" / "f").exists()


@pytest.mark.spec("SAFE-05")
def test_a_copy_whose_source_cannot_be_removed_is_taken_back(cross_fs, monkeypatch):
    src, dst = cross_fs
    (src / "f").write_text("data")
    real_unlink = os.unlink

    def unlink(path, *args, **kwargs):
        if str(path) == str(src / "f"):
            raise PermissionError(1, "Operation not permitted", str(path))
        return real_unlink(path, *args, **kwargs)

    monkeypatch.setattr(filesystem.os, "unlink", unlink)

    code, failed = _failed(src / "f", dst / "f")

    assert code == 1
    assert [f["path"] for f in failed] == [str(src / "f")]
    assert failed[0]["reason"].startswith(
        "Not moved, the source could not be removed ([Errno 1]"
    )
    assert (src / "f").read_text() == "data" and not (dst / "f").exists()


@not_root
@pytest.mark.spec("CONFL-06", "CONFL-02")
@pytest.mark.parametrize("option, code", [("-u", 0), ("-q", 2)])
def test_a_source_that_would_stay_anyway_is_not_a_failure(cross_fs, option, code):
    src, dst = cross_fs
    (src / "ro").mkdir()
    (src / "ro" / "f").write_text("old")
    os.utime(src / "ro" / "f", (1, 1))
    (dst / "f").write_text("newer")
    os.chmod(src / "ro", 0o555)
    try:
        result = run_cli(option, "--no-progress", src / "ro" / "f", dst / "f")
    finally:
        os.chmod(src / "ro", 0o755)

    assert result.returncode == code, result.stderr
    assert (dst / "f").read_text() == "newer"
