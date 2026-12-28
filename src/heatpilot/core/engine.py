"""Pure, I/O-free DUAL/OFF heating decision engine for HeatPilot-lite."""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime, timezone

from heatpilot.config import HeatingConfig, Settings
from heatpilot.models import (
    EconomicsResponse,
    EngineState,
    EvaluateRequest,
    EvaluateResponse,
    Mode,
    RoomSnapshot,
    SatelliteDecision,
    SatelliteEngineState,
    SatelliteMode,
    SatelliteRoomInput,
    StaleStatus,
    UpstreamPrice,
    UpstreamWeather,
)

KWH_PER_GJ = 277.7778
COP_FLOOR = 1.5
DEFROST_MIN_C = -2.0
DEFROST_MAX_C = 5.0
DEFROST_MIN_RH = 85.0


@dataclass(frozen=True)
class BlockerInfo:
    name: str
    deficit: float
    reason_code: str


def format_utc(dt: datetime) -> str:
    """Format a timezone-aware datetime as ISO 8601 UTC with Z suffix."""
    utc_dt = dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    return utc_dt.replace(microsecond=0).isoformat().replace("+00:00", "Z")


def calculate_cop(t_out_c: float, rh_pct: float, heating: HeatingConfig) -> float:
    """Piecewise-linear COP interpolation with clamping, defrost penalty, and floor."""
    curve = sorted(heating.cop_curve, key=lambda pt: pt[0])
    if t_out_c <= curve[0][0]:
        cop = curve[0][1]
    elif t_out_c >= curve[-1][0]:
        cop = curve[-1][1]
    else:
        cop = curve[-1][1]
        for idx in range(len(curve) - 1):
            t0, c0 = curve[idx]
            t1, c1 = curve[idx + 1]
            if t0 <= t_out_c <= t1:
                if t1 == t0:
                    cop = c0
                else:
                    ratio = (t_out_c - t0) / (t1 - t0)
                    cop = c0 + ratio * (c1 - c0)
                break

    if DEFROST_MIN_C <= t_out_c <= DEFROST_MAX_C and rh_pct >= DEFROST_MIN_RH:
        cop -= heating.cop_defrost_penalty

    return max(COP_FLOOR, cop)


def _is_room_active(room: SatelliteRoomInput, heating: HeatingConfig) -> bool:
    if room.active is False:
        return False
    if room.active is None:
        return room.target_c is not None and room.target_c > heating.min_active_target_c
    return not (room.target_c is not None and room.target_c <= heating.min_active_target_c)


def _evaluate_ac_satellite(
    room: SatelliteRoomInput,
    is_active: bool,
    normalized_home: str,
    heating: HeatingConfig,
    price: UpstreamPrice,
    weather: UpstreamWeather,
    saving_pct: float,
    active_override: Mode | None,
    override_remaining_min: int | None,
    prev_state: SatelliteEngineState,
    now_utc: datetime,
) -> tuple[SatelliteDecision, SatelliteEngineState]:
    sat_prev = prev_state.prev_mode

    if active_override is not None:
        sat_raw_mode: SatelliteMode = "AC_ONLY" if active_override == "DUAL" else "OFF"
        sat_mode: SatelliteMode = sat_raw_mode
        sat_dwell_held = False
        sat_reason_code = "manual_override"
        sat_reason = (
            f"Manual override to {sat_mode} active ({override_remaining_min} min remaining)"
        )
    else:
        if normalized_home not in heating.awake_states:
            sat_raw_mode = "OFF"
            raw_code = "home_not_awake"
            raw_reason = "Home state is not awake"
        elif weather.t_out_c > heating.heating_season_max_c:
            sat_raw_mode = "OFF"
            raw_code = "outside_too_warm"
            raw_reason = (
                f"Outdoor temperature ({weather.t_out_c:.1f} °C) above heating limit "
                f"({heating.heating_season_max_c:.1f} °C)"
            )
        elif weather.t_out_c < heating.ac_min_outside_temp_c:
            sat_raw_mode = "OFF"
            raw_code = "frost_cutoff"
            raw_reason = (
                f"Outdoor temperature ({weather.t_out_c:.1f} °C) below AC frost cutoff "
                f"({heating.ac_min_outside_temp_c:.1f} °C)"
            )
        elif price.buy_price_eur_kwh > heating.max_buy_price_eur_kwh:
            sat_raw_mode = "OFF"
            raw_code = "price_too_high"
            raw_reason = (
                f"Electricity price (€ {price.buy_price_eur_kwh:.3f}/kWh) above maximum "
                f"(€ {heating.max_buy_price_eur_kwh:.2f}/kWh)"
            )
        elif saving_pct < heating.min_saving_pct:
            sat_raw_mode = "OFF"
            raw_code = "not_economical"
            raw_reason = (
                f"Savings ({saving_pct * 100:.0f}%) below minimum threshold "
                f"({heating.min_saving_pct * 100:.0f}%)"
            )
        elif not is_active:
            sat_raw_mode = "OFF"
            raw_code = "room_inactive"
            raw_reason = f"{room.name} is inactive"
        elif room.temp_c is None or room.target_c is None:
            sat_raw_mode = "OFF"
            raw_code = "sensor_missing"
            raw_reason = f"{room.name} is missing temperature or target reading"
        elif sat_prev in (None, "OFF") and (
            room.temp_c >= room.target_c - heating.start_demand_hysteresis_c
        ):
            sat_raw_mode = "OFF"
            raw_code = "no_demand"
            raw_reason = (
                f"{room.name} ({room.temp_c:.1f} °C) already at target "
                f"(target {room.target_c:.1f} °C)"
            )
        elif sat_prev == "AC_ONLY" and (
            room.temp_c >= room.target_c + heating.stop_demand_hysteresis_c
        ):
            sat_raw_mode = "OFF"
            raw_code = "target_reached"
            raw_reason = (
                f"{room.name} ({room.temp_c:.1f} °C) reached target temperature "
                f"({room.target_c:.1f} °C)"
            )
        else:
            sat_raw_mode = "AC_ONLY"
            raw_code = "ac_only_economical"
            raw_reason = (
                f"AC is {saving_pct * 100:.0f}% cheaper than district heating; room below target"
            )

        if sat_prev is None or sat_raw_mode == sat_prev:
            sat_mode = sat_raw_mode
            sat_dwell_held = False
            sat_reason_code = raw_code
            sat_reason = raw_reason
        else:
            min_dwell = (
                heating.min_dwell_dual_minutes
                if sat_prev == "AC_ONLY"
                else heating.min_dwell_off_minutes
            )
            elapsed_min = (
                math.inf
                if prev_state.mode_since_utc is None
                else (now_utc - prev_state.mode_since_utc).total_seconds() / 60.0
            )
            bypass = raw_code in (
                "home_not_awake",
                "frost_cutoff",
                "sensor_missing",
                "room_inactive",
            )
            if elapsed_min < min_dwell and not bypass:
                sat_mode = sat_prev
                sat_dwell_held = True
                sat_reason_code = "dwell_time_hold"
                remaining = max(1, math.ceil(min_dwell - elapsed_min))
                sat_reason = (
                    f"Holding {sat_prev} mode for minimum dwell time "
                    f"({remaining} min remaining; requested: {sat_raw_mode})"
                )
            else:
                sat_mode = sat_raw_mode
                sat_dwell_held = False
                sat_reason_code = raw_code
                sat_reason = raw_reason

    new_since = (
        now_utc
        if (sat_prev is None or sat_mode != sat_prev or prev_state.mode_since_utc is None)
        else prev_state.mode_since_utc
    )
    new_sat_state = SatelliteEngineState(prev_mode=sat_mode, mode_since_utc=new_since)
    decision = SatelliteDecision(
        name=room.name,
        mode=sat_mode,
        raw_mode=sat_raw_mode,
        dwell_held=sat_dwell_held,
        reason_code=sat_reason_code,
        reason=sat_reason,
        ac_enabled=(sat_mode == "AC_ONLY"),
        ac_target_c=round(room.target_c, 1) if room.target_c is not None else None,
        ac_fan_mode=heating.ac_fan_mode,
    )
    return decision, new_sat_state


def evaluate(
    request: EvaluateRequest,
    settings: Settings,
    price: UpstreamPrice,
    weather: UpstreamWeather,
    state: EngineState,
    now_utc: datetime,
) -> tuple[EvaluateResponse, EngineState, list[RoomSnapshot]]:
    """Evaluate whether the reference-room AC may run in DUAL mode or must stay OFF.

    Pure function: performs no I/O and returns (response, new_state, room_snapshots).
    """
    now_utc = (
        now_utc.astimezone(timezone.utc)
        if now_utc.tzinfo is not None
        else now_utc.replace(tzinfo=timezone.utc)
    )
    heating = settings.heating
    tariffs = settings.tariffs

    # Step 1: Economy & COP (always calculated)
    p_heat_eneco = tariffs.eneco_eur_per_gj / KWH_PER_GJ
    cop = calculate_cop(weather.t_out_c, weather.rh_pct, heating)
    p_heat_ac = (price.buy_price_eur_kwh + heating.ac_wear_buffer_eur_kwh) / cop
    saving_pct = (p_heat_eneco - p_heat_ac) / p_heat_eneco

    economics = EconomicsResponse(
        t_out_c=round(weather.t_out_c, 1),
        rh_pct=round(weather.rh_pct, 1),
        cop=round(cop, 2),
        buy_price_eur_kwh=round(price.buy_price_eur_kwh, 3),
        p_heat_ac_eur_kwh=round(p_heat_ac, 3),
        p_heat_eneco_eur_kwh=round(p_heat_eneco, 3),
        saving_pct=round(saving_pct, 2),
    )

    # Step 2: Satellite room guard (radiator-only satellites) & AC-only satellites
    prev_blocking_set = set(state.prev_blocking_rooms)
    current_blockers: list[BlockerInfo] = []
    recover_threshold = heating.max_deficit_c - heating.recovery_hysteresis_c
    normalized_home = request.home_state.strip().lower()

    active_override = (
        state.override
        if state.override is not None and state.override.expires_utc > now_utc
        else None
    )
    override_remaining_min = (
        max(1, math.ceil((active_override.expires_utc - now_utc).total_seconds() / 60.0))
        if active_override is not None
        else None
    )

    ref = request.reference_room
    room_snapshots: list[RoomSnapshot] = [
        RoomSnapshot(
            name=ref.name,
            is_reference=True,
            has_ac=True,
            active=True,
            temp_c=round(ref.temp_c, 2),
            target_c=round(ref.target_c, 2),
            deficit_c=round(ref.target_c - ref.temp_c, 2),
            blocked=False,
        )
    ]

    satellite_decisions: list[SatelliteDecision] = []
    new_satellite_states: dict[str, SatelliteEngineState] = dict(state.satellite_states)

    for room in request.satellite_rooms:
        is_active = _is_room_active(room, heating)

        blocked = False
        ac_mode: SatelliteMode | None = None
        deficit_val: float | None = None
        if room.temp_c is not None and room.target_c is not None:
            deficit_val = round(room.target_c - room.temp_c, 2)

        if room.has_ac:
            prev_sat_state = state.satellite_states.get(room.name, SatelliteEngineState())
            sat_decision, new_sat_state = _evaluate_ac_satellite(
                room=room,
                is_active=is_active,
                normalized_home=normalized_home,
                heating=heating,
                price=price,
                weather=weather,
                saving_pct=saving_pct,
                active_override=active_override.mode if active_override else None,
                override_remaining_min=override_remaining_min,
                prev_state=prev_sat_state,
                now_utc=now_utc,
            )
            satellite_decisions.append(sat_decision)
            new_satellite_states[room.name] = new_sat_state
            ac_mode = sat_decision.mode
        elif is_active:
            if room.temp_c is None or room.target_c is None:
                blocked = True
                current_blockers.append(
                    BlockerInfo(
                        name=room.name,
                        deficit=math.inf,
                        reason_code="satellite_sensor_missing",
                    )
                )
            else:
                deficit = round(room.target_c - room.temp_c, 6)
                recover_lim = round(recover_threshold, 6)
                if room.name in prev_blocking_set:
                    if deficit > recover_lim:
                        blocked = True
                        current_blockers.append(
                            BlockerInfo(
                                name=room.name,
                                deficit=deficit,
                                reason_code="satellite_recovering",
                            )
                        )
                elif deficit >= round(heating.max_deficit_c, 6):
                    blocked = True
                    current_blockers.append(
                        BlockerInfo(
                            name=room.name,
                            deficit=deficit,
                            reason_code="satellite_deficit",
                        )
                    )

        room_snapshots.append(
            RoomSnapshot(
                name=room.name,
                is_reference=False,
                has_ac=room.has_ac,
                ac_mode=ac_mode,
                active=is_active,
                temp_c=round(room.temp_c, 2) if room.temp_c is not None else None,
                target_c=round(room.target_c, 2) if room.target_c is not None else None,
                deficit_c=deficit_val,
                blocked=blocked,
            )
        )

    new_blocking_rooms = [b.name for b in current_blockers]
    primary_blocker: BlockerInfo | None = None
    if current_blockers:
        primary_blocker = min(current_blockers, key=lambda b: (-b.deficit, b.name))

    # Step 3: Check active manual override
    blocking_room: str | None = None
    if active_override is not None:
        raw_mode: Mode = active_override.mode
        mode: Mode = active_override.mode
        dwell_held = False
        reason_code = "manual_override"
        reason = f"Manual override to {mode} active ({override_remaining_min} min remaining)"
    else:
        # Step 4: Determine raw_mode (first match wins)
        prev_mode = state.prev_mode

        if normalized_home not in heating.awake_states:
            raw_mode = "OFF"
            raw_reason_code = "home_not_awake"
            raw_reason = f"Home state '{request.home_state}' is not awake"
        elif weather.t_out_c > heating.heating_season_max_c:
            raw_mode = "OFF"
            raw_reason_code = "outside_too_warm"
            raw_reason = (
                f"Outdoor temperature ({weather.t_out_c:.1f} °C) above heating limit "
                f"({heating.heating_season_max_c:.1f} °C)"
            )
        elif weather.t_out_c < heating.ac_min_outside_temp_c:
            raw_mode = "OFF"
            raw_reason_code = "frost_cutoff"
            raw_reason = (
                f"Outdoor temperature ({weather.t_out_c:.1f} °C) below AC frost cutoff "
                f"({heating.ac_min_outside_temp_c:.1f} °C)"
            )
        elif price.buy_price_eur_kwh > heating.max_buy_price_eur_kwh:
            raw_mode = "OFF"
            raw_reason_code = "price_too_high"
            raw_reason = (
                f"Electricity price (€ {price.buy_price_eur_kwh:.3f}/kWh) above maximum "
                f"(€ {heating.max_buy_price_eur_kwh:.2f}/kWh)"
            )
        elif saving_pct < heating.min_saving_pct:
            raw_mode = "OFF"
            raw_reason_code = "not_economical"
            raw_reason = (
                f"Savings ({saving_pct * 100:.0f}%) below minimum threshold "
                f"({heating.min_saving_pct * 100:.0f}%)"
            )
        elif prev_mode in (None, "OFF") and (
            ref.temp_c >= ref.target_c - heating.start_demand_hysteresis_c
        ):
            raw_mode = "OFF"
            raw_reason_code = "no_demand"
            raw_reason = (
                f"{ref.name} ({ref.temp_c:.1f} °C) already at target "
                f"(target {ref.target_c:.1f} °C)"
            )
        elif prev_mode == "DUAL" and (
            ref.temp_c >= ref.target_c + heating.stop_demand_hysteresis_c
        ):
            raw_mode = "OFF"
            raw_reason_code = "target_reached"
            raw_reason = (
                f"{ref.name} ({ref.temp_c:.1f} °C) reached target temperature "
                f"({ref.target_c:.1f} °C)"
            )
        elif primary_blocker is not None:
            raw_mode = "OFF"
            raw_reason_code = primary_blocker.reason_code
            blocking_room = primary_blocker.name
            if primary_blocker.reason_code == "satellite_sensor_missing":
                raw_reason = (
                    f"Active satellite room '{primary_blocker.name}' is missing temperature "
                    "or target reading"
                )
            elif primary_blocker.reason_code == "satellite_recovering":
                raw_reason = (
                    f"Satellite room '{primary_blocker.name}' is still recovering "
                    f"(deficit {primary_blocker.deficit:.1f} °C > {recover_threshold:.1f} °C)"
                )
            else:
                raw_reason = (
                    f"Satellite room '{primary_blocker.name}' lags by "
                    f"{primary_blocker.deficit:.1f} °C "
                    f"(threshold {heating.max_deficit_c:.1f} °C)"
                )
        else:
            raw_mode = "DUAL"
            raw_reason_code = "dual_economical"
            raw_reason = (
                f"AC is {saving_pct * 100:.0f}% cheaper than district heating; "
                "all active rooms on target"
            )

        # Step 5: Anti-pendel (Minimum Dwell Time)
        if prev_mode is None or raw_mode == prev_mode:
            mode = raw_mode
            dwell_held = False
            reason_code = raw_reason_code
            reason = raw_reason
        else:
            min_dwell = (
                heating.min_dwell_dual_minutes
                if prev_mode == "DUAL"
                else heating.min_dwell_off_minutes
            )
            if state.mode_since_utc is None:
                elapsed_min = math.inf
            else:
                elapsed_min = (now_utc - state.mode_since_utc).total_seconds() / 60.0

            emergency_threshold = round(
                heating.max_deficit_c + heating.emergency_deficit_margin_c, 6
            )
            emergency_bypass = (
                raw_reason_code in ("home_not_awake", "frost_cutoff")
                or (
                    primary_blocker is not None
                    and (
                        primary_blocker.reason_code == "satellite_sensor_missing"
                        or primary_blocker.deficit >= emergency_threshold
                    )
                )
            )

            if elapsed_min < min_dwell and not emergency_bypass:
                mode = prev_mode
                dwell_held = True
                reason_code = "dwell_time_hold"
                remaining = max(1, math.ceil(min_dwell - elapsed_min))
                reason = (
                    f"Holding {prev_mode} mode for minimum dwell time "
                    f"({remaining} min remaining; requested: {raw_mode})"
                )
            else:
                mode = raw_mode
                dwell_held = False
                reason_code = raw_reason_code
                reason = raw_reason

    # Update EngineState (mode_since_utc changes ONLY when mode actually changes or is initial)
    new_mode_since = (
        now_utc
        if (state.prev_mode is None or mode != state.prev_mode or state.mode_since_utc is None)
        else state.mode_since_utc
    )
    new_state = EngineState(
        prev_mode=mode,
        mode_since_utc=new_mode_since,
        prev_blocking_rooms=new_blocking_rooms,
        override=active_override,
        satellite_states=new_satellite_states,
    )

    ac_target_c = round(ref.target_c + heating.ac_target_offset_c, 1)
    response = EvaluateResponse(
        timestamp_utc=format_utc(now_utc),
        dry_run=settings.app.dry_run,
        mode=mode,
        raw_mode=raw_mode,
        dwell_held=dwell_held,
        reason_code=reason_code,
        reason=reason,
        ac_enabled=(mode == "DUAL"),
        ac_target_c=ac_target_c,
        ac_target_offset_c=heating.ac_target_offset_c,
        ac_fan_mode=heating.ac_fan_mode,
        blocking_room=blocking_room,
        economics=economics,
        stale=StaleStatus(venuspilot=price.stale, weather=weather.stale),
        satellite_decisions=satellite_decisions,
    )
    return response, new_state, room_snapshots
