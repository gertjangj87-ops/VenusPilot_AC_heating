"""Pydantic request, response, and domain models for HeatPilot-lite."""

from __future__ import annotations

import math
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

Mode = Literal["DUAL", "OFF"]
SatelliteMode = Literal["AC_ONLY", "OFF"]
OverrideMode = Literal["AUTO", "DUAL", "OFF"]


def _require_finite(value: float) -> float:
    if not math.isfinite(value):
        raise ValueError("Value must be finite (NaN/Inf not allowed)")
    return value


def _require_optional_finite(value: float | None) -> float | None:
    if value is not None and not math.isfinite(value):
        raise ValueError("Value must be finite (NaN/Inf not allowed)")
    return value


def _require_non_empty_str(value: str) -> str:
    stripped = value.strip()
    if not stripped:
        raise ValueError("String must not be empty")
    return stripped


class ReferenceRoomInput(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)

    name: str
    temp_c: float
    target_c: float

    @field_validator("name")
    @classmethod
    def _name_non_empty(cls, v: str) -> str:
        return _require_non_empty_str(v)

    @field_validator("temp_c", "target_c")
    @classmethod
    def _finite_nums(cls, v: float) -> float:
        return _require_finite(v)


class SatelliteRoomInput(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)

    name: str
    temp_c: float | None = None
    target_c: float | None = None
    active: bool | None = None
    has_ac: bool = False

    @field_validator("name")
    @classmethod
    def _name_non_empty(cls, v: str) -> str:
        return _require_non_empty_str(v)

    @field_validator("temp_c", "target_c")
    @classmethod
    def _finite_nums(cls, v: float | None) -> float | None:
        return _require_optional_finite(v)


class EvaluateRequest(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)

    home_state: str
    reference_room: ReferenceRoomInput
    satellite_rooms: list[SatelliteRoomInput] = Field(default_factory=list)

    @field_validator("home_state")
    @classmethod
    def _home_state_non_empty(cls, v: str) -> str:
        return _require_non_empty_str(v)


class EconomicsResponse(BaseModel):
    t_out_c: float
    rh_pct: float
    cop: float
    buy_price_eur_kwh: float
    p_heat_ac_eur_kwh: float
    p_heat_eneco_eur_kwh: float
    saving_pct: float


class StaleStatus(BaseModel):
    venuspilot: bool
    weather: bool


class SatelliteDecision(BaseModel):
    name: str
    mode: SatelliteMode
    raw_mode: SatelliteMode
    dwell_held: bool
    reason_code: str
    reason: str
    ac_enabled: bool
    ac_target_c: float | None
    ac_fan_mode: str


class EvaluateResponse(BaseModel):
    timestamp_utc: str
    dry_run: bool
    mode: Mode
    raw_mode: Mode
    dwell_held: bool
    reason_code: str
    reason: str
    ac_enabled: bool
    ac_target_c: float
    ac_target_offset_c: float
    ac_fan_mode: str
    blocking_room: str | None
    economics: EconomicsResponse
    stale: StaleStatus
    satellite_decisions: list[SatelliteDecision] = Field(default_factory=list)


class OverrideRequest(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)

    mode: OverrideMode
    duration_minutes: int | None = None

    @model_validator(mode="after")
    def _validate_duration(self) -> OverrideRequest:
        if self.mode == "AUTO":
            return self
        duration = 60 if self.duration_minutes is None else self.duration_minutes
        if duration < 5 or duration > 1440:
            raise ValueError("duration_minutes must be between 5 and 1440")
        self.duration_minutes = duration
        return self


class OverrideState(BaseModel):
    mode: Mode
    expires_utc: datetime


class SatelliteEngineState(BaseModel):
    prev_mode: SatelliteMode | None = None
    mode_since_utc: datetime | None = None


class EngineState(BaseModel):
    prev_mode: Mode | None = None
    mode_since_utc: datetime | None = None
    prev_blocking_rooms: list[str] = Field(default_factory=list)
    override: OverrideState | None = None
    satellite_states: dict[str, SatelliteEngineState] = Field(default_factory=dict)


class RoomSnapshot(BaseModel):
    name: str
    is_reference: bool = False
    has_ac: bool = False
    ac_mode: SatelliteMode | None = None
    active: bool
    temp_c: float | None
    target_c: float | None
    deficit_c: float | None
    blocked: bool


class UpstreamPrice(BaseModel):
    buy_price_eur_kwh: float
    sell_price_eur_kwh: float | None = None
    expected_soc_pct: float | None = None
    battery_mode: str | None = None
    stale: bool = False


class UpstreamWeather(BaseModel):
    t_out_c: float
    rh_pct: float
    stale: bool = False
