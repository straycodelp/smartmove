"""Contracts of FileMover (parents, method, messages, dry-run questions) and
of the run ledger (names of the run, dry-run view, other sources)."""

from __future__ import annotations

import errno
import logging
import os
import re

import pytest

from smartmove.core.ledger import RunLedger
from smartmove.core.mover import FileMover

TIMESTAMP = r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2},\d{3} - "


def _lines(capsys):
    lines = capsys.readouterr().out.splitlines()
    for line in lines:
        assert re.match(TIMESTAMP, line), line
    return [re.sub(TIMESTAMP, "", line) for line in lines]


def _mover(src, dst, **kwargs):
    kwargs.setdefault("quiet", True)
    kwargs.setdefault("show_progress", False)
    return FileMover(src, dst, **kwargs)


# --- parents (OPER-04) ---------------------------------------------------------


@pytest.mark.spec("OPER-04")
def test_a_missing_parent_is_an_error_without_p(tmp_path):
    (tmp_path / "f").write_text("x")
    with pytest.raises(ValueError) as exc:
        _mover(tmp_path / "f", tmp_path / "missing" / "f")
    assert str(exc.value) == (
        f"Destination parent directory does not exist: {tmp_path / 'missing'}\n"
        "Use -p to create parent directories"
    )
    assert not (tmp_path / "missing").exists()


@pytest.mark.spec("OPER-04", "OUT-02")
def test_p_with_an_existing_parent_creates_nothing(tmp_path, capsys):
    (tmp_path / "f").write_text("x")
    capsys.readouterr()
    assert _mover(
        tmp_path / "f", tmp_path / "g", create_parents=True, quiet=False, verbose=True
    ).move()
    assert _lines(capsys) == [
        f"✓ Moved: {tmp_path / 'f'} → {tmp_path / 'g'}",
        "Operation completed successfully",
    ]


@pytest.mark.spec("OPER-04", "OUT-02")
def test_p_creates_the_parent_and_says_so(tmp_path, capsys):
    (tmp_path / "f").write_text("x")
    capsys.readouterr()
    assert _mover(
        tmp_path / "f",
        tmp_path / "a" / "b" / "f",
        create_parents=True,
        quiet=False,
        verbose=True,
    ).move()
    assert (tmp_path / "a" / "b" / "f").read_text() == "x"
    assert _lines(capsys)[0] == f"✓ Created parent directory: {tmp_path / 'a' / 'b'}"


@pytest.mark.spec("OPER-04", "DRY-01", "OUT-02")
def test_p_in_a_dry_run_creates_nothing(tmp_path, capsys):
    (tmp_path / "f").write_text("x")
    capsys.readouterr()
    mover = _mover(
        tmp_path / "f",
        tmp_path / "a" / "f",
        create_parents=True,
        quiet=False,
        verbose=True,
        dry_run=True,
    )
    assert mover.move()
    lines = _lines(capsys)
    assert lines[:2] == [
        "DRY RUN - Previewing actions only",
        f"Would create parent directory: {tmp_path / 'a'}",
    ]
    assert lines[-1] == "Would complete operation"
    assert not (tmp_path / "a").exists()


@pytest.mark.spec("OUT-02")
def test_without_v_a_move_prints_nothing(tmp_path, capsys):
    (tmp_path / "f").write_text("x")
    (tmp_path / "moved").write_text("x")
    ledger = RunLedger(dry_run=False)
    ledger.moved_sources.add(tmp_path / "moved")
    capsys.readouterr()
    assert _mover(
        tmp_path / "f", tmp_path / "a" / "f", create_parents=True, quiet=False
    ).move()
    assert _mover(tmp_path / "moved", tmp_path / "g", quiet=False, ledger=ledger).move()
    assert capsys.readouterr().out == ""


@pytest.mark.spec("OUT-02", "DRY-01")
def test_without_v_a_dry_run_prints_only_that_it_is_one(tmp_path, capsys):
    (tmp_path / "f").write_text("x")
    capsys.readouterr()
    assert _mover(
        tmp_path / "f",
        tmp_path / "a" / "f",
        create_parents=True,
        quiet=False,
        dry_run=True,
    ).move()
    assert _lines(capsys) == ["DRY RUN - Previewing actions only"]


@pytest.mark.spec("OUT-02", "DRY-01")
def test_quiet_hides_the_dry_run_line(tmp_path, capsys):
    (tmp_path / "f").write_text("x")
    capsys.readouterr()
    assert _mover(tmp_path / "f", tmp_path / "g", dry_run=True, verbose=True).move()
    assert capsys.readouterr().out == ""


# --- method and outcome (OUT-04) ------------------------------------------------


@pytest.mark.spec("OUT-04", "METHOD-01", "METHOD-02")
def test_the_report_names_the_method(tmp_path, cross_fs):
    (tmp_path / "f").write_text("x")
    same = _mover(tmp_path / "f", tmp_path / "g")
    assert same.move() and same.report.method == "rename"

    src_base, dst_base = cross_fs
    (src_base / "f").write_text("x")
    cross = _mover(src_base / "f", dst_base / "f")
    assert cross.move() and cross.report.method == "copy"


@pytest.mark.spec("OUT-02")
def test_a_move_with_problems_does_not_claim_success(tmp_path, capsys, caplog):
    (tmp_path / "f").write_text("new")
    (tmp_path / "g").write_text("old")
    capsys.readouterr()
    with caplog.at_level(logging.WARNING):
        assert (
            _mover(tmp_path / "f", tmp_path / "g", quiet=False, verbose=True).move()
            is False
        )
    assert "Operation completed successfully" not in _lines(capsys)
    assert caplog.messages[-1] == (
        "1 item(s) skipped and left at the source because of conflicts at the "
        "destination (see warnings above)"
    )


@pytest.mark.spec("EXIT-03")
def test_failures_are_summarised_as_an_error(tmp_path, cross_fs, monkeypatch, caplog):
    src_base, dst_base = cross_fs
    (src_base / "f").write_text("x")
    from smartmove.core import filesystem as fs_module

    def fail(*args):
        raise OSError(errno.EIO, "I/O error")

    monkeypatch.setattr(fs_module, "copy_regular", fail)
    with caplog.at_level(logging.ERROR):
        assert _mover(src_base / "f", dst_base / "f").move() is False
    assert caplog.messages[-1] == "1 item(s) could not be moved and were left in place"


@pytest.mark.spec("LINK-04")
def test_outside_links_left_behind_are_summarised(cross_fs, caplog):
    src_base, dst_base = cross_fs
    (src_base / "tree").mkdir()
    (src_base / "tree" / "a").write_text("x")
    os.link(src_base / "tree" / "a", src_base / "outside")
    with caplog.at_level(logging.WARNING):
        assert _mover(src_base / "tree", dst_base / "tree").move()
    assert caplog.messages[-1] == (
        "1 moved hardlinked file(s) also had links outside the moved sources; "
        "those links were left in place and no longer share data with the moved "
        "copies (use --outside-links=move to move them too)"
    )


@pytest.mark.spec("LINK-05")
def test_outside_links_move_reaches_the_cross_filesystem_mover(cross_fs):
    src_base, dst_base = cross_fs
    (src_base / "tree").mkdir()
    (src_base / "tree" / "a").write_text("x")
    os.link(src_base / "tree" / "a", src_base / "outside")
    mover = _mover(
        src_base / "tree", dst_base / "tree", dry_run=True, outside_links="move"
    )
    assert mover.move()
    assert mover.report.entries_moved == 2  # the outside link is planned too


@pytest.mark.spec("LINK-06", "OUT-02")
def test_a_source_moved_with_another_sources_group_is_not_moved_again(tmp_path, capsys):
    (tmp_path / "f").write_text("x")
    ledger = RunLedger(dry_run=False)
    ledger.moved_sources.add(tmp_path / "f")
    capsys.readouterr()
    mover = _mover(
        tmp_path / "f", tmp_path / "g", quiet=False, verbose=True, ledger=ledger
    )
    assert mover.move()
    assert _lines(capsys) == [f"Already moved with a hardlink group: {tmp_path / 'f'}"]


@pytest.mark.spec("DRY-03")
def test_a_dry_run_shows_the_question_and_assumes_yes(tmp_path, capsys):
    (tmp_path / "f").write_text("new")
    (tmp_path / "g").write_text("old")
    capsys.readouterr()
    mover = _mover(
        tmp_path / "f",
        tmp_path / "g",
        quiet=False,
        verbose=True,
        dry_run=True,
        interactive=True,
        ask=lambda q: pytest.fail("a dry run never asks"),
    )
    assert mover.move()
    assert f"Would ask: overwrite '{tmp_path / 'g'}'?" in _lines(capsys)
    assert (tmp_path / "g").read_text() == "old"


# --- the run ledger (CONFL-09, DRY-02, LINK-06) ------------------------------


@pytest.mark.spec("CONFL-09")
def test_an_entry_of_the_run_is_known_under_another_name(tmp_path):
    """Another name of the same entry: a hardlink here, a name differing only in
    case on FAT"""
    (tmp_path / "moved").write_text("x")
    os.link(tmp_path / "moved", tmp_path / "alias")
    ledger = RunLedger(dry_run=False)
    ledger.record(tmp_path / "moved")
    assert tmp_path / "alias" in ledger


@pytest.mark.spec("CONFL-09")
def test_a_tree_of_the_run_is_known_through_another_name(tmp_path):
    (tmp_path / "tree").mkdir()
    (tmp_path / "tree" / "f").write_text("x")
    os.symlink(tmp_path / "tree", tmp_path / "alias")
    ledger = RunLedger(dry_run=False)
    ledger.record_tree(tmp_path / "tree")
    assert tmp_path / "alias" / "f" in ledger


@pytest.mark.spec("CONFL-09")
def test_other_entries_are_not_of_the_run(tmp_path):
    (tmp_path / "moved").write_text("x")
    (tmp_path / "other").write_text("y")
    (tmp_path / "tree").mkdir()
    ledger = RunLedger(dry_run=False)
    ledger.record(tmp_path / "moved")
    ledger.record_tree(tmp_path / "tree")
    assert tmp_path / "other" not in ledger
    assert tmp_path / "missing" not in ledger


@pytest.mark.spec("CONFL-09")
def test_everything_under_a_tree_of_the_run_belongs_to_the_run(tmp_path):
    ledger = RunLedger(dry_run=False)
    ledger.record_tree(tmp_path / "moved")
    assert tmp_path / "moved" in ledger
    assert tmp_path / "moved" / "deep" / "entry" in ledger
    assert tmp_path / "other" not in ledger


@pytest.mark.spec("DRY-02")
def test_a_moved_source_is_gone_in_the_dry_run_view(tmp_path):
    (tmp_path / "f").write_text("x")
    ledger = RunLedger(dry_run=True)
    ledger.moved_sources.add(tmp_path / "f")
    with pytest.raises(FileNotFoundError) as exc:
        ledger.lstat(tmp_path / "f")
    assert exc.value.errno == errno.ENOENT
    assert exc.value.strerror == "moved earlier in this (dry) run"
    assert exc.value.filename == str(tmp_path / "f")


@pytest.mark.spec("DRY-02")
def test_a_planned_entry_takes_the_metadata_of_its_source(tmp_path):
    (tmp_path / "src").write_text("12345")
    ledger = RunLedger(dry_run=True)
    ledger.record(tmp_path / "planned", source=tmp_path / "src")
    ledger.record_tree(tmp_path / "tree", source=tmp_path)
    assert ledger.lstat(tmp_path / "planned").st_size == 5
    assert ledger.stat(tmp_path / "tree" / "src").st_size == 5


@pytest.mark.spec("LINK-06")
def test_other_sources_that_cannot_be_read_have_no_links(tmp_path):
    (tmp_path / "f").write_text("x")
    st = os.stat(tmp_path / "f")
    ledger = RunLedger(dry_run=False)
    ledger.plan_move(tmp_path / "f", tmp_path / "dest-f")
    ledger.plan_move(tmp_path / "missing", tmp_path / "dest-missing")
    ledger.plan_move(tmp_path, tmp_path / "dest-all")  # readable, no such key
    assert ledger.links_in_other_sources((st.st_dev, 0), tmp_path / "f") == []
