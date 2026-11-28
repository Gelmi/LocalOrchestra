# LocalOrchestra

Autonomous orchestrator that consumes unblocked `ready-for-agent` GitHub issues, dispatches isolated disposable Docker `Runner` containers across AI subscription `Provider`s (`Claude`, `Agy/Gemini`, `Codex`, `OpenCode`) and `Worker Node`s (local Docker or SSH workstations), runs CI wait + cold cross-provider review, and delivers review-ready Pull Requests for human merge.

## Architecture

- **Orchestrator & Frontier** (`src/localorchestra/orchestrator.py`, `frontier.py`): Conditional ETag polling, `blocked_by` filtering, atomic ticket claims, concurrent execution, and CI → review → rework state machine.
- **Providers & Circuit Breaker** (`src/localorchestra/provider.py`, `db.py`): Headless `ProviderAdapter` contracts, rate-limit reset parsing, and SQLite cooldowns.
- **Runners & Transports** (`src/localorchestra/runner.py`): Bare Git mirrors with isolated `git clone --local` workdirs, shared package caches, `LocalTransport` / `SshTransport`, and zero GitHub credentials inside containers ([ADR-0004](docs/adr/0004-container-no-github-credentials.md)).
- **Web Dashboard** (`src/localorchestra/dashboard.py`): Embedded FastAPI + HTMX observability and operator controls (Pause/Resume, Clear Cooldown, Cancel Run, Requeue).

## Quickstart

```bash
# Install dependencies (including lint/type/test dev tools)
uv sync

# Run checks locally
uv run ruff check src tests
uv run mypy src
uv run pytest -v

# Build universal Runner container image
docker build -t localorchestra-runner:latest -f deploy/runner/Dockerfile .

# Run a single local cycle or start daemon + dashboard
uv run localorchestra --config config.local.yaml --once --verbose
uv run localorchestra --config config.local.yaml --verbose
```

## Documentation

- [AGENTS.md](AGENTS.md) / [GLOSSARY.md](GLOSSARY.md) — agent navigation, domain terms, and ADRs under `docs/adr/`.
- [CODING_STANDARDS.md](CODING_STANDARDS.md) — review judgement standards.
- [deploy/README.md](deploy/README.md) — Proxmox LXC deployment, systemd unit, and headless `agy` setup.
