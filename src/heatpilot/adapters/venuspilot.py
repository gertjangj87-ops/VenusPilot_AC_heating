"""Read-only adapter for VenusPilot GET /api/schedule."""

from __future__ import annotations

import logging
import math
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx

from heatpilot.config import Settings
from heatpilot.core.engine import format_utc
from heatpilot.models import UpstreamPrice
from heatpilot.storage import Storage

logger = logging.getLogger(__name__)

CACHE_KEY = "venuspilot_cache"
SLOT_DURATION = timedelta(minutes=15)


def _parse_utc(value: str) -> datetime:
    normalized = value.strip()
    if normalized.endswith("Z"):
        normalized = normalized[:-1] + "+00:00"
    dt = datetime.fromisoformat(normalized)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _extract_optional_float(slot: dict[str, Any], keys: tuple[str, ...]) -> float | None:
    for key in keys:
        if key in slot and slot[key] is not None:
            val = float(slot[key])
            if math.isfinite(val):
                return val
    return None


def parse_schedule_payload(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """Parse VenusPilot /api/schedule JSON into normalized slot records.

    Explicitly ignores internal shadow-price fields such as marginal_energy_value_eur_kwh.
    Preserves negative sell prices without clamping to 0.
    """
    raw_slots = payload.get("slots")
    if not isinstance(raw_slots, list):
        raise ValueError("VenusPilot schedule payload missing 'slots' list")

    parsed: list[dict[str, Any]] = []
    for item in raw_slots:
        if not isinstance(item, dict) or "start_utc" not in item:
            continue
        start_dt = _parse_utc(str(item["start_utc"]))
        end_dt = (
            _parse_utc(str(item["end_utc"]))
            if item.get("end_utc") is not None
            else start_dt + SLOT_DURATION
        )
        buy_price = _extract_optional_float(
            item, ("price_buy_eur", "buy_price_eur_kwh", "buy_eur_kwh")
        )
        if buy_price is None:
            continue

        sell_price = _extract_optional_float(
            item, ("price_sell_eur", "sell_price_eur_kwh", "sell_eur_kwh")
        )
        expected_soc = _extract_optional_float(item, ("expected_soc_pct",))
        mode = str(item["mode"]) if item.get("mode") is not None else None

        parsed.append(
            {
                "start_utc": format_utc(start_dt),
                "end_utc": format_utc(end_dt),
                "buy_price_eur_kwh": buy_price,
                "sell_price_eur_kwh": sell_price,
                "expected_soc_pct": expected_soc,
                "battery_mode": mode,
            }
        )

    parsed.sort(key=lambda s: s["start_utc"])
    return parsed


class VenusPilotAdapter:
    """Polls and caches 15-minute tariff slots from VenusPilot."""

    def __init__(self, settings: Settings, storage: Storage | None = None) -> None:
        self.settings = settings
        self.storage = storage
        self._slots: list[dict[str, Any]] = []
        self.last_fetch_utc: str | None = None
        if self.storage is not None:
            self._restore_cache()

    def _restore_cache(self) -> None:
        if self.storage is None:
            return
        cached = self.storage.get_state(CACHE_KEY)
        if isinstance(cached, dict) and isinstance(cached.get("slots"), list):
            self._slots = cached["slots"]
            self.last_fetch_utc = cached.get("last_fetch_utc")

    def _save_cache(self, now_utc: datetime) -> None:
        self.last_fetch_utc = format_utc(now_utc)
        if self.storage is not None:
            self.storage.set_state(
                CACHE_KEY,
                {"last_fetch_utc": self.last_fetch_utc, "slots": self._slots},
                now_utc=now_utc,
            )

    async def refresh(self, client: httpx.AsyncClient | None = None) -> bool:
        """Fetch latest schedule from VenusPilot and update cache. Returns True on success."""
        url = f"{self.settings.venuspilot.base_url.rstrip('/')}/api/schedule"
        timeout = self.settings.venuspilot.timeout_s
        try:
            if client is not None:
                resp = await client.get(url, timeout=timeout)
            else:
                async with httpx.AsyncClient(timeout=timeout) as temp_client:
                    resp = await temp_client.get(url)
            resp.raise_for_status()
            slots = parse_schedule_payload(resp.json())
            if not slots:
                logger.warning("VenusPilot returned 0 usable schedule slots")
                return False
            self._slots = slots
            self._save_cache(datetime.now(timezone.utc))
            logger.info("Refreshed %d VenusPilot schedule slots", len(slots))
            return True
        except Exception as exc:
            logger.warning("Failed to fetch VenusPilot schedule from %s: %s", url, exc)
            return False

    def _find_slot(self, now_utc: datetime) -> dict[str, Any] | None:
        now = (
            now_utc.astimezone(timezone.utc)
            if now_utc.tzinfo is not None
            else now_utc.replace(tzinfo=timezone.utc)
        )
        for slot in self._slots:
            start_dt = _parse_utc(slot["start_utc"])
            end_dt = _parse_utc(slot["end_utc"])
            if start_dt <= now < end_dt:
                return slot
        return None

    def is_stale(self, now_utc: datetime | None = None) -> bool:
        return self._find_slot(now_utc or datetime.now(timezone.utc)) is None

    def get_slots(self) -> list[dict[str, Any]]:
        """Return a shallow copy of cached schedule slots."""
        return list(self._slots)

    def get_current_price(self, now_utc: datetime | None = None) -> UpstreamPrice:
        now = now_utc or datetime.now(timezone.utc)
        slot = self._find_slot(now)
        if slot is not None:
            return UpstreamPrice(
                buy_price_eur_kwh=float(slot["buy_price_eur_kwh"]),
                sell_price_eur_kwh=(
                    float(slot["sell_price_eur_kwh"])
                    if slot.get("sell_price_eur_kwh") is not None
                    else None
                ),
                expected_soc_pct=(
                    float(slot["expected_soc_pct"])
                    if slot.get("expected_soc_pct") is not None
                    else None
                ),
                battery_mode=slot.get("battery_mode"),
                stale=False,
            )

        logger.warning(
            "No valid VenusPilot slot for %s; falling back to %.3f EUR/kWh",
            format_utc(now),
            self.settings.tariffs.fallback_buy_price_eur_kwh,
        )
        return UpstreamPrice(
            buy_price_eur_kwh=self.settings.tariffs.fallback_buy_price_eur_kwh,
            stale=True,
        )
