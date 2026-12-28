# HeatPilot-lite

Minimalistische, zelfgehoste Docker-service (Python 3.12 + SQLite WAL) die één vraag beantwoordt: **mag de woonkamer-airco op dit moment zachtjes meedraaien (`DUAL`) om stadsverwarming te besparen, of blijft hij uit (`OFF`)?**

## Quickstart (Docker Compose)

```bash
cp .env.example .env
cp config/config.yaml.example config/config.yaml
# Vul API_KEY in .env (bijv. openssl rand -hex 24) en pas locatie/instellingen in config/config.yaml aan

docker compose build heatpilot
docker compose up -d
```

- Status-UI: `http://<docker-host>:8090/`
- OpenAPI docs: `http://<docker-host>:8090/docs`
- Healthcheck: `http://<docker-host>:8090/health`

## CLI Tools

```bash
docker compose exec heatpilot python -m heatpilot.cli --version
docker compose exec heatpilot python -m heatpilot.cli probe-venuspilot
docker compose exec heatpilot python -m heatpilot.cli probe-weather
docker compose exec heatpilot python -m heatpilot.cli report --days 7
```

## Development Setup

```bash
python3.12 -m venv .venv
.venv/bin/pip install -e ".[dev]"

PYTHONPATH=src .venv/bin/python -m compileall -q src tests
.venv/bin/ruff check src tests
PYTHONPATH=src .venv/bin/pytest -v
```

## Documentatie

- [Git Way of Working & Release Process](docs/GIT_WORKFLOW.md)
- [Contributing Guidelines](CONTRIBUTING.md)
