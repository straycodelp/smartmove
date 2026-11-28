"""
Traceability between docs/SPEC.md and the test suite.

- every implemented rule is verified by at least one test (marker
  ``@pytest.mark.spec("RULE-ID")``); rules marked "[not implemented yet]"
  are exempt until they are implemented
- every rule a test names exists
- the options accepted by the CLI and the options the specification
  describes are the same

Coverage is only meaningful on the whole suite, so the coverage checks are
skipped when only part of it was selected.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from smartmove import cli

ROOT = Path(__file__).resolve().parent.parent
SPEC = ROOT / "docs" / "SPEC.md"
RULE = re.compile(r"^- \*\*([A-Z]+-\d{2})\*\*(.*?)(?=^- |^## |\Z)", re.M | re.S)
PENDING = "not implemented yet"


def spec_rules() -> dict:
    """rule id -> rule text"""
    rules = {}
    for match in RULE.finditer(SPEC.read_text()):
        assert match.group(1) not in rules, f"duplicate rule {match.group(1)}"
        rules[match.group(1)] = match.group(2)
    return rules


def pending_rules(rules: dict) -> set:
    return {rule for rule, text in rules.items() if PENDING in text}


def referenced_rules(session) -> dict:
    """rule id -> names of the tests that verify it"""
    references = {}
    for item in session.items:
        for marker in item.iter_markers("spec"):
            for rule in marker.args:
                references.setdefault(rule, []).append(item.nodeid)
    return references


def is_whole_suite(session) -> bool:
    option = session.config.option
    if getattr(option, "keyword", "") or getattr(option, "markexpr", ""):
        return False
    if getattr(option, "deselect", None) or getattr(option, "lf", False):
        return False
    collected = {Path(str(item.fspath)).resolve() for item in session.items}
    test_files = {p.resolve() for p in (ROOT / "tests").rglob("test_*.py")}
    return test_files <= collected


def test_specification_is_well_formed():
    rules = spec_rules()
    assert len(rules) >= 60, "rules not found: is the bullet format unchanged?"
    for rule in rules:
        prefix = rule.split("-")[0]
        assert prefix.isupper()


def test_every_named_rule_exists(request):
    unknown = set(referenced_rules(request.session)) - set(spec_rules())
    assert not unknown, f"tests name rules that are not in SPEC.md: {sorted(unknown)}"


def test_every_implemented_rule_is_verified(request):
    if not is_whole_suite(request.session):
        pytest.skip("spec coverage needs the whole test suite")
    rules = spec_rules()
    covered = set(referenced_rules(request.session))
    missing = sorted(set(rules) - pending_rules(rules) - covered)
    assert (
        not missing
    ), "implemented rules of docs/SPEC.md without any test: " + ", ".join(missing)


def _parser_options() -> set:
    options = set()
    for action in cli.build_parser()._actions:
        if getattr(action, "removed", False):
            continue  # accepted only to explain the removal (REMOVED-*)
        options.update(s for s in action.option_strings if s.startswith("--"))
    return options


def _spec_options(text: str) -> set:
    return set(re.findall(r"(?<![\w-])--[a-z][a-z-]*[a-z]", text))


def test_cli_options_and_specification_agree():
    rules = spec_rules()
    text = SPEC.read_text()
    # A REMOVED rule names the removed options before its colon; after it, the
    # explanation may name their replacements
    removed = {
        option
        for rule, body in rules.items()
        if rule.startswith("REMOVED-")
        for option in _spec_options(body.split(":")[0])
    }
    pending_options = {
        option
        for rule in pending_rules(rules)
        if not rule.startswith("REMOVED-")
        for option in _spec_options(rules[rule])
    }
    parser = _parser_options()
    documented = _spec_options(text) - removed

    undocumented = parser - documented - removed
    assert not undocumented, f"CLI options missing from SPEC.md: {sorted(undocumented)}"
    unknown = documented - parser - pending_options
    assert not unknown, f"SPEC.md describes options the CLI lacks: {sorted(unknown)}"
    pending_removals = {
        option
        for rule in pending_rules(rules)
        if rule.startswith("REMOVED-")
        for option in _spec_options(rules[rule].split(":")[0])
    }
    still_accepted = (removed & parser) - pending_removals
    assert (
        not still_accepted
    ), f"removed options still accepted: {sorted(still_accepted)}"
