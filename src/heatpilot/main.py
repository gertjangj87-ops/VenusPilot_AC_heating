"""FastAPI application factory and background polling/cleanup lifespan."""

from __future__ import annotations

import asyncio
import logging
import math
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager, suppress
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import httpx
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from heatpilot import __version__
from heatpilot.adapters.open_meteo import OpenMeteoAdapter
from heatpilot.adapters.venuspilot import VenusPilotAdapter
from heatpilot.api import router
from heatpilot.config import Settings, get_api_key, get_db_path, load_settings
from heatpilot.storage import Storage

logger = logging.getLogger(__name__)


async def _poll_loop(
    name: str,
    interval_s: int,
    refresh_coro: Callable[[httpx.AsyncClient], Any],
    client: httpx.AsyncClient,
) -> None:
    while True:
        await asyncio.sleep(interval_s)
        try:
            await refresh_coro(client)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("Unexpected error in %s poller: %s", name, exc)


def _seconds_until_next_cleanup(tz_name: str = "Europe/Amsterdam") -> float:
    try:
        tz = ZoneInfo(tz_name)
    except Exception:
        tz = timezone.utc
    now_local = datetime.now(tz)
    target = now_local.replace(hour=3, minute=20, second=0, microsecond=0)
    if target <= now_local:
        target += timedelta(days=1)
    return max(60.0, (target - now_local).total_seconds())


async def _cleanup_loop(storage: Storage, retention_days: int) -> None:
    while True:
        wait_s = _seconds_until_next_cleanup()
        await asyncio.sleep(wait_s)
        try:
            deleted = storage.purge_old_data(retention_days)
            logger.info(
                "Daily retention cleanup removed %d decisions older than %d days",
                deleted,
                retention_days,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("Retention cleanup failed: %s", exc)


def _sanitize_json_value(obj: Any) -> Any:
    if isinstance(obj, float) and not math.isfinite(obj):
        return str(obj)
    if isinstance(obj, dict):
        return {k: _sanitize_json_value(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_sanitize_json_value(v) for v in obj]
    return obj


def create_app(
    settings: Settings | None = None,
    db_path: Path | None = None,
    api_key: str | None = None,
    start_background_tasks: bool = True,
    clock: Callable[[], datetime] | None = None,
) -> FastAPI:
    """Create and configure a FastAPI instance for HeatPilot-lite."""

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        cfg = settings if settings is not None else load_settings()
        logging.basicConfig(
            level=getattr(logging, cfg.app.log_level.upper(), logging.INFO),
            format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
        )

        resolved_key = get_api_key() if api_key is None else api_key.strip()
        if not cfg.app.dry_run and not resolved_key:
            logger.error(
                "FAIL-CLOSED: app.dry_run is false while API_KEY is empty; "
                "all POST endpoints will return HTTP 503."
            )
        elif cfg.app.dry_run and not resolved_key:
            logger.warning(
                "Running in Shadow Mode (dry_run=true) with empty API_KEY; "
                "set API_KEY in .env before switching to live mode."
            )

        storage = Storage(db_path if db_path is not None else get_db_path())
        vp_adapter = VenusPilotAdapter(cfg, storage=storage)
        weather_adapter = OpenMeteoAdapter(cfg, storage=storage)

        app.state.settings = cfg
        app.state.api_key = resolved_key
        app.state.storage = storage
        app.state.venuspilot = vp_adapter
        app.state.weather = weather_adapter
        app.state.eval_lock = asyncio.Lock()
        app.state.clock = clock

        tasks: list[asyncio.Task[None]] = []
        http_client: httpx.AsyncClient | None = None

        if start_background_tasks:
            http_client = httpx.AsyncClient()
            await asyncio.gather(
                vp_adapter.refresh(http_client),
                weather_adapter.refresh(http_client),
                return_exceptions=True,
            )
            tasks = [
                asyncio.create_task(
                    _poll_loop(
                        "venuspilot",
                        cfg.venuspilot.poll_interval_s,
                        vp_adapter.refresh,
                        http_client,
                    )
                ),
                asyncio.create_task(
                    _poll_loop(
                        "open_meteo",
                        cfg.weather.poll_interval_s,
                        weather_adapter.refresh,
                        http_client,
                    )
                ),
                asyncio.create_task(_cleanup_loop(storage, cfg.app.retention_days)),
            ]

        try:
            yield
        finally:
            for task in tasks:
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task
            if http_client is not None:
                await http_client.aclose()

    app = FastAPI(
        title="HeatPilot-lite API",
        description="Local 24/7 DUAL-only AC heating decision service.",
        version=__version__,
        lifespan=lifespan,
    )

    @app.exception_handler(RequestValidationError)
    async def validation_exception_handler(
        _request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        return JSONResponse(
            status_code=422,
            content={"detail": _sanitize_json_value(exc.errors())},
        )

    app.include_router(router)
    return app


# Default ASGI app for uvicorn heatpilot.main:app
app = create_app()
