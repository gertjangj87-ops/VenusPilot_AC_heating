"""REST API routes, fail-closed authentication, and status UI serving."""

from __future__ import annotations

import hmac
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, Header, HTTPException, Request, status
from fastapi.responses import HTMLResponse

from heatpilot.core.engine import KWH_PER_GJ, calculate_cop, evaluate, format_utc
from heatpilot.models import (
    EvaluateRequest,
    EvaluateResponse,
    OverrideRequest,
    OverrideState,
)

router = APIRouter()

STATIC_INDEX_PATH = Path(__file__).resolve().parent / "static" / "index.html"


def verify_api_key(
    request: Request,
    x_api_key: str | None = Header(default=None, alias="X-API-Key"),
) -> None:
    """Fail-closed API key authentication for all POST endpoints."""
    settings = request.app.state.settings
    configured_key: str = request.app.state.api_key

    if not settings.app.dry_run and not configured_key:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Service misconfigured: API_KEY is required when app.dry_run is false",
        )

    if configured_key:
        if not x_api_key or not hmac.compare_digest(x_api_key, configured_key):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid or missing X-API-Key",
            )


def _now_utc(request: Request) -> datetime:
    clock = getattr(request.app.state, "clock", None)
    if callable(clock):
        return clock()
    return datetime.now(timezone.utc)


@router.get("/", response_class=HTMLResponse, include_in_schema=False)
@router.get("/dashboard", response_class=HTMLResponse, include_in_schema=False)
async def index() -> HTMLResponse:
    return HTMLResponse(content=STATIC_INDEX_PATH.read_text(encoding="utf-8"))


@router.get("/api/v1/forecast")
async def get_forecast(request: Request) -> dict[str, Any]:
    """Return upcoming 15-minute AC heating economics forecast for the dashboard chart."""
    now = _now_utc(request)
    settings = request.app.state.settings
    vp = request.app.state.venuspilot
    weather_adapter = request.app.state.weather

    heating = settings.heating
    p_heat_eneco = settings.tariffs.eneco_eur_per_gj / KWH_PER_GJ
    horizon_start = now - timedelta(minutes=15)
    horizon_end = now + timedelta(hours=36)

    slots_out: list[dict[str, Any]] = []
    for raw_slot in vp.get_slots():
        start_str = str(raw_slot["start_utc"])
        normalized = start_str[:-1] + "+00:00" if start_str.endswith("Z") else start_str
        slot_dt = datetime.fromisoformat(normalized).astimezone(timezone.utc)
        if slot_dt < horizon_start or slot_dt > horizon_end:
            continue

        buy_price = float(raw_slot["buy_price_eur_kwh"])
        w = weather_adapter.get_current_weather(slot_dt)
        cop = calculate_cop(w.t_out_c, w.rh_pct, heating)
        p_heat_ac = (buy_price + heating.ac_wear_buffer_eur_kwh) / cop
        saving_pct = (p_heat_eneco - p_heat_ac) / p_heat_eneco

        economical = (
            heating.ac_min_outside_temp_c <= w.t_out_c <= heating.heating_season_max_c
            and buy_price <= heating.max_buy_price_eur_kwh
            and saving_pct >= heating.min_saving_pct
        )
        slots_out.append(
            {
                "start_utc": format_utc(slot_dt),
                "buy_price_eur_kwh": round(buy_price, 3),
                "t_out_c": round(w.t_out_c, 1),
                "rh_pct": round(w.rh_pct, 1),
                "cop": round(cop, 2),
                "p_heat_ac_eur_kwh": round(p_heat_ac, 3),
                "p_heat_eneco_eur_kwh": round(p_heat_eneco, 3),
                "saving_pct": round(saving_pct, 2),
                "economical": economical,
            }
        )

    return {
        "generated_utc": format_utc(now),
        "p_heat_eneco_eur_kwh": round(p_heat_eneco, 3),
        "min_saving_pct": heating.min_saving_pct,
        "slots": slots_out,
    }


@router.get("/health")
async def health(request: Request) -> dict[str, Any]:
    now = _now_utc(request)
    settings = request.app.state.settings
    vp = request.app.state.venuspilot
    weather = request.app.state.weather
    storage = request.app.state.storage
    last_decision = storage.load_last_decision()
    return {
        "status": "ok",
        "dry_run": settings.app.dry_run,
        "venuspilot": {
            "stale": vp.is_stale(now),
            "last_fetch_utc": vp.last_fetch_utc,
        },
        "weather": {
            "stale": weather.is_stale(now),
            "last_fetch_utc": weather.last_fetch_utc,
        },
        "last_evaluation_utc": last_decision.timestamp_utc if last_decision else None,
    }


@router.post(
    "/api/v1/evaluate",
    response_model=EvaluateResponse,
    dependencies=[Depends(verify_api_key)],
)
async def evaluate_endpoint(request: Request, payload: EvaluateRequest) -> EvaluateResponse:
    lock = request.app.state.eval_lock
    async with lock:
        now = _now_utc(request)
        settings = request.app.state.settings
        storage = request.app.state.storage
        vp = request.app.state.venuspilot
        weather_adapter = request.app.state.weather

        price = vp.get_current_price(now)
        weather = weather_adapter.get_current_weather(now)
        engine_state = storage.load_engine_state()

        decision, new_state, rooms = evaluate(
            request=payload,
            settings=settings,
            price=price,
            weather=weather,
            state=engine_state,
            now_utc=now,
        )

        storage.save_evaluation(
            decision=decision,
            engine_state=new_state,
            rooms=rooms,
            home_state=payload.home_state,
            ref_name=payload.reference_room.name,
            ref_temp_c=payload.reference_room.temp_c,
            ref_target_c=payload.reference_room.target_c,
            price=price,
            now_utc=now,
        )
        return decision


@router.get("/api/v1/decision", response_model=EvaluateResponse)
async def get_decision(request: Request) -> EvaluateResponse:
    storage = request.app.state.storage
    last_decision = storage.load_last_decision()
    if last_decision is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="No evaluation has been performed yet",
        )
    return last_decision


@router.get("/api/v1/status")
async def get_status(request: Request) -> dict[str, Any]:
    now = _now_utc(request)
    settings = request.app.state.settings
    storage = request.app.state.storage
    vp = request.app.state.venuspilot
    weather = request.app.state.weather

    engine_state = storage.load_engine_state()
    last_decision = storage.load_last_decision()
    last_rooms = storage.load_last_rooms()
    recent_decisions = storage.get_recent_decisions(limit=24)

    override = engine_state.override
    override_active = override is not None and override.expires_utc > now
    override_info = {
        "active": override_active,
        "mode": override.mode if override_active and override is not None else None,
        "expires_utc": (
            format_utc(override.expires_utc) if override_active and override is not None else None
        ),
    }

    return {
        "dry_run": settings.app.dry_run,
        "last_decision": last_decision.model_dump(mode="json") if last_decision else None,
        "mode_since_utc": (
            format_utc(engine_state.mode_since_utc) if engine_state.mode_since_utc else None
        ),
        "prev_blocking_rooms": engine_state.prev_blocking_rooms,
        "override": override_info,
        "last_rooms": last_rooms,
        "stale": {
            "venuspilot": vp.is_stale(now),
            "weather": weather.is_stale(now),
        },
        "recent_decisions": recent_decisions,
    }


@router.post("/api/v1/override", dependencies=[Depends(verify_api_key)])
async def set_override(request: Request, payload: OverrideRequest) -> dict[str, Any]:
    lock = request.app.state.eval_lock
    async with lock:
        now = _now_utc(request)
        storage = request.app.state.storage
        engine_state = storage.load_engine_state()

        if payload.mode == "AUTO":
            engine_state.override = None
            storage.save_engine_state(engine_state, now_utc=now)
            return {
                "active": False,
                "mode": "AUTO",
                "expires_utc": None,
            }

        assert payload.duration_minutes is not None
        expires = now + timedelta(minutes=payload.duration_minutes)
        engine_state.override = OverrideState(mode=payload.mode, expires_utc=expires)
        storage.save_engine_state(engine_state, now_utc=now)
        return {
            "active": True,
            "mode": payload.mode,
            "expires_utc": format_utc(expires),
        }
