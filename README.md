# VenusPilot AC Heating

Local 24/7 AC heating controller for VenusPilot, built with Python 3.12 and Docker Compose.

## Development Setup

```bash
python3.12 -m venv .venv
.venv/bin/pip install -e ".[dev]"
```

Run local verification checks:

```bash
PYTHONPATH=src .venv/bin/python -m compileall -q src tests
.venv/bin/ruff check src tests
PYTHONPATH=src .venv/bin/pytest -v
PYTHONPATH=src .venv/bin/python -m venuspilot_ac_heating.cli --version
```

## Docker Quickstart

```bash
cp .env.example .env
cp config/config.yaml.example config/config.yaml
docker compose build venuspilot-ac-heating
docker compose up -d
```

## Documentation

- [Git Way of Working & Release Process](docs/GIT_WORKFLOW.md)
- [Contributing Guidelines](CONTRIBUTING.md)
