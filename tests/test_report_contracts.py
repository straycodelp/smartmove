"""MoveReport: summary line, sizes, totals of several sources, JSON."""

from pathlib import Path

import pytest

from smartmove.core.report import MoveReport, human_bytes

KIB = 1024
MIB = KIB * KIB
TIB = MIB * MIB


@pytest.mark.spec("OUT-03")
@pytest.mark.parametrize(
    "size, text",
    [
        (0, "0 B"),
        (1023, "1023 B"),
        (KIB, "1.0 KiB"),
        (KIB + KIB // 2, "1.5 KiB"),
        (MIB - 1, "1024.0 KiB"),
        (MIB, "1.0 MiB"),
        (MIB * KIB, "1.0 GiB"),
        (TIB, "1.0 TiB"),
        (TIB * KIB, "1024.0 TiB"),
    ],
)
def test_human_bytes(size, text):
    assert human_bytes(size) == text


@pytest.mark.spec("OUT-03")
def test_summary_line_of_a_copy():
    report = MoveReport(entries_moved=3, bytes_copied=3 * MIB, hardlink_groups=1)
    report.skip(Path("/d/a"), "exists")
    report.fail(Path("/d/b"), "denied")
    report.fail(Path("/d/c"), "denied")

    assert report.summary_line() == (
        "Moved 3 entries, 3.0 MiB copied, 1 hardlink group; 1 skipped, 2 failed"
    )


@pytest.mark.spec("OUT-03", "DRY-01")
def test_summary_line_of_a_dry_run_rename():
    report = MoveReport(
        dry_run=True, method="rename", entries_moved=2, hardlink_groups=2
    )

    assert report.summary_line() == (
        "Would move 2 entries, renamed in place, 2 hardlink groups; 0 skipped, 0 failed"
    )


@pytest.mark.spec("OUT-03")
def test_summary_line_counts_up_to_date_and_backups():
    report = MoveReport(entries_moved=1, bytes_copied=5, backups_created=4)
    report.up_to_date.extend([Path("/d/x"), Path("/d/y")])

    assert report.summary_line() == (
        "Moved 1 entries, 5 B copied, 0 hardlink groups; 0 skipped, 0 failed"
        ", 2 already up to date, 4 backed up"
    )


def test_record_moved_ignores_inodes_without_entries():
    report = MoveReport()

    report.record_moved(0, 100, linked=True)

    assert (report.entries_moved, report.bytes_copied, report.hardlink_groups) == (
        0,
        0,
        0,
    )


@pytest.mark.spec("OUT-04")
def test_to_dict_lists_failures_as_path_and_reason():
    report = MoveReport()
    report.fail(Path("/d/b"), "denied")

    assert report.to_dict()["failed"] == [{"path": "/d/b", "reason": "denied"}]


def _move(**fields):
    return MoveReport(destination="/d", **fields)


@pytest.mark.spec("OUT-04", "EXIT-03")
def test_aggregate_adds_every_counter():
    first = _move(
        source="/s1",
        entries_moved=1,
        bytes_copied=10,
        hardlink_groups=1,
        directories_created=2,
        backups_created=3,
        reflinked_files=5,
        verified_files=4,
    )
    second = _move(
        source="/s2",
        entries_moved=5,
        bytes_copied=20,
        hardlink_groups=6,
        directories_created=7,
        backups_created=8,
        reflinked_files=6,
        verified_files=9,
    )

    total = MoveReport.aggregate([first, second], "/d")

    assert total.to_dict() == {
        "status": "ok",
        "exit_code": 0,
        "source": "",
        "destination": "/d",
        "dry_run": False,
        "method": "copy",
        "entries_moved": 6,
        "bytes_copied": 30,
        "hardlink_groups": 7,
        "directories_created": 9,
        "backups_created": 11,
        "reflinked_files": 11,
        "verified_files": 13,
        "up_to_date": [],
        "outside_links": [],
        "skipped": [],
        "failed": [],
        "error": None,
    }


@pytest.mark.spec("OUT-04")
@pytest.mark.parametrize(
    "methods, total",
    [
        (["rename"], "rename"),
        (["rename", "rename"], "rename"),
        (["copy", "rename"], "mixed"),
    ],
)
def test_aggregate_method(methods, total):
    reports = [_move(method=m) for m in methods]

    assert MoveReport.aggregate(reports, "/d").method == total


@pytest.mark.spec("DRY-01")
@pytest.mark.parametrize(
    "flags, total", [([False, False], False), ([False, True], True)]
)
def test_aggregate_dry_run(flags, total):
    reports = [_move(dry_run=f) for f in flags]

    assert MoveReport.aggregate(reports, "/d").dry_run is total


@pytest.mark.spec("EXIT-03")
def test_aggregate_counts_a_move_that_could_not_start_as_failed():
    started = _move(source="/s1", entries_moved=1)
    started.skip(Path("/d/a"), "exists")
    not_started = _move(source="/s2", error="no such file")

    total = MoveReport.aggregate([started, not_started], "/d")

    assert total.skipped == [(Path("/d/a"), "exists")]
    assert total.failed == [(Path("/s2"), "no such file")]
    assert total.error is None
    assert total.exit_code == 1


@pytest.mark.spec("EXIT-04")
def test_aggregate_keeps_the_interrupting_signal():
    reports = [_move(), _move(interrupted=15), _move()]

    total = MoveReport.aggregate(reports, "/d")

    assert total.interrupted == 15
    assert total.exit_code == 143


def test_aggregate_without_interruption():
    assert MoveReport.aggregate([_move(), _move()], "/d").interrupted is None


@pytest.mark.spec("OUT-03", "METHOD-03")
def test_summary_line_of_a_move_partly_copied():
    report = MoveReport(method="mixed", entries_moved=3, bytes_copied=2 * MIB)

    assert report.summary_line() == (
        "Moved 3 entries, 2.0 MiB copied, the rest renamed in place, "
        "0 hardlink groups; 0 skipped, 0 failed"
    )
