"""Open-Meteo hourly forecast adapter with SQLite caching and interpolation."""

from __future__ import annotations

import logging
import math
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx

from heatpilot.config import Settings
from heatpilot.core.engine import format_utc
from heatpilot.models import UpstreamWeather
from heatpilot.storage import Storage

logger = logging.getLogger(__name__)

CACHE_KEY = "weather_cache"
OPEN_METEO_URL = "https://api.open-meteo.com/v1/forecast"


def _parse_utc(value: str) -> datetime:
    normalized = value.strip()
    if normalized.endswith("Z"):
        normalized = normalized[:-1] + "+00:00"
    dt = datetime.fromisoformat(normalized)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def parse_open_meteo_payload(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """Parse Open-Meteo hourly forecast JSON into sorted UTC records."""
    hourly = payload.get("hourly")
    if not isinstance(hourly, dict):
        raise ValueError("Open-Meteo payload missing 'hourly' object")

    times = hourly.get("time") or []
    temps = hourly.get("temperature_2m") or []
    rhs = hourly.get("relative_humidity_2m") or []

    points: list[dict[str, Any]] = []
    count = min(len(times), len(temps), len(rhs))
    for idx in range(count):
        ts, temp, rh = times[idx], temps[idx], rhs[idx]
        if temp is None or rh is None:
            continue
        t_val = float(temp)
        rh_val = float(rh)
        if not (math.isfinite(t_val) and math.isfinite(rh_val)):
            continue
        dt = _parse_utc(str(ts))
        points.append(
            {
                "time_utc": format_utc(dt),
                "t_out_c": t_val,
                "rh_pct": max(0.0, min(100.0, rh_val)),
            }
        )

    points.sort(key=lambda p: p["time_utc"])
    return points


class OpenMeteoAdapter:
    """Polls, caches, and interpolates outdoor temperature & relative humidity."""

    def __init__(self, settings: Settings, storage: Storage | None = None) -> None:
        self.settings = settings
        self.storage = storage
        self._points: list[dict[str, Any]] = []
        self.last_fetch_utc: str | None = None
        if self.storage is not None:
            self._restore_cache()

    def _restore_cache(self) -> None:
        if self.storage is None:
            return
        cached = self.storage.get_state(CACHE_KEY)
        if isinstance(cached, dict) and isinstance(cached.get("points"), list):
            self._points = cached["points"]
            self.last_fetch_utc = cached.get("last_fetch_utc")

    def _save_cache(self, now_utc: datetime) -> None:
        self.last_fetch_utc = format_utc(now_utc)
        if self.storage is not None:
            self.storage.set_state(
                CACHE_KEY,
                {"last_fetch_utc": self.last_fetch_utc, "points": self._points},
                now_utc=now_utc,
            )

    async def refresh(self, client: httpx.AsyncClient | None = None) -> bool:
        """Fetch 2-day hourly forecast from Open-Meteo and update cache."""
        params = {
            "latitude": self.settings.location.lat,
            "longitude": self.settings.location.lon,
            "hourly": "temperature_2m,relative_humidity_2m",
            "forecast_days": 2,
            "timezone": "UTC",
        }
        timeout = self.settings.weather.timeout_s
        try:
            if client is not None:
                resp = await client.get(OPEN_METEO_URL, params=params, timeout=timeout)
            else:
                async with httpx.AsyncClient(timeout=timeout) as temp_client:
                    resp = await temp_client.get(OPEN_METEO_URL, params=params)
            resp.raise_for_status()
            points = parse_open_meteo_payload(resp.json())
            if not points:
                logger.warning("Open-Meteo returned 0 usable hourly points")
                return False
            self._points = points
            self._save_cache(datetime.now(timezone.utc))
            logger.info("Refreshed %d Open-Meteo hourly forecast points", len(points))
            return True
        except Exception as exc:
            logger.warning("Failed to fetch Open-Meteo forecast: %s", exc)
            return False

    def _interpolate(self, now_utc: datetime) -> tuple[float, float] | None:
        if not self._points:
            return None
        now = (
            now_utc.astimezone(timezone.utc)
            if now_utc.tzinfo is not None
            else now_utc.replace(tzinfo=timezone.utc)
        )
        parsed = [(_parse_utc(p["time_utc"]), p["t_out_c"], p["rh_pct"]) for p in self._points]

        for idx, (t0, temp0, rh0) in enumerate(parsed):
            if now == t0:
                return float(temp0), float(rh0)
            if idx + 1 < len(parsed):
                t1, temp1, rh1 = parsed[idx + 1]
                if t0 <= now <= t1 and (t1 - t0) <= timedelta(hours=2):
                    span = (t1 - t0).total_seconds()
                    ratio = (now - t0).total_seconds() / span if span > 0 else 0.0
                    t_interp = temp0 + ratio * (temp1 - temp0)
                    rh_interp = rh0 + ratio * (rh1 - rh0)
                    return float(t_interp), float(rh_interp)

        last_t, last_temp, last_rh = parsed[-1]
        if last_t <= now < last_t + timedelta(hours=1):
            return float(last_temp), float(last_rh)

        return None

    def is_stale(self, now_utc: datetime | None = None) -> bool:
        return self._interpolate(now_utc or datetime.now(timezone.utc)) is None

    def get_current_weather(self, now_utc: datetime | None = None) -> UpstreamWeather:
        now = now_utc or datetime.now(timezone.utc)
        interp = self._interpolate(now)
        if interp is not None:
            t_out_c, rh_pct = interp
            return UpstreamWeather(t_out_c=t_out_c, rh_pct=rh_pct, stale=False)

        logger.warning(
            "No valid Open-Meteo slot for %s; falling back to %.1f C, %.0f%% RH",
            format_utc(now),
            self.settings.weather.fallback_outside_temp_c,
            self.settings.weather.fallback_rh_pct,
        )
        return UpstreamWeather(
            t_out_c=self.settings.weather.fallback_outside_temp_c,
            rh_pct=self.settings.weather.fallback_rh_pct,
            stale=True,
        )
