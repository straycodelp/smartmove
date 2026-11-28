"""Unit tests for transfer primitives (real files, no mocks)."""

import os

import pytest

from smartmove.core.transfer import (
    DestinationConflict,
    check_destination,
    commit,
    undo_commit,
)


def test_missing_destination_with_existing_parent_is_fine(tmp_path):
    check_destination(tmp_path / "new.txt", force=False)


def test_missing_parents_are_fine_if_an_ancestor_is_a_directory(tmp_path):
    check_destination(tmp_path / "a" / "b" / "new.txt", force=False)


@pytest.mark.spec("CONFL-03")
def test_existing_file_is_a_forceable_conflict(tmp_path):
    (tmp_path / "f").write_text("x")
    with pytest.raises(DestinationConflict) as exc:
        check_destination(tmp_path / "f", force=False)
    assert exc.value.forceable
    check_destination(tmp_path / "f", force=True)


@pytest.mark.spec("CONFL-01")
def test_directory_is_never_replaced(tmp_path):
    (tmp_path / "d").mkdir()
    with pytest.raises(DestinationConflict) as exc:
        check_destination(tmp_path / "d", force=True)
    assert not exc.value.forceable


@pytest.mark.spec("CONFL-01")
def test_ancestor_that_is_a_file_is_a_conflict(tmp_path):
    (tmp_path / "file").write_text("x")
    with pytest.raises(DestinationConflict) as exc:
        check_destination(tmp_path / "file" / "sub" / "new.txt", force=True)
    assert exc.value.path == tmp_path / "file"
    assert not exc.value.forceable


@pytest.mark.spec("CONFL-01")
def test_parent_that_is_a_dangling_symlink_is_a_conflict(tmp_path):
    os.symlink("nowhere", tmp_path / "dangling")
    with pytest.raises(DestinationConflict) as exc:
        check_destination(tmp_path / "dangling" / "new.txt", force=True)
    assert exc.value.path == tmp_path / "dangling"


def test_parent_symlink_to_directory_is_followed(tmp_path):
    (tmp_path / "real").mkdir()
    os.symlink("real", tmp_path / "alias")
    check_destination(tmp_path / "alias" / "new.txt", force=False)


@pytest.mark.spec("SAFE-01")
def test_commit_never_clobbers_without_force(tmp_path):
    temp = tmp_path / "temp"
    temp.write_text("new")
    final = tmp_path / "final"
    final.write_text("old")

    with pytest.raises(DestinationConflict):
        commit(temp, final, force=False)
    assert final.read_text() == "old"

    assert commit(temp, final, force=True).replaced is True
    assert final.read_text() == "new"
    assert [p.name for p in tmp_path.iterdir() if ".smartmove" in p.name] == []


@pytest.mark.spec("CONFL-05", "SAFE-05")
def test_commit_with_backup_and_undo_restores_original(tmp_path):
    temp = tmp_path / "temp"
    temp.write_text("new")
    final = tmp_path / "final"
    final.write_text("old")

    committed = commit(temp, final, force=True, backup_suffix="~")

    assert final.read_text() == "new"
    assert (tmp_path / "final~").read_text() == "old"
    assert committed.backup == tmp_path / "final~"

    undo_commit(committed)

    assert final.read_text() == "old"
    assert not (tmp_path / "final~").exists()


@pytest.mark.spec("SAFE-05")
def test_undo_of_new_entry_removes_it(tmp_path):
    temp = tmp_path / "temp"
    temp.write_text("new")
    committed = commit(temp, tmp_path / "final", force=False)

    undo_commit(committed)

    assert not (tmp_path / "final").exists()
    assert temp.read_text() == "new"


@pytest.mark.spec("CONFL-05")
def test_backup_never_replaces_anything(tmp_path):
    """CONFL-05: NAME~ taken by a directory -> NAME.~1~; undo restores it"""
    temp = tmp_path / "temp"
    temp.write_text("new")
    final = tmp_path / "final"
    final.write_text("old")
    (tmp_path / "final~").mkdir()

    committed = commit(temp, final, force=True, backup_suffix="~")

    assert committed.backup == tmp_path / "final.~1~"
    assert final.read_text() == "new"
    assert (tmp_path / "final~").is_dir()
    assert (tmp_path / "final.~1~").read_text() == "old"

    assert undo_commit(committed) is True
    assert final.read_text() == "old"
    assert not (tmp_path / "final.~1~").exists()


@pytest.mark.spec("CONFL-05", "CONFL-09")
def test_backup_skips_names_taken_by_this_run(tmp_path):
    """CONFL-09: a name created by this run is never used, even if free"""
    temp = tmp_path / "temp"
    temp.write_text("new")
    final = tmp_path / "final"
    final.write_text("old")
    taken = {tmp_path / "final~"}

    committed = commit(temp, final, force=True, backup_suffix="~", taken=taken)

    assert committed.backup == tmp_path / "final.~1~"
    assert not (tmp_path / "final~").exists()
