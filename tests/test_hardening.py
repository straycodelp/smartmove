"""Privilege bits, printing, signals and clashing links."""

import errno
import io
import json
import os
import signal
import stat
import sys

import pytest
from cli_runner import run_cli

from smartmove import cli
from smartmove.core import batches, filesystem, group_commit, transfer

SPECIAL_BITS = stat.S_ISUID | stat.S_ISGID


def _deny_chown(monkeypatch):
    def deny(path, uid, gid):
        raise PermissionError(1, "Operation not permitted", str(path))

    monkeypatch.setattr(transfer.os, "lchown", deny)


@pytest.mark.spec("META-04", "SAFE-06")
@pytest.mark.parametrize("options", [(), ("--verify",)])
@pytest.mark.parametrize("owned", [True, False])
def test_setuid_and_setgid_only_survive_with_the_owner(
    cross_fs, monkeypatch, options, owned
):
    src, dst = cross_fs
    (src / "f").write_text("x")
    os.chmod(src / "f", 0o6755)
    if not owned:
        _deny_chown(monkeypatch)

    result = run_cli(*options, src / "f", dst / "f")

    assert result.returncode == 0, result.stderr
    mode = stat.S_IMODE((dst / "f").stat().st_mode)
    assert mode == (0o6755 if owned else 0o755)


@pytest.mark.spec("ENTRY-06", "OUT-02")
@pytest.mark.parametrize("same_fs", [False, True])
@pytest.mark.parametrize("dry", [(), ("--dry-run",)])
def test_v_prints_a_name_the_output_cannot_encode(cross_fs, monkeypatch, same_fs, dry):
    src, dst = cross_fs
    name = os.fsdecode(b"a\xff")
    (src / "tree").mkdir()
    (src / "tree" / name).write_text("x")
    out = io.TextIOWrapper(io.BytesIO(), encoding="utf-8", errors="strict")
    monkeypatch.setattr(sys, "stdout", out)
    parser = cli.build_parser()
    target = (src if same_fs else dst) / "moved"
    target.mkdir()  # merged, so every entry is named
    args = parser.parse_args(["-v", "-T", *dry, str(src / "tree"), str(target)])

    report, _ = cli.run_all(args)
    out.flush()

    assert report.exit_code == 0
    assert b"a\\udcff" in out.buffer.getvalue()


@pytest.mark.spec("EXIT-04")
def test_sighup_interrupts_like_sigterm():
    before = signal.signal(signal.SIGHUP, signal.SIG_DFL)
    try:
        with pytest.raises(cli.Interrupted) as interrupted:
            with cli.interruptible():
                signal.raise_signal(signal.SIGHUP)
        assert interrupted.value.signum == signal.SIGHUP
        assert signal.getsignal(signal.SIGHUP) == signal.SIG_DFL
    finally:
        signal.signal(signal.SIGHUP, before)


@pytest.mark.spec("EXIT-04")
def test_an_ignored_sighup_stays_ignored():
    """nohup smv ... goes on when the terminal closes"""
    before = signal.signal(signal.SIGHUP, signal.SIG_IGN)
    try:
        with cli.interruptible():
            signal.raise_signal(signal.SIGHUP)
            assert signal.getsignal(signal.SIGHUP) == signal.SIG_IGN
    finally:
        signal.signal(signal.SIGHUP, before)


@pytest.mark.spec("LINK-02", "CONFL-09")
@pytest.mark.parametrize("dry", [(), ("--dry-run",)])
def test_two_links_that_would_get_one_name_are_not_merged(cross_fs, dry):
    src, dst = cross_fs
    (src / "x").mkdir()
    (src / "y").mkdir()
    (src / "x" / "f").write_text("linked")
    os.link(src / "x" / "f", src / "y" / "f")
    (dst / "f").write_text("old")

    result = run_cli("-f", *dry, src / "x" / "f", src / "y" / "f", dst)

    assert result.returncode == 2
    assert "Two links would get the same name" in result.stderr
    assert (src / "x" / "f").exists() and (src / "y" / "f").exists()
    assert (dst / "f").read_text() == "old"


@pytest.mark.spec("META-04")
@pytest.mark.parametrize("owned", [True, False])
def test_a_fifo_keeps_setuid_only_with_its_owner(cross_fs, monkeypatch, owned):
    src, dst = cross_fs
    os.mkfifo(src / "pipe")
    os.chmod(src / "pipe", 0o6750)
    if not owned:
        _deny_chown(monkeypatch)

    result = run_cli(src / "pipe", dst / "pipe")

    assert result.returncode == 0, result.stderr
    mode = stat.S_IMODE(os.lstat(dst / "pipe").st_mode)
    assert mode == (0o6750 if owned else 0o750)


@pytest.mark.spec("LINK-02", "CONFL-09")
def test_the_clashing_name_is_reported(cross_fs):
    src, dst = cross_fs
    (src / "x").mkdir()
    (src / "y").mkdir()
    (src / "x" / "f").write_text("linked")
    os.link(src / "x" / "f", src / "y" / "f")

    result = run_cli("--json", src / "x" / "f", src / "y" / "f", dst)

    assert json.loads(result.stdout)["moves"][0]["skipped"] == [
        {"path": str(dst / "f"), "reason": "Two links would get the same name"}
    ]


@pytest.mark.spec("SAFE-03")
def test_a_failed_flush_names_the_directory(cross_fs, monkeypatch):
    src, dst = cross_fs
    (src / "f").write_text("x")
    monkeypatch.setattr(transfer, "_libc_syncfs", lambda fd: -1)

    result = run_cli(src / "f", dst / "f")

    assert result.returncode == 1
    assert f"'{dst}'" in result.stderr
    assert (src / "f").exists()


@pytest.mark.spec("SAFE-05", "EXIT-04")
def test_an_interruption_waits_until_the_rollback_is_done(monkeypatch):
    from smartmove.core import filesystem as fs_module

    undone = []

    def undo(entry):
        if not undone:
            signal.raise_signal(signal.SIGINT)
        undone.append(entry)
        return True

    monkeypatch.setattr(batches, "undo_commit", undo)
    mover = object.__new__(fs_module.CrossFilesystemMover)
    with cli.interruptible():
        with pytest.raises(cli.Interrupted):
            mover._rollback(["a", "b", "c"])
    assert undone == ["c", "b", "a"]


@pytest.mark.spec("LINK-02", "LINK-06", "DRY-02")
def test_a_link_that_would_land_inside_another_link_is_not_moved(cross_fs):
    """p0/tree/a~ and p1/tree/a~/a are one inode: a~ cannot be both"""
    src, dst = cross_fs
    (src / "p0" / "tree").mkdir(parents=True)
    (src / "p1" / "tree" / "a~").mkdir(parents=True)
    (src / "p0" / "tree" / "a~").write_text("linked")
    os.link(src / "p0" / "tree" / "a~", src / "p1" / "tree" / "a~" / "a")
    sources = (src / "p0" / "tree", src / "p1" / "tree")

    documents = []
    for dry in (("--dry-run",), ()):
        result = run_cli(*dry, "--json", "--no-progress", *sources, f"{dst}/")
        documents.append(json.loads(result.stdout))

    keys = ("exit_code", "entries_moved", "hardlink_groups", "skipped")
    assert [{k: d[k] for k in keys} for d in documents][0] == {
        k: documents[1][k] for k in keys
    }
    assert documents[1]["moves"][0]["skipped"] == [
        {
            "path": str(dst / "tree" / "a~" / "a"),
            "reason": "A link would be placed inside another link of its group",
        }
    ]
    assert (src / "p0" / "tree" / "a~").read_text() == "linked"
    assert (src / "p1" / "tree" / "a~" / "a").read_text() == "linked"


@pytest.mark.spec("SAFE-05", "SAFE-06", "LINK-05")
@pytest.mark.parametrize(
    "stop, code",
    [
        (RuntimeError("Scanning / for hardlinks failed"), 1),
        (cli.Interrupted(signal.SIGTERM), 143),
        (BrokenPipeError(32, "Broken pipe"), 1),
    ],
    ids=["error", "signal", "output"],
)
def test_a_run_that_stops_halfway_takes_back_unflushed_copies(
    cross_fs, monkeypatch, stop, code
):
    src, dst = cross_fs
    (src / "tree").mkdir()
    for name in "abc":
        (src / "tree" / name).write_text(name)
    real_move_entry = filesystem.CrossFilesystemMover.move_entry
    calls = []

    def move_entry(self, source, dest, *args):
        calls.append(source)
        if len(calls) == 3:
            raise stop
        real_move_entry(self, source, dest, *args)

    monkeypatch.setattr(filesystem.CrossFilesystemMover, "move_entry", move_entry)

    result = run_cli("--no-progress", src / "tree", dst)

    assert result.returncode == code
    assert sorted(os.listdir(src / "tree")) == ["a", "b", "c"]
    assert [p for p in (dst / "tree").rglob("*") if p.is_file()] == []


@pytest.mark.spec("CONFL-05", "DRY-02", "ENTRY-04")
@pytest.mark.parametrize("dry", [(), ("--dry-run",)])
@pytest.mark.parametrize("same_fs", [False, True], ids=["cross-fs", "same-fs"])
def test_a_backup_name_longer_than_a_name_can_be_is_a_conflict(
    cross_fs, tmp_path, same_fs, dry
):
    src, dst = (tmp_path / "s", tmp_path / "d") if same_fs else cross_fs
    name = "n" * 255
    for base, content in ((src, "new"), (dst, "old")):
        base.mkdir(exist_ok=True)
        (base / name).write_text(content)

    result = run_cli("-b", "--json", "--no-progress", *dry, src / name, dst / name)

    assert result.returncode == 2, result.stderr
    assert json.loads(result.stdout)["skipped"] == [
        {"path": str(dst / name), "reason": "Backup name too long"}
    ]
    assert (src / name).read_text() == "new" and (dst / name).read_text() == "old"


@pytest.mark.spec("CONFL-05", "SAFE-05", "OUT-03")
def test_a_backup_put_back_is_not_counted(cross_fs, monkeypatch):
    src, dst = cross_fs
    (src / "f").write_text("new")
    (dst / "f").write_text("old")
    monkeypatch.setattr(batches, "source_unchanged", lambda source, st: False)

    result = run_cli("-b", "--json", "--no-progress", src / "f", dst / "f")

    document = json.loads(result.stdout)
    assert result.returncode == 1
    assert document["backups_created"] == 0 and len(document["failed"]) == 1
    assert (dst / "f").read_text() == "old" and not (dst / "f~").exists()
    assert (src / "f").read_text() == "new"


def _three_files(src):
    (src / "tree").mkdir()
    for name in "abc":
        (src / "tree" / name).write_text(name)


def _left_in_place(src, dst):
    return (
        sorted(os.listdir(src / "tree")),
        sorted(str(p.relative_to(dst)) for p in dst.rglob("*") if p.is_file()),
    )


@pytest.mark.spec("SAFE-05", "EXIT-04")
def test_a_signal_during_the_flush_takes_back_the_batch(cross_fs, monkeypatch):
    src, dst = cross_fs
    _three_files(src)

    def interrupted(directory, fd):
        raise cli.Interrupted(signal.SIGINT)

    monkeypatch.setattr(batches, "sync_filesystem", interrupted)

    result = run_cli("--json", "--no-progress", src / "tree", dst)

    assert result.returncode == 130
    assert _left_in_place(src, dst) == (["a", "b", "c"], [])
    assert len(json.loads(result.stdout)["failed"]) == 3


@pytest.mark.spec("SAFE-05", "EXIT-04")
def test_a_signal_while_sources_are_removed_takes_back_the_rest(cross_fs, monkeypatch):
    src, dst = cross_fs
    _three_files(src)
    real_unlink, calls = os.unlink, []

    def unlink(path, *args, **kwargs):
        if os.path.dirname(path) == str(src / "tree"):
            calls.append(path)
            if len(calls) == 2:
                os.kill(os.getpid(), signal.SIGINT)  # acts once b is done
        return real_unlink(path, *args, **kwargs)

    monkeypatch.setattr(filesystem.os, "unlink", unlink)

    result = run_cli("--json", "--no-progress", src / "tree", dst)

    assert result.returncode == 130
    assert _left_in_place(src, dst) == (["c"], ["tree/a", "tree/b"])
    document = json.loads(result.stdout)
    assert document["entries_moved"] == 2 and len(document["failed"]) == 1


@pytest.mark.spec("SAFE-05", "EXIT-04")
def test_a_signal_while_a_group_is_committed_takes_it_back(cross_fs, monkeypatch):
    src, dst = cross_fs
    (src / "tree").mkdir()
    (src / "tree" / "a").write_text("linked")
    os.link(src / "tree" / "a", src / "tree" / "b")
    real_commit, calls = group_commit.commit, []

    def commit(*args, **kwargs):
        calls.append(real_commit(*args, **kwargs))
        if len(calls) == 1:
            os.kill(os.getpid(), signal.SIGINT)  # right after the first link
        return calls[-1]

    monkeypatch.setattr(group_commit, "commit", commit)

    result = run_cli("--json", "--no-progress", src / "tree", dst)

    assert result.returncode == 130
    assert _left_in_place(src, dst) == (["a", "b"], [])
    assert len(json.loads(result.stdout)["failed"]) == 1


@pytest.mark.spec("SAFE-05", "EXIT-04")
def test_a_second_signal_waits_for_the_whole_rollback(cross_fs, monkeypatch):
    src, dst = cross_fs
    _three_files(src)
    real_move_entry = filesystem.CrossFilesystemMover.move_entry
    real_undo, undone = transfer.undo_commit, []

    def move_entry(self, source, dest, *args):
        if source.name == "c":
            raise cli.Interrupted(signal.SIGINT)  # a and b are queued
        real_move_entry(self, source, dest, *args)

    def undo_commit(entry):
        if not undone:
            os.kill(os.getpid(), signal.SIGINT)  # the second Ctrl-C
        undone.append(entry)
        return real_undo(entry)

    monkeypatch.setattr(filesystem.CrossFilesystemMover, "move_entry", move_entry)
    monkeypatch.setattr(batches, "undo_commit", undo_commit)

    result = run_cli("--no-progress", src / "tree", dst)

    assert result.returncode == 130
    assert _left_in_place(src, dst) == (["a", "b", "c"], [])


@pytest.mark.spec("CONFL-05", "DRY-02")
@pytest.mark.parametrize("dry", [(), ("--dry-run",)])
def test_the_name_limit_is_the_one_the_filesystem_states(cross_fs, monkeypatch, dry):
    src, dst = cross_fs
    name = "n" * 255
    (src / name).write_text("new")
    (dst / name).write_text("old")
    monkeypatch.setattr(transfer.os, "pathconf", lambda path, what: 300)

    def too_long(source, target):
        raise OSError(errno.ENAMETOOLONG, "File name too long", str(target))

    monkeypatch.setattr(transfer, "_hardlink", too_long)  # the limit said more

    result = run_cli("-b", "--json", "--no-progress", *dry, src / name, dst / name)

    document = json.loads(result.stdout)
    if dry:  # 256 bytes fit the stated limit
        assert result.returncode == 0 and document["backups_created"] == 1
    else:
        assert result.returncode == 2, result.stderr
        assert document["skipped"] == [
            {"path": str(dst / name), "reason": "Backup name too long"}
        ]
        assert (dst / name).read_text() == "old"
