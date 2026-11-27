"""Embedded FastAPI + HTMX/Jinja2 Web Dashboard for live observability."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates

from localorchestra.config import OrchestratorConfig
from localorchestra.db import Database
from localorchestra.models import Run, RunStatus
from localorchestra.runner import Runner

_TEMPLATES_DIR = Path(__file__).parent / "templates"


def create_dashboard_app(
    config: OrchestratorConfig,
    db: Database,
    runners: dict[str, Runner],
) -> FastAPI:
    """Create the FastAPI ASGI application serving the live Web Dashboard."""
    app = FastAPI(title="LocalOrchestra Dashboard")
    templates = Jinja2Templates(directory=str(_TEMPLATES_DIR))

    def _queue_context() -> dict:
        cached = db.get_cached_tickets_by_repo()
        lifecycles = db.list_all_pr_lifecycles()
        lifecycle_by_key = {(lc.repo, lc.ticket_number): lc for lc in lifecycles}

        frontier_items: list[dict] = []
        for project in config.projects:
            for ticket in cached.get(project.repo, []):
                lc = lifecycle_by_key.get((project.repo, ticket.number))
                frontier_items.append(
                    {
                        "repo": project.repo,
                        "number": ticket.number,
                        "title": ticket.title,
                        "labels": ticket.labels,
                        "assignee": ticket.assignee,
                        "claimed": db.is_claimed(project.repo, ticket.number),
                        "open_blockers": ticket.open_blockers,
                        "lifecycle": lc,
                        "issue_url": f"https://github.com/{project.repo}/issues/{ticket.number}",
                    }
                )

        return {
            "frontier_items": frontier_items,
            "lifecycles": [
                {
                    "repo": lc.repo,
                    "ticket_number": lc.ticket_number,
                    "pr_number": lc.pr_number,
                    "stage": lc.stage.value,
                    "rework_count": lc.rework_count,
                    "implement_provider": lc.implement_provider,
                    "issue_url": f"https://github.com/{lc.repo}/issues/{lc.ticket_number}",
                    "pr_url": f"https://github.com/{lc.repo}/pull/{lc.pr_number}",
                }
                for lc in lifecycles
            ],
        }

    def _nodes_context() -> dict:
        nodes: list[dict] = []
        for nc in sorted(config.worker_nodes, key=lambda n: n.priority):
            runner = runners.get(nc.name)
            telemetry = runner.get_telemetry() if runner else None
            nodes.append(
                {
                    "name": nc.name,
                    "transport": nc.transport,
                    "address": nc.address or nc.tailscale_address or "local",
                    "priority": nc.priority,
                    "max_concurrent": nc.max_concurrent,
                    "active_runs": db.count_active_runs_on_node(nc.name),
                    "telemetry": telemetry,
                }
            )
        return {"nodes": nodes}

    def _providers_context() -> dict:
        cooldowns = db.list_cooldowns()
        now = datetime.now(timezone.utc)
        providers: list[dict] = []
        for pc in config.providers:
            active_slots = db.count_active_runs_for_provider(pc.name)
            cd = cooldowns.get(pc.name)
            remaining = ""
            reason = ""
            if cd is not None:
                until, reason = cd
                secs = max(0, int((until - now).total_seconds()))
                mins, rem_s = divmod(secs, 60)
                remaining = f"{mins}m {rem_s:02d}s"
            providers.append(
                {
                    "name": pc.name,
                    "enabled": pc.enabled,
                    "model": pc.model or "default",
                    "active_slots": active_slots,
                    "max_concurrent": pc.max_concurrent,
                    "cooling": cd is not None,
                    "cooldown_remaining": remaining,
                    "cooldown_reason": reason,
                }
            )
        return {"providers": providers}

    def _runs_context() -> dict:
        runs = [_format_run(r) for r in db.list_recent_runs()]
        return {"runs": runs}

    @app.get("/", response_class=HTMLResponse)
    def index(request: Request) -> HTMLResponse:
        ctx = {
            "request": request,
            **_queue_context(),
            **_nodes_context(),
            **_providers_context(),
            **_runs_context(),
        }
        return templates.TemplateResponse(request, "index.html", ctx)

    @app.get("/partials/queue", response_class=HTMLResponse)
    def partial_queue(request: Request) -> HTMLResponse:
        return templates.TemplateResponse(request, "_queue.html", {"request": request, **_queue_context()})

    @app.get("/partials/nodes", response_class=HTMLResponse)
    def partial_nodes(request: Request) -> HTMLResponse:
        return templates.TemplateResponse(request, "_nodes.html", {"request": request, **_nodes_context()})

    @app.get("/partials/providers", response_class=HTMLResponse)
    def partial_providers(request: Request) -> HTMLResponse:
        return templates.TemplateResponse(request, "_providers.html", {"request": request, **_providers_context()})

    @app.get("/partials/runs", response_class=HTMLResponse)
    def partial_runs(request: Request) -> HTMLResponse:
        return templates.TemplateResponse(request, "_runs.html", {"request": request, **_runs_context()})

    @app.get("/runs/{run_id}/log", response_class=HTMLResponse)
    def run_log_page(request: Request, run_id: str) -> HTMLResponse:
        run = db.get_run(run_id)
        if run is None:
            raise HTTPException(status_code=404, detail="Run not found")
        return templates.TemplateResponse(
            request,
            "run_log.html",
            {"request": request, "run": _format_run(run), "log_text": _read_run_log(config.log_dir, run_id)},
        )

    @app.get("/partials/runs/{run_id}/log", response_class=HTMLResponse)
    def partial_run_log(request: Request, run_id: str) -> HTMLResponse:
        run = db.get_run(run_id)
        if run is None:
            raise HTTPException(status_code=404, detail="Run not found")
        return templates.TemplateResponse(
            request,
            "_log_body.html",
            {"request": request, "run": _format_run(run), "log_text": _read_run_log(config.log_dir, run_id)},
        )

    return app


def _format_run(run: Run) -> dict:
    duration = "-"
    if run.started_at:
        end = run.finished_at or datetime.now(timezone.utc)
        secs = max(0, int((end - run.started_at).total_seconds()))
        mins, rem = divmod(secs, 60)
        duration = f"{mins}m {rem:02d}s" if mins else f"{rem}s"
    return {
        "id": run.id,
        "short_id": run.id[:8],
        "repo": run.repo,
        "ticket_number": run.ticket_number,
        "task": run.task.value,
        "provider": run.provider,
        "worker_node": run.worker_node,
        "status": run.status.value,
        "is_active": run.status in (RunStatus.QUEUED, RunStatus.RUNNING),
        "pr_number": run.pr_number,
        "duration": duration,
        "error": run.error or "",
        "issue_url": f"https://github.com/{run.repo}/issues/{run.ticket_number}",
        "pr_url": f"https://github.com/{run.repo}/pull/{run.pr_number}" if run.pr_number else None,
    }


def _read_run_log(log_dir: str, run_id: str, max_bytes: int = 128_000) -> str:
    if not log_dir:
        return "Log directory not configured."
    path = Path(log_dir) / f"{run_id}.log"
    if not path.exists():
        return "No log output captured yet."
    data = path.read_text(encoding="utf-8", errors="replace")
    if len(data) > max_bytes:
        return "... (truncated)\n" + data[-max_bytes:]
    return data
