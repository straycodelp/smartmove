"""ConflictPolicy.decide() for every option combination (CONFL-03..08).

The CLI tests cover these through a subprocess; these call the policy
directly, so every branch and message is checked in-process.
"""

import os
from pathlib import Path

import pytest

from smartmove.core.policy import ConflictPolicy, Decision

OLD, NEW = 1_000_000_000, 2_000_000_000


def _st(mtime_ns: int) -> os.stat_result:
    # st_mode, st_ino, st_dev, st_nlink, st_uid, st_gid, st_size,
    # int atime, int mtime, int ctime, then float times and ns times
    fields = [0o100644, 1, 1, 1, 0, 0, 0, 0, 0, 0]
    seconds = mtime_ns / 1e9
    return os.stat_result(
        fields + [seconds, seconds, seconds, mtime_ns, mtime_ns, mtime_ns]
    )


def _existing(*mtimes):
    return [(Path(f"/dst/name{i}"), _st(m)) for i, m in enumerate(mtimes)]


def test_no_existing_destination_always_proceeds():
    for policy in (
        ConflictPolicy(),
        ConflictPolicy(update=True),
        ConflictPolicy(interactive=True),
    ):
        assert policy.decide(_st(NEW), []) is Decision.PROCEED


@pytest.mark.spec("CONFL-03")
def test_default_skips():
    assert ConflictPolicy().decide(_st(NEW), _existing(OLD)) is Decision.SKIP
    assert ConflictPolicy().skip_reason == "Destination exists"


@pytest.mark.spec("CONFL-04")
def test_force_proceeds():
    assert ConflictPolicy(force=True).decide(_st(OLD), _existing(NEW)) is (
        Decision.PROCEED
    )


@pytest.mark.spec("CONFL-05")
def test_backup_proceeds_and_exposes_its_suffix():
    policy = ConflictPolicy(backup=True, suffix=".bak")
    assert policy.decide(_st(OLD), _existing(NEW)) is Decision.PROCEED
    assert policy.backup_suffix == ".bak"
    assert ConflictPolicy(suffix=".bak").backup_suffix is None


@pytest.mark.spec("CONFL-06")
@pytest.mark.parametrize(
    "source, dests, expected",
    [
        (NEW, (OLD,), Decision.PROCEED),
        (OLD, (NEW,), Decision.UP_TO_DATE),
        (NEW, (NEW,), Decision.UP_TO_DATE),  # same time: not later
        (NEW, (OLD, NEW), Decision.UP_TO_DATE),  # any link newer or equal
        (NEW, (OLD, OLD), Decision.PROCEED),
    ],
)
def test_update_replaces_only_when_the_source_is_later(source, dests, expected):
    assert ConflictPolicy(update=True).decide(_st(source), _existing(*dests)) is (
        expected
    )


@pytest.mark.spec("CONFL-07")
@pytest.mark.parametrize(
    "answer, expected", [(True, Decision.PROCEED), (False, Decision.SKIP)]
)
def test_interactive_follows_the_answer(answer, expected):
    questions = []

    def ask(question):
        questions.append(question)
        return answer

    policy = ConflictPolicy(interactive=True, ask=ask)
    assert policy.decide(_st(NEW), _existing(OLD)) is expected
    assert questions == ["overwrite '/dst/name0'"]
    assert policy.skip_reason == "Not confirmed"


@pytest.mark.spec("CONFL-07")
def test_a_hardlink_group_is_asked_once_naming_the_other_links():
    questions = []
    policy = ConflictPolicy(interactive=True, ask=lambda q: questions.append(q))
    assert policy.decide(_st(NEW), _existing(OLD, OLD, OLD)) is Decision.SKIP
    assert questions == [
        "overwrite '/dst/name0' (and 2 other hardlinked destination(s))"
    ]


@pytest.mark.spec("CONFL-07")
def test_interactive_without_a_way_to_ask_skips():
    policy = ConflictPolicy(interactive=True)
    assert policy.decide(_st(NEW), _existing(OLD)) is Decision.SKIP


@pytest.mark.spec("CONFL-07")
def test_force_and_interactive_are_exclusive():
    with pytest.raises(
        ValueError, match=r"^--force and --interactive are mutually exclusive$"
    ):
        ConflictPolicy(force=True, interactive=True)


@pytest.mark.spec("CONFL-08")
def test_update_is_evaluated_before_asking():
    asked = []
    policy = ConflictPolicy(update=True, interactive=True, ask=asked.append)
    assert policy.decide(_st(OLD), _existing(NEW)) is Decision.UP_TO_DATE
    assert asked == []
    policy = ConflictPolicy(update=True, interactive=True, ask=lambda q: True)
    assert policy.decide(_st(NEW), _existing(OLD)) is Decision.PROCEED


@pytest.mark.spec("CONFL-08")
def test_backup_combines_with_interactive_no():
    policy = ConflictPolicy(backup=True, interactive=True, ask=lambda q: False)
    assert policy.decide(_st(NEW), _existing(OLD)) is Decision.SKIP


@pytest.mark.parametrize("suffix", ["", "a/b", "/"])
def test_invalid_backup_suffix_is_rejected(suffix):
    with pytest.raises(ValueError, match="Invalid backup suffix"):
        ConflictPolicy(backup=True, suffix=suffix)


def test_suffix_is_only_validated_with_backup():
    assert ConflictPolicy(suffix="").backup_suffix is None
