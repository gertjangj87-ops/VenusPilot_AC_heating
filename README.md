# HeatPilot-lite

A minimalist, self-hosted Docker service (Python 3.12 + FastAPI + SQLite WAL) that answers one question: **should the reference-room air conditioner assist gently in `DUAL` heating mode right now to save on district heating, or stay `OFF`?**

HeatPilot-lite is completely platform-agnostic and contains no hardcoded room names, device IDs, schedules, or hardware integrations. An external thermostat client (such as a Homey app or Home Assistant automation) sends current room temperatures and home state via `POST /api/v1/evaluate` and receives the decision directly in the HTTP response.

---

## Architecture & Data Flow

```text
VenusPilot (:8080, read-only) ──(poll 15m: GET /api/schedule)──┐
Open-Meteo API                ──(poll 60m: T_out, RH)──────────┼──► HeatPilot-lite (:8090, Docker)
                                                               │      • Pure DUAL/OFF decision engine
                                                               │      • COP curve + defrost penalty
                                                               │      • Satellite-room guard & dwell time
                                                               │      • SQLite WAL + CLI report
                                                               │      • Live dark dashboard (GET /)
External Thermostat Client   ◄──(POST /api/v1/evaluate)────────┘
```

### Key Features
- **Pure, deterministic decision engine** (`src/heatpilot/core/engine.py`) with zero I/O:
  - Piecewise-linear **COP curve** with clamping, defrost penalty (`-2..5 °C` & `RH >= 85%`), and `1.5` floor.
  - Compares effective AC thermal cost against the configured district heating tariff (`eneco_eur_per_gj / 277.7778`).
  - **Satellite-room guard** with recovery hysteresis and fail-safe blocking when an active radiator-only satellite room (`has_ac: false`) is missing sensor data.
  - **AC-equipped satellite rooms (`has_ac: true`)** never block the reference room and receive independent `AC_ONLY` / `OFF` decisions in `satellite_decisions` (targeting full `target_c` without the `-1.0 °C` `DUAL` offset, with per-room demand hysteresis and dwell time).
  - **Anti-short-cycling dwell time** (`30 min` in `DUAL`, `15 min` in `OFF`) with immediate emergency bypasses (`home_not_awake`, `frost_cutoff`, deep satellite deficit, missing satellite sensor).
  - **Manual override** (`DUAL`, `OFF`, or `AUTO`) persisted across container restarts.
- **Resilient upstream caching:** VenusPilot 15-minute tariffs (`price_buy_eur`) and Open-Meteo 48-hour forecasts are cached in SQLite (`runtime_state`) so the service continues operating smoothly across brief upstream outages or restarts, with explicit fallback values and `stale` flags when caches expire.
- **Security & safety:**
  - Single source of truth for configuration: `.env` holds only `API_KEY` and `TZ`; `config/config.yaml` holds all runtime parameters (including `app.dry_run`).
  - Fail-closed `X-API-Key` authentication on all `POST` endpoints (`401` on invalid key; `503` if `app.dry_run: false` and `API_KEY` is empty).
  - Strict finite-number validation (`NaN` / `Infinity` rejected with HTTP `422`).
- **Built-in Dashboard (`GET /`):** Compact dark UI matching VenusPilot's `/schedule` aesthetic, featuring a live 24–36h heating cost forecast SVG chart (AC vs. district heating), KPI cards, room overview, and last 24 decisions — built with zero `innerHTML` and automatic pause when the tab is hidden.

---

## Quickstart (Docker Compose)

```bash
git clone https://github.com/gertjangj87-ops/VenusPilot_AC_heating.git heatpilot
cd heatpilot
git checkout v0.1.0-rc.1

cp .env.example .env
cp config/config.yaml.example config/config.yaml

# Generate a strong API key in .env
sed -i "s|replace-with-openssl-rand-hex-24|$(openssl rand -hex 24)|" .env
chmod 600 .env

# Ensure SQLite data directory is writable by the non-root container user (UID 10001)
mkdir -p data
sudo chown -R 10001:10001 data

# Edit config/config.yaml (location, tariffs, VenusPilot URL, dry_run)
docker compose build heatpilot
docker compose up -d
```

Once running on port `8090`:
- **Dashboard:** `http://<docker-host>:8090/`
- **OpenAPI / Swagger Docs:** `http://<docker-host>:8090/docs`
- **Healthcheck:** `http://<docker-host>:8090/health`

---

## REST API Overview

| Method & Path | Auth | Description |
| :--- | :---: | :--- |
| `POST /api/v1/evaluate` | `X-API-Key` | Evaluate `DUAL` vs `OFF` for the submitted `home_state`, `reference_room`, and `satellite_rooms`. |
| `POST /api/v1/override` | `X-API-Key` | Set a temporary `DUAL` or `OFF` override (`5–1440` min), or clear with `AUTO`. |
| `GET /api/v1/decision` | None | Return the most recent evaluation response (`404` before first evaluation). |
| `GET /api/v1/status` | None | Return latest decision, `mode_since_utc`, active override, room snapshots, stale flags, and last 24 decisions. |
| `GET /api/v1/forecast` | None | Return upcoming 15-minute AC vs. district heating cost slots for the dashboard chart. |
| `GET /health` | None | Liveness check with upstream `stale` flags and last fetch/evaluation timestamps. |
| `GET /` | None | Dark-mode live status dashboard (also available at `/dashboard`). |

### Example Request

```bash
curl -sS -X POST http://127.0.0.1:8090/api/v1/evaluate \
  -H "Content-Type: application/json" \
  -H "X-API-Key: YOUR_API_KEY" \
  -d '{
    "home_state": "awake",
    "reference_room": { "name": "Living Room", "temp_c": 19.6, "target_c": 20.5 },
    "satellite_rooms": [
      { "name": "Office 1", "temp_c": 19.8, "target_c": 20.0, "active": true, "has_ac": false },
      { "name": "Office 2", "temp_c": 18.5, "target_c": 20.5, "active": true, "has_ac": true }
    ]
  }'
```

---

## CLI Tools

Run inside the container (or locally via `.venv/bin/python -m heatpilot.cli`):

```bash
docker compose exec heatpilot python -m heatpilot.cli --version
docker compose exec heatpilot python -m heatpilot.cli probe-venuspilot
docker compose exec heatpilot python -m heatpilot.cli probe-weather
docker compose exec heatpilot python -m heatpilot.cli report --days 7
```

`report --days N` calculates time-weighted operating hours (capped per interval so irregular event-driven evaluations never skew totals), top blocking satellite rooms, and indicative energy/cost savings.

---

## Development & Testing

```bash
python3.12 -m venv .venv
.venv/bin/pip install -e ".[dev]"

PYTHONPATH=src .venv/bin/python -m compileall -q src tests
.venv/bin/ruff check src tests
PYTHONPATH=src .venv/bin/pytest -v
```

## Documentation

- [Git Way of Working & Release Process](docs/GIT_WORKFLOW.md)
- [Contributing Guidelines](CONTRIBUTING.md)
