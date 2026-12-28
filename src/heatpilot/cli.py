"""Command-line interface for HeatPilot-lite (probe & report tools)."""

from __future__ import annotations

import argparse
import asyncio
from collections import Counter, defaultdict
from collections.abc import Sequence
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from heatpilot import __version__
from heatpilot.adapters.open_meteo import OpenMeteoAdapter
from heatpilot.adapters.venuspilot import VenusPilotAdapter
from heatpilot.config import Settings, get_db_path, load_settings
from heatpilot.core.engine import KWH_PER_GJ, calculate_cop
from heatpilot.storage import Storage

MAX_INTERVAL_MINUTES = 30.0
LAST_ROW_MAX_MINUTES = 15.0
NON_DEMAND_REASONS = frozenset(
    {"home_not_awake", "outside_too_warm", "no_demand", "target_reached"}
)


def _parse_utc(value: str) -> datetime:
    normalized = value.strip()
    if normalized.endswith("Z"):
        normalized = normalized[:-1] + "+00:00"
    dt = datetime.fromisoformat(normalized)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def compute_report(
    rows: list[dict[str, Any]],
    settings: Settings,
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    """Aggregate time-weighted operating statistics from decision rows."""
    now = now_utc or datetime.now(timezone.utc)
    total_hours = 0.0
    dual_hours = 0.0
    off_hours = 0.0
    awake_demand_hours = 0.0
    hours_by_reason: dict[str, float] = defaultdict(float)
    blocker_hours: dict[str, float] = defaultdict(float)
    blocker_counts: Counter[str] = Counter()

    thermal_kw = settings.heating.estimated_dual_thermal_kw
    saved_kwh_th = 0.0
    extra_ac_kwh_el = 0.0
    net_saving_eur = 0.0

    for idx, row in enumerate(rows):
        t0 = _parse_utc(row["timestamp_utc"])
        if idx + 1 < len(rows):
            t1 = _parse_utc(rows[idx + 1]["timestamp_utc"])
            delta_min = max(0.0, min(MAX_INTERVAL_MINUTES, (t1 - t0).total_seconds() / 60.0))
        else:
            delta_min = max(0.0, min(LAST_ROW_MAX_MINUTES, (now - t0).total_seconds() / 60.0))

        hours = delta_min / 60.0
        total_hours += hours

        mode = row["mode"]
        reason_code = row["reason_code"]
        hours_by_reason[reason_code] += hours

        if mode == "DUAL":
            dual_hours += hours
            awake_demand_hours += hours
            kwh_th = thermal_kw * hours
            cop = max(1.5, float(row["cop"]))
            saved_kwh_th += kwh_th
            extra_ac_kwh_el += kwh_th / cop
            net_saving_eur += kwh_th * (
                float(row["p_heat_eneco_eur_kwh"]) - float(row["p_heat_ac_eur_kwh"])
            )
        else:
            off_hours += hours
            if reason_code not in NON_DEMAND_REASONS:
                awake_demand_hours += hours

        blocking_room = row.get("blocking_room")
        if blocking_room:
            blocker_hours[blocking_room] += hours
            blocker_counts[blocking_room] += 1

    dual_pct_of_demand = (
        (dual_hours / awake_demand_hours * 100.0) if awake_demand_hours > 0 else 0.0
    )
    saved_gj = saved_kwh_th / KWH_PER_GJ

    top_blockers = sorted(
        (
            {"room": room, "hours": hrs, "count": blocker_counts[room]}
            for room, hrs in blocker_hours.items()
        ),
        key=lambda item: (-item["hours"], -item["count"], item["room"]),
    )

    return {
        "row_count": len(rows),
        "total_hours": total_hours,
        "dual_hours": dual_hours,
        "off_hours": off_hours,
        "awake_demand_hours": awake_demand_hours,
        "dual_pct_of_demand": dual_pct_of_demand,
        "hours_by_reason": dict(sorted(hours_by_reason.items(), key=lambda kv: -kv[1])),
        "top_blockers": top_blockers,
        "indicative_saved_gj": saved_gj,
        "indicative_extra_ac_kwh": extra_ac_kwh_el,
        "indicative_net_saving_eur": net_saving_eur,
        "estimated_dual_thermal_kw": thermal_kw,
    }


def format_report(summary: dict[str, Any], days: int) -> str:
    lines = [
        f"HeatPilot-lite Rapport (laatste {days} dagen)",
        "=" * 48,
        f"Evaluaties        : {summary['row_count']}",
        f"Gemeten tijd      : {summary['total_hours']:.2f} uur",
        f"  DUAL            : {summary['dual_hours']:.2f} uur",
        f"  OFF             : {summary['off_hours']:.2f} uur",
        (
            f"DUAL aandeel      : {summary['dual_pct_of_demand']:.1f}% "
            f"van {summary['awake_demand_hours']:.2f} wakkere uren met warmtevraag"
        ),
        "",
        "Uren per reason_code:",
    ]
    if summary["hours_by_reason"]:
        for code, hrs in summary["hours_by_reason"].items():
            lines.append(f"  - {code:<26} {hrs:6.2f} uur")
    else:
        lines.append("  (geen data)")

    lines.append("")
    lines.append("Top blokkerende satellietkamers:")
    if summary["top_blockers"]:
        for b in summary["top_blockers"]:
            lines.append(f"  - {b['room']:<20} {b['hours']:6.2f} uur ({b['count']}x)")
    else:
        lines.append("  (geen blokkades)")

    lines.extend(
        [
            "",
            (
                "Indicatief resultaat "
                f"(o.b.v. {summary['estimated_dual_thermal_kw']:.2f} kW_th in DUAL):"
            ),
            f"  Bespaard Eneco  : {summary['indicative_saved_gj']:.3f} GJ (indicatief)",
            f"  Extra airco     : {summary['indicative_extra_ac_kwh']:.2f} kWh (indicatief)",
            f"  Netto besparing : € {summary['indicative_net_saving_eur']:.2f} (indicatief)",
        ]
    )
    return "\n".join(lines)


async def _cmd_probe_venuspilot(settings: Settings) -> int:
    adapter = VenusPilotAdapter(settings)
    ok = await adapter.refresh()
    price = adapter.get_current_price()
    print(f"VenusPilot URL     : {settings.venuspilot.base_url}")
    print(f"Verbinding OK      : {ok}")
    print(f"Stale              : {price.stale}")
    print(f"buy_price_eur_kwh  : € {price.buy_price_eur_kwh:.5f}/kWh")
    if price.sell_price_eur_kwh is not None:
        print(f"sell_price_eur_kwh : € {price.sell_price_eur_kwh:.5f}/kWh")
    if price.expected_soc_pct is not None:
        print(f"expected_soc_pct   : {price.expected_soc_pct:.1f}%")
    if price.battery_mode is not None:
        print(f"battery_mode       : {price.battery_mode}")
    return 0 if ok else 1


async def _cmd_probe_weather(settings: Settings) -> int:
    adapter = OpenMeteoAdapter(settings)
    ok = await adapter.refresh()
    weather = adapter.get_current_weather()
    cop = calculate_cop(weather.t_out_c, weather.rh_pct, settings.heating)
    print(f"Locatie            : {settings.location.lat}, {settings.location.lon}")
    print(f"Verbinding OK      : {ok}")
    print(f"Stale              : {weather.stale}")
    print(f"t_out_c            : {weather.t_out_c:.1f} °C")
    print(f"rh_pct             : {weather.rh_pct:.1f} %")
    print(f"Berekende COP      : {cop:.2f}")
    return 0 if ok else 1


def _cmd_report(settings: Settings, db_path: Path, days: int) -> int:
    storage = Storage(db_path)
    now = datetime.now(timezone.utc)
    since = now - timedelta(days=days)
    rows = storage.get_decisions_since(since)
    summary = compute_report(rows, settings, now_utc=now)
    print(format_report(summary, days))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="heatpilot",
        description="HeatPilot-lite CLI for probing upstream sources and generating reports.",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=None,
        help="Optional path to config.yaml",
    )
    sub = parser.add_subparsers(dest="command")
    sub.add_parser("probe-venuspilot", help="Test VenusPilot /api/schedule and show current price")
    sub.add_parser("probe-weather", help="Test Open-Meteo and show current T_out, RH, and COP")
    rep = sub.add_parser("report", help="Show time-weighted decision report from SQLite")
    rep.add_argument("--days", type=int, default=7, help="Number of days to include (default: 7)")
    rep.add_argument("--db", type=Path, default=None, help="Optional path to heatpilot.db")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command is None:
        parser.print_help()
        return 0

    settings = load_settings(args.config)
    if args.command == "probe-venuspilot":
        return asyncio.run(_cmd_probe_venuspilot(settings))
    if args.command == "probe-weather":
        return asyncio.run(_cmd_probe_weather(settings))
    if args.command == "report":
        db_path = args.db if args.db is not None else get_db_path()
        return _cmd_report(settings, db_path, max(1, args.days))

    parser.print_help()
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
