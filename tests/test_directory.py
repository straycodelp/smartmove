"""Directories created for -p (OPER-04)."""

import logging
import os

import pytest

from smartmove.utils import directory
from smartmove.utils.directory import DirectoryManager


@pytest.fixture
def chowns(monkeypatch):
    calls = []
    monkeypatch.setattr(directory.os, "chown", lambda *args: calls.append(args))
    return calls


@pytest.fixture
def under_sudo(monkeypatch):
    monkeypatch.setenv("SUDO_UID", "12345")
    monkeypatch.setenv("SUDO_GID", "23456")


@pytest.mark.spec("OPER-04")
def test_missing_parents_are_created(tmp_path, chowns, monkeypatch):
    monkeypatch.delenv("SUDO_UID", raising=False)
    path = tmp_path / "a" / "b"

    DirectoryManager(dry_run=False).ensure_directory(path)

    assert path.is_dir()
    assert chowns == []  # owned by whoever runs smv; a setgid group is kept


@pytest.mark.spec("OPER-04", "DRY-01")
def test_a_dry_run_creates_nothing(tmp_path, chowns, under_sudo):
    DirectoryManager(dry_run=True).ensure_directory(tmp_path / "a")

    assert list(tmp_path.iterdir()) == [] and chowns == []


@pytest.mark.spec("OPER-04")
def test_every_created_directory_goes_to_the_sudo_user(tmp_path, chowns, under_sudo):
    path = tmp_path / "a" / "b" / "c"

    DirectoryManager(dry_run=False).ensure_directory(path)

    assert chowns == [
        (p, 12345, 23456) for p in (path, path.parent, path.parent.parent)
    ]


@pytest.mark.parametrize("uid, gid", [("12345", "x"), ("", "1"), ("1", None)])
def test_an_unusable_sudo_identity_is_ignored(tmp_path, chowns, monkeypatch, uid, gid):
    monkeypatch.setenv("SUDO_UID", uid)
    if gid is None:
        monkeypatch.delenv("SUDO_GID", raising=False)
    else:
        monkeypatch.setenv("SUDO_GID", gid)

    DirectoryManager(dry_run=False).ensure_directory(tmp_path / "a")

    assert (tmp_path / "a").is_dir() and chowns == []


@pytest.mark.spec("OPER-04")
def test_a_failed_chown_is_one_warning(tmp_path, monkeypatch, under_sudo, caplog):
    def chown(*args):
        raise PermissionError(1, "Operation not permitted")

    monkeypatch.setattr(directory.os, "chown", chown)
    path = tmp_path / "a" / "b"

    with caplog.at_level(logging.WARNING):
        DirectoryManager(dry_run=False).ensure_directory(path)

    assert path.is_dir()
    assert caplog.messages == [
        f"Cannot give {path} to the invoking user (uid 12345): "
        "[Errno 1] Operation not permitted"
    ]


@pytest.mark.skipif(os.geteuid() != 0, reason="needs root to give files away")
@pytest.mark.spec("OPER-04")
def test_sudo_user_owns_the_created_directories(tmp_path, under_sudo):
    path = tmp_path / "a" / "b"
    before = os.stat(tmp_path)

    DirectoryManager(dry_run=False).ensure_directory(path)

    for created in (path, path.parent):
        st = os.stat(created)
        assert (st.st_uid, st.st_gid) == (12345, 23456)
    st = os.stat(tmp_path)
    assert (st.st_uid, st.st_gid) == (before.st_uid, before.st_gid)
