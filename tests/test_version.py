"""Tests verifying version consistency, CLI --version, and example config validity."""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

from heatpilot import __version__
from heatpilot.config import load_settings

ROOT = Path(__file__).resolve().parents[1]


def _read_pyproject_version() -> str:
    content = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    try:
        import tomllib

        return tomllib.loads(content)["project"]["version"]
    except ImportError:
        match = re.search(r'^version\s*=\s*"([^"]+)"', content, flags=re.MULTILINE)
        assert match is not None, "Could not find version in pyproject.toml"
        return match.group(1)


def test_version_matches_pyproject() -> None:
    assert __version__ == _read_pyproject_version()


def test_cli_version_flag() -> None:
    result = subprocess.run(
        [sys.executable, "-m", "heatpilot.cli", "--version"],
        capture_output=True,
        text=True,
        check=True,
    )
    assert result.stdout.strip() == f"heatpilot {__version__}"


def test_example_config_validates() -> None:
    cfg = load_settings(ROOT / "config" / "config.yaml.example")
    assert cfg.app.dry_run is True
    assert cfg.app.port == 8090
    assert cfg.tariffs.eneco_eur_per_gj == 59.31
