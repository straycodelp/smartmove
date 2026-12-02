"""Checks made before a move: the name limit a filesystem states, whether a
source can be removed from its directory, a file where a directory is due."""

import json
import os

import pytest
from cli_runner import run_cli

from smartmove.core import transfer
from smartmove.core.ledger import RunLedger
from smartmove.core.merge import SameFilesystemMove
from smartmove.core.policy import ConflictPolicy
from smartmove.core.report import MoveReport
from smartmove.core.transfer import DestinationConflict

# --- the name limit (CONFL-05) ----------------------------------------------


@pytest.fixture
def stated(tmp_path, monkeypatch):
    """pathconf states 100 for tmp_path and 255 elsewhere, as an existing
    directory and PC_NAME_MAX only, like the real call"""
    real = os.path.realpath(tmp_path)

    def pathconf(path, name):
        if name != "PC_NAME_MAX":
            raise ValueError(f"unrecognized configuration name {name!r}")
        if not os.path.isdir(path):
            raise FileNotFoundError(2, "No such file or directory", str(path))
        return 100 if os.path.realpath(path) == real else 255

    monkeypatch.setattr(transfer.os, "pathconf", pathconf)
    return tmp_path


def test_the_limit_is_that_of_the_directory_itself(stated):
    assert transfer._name_max(stated) == 100


def test_a_missing_directory_has_the_limit_of_its_nearest_ancestor(stated):
    assert transfer._name_max(stated / "missing" / "deeper") == 100


def test_without_a_stated_limit_a_name_may_have_255_bytes(tmp_path, monkeypatch):
    def unknown(path, name):
        raise OSError(22, "Invalid argument", str(path))

    monkeypatch.setattr(transfer.os, "pathconf", unknown)

    assert transfer._name_max(tmp_path) == 255


@pytest.mark.spec("CONFL-05")
def test_a_backup_name_as_long_as_the_limit_fits(stated):
    transfer.check_backup_name(stated / ("n" * 99), "~")  # 100 bytes

    with pytest.raises(DestinationConflict) as conflict:
        transfer.check_backup_name(stated / ("n" * 100), "~")  # 101 bytes

    assert conflict.value.reason == transfer.NAME_TOO_LONG
    assert conflict.value.path == stated / ("n" * 100)


# --- a source that cannot be removed (SAFE-05) ------------------------------


@pytest.fixture
def entry(tmp_path):
    """d/f, owned by the user running the tests"""
    (tmp_path / "d").mkdir()
    (tmp_path / "d" / "f").write_text("f")
    return tmp_path / "d" / "f"


def _as(monkeypatch, euid):
    monkeypatch.setattr(transfer.os, "geteuid", lambda: euid)


def _sticky(directory, on):
    os.chmod(directory, 0o1777 if on else 0o777)


@pytest.mark.spec("SAFE-05")
def test_a_sticky_directory_owned_by_someone_else_keeps_the_source(entry, monkeypatch):
    _sticky(entry.parent, True)
    _as(monkeypatch, os.stat(entry).st_uid + 1)

    assert (
        transfer.removal_error(entry, []) == "sticky directory, owned by someone else"
    )


@pytest.mark.parametrize(
    "sticky, euid",
    [
        (True, "owner"),  # of the directory and the file
        (True, 0),  # root
        (False, "other"),  # without the sticky bit anyone with w may remove
    ],
)
def test_a_source_that_can_be_removed(entry, monkeypatch, sticky, euid):
    owner = os.stat(entry).st_uid
    _sticky(entry.parent, sticky)
    _as(monkeypatch, {"owner": owner, "other": owner + 1}.get(euid, euid))

    assert transfer.removal_error(entry, []) is None


@pytest.mark.spec("CONFL-05", "DRY-02")
@pytest.mark.parametrize("dry", [(), ("--dry-run",)])
def test_a_long_name_with_nothing_to_back_up_is_moved(cross_fs, dry):
    src, dst = cross_fs
    name = "n" * 255  # no backup name could be longer, none is needed
    (src / "tree").mkdir()
    (src / "tree" / name).write_text("new")

    result = run_cli("-b", "--json", "--no-progress", *dry, src / "tree", dst)

    document = json.loads(result.stdout)
    assert result.returncode == 0, result.stderr
    assert document["entries_moved"] == 1 and document["skipped"] == []


# --- a file above the destination (CONFL-01) --------------------------------


def test_the_conflict_names_the_file_however_far_above(tmp_path):
    (tmp_path / "afile").write_text("x")
    merge = SameFilesystemMove(
        tmp_path / "s",
        tmp_path / "afile",
        ConflictPolicy(),
        False,
        MoveReport(),
        print,
        RunLedger(dry_run=False),
        copy=None,
    )

    assert merge._file_above(tmp_path / "afile" / "x" / "y" / "z") == (
        tmp_path / "afile"
    )
