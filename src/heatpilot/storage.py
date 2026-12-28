"""SQLite WAL storage for decisions, room snapshots, and runtime state."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from heatpilot.core.engine import format_utc
from heatpilot.models import (
    EngineState,
    EvaluateResponse,
    RoomSnapshot,
    UpstreamPrice,
)

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS decisions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp_utc TEXT NOT NULL,
    dry_run INTEGER NOT NULL,
    mode TEXT NOT NULL,
    raw_mode TEXT NOT NULL,
    dwell_held INTEGER NOT NULL,
    reason_code TEXT NOT NULL,
    reason TEXT NOT NULL,
    blocking_room TEXT,
    home_state TEXT NOT NULL,
    ref_name TEXT NOT NULL,
    ref_temp_c REAL NOT NULL,
    ref_target_c REAL NOT NULL,
    ac_target_c REAL NOT NULL,
    t_out_c REAL NOT NULL,
    rh_pct REAL NOT NULL,
    cop REAL NOT NULL,
    buy_price_eur_kwh REAL NOT NULL,
    sell_price_eur_kwh REAL,
    battery_soc_pct REAL,
    battery_mode TEXT,
    p_heat_ac_eur_kwh REAL NOT NULL,
    p_heat_eneco_eur_kwh REAL NOT NULL,
    saving_pct REAL NOT NULL,
    stale_venuspilot INTEGER NOT NULL,
    stale_weather INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_decisions_timestamp_utc
    ON decisions (timestamp_utc);

CREATE TABLE IF NOT EXISTS room_snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    decision_id INTEGER NOT NULL,
    timestamp_utc TEXT NOT NULL,
    name TEXT NOT NULL,
    active INTEGER NOT NULL,
    temp_c REAL,
    target_c REAL,
    deficit_c REAL,
    blocked INTEGER NOT NULL,
    FOREIGN KEY (decision_id) REFERENCES decisions(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_room_snapshots_decision_id
    ON room_snapshots (decision_id);

CREATE TABLE IF NOT EXISTS runtime_state (
    key TEXT PRIMARY KEY,
    value_json TEXT NOT NULL,
    updated_utc TEXT NOT NULL
);
"""


class Storage:
    """Thread-safe SQLite WAL persistence wrapper."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=15.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        return conn

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.executescript(SCHEMA_SQL)

    def get_state(self, key: str) -> Any | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT value_json FROM runtime_state WHERE key = ?",
                (key,),
            ).fetchone()
        if row is None:
            return None
        return json.loads(row["value_json"])

    def set_state(self, key: str, value: Any, now_utc: datetime | None = None) -> None:
        ts = format_utc(now_utc or datetime.now(timezone.utc))
        payload = json.dumps(value)
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO runtime_state (key, value_json, updated_utc)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    value_json = excluded.value_json,
                    updated_utc = excluded.updated_utc
                """,
                (key, payload, ts),
            )

    def load_engine_state(self) -> EngineState:
        raw = self.get_state("engine_state")
        if raw is None:
            return EngineState()
        return EngineState.model_validate(raw)

    def save_engine_state(self, state: EngineState, now_utc: datetime | None = None) -> None:
        self.set_state("engine_state", state.model_dump(mode="json"), now_utc=now_utc)

    def load_last_decision(self) -> EvaluateResponse | None:
        raw = self.get_state("last_decision")
        if raw is None:
            return None
        return EvaluateResponse.model_validate(raw)

    def load_last_rooms(self) -> list[dict[str, Any]]:
        raw = self.get_state("last_rooms")
        if not isinstance(raw, list):
            return []
        return raw

    def save_evaluation(
        self,
        decision: EvaluateResponse,
        engine_state: EngineState,
        rooms: list[RoomSnapshot],
        home_state: str,
        ref_name: str,
        ref_temp_c: float,
        ref_target_c: float,
        price: UpstreamPrice,
        now_utc: datetime,
    ) -> int:
        ts = decision.timestamp_utc
        econ = decision.economics
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO decisions (
                    timestamp_utc, dry_run, mode, raw_mode, dwell_held,
                    reason_code, reason, blocking_room, home_state,
                    ref_name, ref_temp_c, ref_target_c, ac_target_c,
                    t_out_c, rh_pct, cop,
                    buy_price_eur_kwh, sell_price_eur_kwh,
                    battery_soc_pct, battery_mode,
                    p_heat_ac_eur_kwh, p_heat_eneco_eur_kwh, saving_pct,
                    stale_venuspilot, stale_weather
                ) VALUES (
                    ?, ?, ?, ?, ?,
                    ?, ?, ?, ?,
                    ?, ?, ?, ?,
                    ?, ?, ?,
                    ?, ?,
                    ?, ?,
                    ?, ?, ?,
                    ?, ?
                )
                """,
                (
                    ts,
                    int(decision.dry_run),
                    decision.mode,
                    decision.raw_mode,
                    int(decision.dwell_held),
                    decision.reason_code,
                    decision.reason,
                    decision.blocking_room,
                    home_state,
                    ref_name,
                    ref_temp_c,
                    ref_target_c,
                    decision.ac_target_c,
                    econ.t_out_c,
                    econ.rh_pct,
                    econ.cop,
                    econ.buy_price_eur_kwh,
                    price.sell_price_eur_kwh,
                    price.expected_soc_pct,
                    price.battery_mode,
                    econ.p_heat_ac_eur_kwh,
                    econ.p_heat_eneco_eur_kwh,
                    econ.saving_pct,
                    int(decision.stale.venuspilot),
                    int(decision.stale.weather),
                ),
            )
            decision_id = int(cur.lastrowid)

            conn.executemany(
                """
                INSERT INTO room_snapshots (
                    decision_id, timestamp_utc, name, active,
                    temp_c, target_c, deficit_c, blocked
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        decision_id,
                        ts,
                        r.name,
                        int(r.active),
                        r.temp_c,
                        r.target_c,
                        r.deficit_c,
                        int(r.blocked),
                    )
                    for r in rooms
                ],
            )

            now_str = format_utc(now_utc)
            state_items = [
                ("engine_state", json.dumps(engine_state.model_dump(mode="json")), now_str),
                ("last_decision", json.dumps(decision.model_dump(mode="json")), now_str),
                (
                    "last_rooms",
                    json.dumps([r.model_dump(mode="json") for r in rooms]),
                    now_str,
                ),
            ]
            conn.executemany(
                """
                INSERT INTO runtime_state (key, value_json, updated_utc)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    value_json = excluded.value_json,
                    updated_utc = excluded.updated_utc
                """,
                state_items,
            )
        return decision_id

    def get_recent_decisions(self, limit: int = 24) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT
                    timestamp_utc, dry_run, mode, raw_mode, dwell_held,
                    reason_code, reason, blocking_room, saving_pct
                FROM decisions
                ORDER BY id DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
        return [
            {
                "timestamp_utc": r["timestamp_utc"],
                "dry_run": bool(r["dry_run"]),
                "mode": r["mode"],
                "raw_mode": r["raw_mode"],
                "dwell_held": bool(r["dwell_held"]),
                "reason_code": r["reason_code"],
                "reason": r["reason"],
                "blocking_room": r["blocking_room"],
                "saving_pct": r["saving_pct"],
            }
            for r in rows
        ]

    def get_decisions_since(self, since_utc: datetime) -> list[dict[str, Any]]:
        since_str = format_utc(since_utc)
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT *
                FROM decisions
                WHERE timestamp_utc >= ?
                ORDER BY timestamp_utc ASC, id ASC
                """,
                (since_str,),
            ).fetchall()
        return [dict(r) for r in rows]

    def purge_old_data(self, retention_days: int, now_utc: datetime | None = None) -> int:
        cutoff = (now_utc or datetime.now(timezone.utc)) - timedelta(days=retention_days)
        cutoff_str = format_utc(cutoff)
        with self._connect() as conn:
            cur = conn.execute(
                "DELETE FROM decisions WHERE timestamp_utc < ?",
                (cutoff_str,),
            )
            return cur.rowcount
