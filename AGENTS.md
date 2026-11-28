# LocalOrchestra

Autonomous orchestrator that consumes structured GitHub issues (`ready-for-agent`), dispatches isolated containerized Runs across available AI subscription providers, and delivers cold-reviewed PRs for human approval.

## Agent skills

### Issue tracker

GitHub Issues in `Gelmi/LocalOrchestra` via `gh` CLI. See `docs/agents/issue-tracker.md`.

### Triage labels

Default five-role vocabulary (`needs-triage`, `needs-info`, `ready-for-agent`, `ready-for-human`, `wontfix`). See `docs/agents/triage-labels.md`.

### Domain docs

Single-context layout (`GLOSSARY.md` and `docs/adr/` at repo root). See `docs/agents/domain.md`.

### Architecture & Operations

- Core modules under `src/localorchestra/`: `orchestrator.py` (lifecycle loop), `frontier.py` (dependency/ETag filtering), `provider.py` (CLI adapters & rate limits), `runner.py` (`LocalTransport`/`SshTransport` & `DockerRunner`), `tracker.py` (`gh` integration), `db.py` (SQLite state), `dashboard.py` (FastAPI + HTMX UI).
- Review standards live in `CODING_STANDARDS.md`; local & Proxmox LXC setup live in `deploy/README.md`.
