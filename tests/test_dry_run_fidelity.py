"""
DRY-02: a dry run reports exactly what the real run does.

Differential test, independent of any oracle: the same trees are built twice;
one copy gets the dry run, the other the real run, and their JSON reports must
be identical (paths compared relative to their copy). The scenarios focus on
interactions a dry run must simulate: several sources with the same names,
merged directories, shared hardlinks, backup names, outside links.
"""

from __future__ import annotations

import io
import os
import sys

import pytest

from smartmove import cli

T_OLD = 1_000_000_000
T_NEW = 1_500_000_000


def _file(path, content, mtime=T_NEW):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)
    os.utime(path, (mtime, mtime))


# Each scenario builds sources under `s` and the destination directory `d`
# (which exists), and returns the source operands.


def same_names(s, d):
    _file(s / "d1" / "x", "first")
    _file(s / "d2" / "x", "second")
    return [s / "d1" / "x", s / "d2" / "x"]


def same_names_existing(s, d):
    _file(d / "x", "already there", T_OLD)
    return same_names(s, d)


def merged_directories(s, d):
    _file(s / "a" / "photos" / "p1", "1")
    _file(s / "a" / "photos" / "same", "from a")
    _file(s / "b" / "photos" / "p2", "2")
    _file(s / "b" / "photos" / "same", "from b")
    return [s / "a" / "photos", s / "b" / "photos"]


def file_then_directory(s, d):
    _file(s / "a" / "thing", "a file")
    _file(s / "b" / "thing" / "inside", "in a dir")
    return [s / "a" / "thing", s / "b" / "thing"]


def shared_hardlinks(s, d):
    _file(s / "A" / "f", "shared")
    (s / "B").mkdir()
    os.link(s / "A" / "f", s / "B" / "g")
    _file(s / "B" / "other", "other")
    return [s / "A", s / "B"]


def single_file_and_its_link(s, d):
    _file(s / "a", "shared")
    os.link(s / "a", s / "b")
    return [s / "a", s / "b"]


def backup_names(s, d):
    _file(s / "x", "new x")
    _file(s / "x~", "new x~")
    _file(d / "x", "old x", T_OLD)
    return [s / "x", s / "x~"]


def outside_link(s, d):
    _file(s / "tree" / "a", "shared")
    os.link(s / "tree" / "a", s / "outside")
    return [s / "tree"]


SCENARIOS = {
    f.__name__.replace("_", "-"): f
    for f in (
        same_names,
        same_names_existing,
        merged_directories,
        file_then_directory,
        shared_hardlinks,
        single_file_and_its_link,
        backup_names,
        outside_link,
    )
}
OPTIONS = [[], ["-f"], ["-b"], ["-u"], ["-u", "-b"], ["-i"]]


def _run(argv, monkeypatch):
    monkeypatch.setattr(sys, "stdin", io.StringIO("y\n" * 20))
    parser = cli.build_parser()
    args = parser.parse_args(argv)
    cli.configure_logging(args, parser)
    _report, document = cli.run_all(args)
    return document


def _normalize(value, replacements):
    if isinstance(value, str):
        for old, new in replacements:
            value = value.replace(old, new)
        return value
    if isinstance(value, list):
        return [_normalize(v, replacements) for v in value]
    if isinstance(value, dict):
        return {
            k: _normalize(v, replacements) for k, v in value.items() if k != "dry_run"
        }
    return value


@pytest.mark.spec("DRY-02", "DRY-03")
@pytest.mark.parametrize("options", OPTIONS, ids=lambda o: "+".join(o) or "default")
@pytest.mark.parametrize("topology", ["same-fs", "cross-fs"])
@pytest.mark.parametrize("scenario", list(SCENARIOS))
def test_dry_run_reports_what_the_real_run_does(
    scenario, topology, options, tmp_path, request, monkeypatch
):
    if topology == "cross-fs":
        src_base, dst_base = request.getfixturevalue("cross_fs")
    else:
        src_base, dst_base = tmp_path / "src", tmp_path / "dst"
    reports = {}
    for label in ("dry", "real"):
        s, d = src_base / label, dst_base / label
        s.mkdir(parents=True)
        d.mkdir(parents=True)
        sources = SCENARIOS[scenario](s, d)
        argv = [*options, "-q", "--json", *map(str, sources), str(d)]
        if label == "dry":
            argv.insert(0, "--dry-run")
        document = _run(argv, monkeypatch)
        reports[label] = _normalize(document, [(str(s), "<src>"), (str(d), "<dst>")])
    assert reports["dry"] == reports["real"]
