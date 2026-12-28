"""Integration tests for HeatPilot-lite FastAPI endpoints, auth matrix, and persistence."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from heatpilot.cli import compute_report
from heatpilot.config import AppConfig, Settings
from heatpilot.main import create_app

VALID_PAYLOAD = {
    "home_state": "wakker",
    "reference_room": {"name": "Woonkamer", "temp_c": 19.6, "target_c": 20.5},
    "satellite_rooms": [
        {"name": "Kantoor 1", "temp_c": 19.8, "target_c": 20.0, "active": True},
        {"name": "Badkamer", "temp_c": 18.0, "target_c": 16.0, "active": False},
        {"name": "Kantoor 2", "temp_c": 18.5, "target_c": 20.5, "active": True, "has_ac": True},
    ],
}


def _seed_adapters(client: TestClient, now: datetime) -> None:
    app = client.app
    app.state.venuspilot._slots = [
        {
            "start_utc": (now - timedelta(minutes=15)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "end_utc": (now + timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "buy_price_eur_kwh": 0.25,
            "sell_price_eur_kwh": 0.05,
            "expected_soc_pct": 80.0,
            "battery_mode": "HOLD",
        }
    ]
    app.state.weather._points = [
        {
            "time_utc": (now - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "t_out_c": 6.0,
            "rh_pct": 80.0,
        },
        {
            "time_utc": (now + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "t_out_c": 6.0,
            "rh_pct": 80.0,
        },
    ]


# --- Auth matrix ---


@pytest.mark.parametrize(
    ("dry_run", "configured_key", "sent_key", "expected_status"),
    [
        (True, "", None, 200),
        (True, "secret-123", None, 401),
        (True, "secret-123", "wrong", 401),
        (True, "secret-123", "secret-123", 200),
        (False, "", None, 503),
        (False, "", "anything", 503),
        (False, "secret-123", None, 401),
        (False, "secret-123", "wrong", 401),
        (False, "secret-123", "secret-123", 200),
    ],
)
def test_auth_matrix(
    tmp_path: Path,
    dry_run: bool,
    configured_key: str,
    sent_key: str | None,
    expected_status: int,
) -> None:
    now = datetime(2027, 1, 2, 14, 0, 0, tzinfo=timezone.utc)
    settings = Settings(app=AppConfig(dry_run=dry_run))
    app = create_app(
        settings=settings,
        db_path=tmp_path / "test.db",
        api_key=configured_key,
        start_background_tasks=False,
        clock=lambda: now,
    )
    with TestClient(app) as client:
        _seed_adapters(client, now)
        headers = {"X-API-Key": sent_key} if sent_key is not None else {}
        resp = client.post("/api/v1/evaluate", json=VALID_PAYLOAD, headers=headers)
        assert resp.status_code == expected_status

        ov_resp = client.post(
            "/api/v1/override",
            json={"mode": "OFF", "duration_minutes": 30},
            headers=headers,
        )
        assert ov_resp.status_code == expected_status


# --- Validation (422) ---


def test_validation_rejects_nan_inf_and_missing_reference_room(tmp_path: Path) -> None:
    app = create_app(
        settings=Settings(),
        db_path=tmp_path / "test.db",
        api_key="",
        start_background_tasks=False,
    )
    with TestClient(app) as client:
        # Raw JSON with NaN
        resp_nan = client.post(
            "/api/v1/evaluate",
            content=(
                '{"home_state":"wakker",'
                '"reference_room":{"name":"Woonkamer","temp_c":NaN,"target_c":20.5}}'
            ),
            headers={"Content-Type": "application/json"},
        )
        assert resp_nan.status_code == 422

        # Raw JSON with Infinity
        resp_inf = client.post(
            "/api/v1/evaluate",
            content=(
                '{"home_state":"wakker",'
                '"reference_room":{"name":"Woonkamer","temp_c":Infinity,"target_c":20.5}}'
            ),
            headers={"Content-Type": "application/json"},
        )
        assert resp_inf.status_code == 422

        # Missing reference_room
        resp_missing = client.post("/api/v1/evaluate", json={"home_state": "wakker"})
        assert resp_missing.status_code == 422


# --- Endpoints, override, UI & restart persistence ---


def test_endpoints_override_and_persistence_across_restart(tmp_path: Path) -> None:
    db_path = tmp_path / "persist.db"
    t0 = datetime(2027, 1, 2, 14, 0, 0, tzinfo=timezone.utc)
    current_time = [t0]

    app1 = create_app(
        settings=Settings(),
        db_path=db_path,
        api_key="test-key",
        start_background_tasks=False,
        clock=lambda: current_time[0],
    )
    headers = {"X-API-Key": "test-key"}

    with TestClient(app1) as client1:
        _seed_adapters(client1, t0)

        # Before first eval: /api/v1/decision returns 404
        assert client1.get("/api/v1/decision").status_code == 404

        # /health returns 200
        h = client1.get("/health")
        assert h.status_code == 200
        assert h.json()["status"] == "ok"
        assert h.json()["last_evaluation_utc"] is None

        # GET / returns HTML without innerHTML
        ui = client1.get("/")
        assert ui.status_code == 200
        assert "innerHTML" not in ui.text

        # GET /api/v1/forecast returns upcoming slots with economics
        fc = client1.get("/api/v1/forecast")
        assert fc.status_code == 200
        fc_json = fc.json()
        assert len(fc_json["slots"]) == 1
        assert fc_json["slots"][0]["economical"] is True

        # First evaluate -> DUAL for reference room + AC_ONLY for Kantoor 2
        r1 = client1.post("/api/v1/evaluate", json=VALID_PAYLOAD, headers=headers)
        assert r1.status_code == 200
        d1 = r1.json()
        assert d1["mode"] == "DUAL"
        assert d1["ac_enabled"] is True
        assert d1["dry_run"] is True
        assert len(d1["satellite_decisions"]) == 1
        assert d1["satellite_decisions"][0]["name"] == "Kantoor 2"
        assert d1["satellite_decisions"][0]["mode"] == "AC_ONLY"
        assert d1["satellite_decisions"][0]["ac_target_c"] == 20.5

        # /api/v1/decision now returns 200
        dec = client1.get("/api/v1/decision")
        assert dec.status_code == 200
        assert dec.json()["mode"] == "DUAL"

        # Set manual override to OFF for 60 min
        ov = client1.post(
            "/api/v1/override",
            json={"mode": "OFF", "duration_minutes": 60},
            headers=headers,
        )
        assert ov.status_code == 200
        assert ov.json()["active"] is True
        assert ov.json()["mode"] == "OFF"

    # Simulate container restart with a brand new app instance on the same SQLite DB
    current_time[0] = t0 + timedelta(minutes=10)
    app2 = create_app(
        settings=Settings(),
        db_path=db_path,
        api_key="test-key",
        start_background_tasks=False,
        clock=lambda: current_time[0],
    )
    with TestClient(app2) as client2:
        _seed_adapters(client2, current_time[0])

        # Last decision and override survived restart
        st = client2.get("/api/v1/status")
        assert st.status_code == 200
        st_json = st.json()
        assert st_json["override"]["active"] is True
        assert st_json["override"]["mode"] == "OFF"
        assert st_json["last_decision"]["mode"] == "DUAL"

        # Evaluate honors persisted override
        r2 = client2.post("/api/v1/evaluate", json=VALID_PAYLOAD, headers=headers)
        assert r2.status_code == 200
        assert r2.json()["mode"] == "OFF"
        assert r2.json()["reason_code"] == "manual_override"

        # Clear override with AUTO
        ov_clear = client2.post("/api/v1/override", json={"mode": "AUTO"}, headers=headers)
        assert ov_clear.status_code == 200
        assert ov_clear.json()["active"] is False


def test_cli_report_time_weighted_aggregation() -> None:
    t0 = datetime(2027, 1, 2, 10, 0, 0, tzinfo=timezone.utc)
    rows = [
        {
            "timestamp_utc": t0.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "mode": "DUAL",
            "reason_code": "dual_economical",
            "blocking_room": None,
            "cop": 3.0,
            "p_heat_ac_eur_kwh": 0.10,
            "p_heat_eneco_eur_kwh": 0.214,
        },
        {
            "timestamp_utc": (t0 + timedelta(minutes=15)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "mode": "OFF",
            "reason_code": "satellite_deficit",
            "blocking_room": "Kantoor 1",
            "cop": 3.0,
            "p_heat_ac_eur_kwh": 0.10,
            "p_heat_eneco_eur_kwh": 0.214,
        },
    ]
    summary = compute_report(rows, Settings(), now_utc=t0 + timedelta(minutes=30))
    assert summary["dual_hours"] == pytest.approx(0.25)
    assert summary["off_hours"] == pytest.approx(0.25)
    assert summary["dual_pct_of_demand"] == pytest.approx(50.0)
    assert summary["top_blockers"][0]["room"] == "Kantoor 1"
    assert summary["top_blockers"][0]["hours"] == pytest.approx(0.25)
