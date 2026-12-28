"""Unit tests for the pure HeatPilot-lite decision engine and adapters."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from heatpilot.adapters.open_meteo import OpenMeteoAdapter, parse_open_meteo_payload
from heatpilot.adapters.venuspilot import parse_schedule_payload
from heatpilot.config import Settings
from heatpilot.core.engine import calculate_cop, evaluate
from heatpilot.models import (
    EngineState,
    EvaluateRequest,
    OverrideState,
    ReferenceRoomInput,
    SatelliteRoomInput,
    UpstreamPrice,
    UpstreamWeather,
)

T0 = datetime(2027, 1, 2, 14, 0, 0, tzinfo=timezone.utc)


def _req(
    *,
    home_state: str = "wakker",
    ref_temp: float = 19.6,
    ref_target: float = 20.5,
    satellites: list[SatelliteRoomInput] | None = None,
) -> EvaluateRequest:
    return EvaluateRequest(
        home_state=home_state,
        reference_room=ReferenceRoomInput(
            name="Woonkamer", temp_c=ref_temp, target_c=ref_target
        ),
        satellite_rooms=satellites or [],
    )


def _price(buy: float = 0.28) -> UpstreamPrice:
    return UpstreamPrice(buy_price_eur_kwh=buy, stale=False)


def _weather(t_out: float = 6.2, rh: float = 80.0) -> UpstreamWeather:
    return UpstreamWeather(t_out_c=t_out, rh_pct=rh, stale=False)


# --- COP interpolation & defrost ---


def test_cop_interpolation_clamping_defrost_and_floor() -> None:
    settings = Settings()
    heating = settings.heating

    assert calculate_cop(15.0, 70.0, heating) == pytest.approx(4.0)
    assert calculate_cop(12.0, 70.0, heating) == pytest.approx(4.0)
    assert calculate_cop(9.5, 70.0, heating) == pytest.approx(3.75)
    assert calculate_cop(2.0, 70.0, heating) == pytest.approx(3.0)
    assert calculate_cop(-10.0, 70.0, heating) == pytest.approx(2.0)
    assert calculate_cop(-20.0, 70.0, heating) == pytest.approx(2.0)

    # Defrost penalty applies in [-2.0, 5.0] and RH >= 85%
    assert calculate_cop(2.0, 85.0, heating) == pytest.approx(2.7)
    assert calculate_cop(2.0, 84.9, heating) == pytest.approx(3.0)
    assert calculate_cop(5.1, 95.0, heating) == pytest.approx(
        calculate_cop(5.1, 70.0, heating)
    )

    # Floor at 1.5
    heating_low = heating.model_copy(
        update={"cop_curve": [(-10.0, 1.6), (12.0, 1.6)], "cop_defrost_penalty": 0.5}
    )
    assert calculate_cop(0.0, 90.0, heating_low) == pytest.approx(1.5)


# --- Core reason_code paths ---


def test_reason_dual_economical() -> None:
    settings = Settings()
    resp, state, _ = evaluate(
        _req(), settings, _price(0.28), _weather(6.2, 82.0), EngineState(), T0
    )
    assert resp.mode == "DUAL"
    assert resp.raw_mode == "DUAL"
    assert resp.reason_code == "dual_economical"
    assert resp.ac_enabled is True
    assert resp.ac_target_c == pytest.approx(19.5)
    assert resp.blocking_room is None
    assert state.prev_mode == "DUAL"
    assert state.mode_since_utc == T0


def test_reason_home_not_awake() -> None:
    resp, _, _ = evaluate(
        _req(home_state="slapen"), Settings(), _price(), _weather(), EngineState(), T0
    )
    assert resp.mode == "OFF"
    assert resp.reason_code == "home_not_awake"
    assert resp.ac_enabled is False


def test_reason_outside_too_warm() -> None:
    resp, _, _ = evaluate(_req(), Settings(), _price(), _weather(17.5, 60.0), EngineState(), T0)
    assert resp.mode == "OFF"
    assert resp.reason_code == "outside_too_warm"


def test_reason_frost_cutoff() -> None:
    resp, _, _ = evaluate(_req(), Settings(), _price(), _weather(-8.5, 70.0), EngineState(), T0)
    assert resp.mode == "OFF"
    assert resp.reason_code == "frost_cutoff"


def test_reason_price_too_high() -> None:
    resp, _, _ = evaluate(_req(), Settings(), _price(0.55), _weather(), EngineState(), T0)
    assert resp.mode == "OFF"
    assert resp.reason_code == "price_too_high"


def test_reason_not_economical() -> None:
    # At -5C COP=2.5; buy=0.48 -> (0.48+0.01)/2.5 = 0.196 vs 0.2135 -> saving ~8.2% < 15%
    resp, _, _ = evaluate(_req(), Settings(), _price(0.48), _weather(-5.0, 70.0), EngineState(), T0)
    assert resp.mode == "OFF"
    assert resp.reason_code == "not_economical"


def test_reason_no_demand_and_target_reached() -> None:
    settings = Settings()
    # From OFF: ref_temp 20.3 >= 20.5 - 0.2 -> no_demand
    resp_off, _, _ = evaluate(
        _req(ref_temp=20.3, ref_target=20.5), settings, _price(), _weather(), EngineState(), T0
    )
    assert resp_off.mode == "OFF"
    assert resp_off.reason_code == "no_demand"

    # From DUAL (after dwell elapsed): ref_temp 20.3 still < 20.5 -> stays DUAL
    state_dual = EngineState(prev_mode="DUAL", mode_since_utc=T0 - timedelta(minutes=45))
    resp_stay, _, _ = evaluate(
        _req(ref_temp=20.3, ref_target=20.5), settings, _price(), _weather(), state_dual, T0
    )
    assert resp_stay.mode == "DUAL"

    # From DUAL: ref_temp 20.5 >= 20.5 + 0.0 -> target_reached
    resp_done, _, _ = evaluate(
        _req(ref_temp=20.5, ref_target=20.5), settings, _price(), _weather(), state_dual, T0
    )
    assert resp_done.mode == "OFF"
    assert resp_done.reason_code == "target_reached"


# --- Satellite room guard ---


def test_satellite_deficit_and_recovery_hysteresis() -> None:
    settings = Settings()
    # Deficit = 0.9 >= 0.8 -> satellite_deficit
    sat_cold = SatelliteRoomInput(name="Kantoor 1", temp_c=19.1, target_c=20.0, active=True)
    resp1, state1, _ = evaluate(
        _req(satellites=[sat_cold]), settings, _price(), _weather(), EngineState(), T0
    )
    assert resp1.mode == "OFF"
    assert resp1.reason_code == "satellite_deficit"
    assert resp1.blocking_room == "Kantoor 1"
    assert state1.prev_blocking_rooms == ["Kantoor 1"]

    # Deficit = 0.6 > 0.5 (0.8 - 0.3) -> still blocked (satellite_recovering)
    sat_rec = SatelliteRoomInput(name="Kantoor 1", temp_c=19.4, target_c=20.0, active=True)
    resp2, state2, _ = evaluate(
        _req(satellites=[sat_rec]),
        settings,
        _price(),
        _weather(),
        state1,
        T0 + timedelta(minutes=20),
    )
    assert resp2.mode == "OFF"
    assert resp2.reason_code == "satellite_recovering"
    assert resp2.blocking_room == "Kantoor 1"
    assert state2.prev_blocking_rooms == ["Kantoor 1"]

    # Deficit = 0.5 <= 0.5 -> recovered -> DUAL
    sat_ok = SatelliteRoomInput(name="Kantoor 1", temp_c=19.5, target_c=20.0, active=True)
    resp3, state3, _ = evaluate(
        _req(satellites=[sat_ok]),
        settings,
        _price(),
        _weather(),
        state2,
        T0 + timedelta(minutes=40),
    )
    assert resp3.mode == "DUAL"
    assert resp3.blocking_room is None
    assert state3.prev_blocking_rooms == []


def test_multiple_blocking_satellites_one_recovers() -> None:
    settings = Settings()
    sats1 = [
        SatelliteRoomInput(name="Badkamer", temp_c=19.0, target_c=20.0, active=True),  # def 1.0
        SatelliteRoomInput(name="Kantoor 1", temp_c=19.1, target_c=20.0, active=True),  # def 0.9
    ]
    resp1, state1, _ = evaluate(
        _req(satellites=sats1), settings, _price(), _weather(), EngineState(), T0
    )
    assert resp1.blocking_room == "Badkamer"
    assert set(state1.prev_blocking_rooms) == {"Badkamer", "Kantoor 1"}

    # Badkamer recovers (def 0.4), Kantoor 1 still recovering (def 0.6 > 0.5)
    sats2 = [
        SatelliteRoomInput(name="Badkamer", temp_c=19.6, target_c=20.0, active=True),
        SatelliteRoomInput(name="Kantoor 1", temp_c=19.4, target_c=20.0, active=True),
    ]
    resp2, state2, _ = evaluate(
        _req(satellites=sats2),
        settings,
        _price(),
        _weather(),
        state1,
        T0 + timedelta(minutes=20),
    )
    assert resp2.mode == "OFF"
    assert resp2.reason_code == "satellite_recovering"
    assert resp2.blocking_room == "Kantoor 1"
    assert state2.prev_blocking_rooms == ["Kantoor 1"]


def test_inactive_satellites_ignored() -> None:
    settings = Settings()
    sats = [
        SatelliteRoomInput(name="Bar", temp_c=14.0, target_c=20.0, active=False),
        SatelliteRoomInput(name="Badkamer", temp_c=14.0, target_c=16.5, active=True),
        SatelliteRoomInput(name="Hal", temp_c=14.0, target_c=16.0, active=None),
    ]
    resp, state, _ = evaluate(
        _req(satellites=sats), settings, _price(), _weather(), EngineState(), T0
    )
    assert resp.mode == "DUAL"
    assert resp.blocking_room is None
    assert state.prev_blocking_rooms == []


def test_satellite_sensor_missing_fails_safe() -> None:
    settings = Settings()
    sat_missing = SatelliteRoomInput(name="Kantoor 1", temp_c=None, target_c=20.0, active=True)
    resp, state, _ = evaluate(
        _req(satellites=[sat_missing]), settings, _price(), _weather(), EngineState(), T0
    )
    assert resp.mode == "OFF"
    assert resp.reason_code == "satellite_sensor_missing"
    assert resp.blocking_room == "Kantoor 1"
    assert state.prev_blocking_rooms == ["Kantoor 1"]


# --- Minimum dwell time & emergency bypasses ---


def test_dwell_time_hold_and_mode_since_stability() -> None:
    settings = Settings()
    # Initial DUAL at T0
    resp0, state0, _ = evaluate(_req(), settings, _price(), _weather(), EngineState(), T0)
    assert resp0.mode == "DUAL"
    assert state0.mode_since_utc == T0

    # Repeated DUAL at T0 + 10 min -> mode_since_utc MUST remain T0
    resp1, state1, _ = evaluate(
        _req(), settings, _price(), _weather(), state0, T0 + timedelta(minutes=10)
    )
    assert resp1.mode == "DUAL"
    assert state1.mode_since_utc == T0

    # Target reached at T0 + 15 min (< 30 min DUAL dwell) -> held in DUAL
    resp2, state2, _ = evaluate(
        _req(ref_temp=20.5, ref_target=20.5),
        settings,
        _price(),
        _weather(),
        state1,
        T0 + timedelta(minutes=15),
    )
    assert resp2.mode == "DUAL"
    assert resp2.raw_mode == "OFF"
    assert resp2.dwell_held is True
    assert resp2.reason_code == "dwell_time_hold"
    assert state2.mode_since_utc == T0

    # At T0 + 30 min -> switches to OFF and updates mode_since_utc
    t_switch = T0 + timedelta(minutes=30)
    resp3, state3, _ = evaluate(
        _req(ref_temp=20.5, ref_target=20.5), settings, _price(), _weather(), state2, t_switch
    )
    assert resp3.mode == "OFF"
    assert resp3.dwell_held is False
    assert resp3.reason_code == "target_reached"
    assert state3.mode_since_utc == t_switch

    # Demand returns at t_switch + 10 min (< 15 min OFF dwell) -> held in OFF
    resp4, state4, _ = evaluate(
        _req(ref_temp=19.5, ref_target=20.5),
        settings,
        _price(),
        _weather(),
        state3,
        t_switch + timedelta(minutes=10),
    )
    assert resp4.mode == "OFF"
    assert resp4.raw_mode == "DUAL"
    assert resp4.dwell_held is True
    assert resp4.reason_code == "dwell_time_hold"
    assert state4.mode_since_utc == t_switch

    # At t_switch + 15 min -> switches back to DUAL
    resp5, _, _ = evaluate(
        _req(ref_temp=19.5, ref_target=20.5),
        settings,
        _price(),
        _weather(),
        state4,
        t_switch + timedelta(minutes=15),
    )
    assert resp5.mode == "DUAL"
    assert resp5.dwell_held is False


@pytest.mark.parametrize(
    ("kwargs", "weather", "expected_code"),
    [
        ({"home_state": "slapen"}, _weather(), "home_not_awake"),
        ({}, _weather(-9.0, 70.0), "frost_cutoff"),
        (
            {
                "satellites": [
                    SatelliteRoomInput(name="Kantoor 1", temp_c=18.8, target_c=20.0, active=True)
                ]
            },
            _weather(),
            "satellite_deficit",
        ),
        (
            {
                "satellites": [
                    SatelliteRoomInput(name="Kantoor 1", temp_c=None, target_c=20.0, active=True)
                ]
            },
            _weather(),
            "satellite_sensor_missing",
        ),
    ],
)
def test_dwell_time_emergency_bypasses(
    kwargs: dict, weather: UpstreamWeather, expected_code: str
) -> None:
    settings = Settings()
    state_dual = EngineState(prev_mode="DUAL", mode_since_utc=T0)
    resp, _, _ = evaluate(
        _req(**kwargs),
        settings,
        _price(),
        weather,
        state_dual,
        T0 + timedelta(minutes=5),
    )
    assert resp.mode == "OFF"
    assert resp.dwell_held is False
    assert resp.reason_code == expected_code


# --- Manual override ---


def test_manual_override_active_and_expired() -> None:
    settings = Settings()
    active_state = EngineState(
        prev_mode="DUAL",
        mode_since_utc=T0 - timedelta(minutes=5),
        override=OverrideState(mode="OFF", expires_utc=T0 + timedelta(minutes=30)),
    )
    resp, new_state, _ = evaluate(_req(), settings, _price(), _weather(), active_state, T0)
    assert resp.mode == "OFF"
    assert resp.raw_mode == "OFF"
    assert resp.reason_code == "manual_override"
    assert new_state.override is not None

    # Expired override is cleared and normal logic resumes
    resp_exp, state_exp, _ = evaluate(
        _req(), settings, _price(), _weather(), new_state, T0 + timedelta(minutes=45)
    )
    assert resp_exp.mode == "DUAL"
    assert resp_exp.reason_code == "dual_economical"
    assert state_exp.override is None


# --- Adapter parsing ---


def test_venuspilot_payload_parsing_ignores_marginal_and_preserves_negative_sell() -> None:
    payload = {
        "slots": [
            {
                "start_utc": "2027-01-02T14:00:00+00:00",
                "end_utc": "2027-01-02T14:15:00+00:00",
                "mode": "HOLD",
                "expected_soc_pct": 85.0,
                "price_buy_eur": 0.16022,
                "price_sell_eur": -0.05,
                "marginal_energy_value_eur_kwh": 0.80,
            }
        ]
    }
    slots = parse_schedule_payload(payload)
    assert len(slots) == 1
    assert slots[0]["buy_price_eur_kwh"] == pytest.approx(0.16022)
    assert slots[0]["sell_price_eur_kwh"] == pytest.approx(-0.05)
    assert slots[0]["expected_soc_pct"] == pytest.approx(85.0)
    assert slots[0]["battery_mode"] == "HOLD"


def test_open_meteo_linear_interpolation() -> None:
    payload = {
        "hourly": {
            "time": ["2027-01-02T14:00", "2027-01-02T15:00"],
            "temperature_2m": [4.0, 6.0],
            "relative_humidity_2m": [80.0, 90.0],
        }
    }
    adapter = OpenMeteoAdapter(Settings())
    adapter._points = parse_open_meteo_payload(payload)
    w = adapter.get_current_weather(datetime(2027, 1, 2, 14, 30, 0, tzinfo=timezone.utc))
    assert w.stale is False
    assert w.t_out_c == pytest.approx(5.0)
    assert w.rh_pct == pytest.approx(85.0)


# --- AC-equipped satellite rooms (has_ac=True -> AC_ONLY) ---


def test_ac_satellite_never_blocks_reference_and_heats_ac_only() -> None:
    settings = Settings()
    # Large deficit (2.0 C) on has_ac=True room must NOT block reference DUAL
    sats = [
        SatelliteRoomInput(
            name="Office 2", temp_c=18.5, target_c=20.5, active=True, has_ac=True
        ),
        SatelliteRoomInput(
            name="Office 1", temp_c=19.8, target_c=20.0, active=True, has_ac=False
        ),
    ]
    resp, state, snapshots = evaluate(
        _req(satellites=sats), settings, _price(0.25), _weather(6.2, 80.0), EngineState(), T0
    )
    assert resp.mode == "DUAL"
    assert resp.blocking_room is None
    assert state.prev_blocking_rooms == []

    # Only has_ac=True room appears in satellite_decisions, with full target (no -1.0 offset)
    assert len(resp.satellite_decisions) == 1
    sd = resp.satellite_decisions[0]
    assert sd.name == "Office 2"
    assert sd.mode == "AC_ONLY"
    assert sd.reason_code == "ac_only_economical"
    assert sd.ac_enabled is True
    assert sd.ac_target_c == pytest.approx(20.5)
    assert state.satellite_states["Office 2"].prev_mode == "AC_ONLY"

    office2_snap = next(s for s in snapshots if s.name == "Office 2")
    assert office2_snap.has_ac is True
    assert office2_snap.ac_mode == "AC_ONLY"
    assert office2_snap.blocked is False


def test_ac_satellite_off_conditions_and_dwell_time() -> None:
    settings = Settings()
    sat_cold = SatelliteRoomInput(
        name="Office 2", temp_c=18.5, target_c=20.5, active=True, has_ac=True
    )
    # Turn ON at T0
    resp0, state0, _ = evaluate(
        _req(satellites=[sat_cold]), settings, _price(0.25), _weather(6.2, 80.0), EngineState(), T0
    )
    assert resp0.satellite_decisions[0].mode == "AC_ONLY"

    # Reaches target at T0 + 10 min (< 30 min dwell) -> held in AC_ONLY
    sat_warm = SatelliteRoomInput(
        name="Office 2", temp_c=20.6, target_c=20.5, active=True, has_ac=True
    )
    resp1, state1, _ = evaluate(
        _req(satellites=[sat_warm]),
        settings,
        _price(0.25),
        _weather(6.2, 80.0),
        state0,
        T0 + timedelta(minutes=10),
    )
    sd1 = resp1.satellite_decisions[0]
    assert sd1.mode == "AC_ONLY"
    assert sd1.raw_mode == "OFF"
    assert sd1.dwell_held is True
    assert sd1.reason_code == "dwell_time_hold"

    # Inactive room bypasses dwell immediately
    sat_inactive = SatelliteRoomInput(
        name="Office 2", temp_c=18.5, target_c=16.0, active=False, has_ac=True
    )
    resp2, _, _ = evaluate(
        _req(satellites=[sat_inactive]),
        settings,
        _price(0.25),
        _weather(6.2, 80.0),
        state1,
        T0 + timedelta(minutes=12),
    )
    assert resp2.satellite_decisions[0].mode == "OFF"
    assert resp2.satellite_decisions[0].reason_code == "room_inactive"

    # Not economical -> OFF (when starting from None)
    resp3, _, _ = evaluate(
        _req(satellites=[sat_cold]),
        settings,
        _price(0.48),
        _weather(-5.0, 70.0),
        EngineState(),
        T0,
    )
    assert resp3.satellite_decisions[0].mode == "OFF"
    assert resp3.satellite_decisions[0].reason_code == "not_economical"
