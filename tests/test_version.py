"""The version has one source of truth (pyproject.toml); nothing may drift from it."""

import re
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


def pyproject_version():
    text = (ROOT / "pyproject.toml").read_text()
    return re.search(r'^version\s*=\s*"([^"]+)"', text, re.M).group(1)


@pytest.mark.spec("OUT-05")
def test_cli_version_comes_from_package_metadata():
    result = subprocess.run(
        [sys.executable, "-m", "smartmove", "--version"],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0
    assert result.stdout.strip() == f"SmartMove {pyproject_version()}"


def test_sonar_project_version_matches():
    text = (ROOT / "sonar-project.properties").read_text()
    sonar = re.search(r"^sonar\.projectVersion=(.+)$", text, re.M).group(1).strip()
    assert sonar == pyproject_version()


def test_changelog_has_an_entry_for_the_current_version():
    changelog = (ROOT / "CHANGELOG.md").read_text()
    assert f"## [{pyproject_version()}]" in changelog


@pytest.mark.spec("ENV-01")
def test_supported_python_versions_are_declared_and_met():
    text = (ROOT / "pyproject.toml").read_text()
    assert re.search(r'^requires-python\s*=\s*">=3\.10"', text, re.M)
    assert sys.version_info >= (3, 10)
    assert sys.platform.startswith("linux"), "SmartMove is Linux-only"
