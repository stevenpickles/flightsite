"""The watchdog's version follows FlightSite's (owner decision, 2026-11-28).

``event=start version=…`` in the journal then names the release tag the watchdog
was installed from. The release branch bumps all of them together (docs/RELEASE.md).
"""

from __future__ import annotations

import tomllib
from pathlib import Path

import sdr_watchdog

PACKAGE_ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = PACKAGE_ROOT.parents[1]


def _project_version(pyproject: Path) -> str:
    with pyproject.open("rb") as f:
        version = tomllib.load(f)["project"]["version"]
    assert isinstance(version, str)
    return version


def test_module_version_matches_its_pyproject() -> None:
    assert sdr_watchdog.__version__ == _project_version(PACKAGE_ROOT / "pyproject.toml")


def test_version_follows_flightsite() -> None:
    assert sdr_watchdog.__version__ == _project_version(REPO_ROOT / "backend" / "pyproject.toml")
