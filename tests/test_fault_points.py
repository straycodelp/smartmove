"""
Deterministic fault injection at every step of a move (SAFE-03..07, EXIT-04).

A driver runs the real CLI in a subprocess and wraps one step of the pipeline
(copy, commit, backup, flush, unlink, link, directory metadata, rename). At its
N-th call it either signals itself (SIGINT) or fails with EIO, before or after
the real step runs. Batches are shrunk to 2 entries so there are several
flushes and deletions to hit. A marker file proves the fault actually fired;
cases where it did not are skipped, not counted as passed.

After every case: no source content is lost, no pre-existing destination file
is lost (a backup must survive), no temporary file is left behind, and the exit
status is consistent (130 after SIGINT; 0 only if everything moved).
"""

from __future__ import annotations

import itertools
import os
import subprocess
import sys
import textwrap

import pytest

DRIVER = textwrap.dedent("""
    import errno, importlib, os, signal, sys
    from pathlib import Path
    from smartmove.core import filesystem

    target, when, action, at, marker = sys.argv[1:6]
    module_name, _, attr = target.rpartition(".")
    module = importlib.import_module(module_name)
    real = getattr(module, attr)
    calls = []
    filesystem.SYNC_BATCH_MAX_ENTRIES = 2

    def fire():
        Path(marker).write_text("fired")
        if action == "SIGINT":
            os.kill(os.getpid(), signal.SIGINT)
        else:
            raise OSError(errno.EIO, "injected I/O error")

    def wrapper(*args, **kwargs):
        calls.append(1)
        hit = len(calls) == int(at)
        if hit and when == "before":
            fire()
        result = real(*args, **kwargs)
        if hit and when == "after":
            fire()
        return result

    setattr(module, attr, wrapper)
    from smartmove.cli import main
    sys.argv = ["smv", *sys.argv[6:]]
    main()
    """)

CROSS_FS_POINTS = [
    "smartmove.core.filesystem.copy_regular",
    "smartmove.core.filesystem.commit",
    "smartmove.core.transfer.take_backup",
    "smartmove.core.filesystem.sync_filesystem",
    "smartmove.core.filesystem.apply_directory_metadata",
    "os.unlink",
    "os.link",
]
SAME_FS_POINTS = [
    "smartmove.core.merge.rename_no_clobber",
    "smartmove.core.merge.rename_replacing",
    "smartmove.core.transfer.take_backup",
    "os.link",
    "os.unlink",
]


def _build(src, dst):
    """Sources with files, a hardlink group, a symlink and a subdirectory;
    the destination already holds a conflicting file (backed up with -b)."""
    manifest = {}
    for i in range(5):
        path = src / ("sub" if i % 2 else ".") / f"f{i}.txt"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"file {i}")
        manifest[f"f{i}.txt"] = f"file {i}"
    (src / "h1").write_text("linked")
    os.link(src / "h1", src / "sub" / "h2")
    manifest["h1"] = manifest["h2"] = "linked"
    os.symlink("f0.txt", src / "lnk")
    dst.mkdir(parents=True, exist_ok=True)
    (dst / "f0.txt").write_text("old destination f0")
    os.utime(dst / "f0.txt", (1, 1))
    return manifest


def _contents(*roots):
    found = []
    for root in roots:
        for dirpath, _dirs, files in os.walk(root):
            for name in files:
                path = os.path.join(dirpath, name)
                if not os.path.islink(path):
                    with open(path) as f:
                        found.append(f.read())
    return found


def _cases():
    for topology, points in (
        ("cross-fs", CROSS_FS_POINTS),
        ("same-fs", SAME_FS_POINTS),
    ):
        for point, when, action, at, options in itertools.product(
            points, ("before", "after"), ("SIGINT", "EIO"), (1, 3), ("", "-b")
        ):
            case_id = f"{topology}-{point.rsplit('.', 1)[-1]}-{when}-{action}-{at}"
            case_id += f"-{options.lstrip('-') or 'default'}"
            yield pytest.param(topology, point, when, action, at, options, id=case_id)


@pytest.mark.spec("SAFE-03", "SAFE-05", "SAFE-06", "SAFE-07", "EXIT-04", "META-02")
@pytest.mark.parametrize("topology, point, when, action, at, options", list(_cases()))
def test_fault_at_every_step(
    topology, point, when, action, at, options, tmp_path, request
):
    if topology == "cross-fs":
        src_base, dst_base = request.getfixturevalue("cross_fs")
    else:
        src_base, dst_base = tmp_path / "s", tmp_path / "d"
    src, dst = src_base / "tree", dst_base / "tree"
    manifest = _build(src, dst)
    driver, marker = tmp_path / "driver.py", tmp_path / "fired"
    driver.write_text(DRIVER)
    args = [str(driver), point, when, action, str(at), str(marker)]
    args += [a for a in (options,) if a] + [
        "-q",
        "--no-progress",
        str(src),
        str(dst_base),
    ]

    result = subprocess.run(
        [sys.executable, *args], capture_output=True, text=True, timeout=60
    )

    if not marker.exists():
        pytest.skip("this step does not run that many times in this scenario")
    after = _contents(src, dst)
    for name, content in manifest.items():
        assert content in after, f"data lost: {name}\n{result.stderr}"
    if options == "-b":
        assert "old destination f0" in after, "a backup was lost"
    leftovers = [p for p in dst_base.rglob("*") if ".smartmove" in p.name]
    assert leftovers == [], leftovers
    for dest_dir in [p for p in dst.rglob("*") if p.is_dir() and not p.is_symlink()]:
        source_dir = src / dest_dir.relative_to(dst)
        if source_dir.is_dir():  # META-02, also after an interruption
            assert (dest_dir.stat().st_mode & 0o7777) == (
                source_dir.stat().st_mode & 0o7777
            ), f"directory metadata not applied: {dest_dir}"
    if action == "SIGINT":
        assert result.returncode == 130, result.stderr
    if result.returncode == 0:
        assert not src.exists(), "exit status 0 although the source is still there"
