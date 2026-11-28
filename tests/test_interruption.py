"""
Interruption tests: SIGINT/SIGTERM in the middle of a real cross-filesystem move.

The CLI runs in a subprocess. A small driver slows down each copy (test-side
only, no production hook) so the signal lands at a reproducible stage:
before the first durability flush, and after some sources were deleted.

Invariant: every file still exists, with its original content, at the source
or at the destination (possibly both). No temporary file is left behind.
"""

import os
import signal
import stat
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

from smartmove.core.filesystem import SYNC_BATCH_MAX_ENTRIES

FILES = SYNC_BATCH_MAX_ENTRIES + 400
GROUPS = 50

DRIVER = textwrap.dedent("""
    import shutil, sys, time
    real_copyfile = shutil.copyfile

    def slow_copyfile(*args, **kwargs):
        time.sleep(0.002)
        return real_copyfile(*args, **kwargs)

    shutil.copyfile = slow_copyfile
    from smartmove.cli import main
    sys.argv = ["smv", *sys.argv[1:]]
    main()
    """)


def _build_tree(src: Path):
    """Regular files plus hardlink groups; returns {relative path: content}"""
    manifest = {}
    for i in range(FILES):
        rel = Path(f"dir_{i % 20:02d}") / f"f_{i}.txt"
        manifest[rel] = f"file {i} ".encode() * 20
        (src / rel).parent.mkdir(parents=True, exist_ok=True)
        (src / rel).write_bytes(manifest[rel])
    (src / "links").mkdir()
    for g in range(GROUPS):
        rel = Path(f"dir_{g % 20:02d}") / f"group_{g}.txt"
        link_rel = Path("links") / f"group_{g}_link.txt"
        manifest[rel] = manifest[link_rel] = f"group {g} ".encode() * 20
        (src / rel).write_bytes(manifest[rel])
        os.link(src / rel, src / link_rel)
    return manifest


def _count_files(root: Path):
    if not root.exists():
        return 0
    return sum(len(files) for _r, _d, files in os.walk(root))


def _wait_until(predicate, timeout=60):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.005)
    return False


@pytest.mark.parametrize("sig", [signal.SIGINT, signal.SIGTERM], ids=["INT", "TERM"])
@pytest.mark.parametrize(
    "stage", ["before-first-flush", "after-first-flush"], ids=lambda s: s
)
@pytest.mark.spec("SAFE-06", "SAFE-07", "META-02")
def test_interrupted_move_never_loses_data(cross_fs, tmp_path, sig, stage):
    src_base, dst_base = cross_fs
    src = src_base / "tree"
    manifest = _build_tree(src)
    dest = dst_base / "tree"
    driver = tmp_path / "driver.py"
    driver.write_text(DRIVER)

    proc = subprocess.Popen(
        [sys.executable, str(driver), str(src), str(dest), "--no-progress", "-q"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )
    try:
        if stage == "before-first-flush":
            reached = _wait_until(lambda: _count_files(dest) >= 50)
        else:
            reached = _wait_until(
                lambda: _count_files(src) <= len(manifest) - SYNC_BATCH_MAX_ENTRIES
            )
        assert reached, "move did not reach the expected stage"
        proc.send_signal(sig)
        proc.wait(timeout=60)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()

    assert proc.returncode != 0, "the move must have been interrupted"

    deleted = 0
    for rel, content in manifest.items():
        copies = [p for p in (src / rel, dest / rel) if p.exists()]
        assert copies, f"data lost: {rel}"
        for path in copies:
            assert path.read_bytes() == content, f"corrupted: {path}"
        deleted += not (src / rel).exists()

    if stage == "before-first-flush":
        assert deleted == 0, "no source may be deleted before the first flush"
    else:
        assert deleted >= SYNC_BATCH_MAX_ENTRIES

    leftovers = [p for p in dst_base.rglob("*") if ".smartmove" in p.name]
    assert leftovers == []

    for dest_dir in [dest, *(p for p in dest.rglob("*") if p.is_dir())]:
        source_dir = src / dest_dir.relative_to(dest)
        if source_dir.is_dir():
            assert stat.S_IMODE(dest_dir.stat().st_mode) == stat.S_IMODE(
                source_dir.stat().st_mode
            ), f"directory metadata not applied after interruption: {dest_dir}"


# ---------------------------------------------------------------------------
# EXIT-04, deterministic: the process signals itself at an exact step
# ---------------------------------------------------------------------------

SELF_SIGNAL_DRIVER = textwrap.dedent("""
    import os, signal, sys
    from smartmove.core import filesystem, merge

    SIG = getattr(signal, sys.argv[1])
    AT = int(sys.argv[2])
    calls = []

    def at_step(real):
        def wrapper(*args, **kwargs):
            calls.append(1)
            if len(calls) == AT:
                os.kill(os.getpid(), SIG)
            return real(*args, **kwargs)
        return wrapper

    filesystem.commit = at_step(filesystem.commit)
    merge.rename_no_clobber = at_step(merge.rename_no_clobber)
    from smartmove.cli import main
    sys.argv = ["smv", *sys.argv[3:]]
    main()
    """)


def _signal_tree(src):
    for i in range(6):
        (src / f"f{i}.txt").parent.mkdir(parents=True, exist_ok=True)
        (src / f"f{i}.txt").write_text(f"file {i}")
    return {f"f{i}.txt": f"file {i}" for i in range(6)}


@pytest.mark.spec("EXIT-04", "SAFE-06", "SAFE-07", "OUT-04")
@pytest.mark.parametrize("sig, code", [("SIGINT", 130), ("SIGTERM", 143)])
@pytest.mark.parametrize("topology", ["cross-fs", "same-fs"])
def test_interruption_exit_status_and_report(topology, sig, code, tmp_path, request):
    if topology == "cross-fs":
        src_base, dst_base = request.getfixturevalue("cross_fs")
    else:
        src_base, dst_base = tmp_path / "s", tmp_path / "d"
        dst_base.mkdir()
    src = src_base / "tree"
    dst = dst_base / "tree"
    dst.mkdir(parents=True)  # merge, so same-fs renames entry by entry
    manifest = _signal_tree(src)
    second = src_base / "second"
    second.mkdir()
    (second / "untouched").write_text("must not be started")
    driver = tmp_path / "self_signal.py"
    driver.write_text(SELF_SIGNAL_DRIVER)

    result = subprocess.run(
        [
            sys.executable,
            str(driver),
            sig,
            "3",
            "--json",
            str(src),
            str(second),
            str(dst_base),
        ],
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert result.returncode == code, result.stderr
    import json

    report = json.loads(result.stdout)
    assert report["status"] == "interrupted"
    assert report["exit_code"] == code
    for name, content in manifest.items():
        copies = [p for p in (src / name, dst / name) if p.exists()]
        assert copies and all(p.read_text() == content for p in copies), name
    assert (second / "untouched").exists(), "no further source is started"
    assert not (dst_base / "second").exists()
    assert [p for p in dst_base.rglob("*") if ".smartmove" in p.name] == []
