"""rename_noreplace() under every implementation it can fall back to.

The native path (renameat2 with RENAME_NOREPLACE) is what the rest of the
suite exercises. Older kernels, other libcs and some filesystems take the
fallbacks instead: no renameat2 symbol, the flag rejected (EINVAL, ENOSYS,
EOPNOTSUPP), and link(2) refused (fs.protected_hardlinks, no hardlinks).
Each one must keep the same contract: the name is claimed without ever
replacing an existing entry (SAFE-01, ENTRY-07).
"""

import ctypes
import errno
import os

import pytest

from smartmove.core import transfer
from smartmove.core.transfer import rename_noreplace

pytestmark = pytest.mark.spec("SAFE-01")


class _NoRenameat2:
    """A libc without the renameat2 symbol"""


class _RejectingRenameat2:
    """A libc whose renameat2 fails with a given errno, touching nothing"""

    def __init__(self, err):
        self.err = err
        self.calls = 0

    def renameat2(self, *args):
        self.calls += 1
        ctypes.set_errno(self.err)
        return -1


def _forbid_hardlinks(monkeypatch):
    def refuse(*args, **kwargs):
        raise PermissionError(errno.EPERM, "Operation not permitted")

    monkeypatch.setattr(transfer.os, "link", refuse)


IMPLEMENTATIONS = [
    "renameat2",
    "no-renameat2",
    "EINVAL",
    "ENOSYS",
    "EOPNOTSUPP",
    "no-renameat2-no-hardlinks",
]


@pytest.fixture(params=IMPLEMENTATIONS)
def implementation(request, monkeypatch):
    name = request.param
    if name.startswith("no-renameat2"):
        monkeypatch.setattr(transfer, "_LIBC", _NoRenameat2())
    elif name != "renameat2":
        monkeypatch.setattr(
            transfer, "_LIBC", _RejectingRenameat2(getattr(errno, name))
        )
    if name.endswith("no-hardlinks"):
        _forbid_hardlinks(monkeypatch)
    return name


def test_file_takes_a_free_name(tmp_path, implementation):
    src, dst = tmp_path / "src", tmp_path / "dst"
    src.write_text("data")
    ino = src.stat().st_ino

    rename_noreplace(src, dst)

    assert not os.path.lexists(src)
    assert dst.read_text() == "data"
    assert dst.stat().st_ino == ino  # renamed, not copied
    assert dst.stat().st_nlink == 1  # no link left behind


@pytest.mark.parametrize("existing", ["file", "dangling-symlink", "directory"])
def test_existing_name_is_never_replaced(tmp_path, implementation, existing):
    src, dst = tmp_path / "src", tmp_path / "dst"
    src.write_text("new")
    if existing == "file":
        dst.write_text("old")
    elif existing == "dangling-symlink":
        dst.symlink_to(tmp_path / "nowhere")
    else:
        dst.mkdir()

    with pytest.raises(FileExistsError) as exc:
        rename_noreplace(src, dst)

    assert exc.value.errno == errno.EEXIST
    assert exc.value.strerror == os.strerror(errno.EEXIST)
    assert exc.value.filename == str(dst)
    assert src.read_text() == "new"
    if existing == "file":
        assert dst.read_text() == "old"
        assert dst.stat().st_nlink == 1
    elif existing == "dangling-symlink":
        assert os.readlink(dst) == str(tmp_path / "nowhere")
    else:
        assert dst.is_dir() and not any(dst.iterdir())


def test_directory_takes_a_free_name(tmp_path, implementation):
    src, dst = tmp_path / "src", tmp_path / "dst"
    (src / "sub").mkdir(parents=True)
    (src / "sub" / "f").write_text("x")

    rename_noreplace(src, dst)

    assert not os.path.lexists(src)
    assert (dst / "sub" / "f").read_text() == "x"


@pytest.mark.parametrize("existing", ["empty-directory", "file"])
def test_directory_never_replaces_an_existing_name(tmp_path, implementation, existing):
    src, dst = tmp_path / "src", tmp_path / "dst"
    src.mkdir()
    (src / "f").write_text("x")
    if existing == "file":
        dst.write_text("old")
    else:
        dst.mkdir()

    with pytest.raises(FileExistsError) as exc:
        rename_noreplace(src, dst)

    assert exc.value.errno == errno.EEXIST
    assert exc.value.filename == str(dst)
    assert (src / "f").read_text() == "x"
    if existing == "file":
        assert dst.read_text() == "old"
    else:
        assert not any(dst.iterdir())


@pytest.mark.parametrize("kind", ["file", "directory", "dangling"])
def test_symlink_is_renamed_not_followed(tmp_path, implementation, kind):
    target = tmp_path / "target"
    if kind == "file":
        target.write_text("t")
    elif kind == "directory":
        target.mkdir()
    src, dst = tmp_path / "link", tmp_path / "moved"
    src.symlink_to(target)

    rename_noreplace(src, dst)

    assert not os.path.lexists(src)
    assert dst.is_symlink() and os.readlink(dst) == str(target)
    if kind == "file":
        assert target.stat().st_nlink == 1  # no hardlink to the target


def test_hardlink_fallback_leaves_no_second_name(tmp_path, monkeypatch):
    """link(2) + unlink(2): the source name is gone, the inode has one name"""
    monkeypatch.setattr(transfer, "_LIBC", _NoRenameat2())
    src, dst = tmp_path / "src", tmp_path / "dst"
    src.write_text("x")

    rename_noreplace(src, dst)

    assert not os.path.lexists(src)
    assert dst.stat().st_nlink == 1


def test_file_fallback_claims_the_name_atomically(tmp_path, monkeypatch):
    """A name appearing right after any existence check is still not replaced:
    for files the fallback relies on link(2) failing, not on a check"""
    monkeypatch.setattr(transfer, "_LIBC", _NoRenameat2())
    monkeypatch.setattr(transfer.os.path, "lexists", lambda path: False)
    src, dst = tmp_path / "src", tmp_path / "dst"
    src.write_text("new")
    dst.write_text("racer")

    with pytest.raises(FileExistsError) as exc:
        rename_noreplace(src, dst)

    assert exc.value.filename == str(dst)
    assert dst.read_text() == "racer" and src.read_text() == "new"


@pytest.mark.parametrize("err", [errno.EXDEV, errno.EACCES, errno.ENOENT])
def test_other_renameat2_errors_are_raised_without_fallback(tmp_path, monkeypatch, err):
    """Only "flag not supported" falls back; any other error is the answer"""
    libc = _RejectingRenameat2(err)
    monkeypatch.setattr(transfer, "_LIBC", libc)
    linked = []
    monkeypatch.setattr(transfer.os, "link", lambda *a, **k: linked.append(a))
    src, dst = tmp_path / "src", tmp_path / "dst"
    src.write_text("x")

    with pytest.raises(OSError) as exc:
        rename_noreplace(src, dst)

    assert exc.value.errno == err
    assert exc.value.strerror == os.strerror(err)
    assert not isinstance(exc.value, FileExistsError)
    assert exc.value.filename == str(dst)
    assert libc.calls == 1 and linked == []
    assert src.read_text() == "x" and not os.path.lexists(dst)


def test_eexist_from_renameat2_is_file_exists(tmp_path, monkeypatch):
    monkeypatch.setattr(transfer, "_LIBC", _RejectingRenameat2(errno.EEXIST))
    src, dst = tmp_path / "src", tmp_path / "dst"
    src.write_text("x")

    with pytest.raises(FileExistsError) as exc:
        rename_noreplace(src, dst)

    assert exc.value.errno == errno.EEXIST and exc.value.filename == str(dst)
    assert src.read_text() == "x"


def test_native_call_passes_both_paths_and_the_noreplace_flag(tmp_path, monkeypatch):
    seen = []

    class Recording:
        def renameat2(self, *args):
            seen.append(args)
            return 0

    monkeypatch.setattr(transfer, "_LIBC", Recording())
    src, dst = tmp_path / "src", tmp_path / "dst"

    rename_noreplace(src, dst)

    assert seen == [
        (
            transfer.AT_FDCWD,
            os.fsencode(src),
            transfer.AT_FDCWD,
            os.fsencode(dst),
            transfer.RENAME_NOREPLACE,
        )
    ]
    assert transfer.RENAME_NOREPLACE == 1 and transfer.AT_FDCWD == -100
