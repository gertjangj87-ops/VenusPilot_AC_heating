"""Configuration loading and validation for HeatPilot-lite."""

from __future__ import annotations

import logging
import math
import os
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator

logger = logging.getLogger(__name__)


def _check_finite(value: float) -> float:
    if not math.isfinite(value):
        raise ValueError("Value must be finite")
    return value


class AppConfig(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)

    dry_run: bool = True
    port: int = Field(default=8090, ge=1, le=65535)
    log_level: str = "INFO"
    retention_days: int = Field(default=90, ge=1)


class LocationConfig(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)

    lat: float = Field(default=52.09, ge=-90.0, le=90.0)
    lon: float = Field(default=5.12, ge=-180.0, le=180.0)


class TariffsConfig(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)

    eneco_eur_per_gj: float = Field(default=59.31, gt=0.0)
    fallback_buy_price_eur_kwh: float = Field(default=0.29)

    @field_validator("eneco_eur_per_gj", "fallback_buy_price_eur_kwh")
    @classmethod
    def _finite(cls, v: float) -> float:
        return _check_finite(v)


class VenusPilotConfig(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)

    base_url: str = "http://192.168.1.62:8080"
    timeout_s: float = Field(default=5.0, gt=0.0)
    poll_interval_s: int = Field(default=900, ge=30)


class WeatherConfig(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)

    timeout_s: float = Field(default=10.0, gt=0.0)
    poll_interval_s: int = Field(default=3600, ge=60)
    fallback_outside_temp_c: float = 5.0
    fallback_rh_pct: float = Field(default=80.0, ge=0.0, le=100.0)


class HeatingConfig(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)

    awake_states: list[str] = Field(default_factory=lambda: ["wakker", "home", "awake"])
    heating_season_max_c: float = 17.0
    ac_min_outside_temp_c: float = -8.0
    max_buy_price_eur_kwh: float = 0.50
    ac_wear_buffer_eur_kwh: float = Field(default=0.01, ge=0.0)
    min_saving_pct: float = 0.15
    ac_target_offset_c: float = -1.0
    ac_fan_mode: str = "quiet"
    start_demand_hysteresis_c: float = 0.2
    stop_demand_hysteresis_c: float = 0.0
    min_active_target_c: float = 16.5
    max_deficit_c: float = Field(default=0.8, gt=0.0)
    recovery_hysteresis_c: float = Field(default=0.3, ge=0.0)
    emergency_deficit_margin_c: float = Field(default=0.4, ge=0.0)
    min_dwell_dual_minutes: int = Field(default=30, ge=0)
    min_dwell_off_minutes: int = Field(default=15, ge=0)
    cop_curve: list[tuple[float, float]] = Field(
        default_factory=lambda: [
            (12.0, 4.0),
            (7.0, 3.5),
            (2.0, 3.0),
            (-5.0, 2.5),
            (-10.0, 2.0),
        ]
    )
    cop_defrost_penalty: float = Field(default=0.3, ge=0.0)
    estimated_dual_thermal_kw: float = Field(default=0.9, gt=0.0)

    @field_validator("awake_states")
    @classmethod
    def _normalize_awake_states(cls, v: list[str]) -> list[str]:
        return [item.strip().lower() for item in v if item.strip()]

    @field_validator("cop_curve")
    @classmethod
    def _validate_cop_curve(cls, v: list[tuple[float, float]]) -> list[tuple[float, float]]:
        if not v:
            raise ValueError("cop_curve must contain at least one point")
        for temp, cop in v:
            _check_finite(temp)
            _check_finite(cop)
            if cop <= 0:
                raise ValueError("COP values must be positive")
        return v


class Settings(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)

    app: AppConfig = Field(default_factory=AppConfig)
    location: LocationConfig = Field(default_factory=LocationConfig)
    tariffs: TariffsConfig = Field(default_factory=TariffsConfig)
    venuspilot: VenusPilotConfig = Field(default_factory=VenusPilotConfig)
    weather: WeatherConfig = Field(default_factory=WeatherConfig)
    heating: HeatingConfig = Field(default_factory=HeatingConfig)


def get_api_key() -> str:
    """Return API_KEY from environment (stripped). Empty string if unset."""
    return os.environ.get("API_KEY", "").strip()


def get_db_path() -> Path:
    """Resolve SQLite database path."""
    override = os.environ.get("HEATPILOT_DB_PATH")
    if override:
        return Path(override)
    app_data = Path("/app/data")
    if app_data.is_dir():
        return app_data / "heatpilot.db"
    return Path("data/heatpilot.db")


def resolve_config_path(config_path: Path | None = None) -> Path:
    if config_path is not None:
        return config_path
    env_path = os.environ.get("HEATPILOT_CONFIG_PATH")
    if env_path:
        return Path(env_path)
    app_cfg = Path("/app/config/config.yaml")
    if app_cfg.is_file():
        return app_cfg
    return Path("config/config.yaml")


def load_settings(config_path: Path | None = None) -> Settings:
    """Load and validate YAML configuration. Falls back to defaults if file is missing."""
    path = resolve_config_path(config_path)
    if not path.is_file():
        logger.warning("Config file %s not found; using built-in defaults (dry_run=true)", path)
        return Settings()
    raw: Any = yaml.safe_load(path.read_text(encoding="utf-8"))
    if raw is None:
        return Settings()
    if not isinstance(raw, dict):
        raise ValueError(f"Expected YAML mapping in {path}")
    return Settings.model_validate(raw)
