"""
Traceability between docs/SPEC.md and the test suite:

- every rule is verified by at least one test (``@pytest.mark.spec("RULE-ID")``);
- every rule a test names exists;
- the CLI accepts exactly the options the specification describes.

Rule coverage is checked only when the whole suite runs.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from smartmove import cli

ROOT = Path(__file__).resolve().parent.parent
SPEC = ROOT / "docs" / "SPEC.md"
RULE = re.compile(r"^- \*\*([A-Z]+-\d{2})\*\*(.*?)(?=^- |^## |\Z)", re.M | re.S)


def spec_rules() -> dict:
    """rule id -> rule text"""
    rules = {}
    for match in RULE.finditer(SPEC.read_text()):
        assert match.group(1) not in rules, f"duplicate rule {match.group(1)}"
        rules[match.group(1)] = match.group(2)
    return rules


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
        assert rule.split("-")[0].isupper()


def test_every_named_rule_exists(request):
    unknown = set(referenced_rules(request.session)) - set(spec_rules())
    assert not unknown, f"tests name rules that are not in SPEC.md: {sorted(unknown)}"


def test_every_rule_is_verified(request):
    if not is_whole_suite(request.session):
        pytest.skip("spec coverage needs the whole test suite")
    missing = sorted(set(spec_rules()) - set(referenced_rules(request.session)))
    assert not missing, "rules of docs/SPEC.md without any test: " + ", ".join(missing)


def _parser_options() -> set:
    return {
        option
        for action in cli.build_parser()._actions
        for option in action.option_strings
        if option.startswith("--")
    }


def _spec_options(text: str) -> set:
    return set(re.findall(r"(?<![\w-])--[a-z][a-z-]*[a-z]", text))


def test_cli_options_and_specification_agree():
    parser = _parser_options()
    documented = _spec_options(SPEC.read_text())
    assert not parser - documented, (
        f"CLI options missing from SPEC.md: {sorted(parser - documented)}"
    )
    assert not documented - parser, (
        f"SPEC.md describes options the CLI lacks: {sorted(documented - parser)}"
    )
