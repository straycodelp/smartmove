"""Contracts of same-filesystem moves and merges: report entries, warnings,
the -v transcript, backups, EXDEV handling."""

from __future__ import annotations

import errno
import json
import logging
import os
import re
from pathlib import Path

import pytest
from cli_runner import run_cli

from smartmove.core import merge as merge_module
from smartmove.core.ledger import RunLedger
from smartmove.core.mover import FileMover

TIMESTAMP = r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2},\d{3} - "


def _tree(root, files):
    for rel, content in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)


def _move(src, dst, **kwargs):
    kwargs.setdefault("quiet", True)
    kwargs.setdefault("show_progress", False)
    mover = FileMover(src, dst, no_target_directory=True, **kwargs)
    mover.move()
    return mover


def _lines(capsys):
    lines = capsys.readouterr().out.splitlines()
    for line in lines:
        assert re.match(TIMESTAMP, line), line
    return [re.sub(TIMESTAMP, "", line) for line in lines]


@pytest.fixture
def trees(tmp_path):
    src, dst = tmp_path / "src", tmp_path / "dst"
    _tree(src, {"a": "new a", "sub/b": "new b"})
    dst.mkdir()
    return src, dst


# --- report entries and warnings (CONFL-01..10) -----------------------------


@pytest.mark.spec("CONFL-01", "CONFL-02")
def test_a_file_where_a_directory_is_is_reported(trees, caplog):
    src, dst = trees
    (dst / "a").mkdir()
    with caplog.at_level(logging.WARNING):
        mover = _move(src, dst)
    reason = "Cannot replace a directory with a file or vice versa"
    assert mover.report.skipped == [(dst / "a", reason)]
    assert f"{reason}, skipped: {dst / 'a'}" in caplog.messages


@pytest.mark.spec("CONFL-10")
def test_another_link_of_the_same_file_is_a_conflict(trees, caplog):
    src, dst = trees
    os.link(src / "a", dst / "a")
    with caplog.at_level(logging.WARNING):
        mover = _move(src, dst)
    reason = "Source and destination are the same file"
    assert mover.report.skipped == [(dst / "a", reason)]
    assert f"{reason}, skipped: {dst / 'a'}" in caplog.messages
    assert (src / "a").exists()


@pytest.mark.spec("CONFL-09")
def test_an_entry_created_by_this_run_is_never_replaced(trees, caplog):
    src, dst = trees
    (dst / "a").write_text("moved earlier")
    ledger = RunLedger(dry_run=False)
    ledger.record(dst / "a")
    with caplog.at_level(logging.WARNING):
        mover = _move(src, dst, force=True, ledger=ledger)
    reason = "Would overwrite an entry created earlier in this run"
    assert mover.report.skipped == [(dst / "a", reason)]
    assert f"{reason}, skipped: {dst / 'a'}" in caplog.messages
    assert (dst / "a").read_text() == "moved earlier"


@pytest.mark.spec("CONFL-03")
def test_an_existing_file_is_skipped_with_a_hint(trees, caplog):
    src, dst = trees
    (dst / "a").write_text("old")
    with caplog.at_level(logging.WARNING):
        mover = _move(src, dst)
    assert mover.report.skipped == [(dst / "a", "Destination exists")]
    assert (
        f"Destination exists, skipped: {dst / 'a'} (use --force to overwrite)"
        in caplog.messages
    )


@pytest.mark.spec("CONFL-07")
def test_a_declined_question_is_skipped_without_a_hint(trees, caplog):
    src, dst = trees
    (dst / "a").write_text("old")
    with caplog.at_level(logging.WARNING):
        mover = _move(src, dst, interactive=True, ask=lambda q: False)
    assert mover.report.skipped == [(dst / "a", "Not confirmed")]
    assert f"Not confirmed, skipped: {dst / 'a'}" in caplog.messages


@pytest.mark.spec("SAFE-01")
def test_a_name_taken_during_the_rename_is_skipped(trees, monkeypatch, caplog):
    src, dst = trees
    (dst / "sub").mkdir()  # merge, so entries are renamed one by one

    def taken(source, dest):
        raise FileExistsError(errno.EEXIST, "File exists", str(dest))

    monkeypatch.setattr(merge_module, "rename_no_clobber", taken)
    with caplog.at_level(logging.WARNING):
        mover = _move(src, dst)
    assert sorted(mover.report.skipped) == [
        (dst / "a", "Destination exists"),
        (dst / "sub" / "b", "Destination exists"),
    ]
    assert (
        f"Destination exists, skipped: {dst / 'a'} (use --force to overwrite)"
        in caplog.messages
    )


@pytest.mark.spec("ENTRY-04")
def test_an_unreadable_directory_is_reported(trees):
    if os.geteuid() == 0:
        pytest.skip("root reads every directory")
    src, dst = trees
    (dst / "sub").mkdir()
    os.chmod(src / "sub", 0)
    try:
        mover = _move(src, dst)
    finally:
        os.chmod(src / "sub", 0o755)
    assert mover.report.failed == [
        (src / "sub", "Cannot read directory, left in place: Permission denied")
    ]


@pytest.mark.spec("OPER-05", "CONFL-01")
def test_a_symlink_to_a_directory_is_never_merged_into(tmp_path):
    src, dst, elsewhere = tmp_path / "src", tmp_path / "dst", tmp_path / "elsewhere"
    _tree(elsewhere, {"precious": "not part of the move"})
    src.mkdir()
    (src / "link").symlink_to(elsewhere)
    (dst / "link").mkdir(parents=True)

    mover = _move(src, dst)

    assert mover.report.skipped == [
        (dst / "link", "Cannot replace a directory with a file or vice versa")
    ]
    assert (elsewhere / "precious").read_text() == "not part of the move"
    assert (src / "link").is_symlink()


# --- rename errors (METHOD-03) -----------------------------------------------


@pytest.mark.spec("METHOD-03")
def test_a_failed_rename_inside_a_merge_is_reported(trees, monkeypatch):
    src, dst = trees
    (dst / "sub").mkdir()

    def fail(source, dest):
        raise OSError(errno.EIO, "I/O error")

    monkeypatch.setattr(merge_module, "rename_no_clobber", fail)
    mover = _move(src, dst)

    reason = "Move failed, source kept: [Errno 5] I/O error"
    assert sorted(mover.report.failed) == [
        (src / "a", reason),
        (src / "sub" / "b", reason),
    ]
    assert (src / "a").exists()


@pytest.mark.spec("METHOD-03")
def test_a_cross_device_rename_inside_a_merge_copies_that_entry(trees, monkeypatch):
    """A mount the mount table did not show: rename refuses, the entry is copied"""
    src, dst = trees
    (dst / "sub").mkdir()

    def refuse(source, dest):
        raise OSError(errno.EXDEV, "Invalid cross-device link")

    monkeypatch.setattr(merge_module, "rename_no_clobber", refuse)
    mover = _move(src, dst)

    assert mover.report.failed == []
    assert (mover.report.entries_moved, mover.report.method) == (2, "mixed")
    assert (dst / "a").read_text() == "new a"
    assert (dst / "sub" / "b").read_text() == "new b"
    assert not (src / "a").exists()


@pytest.mark.spec("METHOD-03")
def test_a_cross_device_rename_of_the_source_falls_back_to_copying(
    tmp_path, monkeypatch
):
    (tmp_path / "f").write_text("x")
    real = merge_module.rename_no_clobber

    def exdev(source, dest):
        if source == tmp_path / "f":
            raise OSError(errno.EXDEV, "Invalid cross-device link")
        return real(source, dest)

    monkeypatch.setattr(merge_module, "rename_no_clobber", exdev)
    mover = _move(tmp_path / "f", tmp_path / "g")

    assert mover.report.method == "copy"
    assert mover.report.ok
    assert (tmp_path / "g").read_text() == "x" and not (tmp_path / "f").exists()


# --- backups (CONFL-05, CONFL-09, DRY-02) ------------------------------------


@pytest.mark.spec("CONFL-05", "DRY-02")
@pytest.mark.parametrize("dry_run", [False, True])
def test_every_backup_is_counted(trees, dry_run):
    src, dst = trees
    (dst / "a").write_text("old a")
    (dst / "sub").mkdir()
    (dst / "sub" / "b").write_text("old b")
    mover = _move(src, dst, backup=True, dry_run=dry_run)
    assert mover.report.backups_created == 2


@pytest.mark.spec("CONFL-05", "CONFL-09")
def test_a_backup_never_takes_a_name_of_this_run(trees):
    src, dst = trees
    (dst / "a").write_text("old")
    ledger = RunLedger(dry_run=False)
    ledger.record(dst / "a~")  # planned by this run, not on disk yet
    _move(src / "a", dst / "a", backup=True, ledger=ledger)
    assert (dst / "a.~1~").read_text() == "old"
    assert not (dst / "a~").exists()


@pytest.mark.spec("DRY-02")
def test_a_dry_run_sees_moved_sources_as_gone(trees):
    src, dst = trees
    ledger = RunLedger(dry_run=True)
    _move(src / "a", dst / "a", dry_run=True, ledger=ledger)
    assert not ledger.lexists(src / "a")
    assert (src / "a").exists()


# --- the -v transcript (OUT-02) ----------------------------------------------


@pytest.mark.spec("OUT-02")
def test_verbose_transcript_of_a_merge(trees, capsys):
    src, dst = trees
    (dst / "sub").mkdir()
    (dst / "a").write_text("old")
    capsys.readouterr()
    _move(src, dst, quiet=False, verbose=True, force=True)
    assert _lines(capsys) == [
        f"✓ Moved: {src / 'a'} → {dst / 'a'}",
        f"✓ Moved: {src / 'sub' / 'b'} → {dst / 'sub' / 'b'}",
        f"✓ Removed empty directory: {src / 'sub'}",
        f"✓ Removed empty directory: {src}",
        "Operation completed successfully",
    ]


@pytest.mark.spec("OUT-02", "DRY-01")
def test_verbose_transcript_of_a_dry_run_merge(trees, capsys):
    src, dst = trees
    (dst / "sub").mkdir()
    (dst / "a").write_text("old")
    capsys.readouterr()
    _move(src, dst, quiet=False, verbose=True, force=True, dry_run=True)
    assert _lines(capsys) == [
        "DRY RUN - Previewing actions only",
        f"Would replace: {src / 'a'} → {dst / 'a'}",
        f"Would move: {src / 'sub' / 'b'} → {dst / 'sub' / 'b'}",
        "Would complete operation",
    ]


@pytest.mark.spec("OUT-02", "CONFL-06")
def test_verbose_transcript_of_skips_and_up_to_date_files(trees, capsys):
    src, dst = trees
    os.utime(src / "a", (1_000_000_000, 1_000_000_000))
    (dst / "a").write_text("newer destination")
    (dst / "sub").mkdir()
    (dst / "sub" / "b").write_text("old")
    os.utime(dst / "sub" / "b", (1_000_000_000, 1_000_000_000))
    capsys.readouterr()
    _move(src / "a", dst / "a", quiet=False, verbose=True, update=True)
    _move(src / "sub" / "b", dst / "sub" / "b", quiet=False, verbose=True)
    _move(src / "sub" / "b", dst / "sub" / "b", quiet=False, verbose=True, dry_run=True)
    assert _lines(capsys) == [
        f"Up to date, left in place: {dst / 'a'}",
        "Operation completed successfully",
        f"Skipped: {dst / 'sub' / 'b'}",
        "DRY RUN - Previewing actions only",
        f"Would skip: {dst / 'sub' / 'b'}",
    ]


@pytest.mark.spec("CONFL-05")
def test_no_free_backup_name_is_a_conflict_on_the_same_filesystem(trees, monkeypatch):
    from smartmove.core import transfer

    src, dst = trees
    (dst / "a").write_text("old")
    (dst / "a~").write_text("taken")
    monkeypatch.setattr(transfer, "MAX_BACKUP_NUMBER", 0)
    mover = _move(src / "a", dst / "a", backup=True)
    assert mover.report.skipped == [(dst / "a", "No free backup name")]
    assert (dst / "a").read_text() == "old" and (src / "a").exists()


@pytest.mark.spec("OUT-01")
def test_a_failed_rename_is_an_error_naming_the_source(trees, monkeypatch, caplog):
    src, dst = trees

    def fail(source, dest):
        raise OSError(errno.EIO, "I/O error")

    monkeypatch.setattr(merge_module, "rename_no_clobber", fail)
    with caplog.at_level(logging.ERROR):
        _move(src / "a", dst / "a")
    assert (
        f"Move failed, source kept: [Errno 5] I/O error: {src / 'a'}" in caplog.messages
    )


@pytest.mark.spec("DRY-02")
def test_a_dry_run_without_a_given_ledger_still_plans(trees):
    src, dst = trees
    mover = FileMover(src / "a", dst / "a", dry_run=True, quiet=True)
    mover.move()
    assert not mover.ledger.lexists(src / "a")  # planned as moved
    assert (src / "a").exists()


@pytest.mark.spec("DRY-02", "LINK-06")
def test_a_dry_run_sees_inside_a_tree_renamed_by_an_earlier_source(tmp_path):
    """The innermost renamed tree stands for what lies under it"""
    for n in range(3):
        (tmp_path / f"p{n}" / "tree").mkdir(parents=True)
    (tmp_path / "p1" / "tree" / "a").mkdir()
    (tmp_path / "p1" / "tree" / "a" / "a").write_text("file")
    (tmp_path / "p2" / "tree" / "a" / "a").mkdir(parents=True)
    (tmp_path / "d").mkdir()
    sources = [tmp_path / f"p{n}" / "tree" for n in range(3)]

    reports = []
    for dry in (("--dry-run",), ()):
        result = run_cli(*dry, "--json", "--no-progress", *sources, f"{tmp_path}/d/")
        document = json.loads(result.stdout)
        reports.append(
            (result.returncode, document["entries_moved"], document["skipped"])
        )

    assert reports[0] == reports[1]
    assert reports[1][0] == 2 and len(reports[1][2]) == 1


@pytest.mark.spec("CONFL-01", "EXIT-02")
@pytest.mark.parametrize("dry", [(), ("--dry-run",)])
def test_a_file_named_as_a_directory_is_a_conflict(tmp_path, dry):
    (tmp_path / "src").write_text("data")
    (tmp_path / "afile").write_text("other")

    result = run_cli(
        *dry, "--json", "--no-progress", tmp_path / "src", f"{tmp_path}/afile/"
    )

    assert result.returncode == 2, result.stderr
    assert json.loads(result.stdout)["skipped"] == [
        {
            "path": str(tmp_path / "afile"),
            "reason": "Destination parent is not a directory",
        }
    ]
    assert (tmp_path / "src").read_text() == "data"


@pytest.mark.spec("ENTRY-04", "EXIT-03")
def test_a_destination_that_cannot_be_examined_fails_alone_in_a_merge(
    tmp_path, monkeypatch
):
    _tree(tmp_path / "s", {"long": "1", "ok": "2"})
    (tmp_path / "d" / "s").mkdir(parents=True)
    real_lstat = RunLedger.lstat

    def lstat(self, path):
        if Path(path).name == "long":
            raise OSError(errno.ENAMETOOLONG, "File name too long", str(path))
        return real_lstat(self, path)

    monkeypatch.setattr(RunLedger, "lstat", lstat)

    result = run_cli("--json", "--no-progress", tmp_path / "s", f"{tmp_path}/d/")

    assert result.returncode == 1, result.stderr
    document = json.loads(result.stdout)
    assert document["entries_moved"] == 1
    assert document["failed"] == [
        {
            "path": str(tmp_path / "s" / "long"),
            "reason": f"Cannot check the destination {tmp_path / 'd' / 's' / 'long'}: "
            f"[Errno 36] File name too long: '{tmp_path / 'd' / 's' / 'long'}'",
        }
    ]
    assert (tmp_path / "s" / "long").read_text() == "1"
