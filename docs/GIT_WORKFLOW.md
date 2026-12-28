# VenusPilot AC Heating — Git Way of Working & Release Process

This repository controls 24/7 home AC heating locally. The Git workflow is intentionally **KISS** (simple enough for solo maintainers and community contributors alike, strict enough that untested experiments never land on a live Docker host).

## 1. Branching Model

We use two permanent branches (`main` and `develop`) plus short-lived topic branches (and community Pull Requests targeting `develop`; see [CONTRIBUTING.md](../CONTRIBUTING.md)):

```mermaid
flowchart LR
    D1["develop (next work)"] --> F1["feat/my-change or fix/bug"]
    F1 -->|"CI green + PR merge"| D2["develop"]
    D2 -->|"bump version + merge"| M1["main (tag v0.1.0-rc.3)"]
    M1 -.->|"deploy pinned tag"| P["Docker Host"]
    M1 -->|"urgent live bug only"| H1["hotfix/urgent-fix"]
    H1 -->|"merge + tag"| M2["main (tag v0.1.0-rc.4)"]
    H1 -->|"merge back"| D3["develop"]
```

| Branch | Purpose | Deployed to Host? | Direct commits allowed? |
| :--- | :--- | :---: | :--- |
| **`main`** | Always deployable. Holds the latest Release Candidate (`v0.1.0-rc.x`) or stable release (`v1.x.y`). | Yes (via Git tags) | Only release/merge commits; never untested experiments |
| **`develop`** | Default integration branch for upcoming features, refactors, and field-test tuning. | Only intentionally during testing | Small verified fixes OK; prefer topic branches for multi-commit work |
| **`feat/<topic>`** | New feature or enhancement branched off `develop`. Deleted after merge. | No | Yes |
| **`fix/<topic>`** | Non-urgent bug fix branched off `develop`. Deleted after merge. | No | Yes |
| **`hotfix/<topic>`** | Urgent fix for a bug discovered on the live AC heating setup when `develop` contains unrelated changes. Branched off `main`, merged into **both** `main` and `develop`. | After merge & tag on `main` | Yes |

> **Why not full GitFlow?** Heavyweight `release/*` branches, separate `support/*` branches, and automated release bots add ceremony without safety value for a focused home-automation repository. `main` + `develop` + annotated tags gives clean separation between "running on the house" and "work in progress" with minimal overhead.

---

## 2. Versioning & Release Candidate Lifecycle

VenusPilot AC Heating follows **Semantic Versioning (SemVer)** for Git tags and matching **PEP 440** strings for Python packaging (`pyproject.toml` and `src/venuspilot_ac_heating/__init__.py`).

| Stage | Git Tag (SemVer) | Python `__version__` (PEP 440) | Meaning |
| :--- | :--- | :--- | :--- |
| **Pre-RC Development** | *(untagged)* | `0.1.0.dev0` | Initial bootstrap and active development prior to the first Release Candidate. |
| **First Release Candidate** | `v0.1.0-rc.1` | `0.1.0rc1` | Code-complete, audited, and simulation-verified, **not yet field-tested** on live hardware. |
| **Subsequent RCs** | `v0.1.0-rc.2`, `v0.1.0-rc.3`, … | `0.1.0rc2`, `0.1.0rc3`, … | Fixes and adjustments discovered during hardware probing, Shadow Mode, or early live trials. |
| **First Stable Release** | `v1.0.0` | `1.0.0` | First field-proven production release (only after meeting the graduation criteria below). |
| **Patch Release** | `v1.0.1`, `v1.0.2`, … | `1.0.1`, `1.0.2`, … | Backwards-compatible bug fixes, safety hardening, or doc fixes. |
| **Minor Release** | `v1.1.0`, `v1.2.0`, … | `1.1.0`, `1.2.0`, … | Backwards-compatible new features or optional config settings. |
| **Major Release** | `v2.0.0` | `2.0.0` | Breaking config, API, or database changes. |

### Criteria to Promote from `v0.1.0-rc.x` to `v1.0.0`

Do **not** tag `v1.0.0` until the software has been proven in real operation:

1. Direct communication and safe control checks succeed on your actual AC unit(s) and sensors.
2. At least **48 hours of Shadow Mode (`DRY_RUN=true`)** with clean logs, accurate price/weather/sensor fetches, and verified heating decisions without unexpected errors.
3. At least **1–2 weeks of live operation (`DRY_RUN=false`)** with confirmed setpoint/mode read-back, stable comfort & energy behavior, and verified persistent data/logs.

---

## 3. Daily Development Workflow

### Starting New Work (from `develop`)

Keep `develop` as your default working branch for future changes:

```bash
git checkout develop
git pull --ff-only origin develop

# For a new feature or multi-step fix, create a short-lived branch:
git checkout -b feat/short-descriptive-name
```

Run the local verification checks before committing:

```bash
PYTHONPATH=src .venv/bin/python -m compileall -q src tests
.venv/bin/ruff check src tests
PYTHONPATH=src .venv/bin/pytest -v
```

Merge back into `develop` once verified (locally or via a GitHub Pull Request):

```bash
git checkout develop
git merge --no-ff feat/short-descriptive-name
git push origin develop
git branch -d feat/short-descriptive-name
```

---

## 4. Cutting a Release Candidate or Stable Release

When `develop` is green in CI and ready to deploy to `main`:

1. **Bump the version** in both files (keep them strictly identical):
   - `pyproject.toml` (`version = "0.1.0rc1"` or `"1.0.0"`)
   - `src/venuspilot_ac_heating/__init__.py` (`__version__ = "0.1.0rc1"` or `"1.0.0"`)
2. **Verify locally:**
   ```bash
   PYTHONPATH=src .venv/bin/python -m compileall -q src tests
   .venv/bin/ruff check src tests
   PYTHONPATH=src .venv/bin/pytest -v
   PYTHONPATH=src .venv/bin/python -m venuspilot_ac_heating.cli --version
   ```
3. **Commit the version bump on `develop`**, then merge `develop` into `main` and create an **annotated** tag:
   ```bash
   git add pyproject.toml src/venuspilot_ac_heating/__init__.py
   git commit -m "Bump version to 0.1.0rc1"
   git push origin develop

   git checkout main
   git pull --ff-only origin main
   git merge --no-ff develop -m "Release v0.1.0-rc.1"
   git tag -a v0.1.0-rc.1 -m "VenusPilot AC Heating v0.1.0-rc.1 — initial release candidate"
   git push origin main
   git push origin v0.1.0-rc.1
   ```
4. **Sync `develop` back with `main`** so both branches share the merge commit, and return to `develop`:
   ```bash
   git checkout develop
   git merge --ff-only main
   git push origin develop
   ```

> Always use **annotated tags** (`git tag -a ... -m ...`), never lightweight tags, so every release records author, date, and release summary.

---

## 5. Emergency Hotfix Workflow (Live Bug on `main`)

If a critical bug occurs on the live AC heating system while `develop` already contains unfinished work:

```bash
# 1. Branch off main (never off develop)
git checkout main
git pull --ff-only origin main
git checkout -b hotfix/ac-control-fix

# 2. Fix, add regression test, bump version (e.g. 0.1.0rc2), run pytest + ruff
git commit -m "fix: handle AC unit communication edge case"

# 3. Merge into main and tag
git checkout main
git merge --no-ff hotfix/ac-control-fix -m "Release v0.1.0-rc.2 (hotfix)"
git tag -a v0.1.0-rc.2 -m "Hotfix: handle AC unit communication edge case"
git push origin main
git push origin v0.1.0-rc.2

# 4. Merge back into develop immediately so the fix is never overwritten
git checkout develop
git merge --no-ff main -m "Sync hotfix v0.1.0-rc.2 into develop"
git push origin develop

# 5. Clean up
git branch -d hotfix/ac-control-fix
```

---

## 6. Deploying & Rolling Back on Your Docker Host

On your Docker host (Linux VM, Raspberry Pi, mini-PC, or NAS), deploy **explicit Git tags** rather than tracking `develop` blindly:

```bash
# Deploy a specific Release Candidate or release tag
git fetch --tags origin
git checkout v0.1.0-rc.1
docker compose build venuspilot-ac-heating
docker compose up -d

# Confirm the running version inside the container
docker compose run --rm venuspilot-ac-heating python -m venuspilot_ac_heating.cli --version
```

### Instant Rollback

Because `.env`, `config/config.yaml`, and `data/` are git-ignored, rolling back to a previous tag is completely safe and takes under a minute:

```bash
git checkout v0.1.0-rc.1
docker compose build venuspilot-ac-heating
docker compose up -d
```

---

## 7. Commit Hygiene & CI Gate

- **Commit messages:** Keep the subject line concise, English, and imperative (around 50–72 characters), e.g., `fix: mask secrets in log sanitizer` or `feat: add CLI --version flag`. Group related code, tests, and doc updates into one logical commit.
- **Automated CI (`.github/workflows/ci.yml`):** GitHub Actions runs automatically on every push and pull request targeting `main` or `develop`, and on every `v*` tag. It checks:
  1. Dependency installation on `ubuntu-latest` (`linux/amd64`, Python 3.12) and `pip check`.
  2. Byte compilation (`compileall`) and linting (`ruff check src tests`).
  3. Full `pytest -v` test suite (including strict version parity between `pyproject.toml` and `src/venuspilot_ac_heating/__init__.py`).
  4. CLI `--version` smoke test.
- **Recommended GitHub setting (optional):** Under **Settings -> Branches**, add a simple protection rule on `main` that blocks force-pushes and requires the `CI / test` status check before merging.
