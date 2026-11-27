"""Embedded FastAPI + HTMX/Jinja2 Web Dashboard for observability and operational controls."""

from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING

from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates

from localorchestra.config import OrchestratorConfig
from localorchestra.db import Database
from localorchestra.models import NodeTelemetry, PrStage, Run, RunStatus
from localorchestra.runner import Runner

if TYPE_CHECKING:
    from localorchestra.orchestrator import Orchestrator

_TEMPLATES_DIR = Path(__file__).parent / "templates"
_TELEMETRY_TTL_SECONDS = 5.0


class _TelemetryCache:
    """Probes Worker Nodes concurrently with a short TTL so HTTP handlers stay non-blocking."""

    def __init__(self, runners: dict[str, Runner], ttl_seconds: float = _TELEMETRY_TTL_SECONDS) -> None:
        self._runners = runners
        self._ttl = ttl_seconds
        self._lock = threading.Lock()
        self._cached: dict[str, tuple[float, NodeTelemetry]] = {}

    def get_all(self) -> dict[str, NodeTelemetry]:
        now = time.monotonic()
        stale: dict[str, Runner] = {}
        result: dict[str, NodeTelemetry] = {}
        with self._lock:
            for name, runner in self._runners.items():
                entry = self._cached.get(name)
                if entry is not None and (now - entry[0]) < self._ttl:
                    result[name] = entry[1]
                else:
                    stale[name] = runner

        if stale:
            with ThreadPoolExecutor(max_workers=len(stale)) as pool:
                futs = {pool.submit(r.get_telemetry): name for name, r in stale.items()}
                probed: dict[str, NodeTelemetry] = {}
                for fut, name in futs.items():
                    try:
                        probed[name] = fut.result(timeout=10)
                    except Exception:
                        probed[name] = NodeTelemetry(reachable=False, docker_ready=False)
            ts = time.monotonic()
            with self._lock:
                for name, tel in probed.items():
                    self._cached[name] = (ts, tel)
                    result[name] = tel
        return result


def create_dashboard_app(
    config: OrchestratorConfig,
    db: Database,
    runners: dict[str, Runner],
    *,
    orchestrator: Orchestrator | None = None,
) -> FastAPI:
    """Create the FastAPI ASGI application serving the live Web Dashboard and controls."""
    app = FastAPI(title="LocalOrchestra Dashboard")
    templates = Jinja2Templates(directory=str(_TEMPLATES_DIR))
    telemetry_cache = _TelemetryCache(runners)

    def _controls_context() -> dict:
        return {"paused": db.is_paused()}

    def _queue_context() -> dict:
        cached = db.get_cached_tickets_by_repo()
        lifecycles = db.list_all_pr_lifecycles()
        lifecycle_by_key = {(lc.repo, lc.ticket_number): lc for lc in lifecycles}
        escalated = db.list_escalated_tickets()

        eligible: list[dict] = []
        blocked: list[dict] = []
        active: list[dict] = []

        for project in config.projects:
            for ticket in cached.get(project.repo, []):
                entry = {
                    "repo": project.repo,
                    "number": ticket.number,
                    "title": ticket.title,
                    "open_blockers": ticket.open_blockers,
                    "issue_url": _issue_url(project.repo, ticket.number),
                }
                if db.has_active_run(project.repo, ticket.number) or db.is_claimed(project.repo, ticket.number):
                    active.append(entry)
                elif ticket.open_blockers > 0:
                    blocked.append(entry)
                elif ticket.assignee is None and (project.repo, ticket.number) not in lifecycle_by_key:
                    eligible.append(entry)

        review_ready = [_format_lifecycle(lc) for lc in lifecycles if lc.stage == PrStage.COMPLETED]
        in_progress_prs = [
            _format_lifecycle(lc)
            for lc in lifecycles
            if lc.stage in (PrStage.AWAITING_CI, PrStage.AWAITING_REVIEW, PrStage.NEEDS_REWORK)
        ]
        ready_for_human = [_format_lifecycle(lc) for lc in lifecycles if lc.stage == PrStage.READY_FOR_HUMAN]
        seen_human = {(x["repo"], x["ticket_number"]) for x in ready_for_human}
        for esc in escalated:
            key = (esc["repo"], esc["ticket_number"])
            if key not in seen_human:
                ready_for_human.append(
                    {
                        "repo": esc["repo"],
                        "ticket_number": esc["ticket_number"],
                        "pr_number": None,
                        "stage": PrStage.READY_FOR_HUMAN.value,
                        "rework_count": "-",
                        "implement_provider": "-",
                        "issue_url": _issue_url(esc["repo"], esc["ticket_number"]),
                        "pr_url": None,
                        "title": esc["title"],
                    }
                )

        return {
            "eligible": eligible,
            "blocked": blocked,
            "active_tickets": active,
            "in_progress_prs": in_progress_prs,
            "review_ready_prs": review_ready,
            "ready_for_human": ready_for_human,
        }

    def _nodes_context() -> dict:
        telemetry_map = telemetry_cache.get_all()
        nodes = [
            {
                "name": nc.name,
                "transport": nc.transport,
                "address": nc.address or nc.tailscale_address or "local",
                "priority": nc.priority,
                "max_concurrent": nc.max_concurrent,
                "active_runs": db.count_active_runs_on_node(nc.name),
                "telemetry": telemetry_map.get(nc.name),
            }
            for nc in sorted(config.worker_nodes, key=lambda n: n.priority)
        ]
        return {"nodes": nodes}

    def _providers_context() -> dict:
        cooldowns = db.list_cooldowns()
        now = datetime.now(timezone.utc)
        providers: list[dict] = []
        for pc in config.providers:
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
                    "active_slots": db.count_active_runs_for_provider(pc.name),
                    "max_concurrent": pc.max_concurrent,
                    "cooling": cd is not None,
                    "cooldown_remaining": remaining,
                    "cooldown_reason": reason,
                }
            )
        return {"providers": providers}

    def _runs_context() -> dict:
        return {"runs": [_format_run(r) for r in db.list_recent_runs()]}

    def _render_log(request: Request, run_id: str, template_name: str, *, stop_if_done: bool = False) -> HTMLResponse:
        run = db.get_run(run_id)
        if run is None:
            raise HTTPException(status_code=404, detail="Run not found")
        formatted = _format_run(run)
        status_code = 286 if (stop_if_done and not formatted["is_active"]) else 200
        return templates.TemplateResponse(
            request,
            template_name,
            {"request": request, "run": formatted, "log_text": _read_run_log(config.log_dir, run_id)},
            status_code=status_code,
        )

    @app.get("/", response_class=HTMLResponse)
    def index(request: Request) -> HTMLResponse:
        ctx = {
            "request": request,
            **_controls_context(),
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
        return _render_log(request, run_id, "run_log.html")

    @app.get("/partials/runs/{run_id}/log", response_class=HTMLResponse)
    def partial_run_log(request: Request, run_id: str) -> HTMLResponse:
        return _render_log(request, run_id, "_log_body.html", stop_if_done=True)

    # -- Operational controls (#9) --------------------------------------------

    @app.post("/controls/pause", response_class=HTMLResponse)
    def toggle_pause(request: Request) -> HTMLResponse:
        db.set_paused(not db.is_paused())
        return templates.TemplateResponse(request, "_controls.html", {"request": request, **_controls_context()})

    @app.post("/controls/providers/{provider_name}/clear-cooldown", response_class=HTMLResponse)
    def clear_provider_cooldown(request: Request, provider_name: str) -> HTMLResponse:
        db.clear_cooldown(provider_name)
        return templates.TemplateResponse(request, "_providers.html", {"request": request, **_providers_context()})

    @app.post("/controls/runs/{run_id}/cancel", response_class=HTMLResponse)
    def cancel_active_run(request: Request, run_id: str) -> HTMLResponse:
        if orchestrator is not None:
            orchestrator.cancel_run(run_id)
        else:
            run = db.get_run(run_id)
            if run and run.status in (RunStatus.QUEUED, RunStatus.RUNNING):
                runner = runners.get(run.worker_node)
                if runner is not None:
                    runner.cleanup_orphaned_containers({run.id})
                db.update_run_status(run.id, RunStatus.ABORTED, error="cancelled from dashboard")
                db.release_claim(run.repo, run.ticket_number)
        return templates.TemplateResponse(request, "_runs.html", {"request": request, **_runs_context()})

    @app.post("/controls/tickets/requeue", response_class=HTMLResponse)
    def requeue_ticket(
        request: Request,
        repo: str = Form(...),
        ticket_number: int = Form(...),
    ) -> HTMLResponse:
        if orchestrator is not None:
            orchestrator.requeue_ticket(repo, ticket_number)
        else:
            db.clear_escalated_ticket(repo, ticket_number)
            db.release_claim(repo, ticket_number)
        return templates.TemplateResponse(request, "_queue.html", {"request": request, **_queue_context()})

    return app


def _issue_url(repo: str, number: int) -> str:
    return f"https://github.com/{repo}/issues/{number}"


def _pr_url(repo: str, pr_number: int) -> str:
    return f"https://github.com/{repo}/pull/{pr_number}"


def _format_lifecycle(lc) -> dict:
    return {
        "repo": lc.repo,
        "ticket_number": lc.ticket_number,
        "pr_number": lc.pr_number,
        "stage": lc.stage.value,
        "rework_count": lc.rework_count,
        "implement_provider": lc.implement_provider,
        "issue_url": _issue_url(lc.repo, lc.ticket_number),
        "pr_url": _pr_url(lc.repo, lc.pr_number),
    }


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
        "issue_url": _issue_url(run.repo, run.ticket_number),
        "pr_url": _pr_url(run.repo, run.pr_number) if run.pr_number else None,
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
