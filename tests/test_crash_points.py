"""
SIGKILL at every call that changes the filesystem (SAFE-06).

Unlike test_fault_points (SIGINT or EIO at chosen steps, with cleanup), SIGKILL
leaves no chance to clean up: the nearest to a power loss without a block-level
simulation. A driver runs the real CLI in a subprocess and kills it at the N-th
call to any wrapped function; a first run counts the calls. After every kill:
no source content is lost, no replaced destination content is lost when -b
keeps it, and the symlink still exists on one side. Temporary files may remain
(SAFE-07 allows them after SIGKILL).
"""

from __future__ import annotations

import os
import subprocess
import sys
import textwrap

import pytest
from fs_topologies import TOPOLOGIES

DRIVER = textwrap.dedent("""
    import os, shutil, signal, sys
    from smartmove.core import transfer

    kill_at, calls = int(sys.argv[1]), [0]

    def wrap(module, name):
        real = getattr(module, name)

        def counted(*args, **kwargs):
            calls[0] += 1
            if calls[0] == kill_at:
                os.kill(os.getpid(), signal.SIGKILL)
            return real(*args, **kwargs)

        setattr(module, name, counted)

    for name in (
        "unlink", "rename", "replace", "link", "mkdir", "symlink", "rmdir",
        "chmod", "utime", "chown", "lchown", "mkfifo", "mknod", "open", "remove",
    ):
        wrap(os, name)
    wrap(shutil, "copyfile")
    wrap(shutil, "copystat")
    wrap(transfer, "rename_noreplace")
    wrap(transfer, "_libc_syncfs")
    wrap(transfer, "_ficlone")
    from smartmove.cli import main

    sys.argv = ["smv", *sys.argv[2:]]
    try:
        main()
    finally:
        print("CALLS", calls[0], file=sys.stderr)
    """)


def _build(src, dst):
    """Files, a hardlink group, a symlink, a FIFO, an empty directory; the
    destination holds older versions of some of them"""
    (src / "sub").mkdir(parents=True)
    (src / "empty").mkdir()
    for name in ("a", "b", "c", "sub/d", "sub/e"):
        (src / name).write_text(f"new {name}")
    os.link(src / "a", src / "sub" / "a2")
    os.symlink("a", src / "lnk")
    os.mkfifo(src / "fifo")
    (dst / "sub").mkdir(parents=True)
    old = {}
    for name in ("a", "c", "sub/d", "sub/a2"):
        (dst / name).write_text(f"old {name}")
        os.utime(dst / name, (1, 1))
        old[name] = f"old {name}"
    return old


def _contents(*roots):
    found = set()
    for root in roots:
        for dirpath, _dirs, files in os.walk(root):
            for name in files:
                path = os.path.join(dirpath, name)
                if os.path.isfile(path) and not os.path.islink(path):
                    with open(path) as f:
                        found.add(f.read())
    return found


def _run(driver, kill_at, options, src, dst_base):
    args = [sys.executable, str(driver), str(kill_at), *options, "-q", "--no-progress"]
    return subprocess.run(
        [*args, str(src), str(dst_base)], capture_output=True, text=True, timeout=60
    )


@pytest.mark.spec("SAFE-06", "SAFE-03", "SAFE-05")
@pytest.mark.parametrize(
    "topology, options",
    [
        ("cross-fs", ("-f",)),
        ("cross-fs", ("-b", "--verify")),
        ("same-fs", ("-b",)),
    ],
    ids=["cross-f", "cross-b-verify", "same-b"],
)
def test_sigkill_at_every_call_loses_nothing(topology, options, tmp_path, request):
    if topology == "cross-fs":
        src_base, dst_base = request.getfixturevalue("cross_fs")
    else:
        src_base, dst_base = tmp_path / "s", tmp_path / "d"
    _sweep(options, src_base, dst_base, tmp_path)


@pytest.mark.spec("SAFE-06", "SAFE-03", "SAFE-05")
@pytest.mark.parametrize("name", TOPOLOGIES)
def test_sigkill_on_other_filesystems_loses_nothing(name, topologies, tmp_path):
    src_base, dst_base = topologies.make(name, tmp_path / "fs")
    _sweep(("-b",), src_base, dst_base, tmp_path)


@pytest.mark.spec("SAFE-06", "LINK-08")
def test_sigkill_while_cloning_loses_nothing(topologies, tmp_path):
    src_base, dst_base = topologies.make("xfs-to-btrfs", tmp_path / "fs")
    _sweep(("-b", "--reflink"), src_base, dst_base, tmp_path)


def _sweep(options, src_base, dst_base, tmp_path):
    """Kill the run at every call in turn; nothing may be lost"""
    driver = tmp_path / "driver.py"
    driver.write_text(DRIVER)

    def fresh():
        for base in (src_base, dst_base):
            subprocess.run(["rm", "-rf", str(base / "tree")], check=True)
        return _build(src_base / "tree", dst_base / "tree")

    fresh()
    counted = _run(driver, 0, options, src_base / "tree", dst_base)
    total = int(counted.stderr.rsplit("CALLS", 1)[1].split()[0])
    assert total > 10, counted.stderr  # the sweep has something to hit

    problems = []
    for kill_at in range(1, total + 1):
        old = fresh()
        before = _contents(src_base / "tree")
        result = _run(driver, kill_at, options, src_base / "tree", dst_base)
        after = _contents(src_base / "tree", dst_base / "tree")
        lost = sorted(before - after)
        if "-b" in options:
            lost += sorted(set(old.values()) - after)
        if not any(
            os.path.lexists(base / "tree" / "lnk") for base in (src_base, dst_base)
        ):
            lost.append("lnk")
        if lost:
            problems.append(
                f"killed at call {kill_at} (rc {result.returncode}): {lost}\n"
                f"{result.stderr[-2000:]}"
            )
    assert problems == [], "\n".join(problems)
