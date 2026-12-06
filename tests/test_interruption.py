"""
Interruption: exit status 130/143 and the report printed (EXIT-04).

Interrupting at every step of the pipeline is covered deterministically by
tests/test_fault_points.py; the earlier timing-based test was replaced by it.
"""

import subprocess
import sys
import textwrap

import pytest

# ---------------------------------------------------------------------------
# EXIT-04, deterministic: the process signals itself at an exact step
# ---------------------------------------------------------------------------

SELF_SIGNAL_DRIVER = textwrap.dedent("""
    import os, signal, sys
    from smartmove.core import group_commit, merge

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

    group_commit.commit = at_step(group_commit.commit)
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


# ---------------------------------------------------------------------------
# A signal during the last cleanup steps still leaves no temporary file and
# applies directory metadata (SAFE-07, META-02)
# ---------------------------------------------------------------------------

CLEANUP_SIGNAL_DRIVER = textwrap.dedent("""
    import os, signal, sys
    from smartmove.core import filesystem

    cls = filesystem.CrossFilesystemMover
    real = getattr(cls, sys.argv[1])

    def wrapper(self, *args, **kwargs):
        os.kill(os.getpid(), signal.SIGINT)
        return real(self, *args, **kwargs)

    setattr(cls, sys.argv[1], wrapper)
    from smartmove.cli import main
    sys.argv = ["smv", *sys.argv[2:]]
    main()
    """)


@pytest.mark.spec("EXIT-04", "SAFE-06", "SAFE-07", "META-02")
@pytest.mark.parametrize("step", ["_close_sync_fds", "_cleanup_temp_files"])
def test_a_signal_during_the_final_cleanup_finishes_it(step, cross_fs, tmp_path):
    src_base, dst_base = cross_fs
    src = src_base / "tree"
    manifest = {}
    for sub in ("a", "a/b", "c"):
        (src / sub).mkdir(parents=True)
        (src / sub).chmod(0o751)
        (src / sub / "f.txt").write_text(f"file in {sub}")
        manifest[f"{sub}/f.txt"] = f"file in {sub}"
    driver = tmp_path / "driver.py"
    driver.write_text(CLEANUP_SIGNAL_DRIVER)

    result = subprocess.run(
        [
            sys.executable,
            str(driver),
            step,
            "-q",
            "--no-progress",
            str(src),
            str(dst_base),
        ],
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert result.returncode == 130, result.stderr
    dst = dst_base / "tree"
    for name, content in manifest.items():
        copies = [p for p in (src / name, dst / name) if p.exists()]
        assert copies and all(p.read_text() == content for p in copies), name
    assert [p for p in dst_base.rglob("*") if ".smartmove" in p.name] == []
    for sub in ("a", "a/b", "c"):
        if (dst / sub).is_dir():
            assert ((dst / sub).stat().st_mode & 0o7777) == 0o751, sub
