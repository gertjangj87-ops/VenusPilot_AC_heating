"""Command-line interface for VenusPilot AC Heating."""

from __future__ import annotations

import argparse
from collections.abc import Sequence

from venuspilot_ac_heating import __version__


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="venuspilot-ac-heating",
        description="Local 24/7 AC heating controller for VenusPilot.",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    parser.parse_args(argv)
    parser.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
