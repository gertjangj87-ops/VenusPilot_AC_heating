# Contributing to HeatPilot-lite

Thank you for contributing! This project controls 24/7 home AC heating decisions locally, so changes follow a simple, disciplined workflow to keep `main` always deployable.

## Workflow Summary

1. **Target `develop`** for all feature and bug-fix Pull Requests (never target `main` directly unless cutting a release or an urgent production hotfix).
2. Create a short-lived branch off `develop`:
   - `feat/<topic>` for new features or enhancements
   - `fix/<topic>` for non-urgent bug fixes
3. Run the local verification checks before opening a PR:
   ```bash
   PYTHONPATH=src .venv/bin/python -m compileall -q src tests
   .venv/bin/ruff check src tests
   PYTHONPATH=src .venv/bin/pytest -v
   ```
4. Keep commit subject lines concise, English, and imperative (50–72 characters), e.g. `feat: add satellite recovery hysteresis` or `fix: sanitize NaN floats in validation errors`.
5. Ensure GitHub Actions CI passes before merging.

For the full branching model, Release Candidate lifecycle, hotfix procedure, and Docker deployment steps, see [docs/GIT_WORKFLOW.md](docs/GIT_WORKFLOW.md).
