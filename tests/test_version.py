"""Tests verifying version consistency and CLI --version output."""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

from venuspilot_ac_heating import __version__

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
        [sys.executable, "-m", "venuspilot_ac_heating.cli", "--version"],
        capture_output=True,
        text=True,
        check=True,
    )
    assert result.stdout.strip() == f"venuspilot-ac-heating {__version__}"
