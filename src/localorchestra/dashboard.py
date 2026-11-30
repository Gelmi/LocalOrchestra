"""Embedded FastAPI + HTMX/Jinja2 Web Dashboard for observability and operational controls."""

from __future__ import annotations

import asyncio
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from fastapi import FastAPI, Form, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from localorchestra.auth_login import (
    LoginConflictError,
    LoginNodeUnavailableError,
    LoginSessionManager,
)
from localorchestra.config import (
    OrchestratorConfig,
    ProjectConfig,
    apply_provider_override,
    resolve_effective_projects,
)
from localorchestra.db import Database
from localorchestra.models import (
    NodeTelemetry,
    ProviderOverride,
    PrStage,
    QuotaSnapshot,
    Run,
    RunStatus,
)
from localorchestra.provider import build_provider_adapters
from localorchestra.runner import Runner

if TYPE_CHECKING:
    from localorchestra.orchestrator import Orchestrator

_TEMPLATES_DIR = Path(__file__).parent / "templates"
_STATIC_DIR = Path(__file__).parent / "static"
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
    login_manager: LoginSessionManager | None = None,
) -> FastAPI:
    """Create the FastAPI ASGI application serving the live Web Dashboard and controls."""
    app = FastAPI(title="LocalOrchestra Dashboard")
    app.mount("/static", StaticFiles(directory=str(_STATIC_DIR)), name="static")
    templates = Jinja2Templates(directory=str(_TEMPLATES_DIR))
    telemetry_cache = _TelemetryCache(runners)
    active_login_manager = (
        login_manager
        if login_manager is not None
        else (orchestrator.login_manager if orchestrator is not None else LoginSessionManager(config, runners))
    )

    def _controls_context() -> dict:
        return {"paused": db.is_paused()}

    def _effective_projects() -> list[ProjectConfig]:
        if orchestrator is not None:
            return orchestrator.get_effective_projects()
        return resolve_effective_projects(config.projects, db.list_project_records())

    def _queue_context() -> dict:
        cached = db.get_cached_tickets_by_repo()
        lifecycles = db.list_all_pr_lifecycles()
        open_lifecycle_keys = {
            (lc.repo, lc.ticket_number)
            for lc in lifecycles
            if lc.stage not in (PrStage.MERGED, PrStage.CLOSED)
        }
        escalated = db.list_escalated_tickets()

        eligible: list[dict] = []
        blocked: list[dict] = []
        active: list[dict] = []

        for project in _effective_projects():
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
                elif ticket.assignee is None and (project.repo, ticket.number) not in open_lifecycle_keys:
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

    def _provider_auth_status(provider_name: str, telemetry_map: dict[str, NodeTelemetry]) -> dict:
        if orchestrator is not None:
            return orchestrator.get_provider_auth_status(provider_name)
        pc = next((p for p in config.providers if p.name == provider_name), None)
        if pc is None:
            return {"authenticated": False, "auth_dir": None, "worker_node": None}
        adapters = build_provider_adapters([pc.model_copy(update={"enabled": True})])
        adapter = adapters.get(provider_name)
        if adapter is None:
            return {"authenticated": False, "auth_dir": None, "worker_node": None}
        for nc in sorted(config.worker_nodes, key=lambda n: n.priority):
            runner = runners.get(nc.name)
            tel = telemetry_map.get(nc.name)
            if runner is not None and tel is not None and tel.reachable:
                mount = adapter.resolve_auth_mount(pc, nc)
                if mount is None:
                    return {"authenticated": False, "auth_dir": None, "worker_node": nc.name}
                return {
                    "authenticated": runner.has_auth_dir(mount.node_dir),
                    "auth_dir": mount.node_dir,
                    "worker_node": nc.name,
                }
        return {"authenticated": False, "auth_dir": None, "worker_node": None}

    def _providers_context(*, overview: bool = False) -> dict:
        cooldowns = db.list_cooldowns()
        quotas = db.list_quota_snapshots()
        overrides = db.list_provider_overrides()
        telemetry_map = telemetry_cache.get_all()
        now = datetime.now(UTC)
        providers: list[dict] = []
        for base_pc in config.providers:
            override = overrides.get(base_pc.name)
            pc = apply_provider_override(base_pc, override)
            auth_status = _provider_auth_status(pc.name, telemetry_map)
            if overview and not (pc.enabled and auth_status["authenticated"]):
                continue
            cd = cooldowns.get(pc.name)
            remaining = ""
            reason = ""
            if cd is not None:
                until, reason = cd
                secs = max(0, int((until - now).total_seconds()))
                mins, rem_s = divmod(secs, 60)
                remaining = f"{mins}m {rem_s:02d}s"
            quota_view = _format_quota_snapshot(quotas.get(pc.name), now=now)
            providers.append(
                {
                    "name": pc.name,
                    "enabled": pc.enabled,
                    "model": pc.model or "default",
                    "model_raw": pc.model or "",
                    "effort": pc.effort or "",
                    "active_slots": db.count_active_runs_for_provider(pc.name),
                    "max_concurrent": pc.max_concurrent,
                    "has_override": override is not None,
                    "cooling": cd is not None,
                    "cooldown_remaining": remaining,
                    "cooldown_reason": reason,
                    "auth_authenticated": auth_status["authenticated"],
                    "auth_dir": auth_status["auth_dir"],
                    "auth_synced_nodes": auth_status.get("synced_nodes", 0),
                    "auth_total_nodes": auth_status.get("total_nodes", len(config.worker_nodes)),
                    "auth_pending_nodes": auth_status.get("pending_nodes", []),
                    **quota_view,
                }
            )
        return {"providers": providers, "providers_overview": overview}

    def _projects_context() -> dict:
        yaml_by_repo = {p.repo: p for p in config.projects}
        db_records = db.list_project_records()
        poll_errors = db.list_project_poll_errors()
        cached = db.get_cached_tickets_by_repo()
        lifecycles = db.list_all_pr_lifecycles()
        open_lifecycle_keys = {
            (lc.repo, lc.ticket_number)
            for lc in lifecycles
            if lc.stage not in (PrStage.MERGED, PrStage.CLOSED)
        }

        items: list[dict] = []
        for project in _effective_projects():
            is_yaml = project.repo in yaml_by_repo
            has_db = project.repo in db_records
            if is_yaml and has_db:
                origin = "Override"
            elif is_yaml:
                origin = "YAML"
            else:
                origin = "Custom"

            frontier_count = sum(
                1
                for ticket in cached.get(project.repo, [])
                if not db.has_active_run(project.repo, ticket.number)
                and not db.is_claimed(project.repo, ticket.number)
                and ticket.open_blockers == 0
                and ticket.assignee is None
                and (project.repo, ticket.number) not in open_lifecycle_keys
            )
            cache_lines = "\n".join(
                f"{name}={path}" for name, path in project.cache_volumes.items()
            )
            items.append(
                {
                    "repo": project.repo,
                    "repo_url": f"https://github.com/{project.repo}",
                    "enabled": project.enabled,
                    "origin": origin,
                    "is_yaml_seeded": is_yaml,
                    "has_override": is_yaml and has_db,
                    "frontier_count": frontier_count,
                    "active_runs": db.count_active_runs_for_repo(project.repo),
                    "last_poll_error": poll_errors.get(project.repo),
                    "docker_image": project.docker_image or "default",
                    "docker_image_raw": project.docker_image or "",
                    "clone_url": project.clone_url or "",
                    "check_commands": list(project.check_commands),
                    "check_commands_text": "\n".join(project.check_commands),
                    "cache_volumes": dict(project.cache_volumes),
                    "cache_volumes_text": cache_lines,
                }
            )
        return {"projects": items}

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

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/", response_class=HTMLResponse)
    def index(request: Request) -> HTMLResponse:
        ctx = {
            "request": request,
            "active_nav": "overview",
            **_controls_context(),
            **_queue_context(),
            **_nodes_context(),
            **_providers_context(overview=True),
            **_runs_context(),
        }
        return templates.TemplateResponse(request, "index.html", ctx)

    @app.get("/providers", response_class=HTMLResponse)
    def providers_page(request: Request) -> HTMLResponse:
        ctx = {
            "request": request,
            "active_nav": "providers",
            **_controls_context(),
            **_nodes_context(),
            **_providers_context(overview=False),
        }
        return templates.TemplateResponse(request, "providers.html", ctx)

    @app.get("/projects", response_class=HTMLResponse)
    def projects_page(request: Request) -> HTMLResponse:
        ctx = {
            "request": request,
            "active_nav": "projects",
            **_controls_context(),
            **_projects_context(),
        }
        return templates.TemplateResponse(request, "projects.html", ctx)

    @app.get("/partials/projects", response_class=HTMLResponse)
    def partial_projects(request: Request) -> HTMLResponse:
        return templates.TemplateResponse(request, "_projects.html", {"request": request, **_projects_context()})

    @app.get("/partials/queue", response_class=HTMLResponse)
    def partial_queue(request: Request) -> HTMLResponse:
        return templates.TemplateResponse(request, "_queue.html", {"request": request, **_queue_context()})

    @app.get("/partials/nodes", response_class=HTMLResponse)
    def partial_nodes(request: Request) -> HTMLResponse:
        return templates.TemplateResponse(request, "_nodes.html", {"request": request, **_nodes_context()})

    def _render_providers_partial(request: Request, view: str | None = None) -> HTMLResponse:
        overview = _is_overview_providers_request(request, view)
        return templates.TemplateResponse(
            request,
            "_providers.html",
            {"request": request, **_providers_context(overview=overview)},
        )

    @app.get("/partials/providers", response_class=HTMLResponse)
    def partial_providers(request: Request, view: str | None = None) -> HTMLResponse:
        return _render_providers_partial(request, view)

    @app.get("/partials/runs", response_class=HTMLResponse)
    def partial_runs(request: Request) -> HTMLResponse:
        return templates.TemplateResponse(request, "_runs.html", {"request": request, **_runs_context()})

    @app.get("/runs/{run_id}/log", response_class=HTMLResponse)
    def run_log_page(request: Request, run_id: str) -> HTMLResponse:
        return _render_log(request, run_id, "run_log.html")

    @app.get("/partials/runs/{run_id}/log", response_class=HTMLResponse)
    def partial_run_log(request: Request, run_id: str) -> HTMLResponse:
        return _render_log(request, run_id, "_log_body.html", stop_if_done=True)

    # -- Operational controls (#9, #25, #26) ----------------------------------

    @app.post("/controls/pause", response_class=HTMLResponse)
    def toggle_pause(request: Request) -> HTMLResponse:
        db.set_paused(not db.is_paused())
        return templates.TemplateResponse(request, "_controls.html", {"request": request, **_controls_context()})

    @app.post("/controls/providers/refresh-all-quotas", response_class=HTMLResponse)
    def refresh_all_provider_quotas(request: Request, view: str | None = None) -> HTMLResponse:
        if orchestrator is None:
            raise HTTPException(status_code=503, detail="Orchestrator controls unavailable")
        orchestrator.refresh_all_provider_quotas()
        return _render_providers_partial(request, view)

    @app.post("/controls/providers/{provider_name}/refresh-quota", response_class=HTMLResponse)
    def refresh_provider_quota(
        request: Request, provider_name: str, view: str | None = None
    ) -> HTMLResponse:
        if orchestrator is None:
            raise HTTPException(status_code=503, detail="Orchestrator controls unavailable")
        orchestrator.refresh_provider_quota(provider_name)
        return _render_providers_partial(request, view)

    @app.post("/controls/providers/{provider_name}/clear-cooldown", response_class=HTMLResponse)
    def clear_provider_cooldown(
        request: Request, provider_name: str, view: str | None = None
    ) -> HTMLResponse:
        db.clear_cooldown(provider_name)
        return _render_providers_partial(request, view)

    @app.post("/controls/providers/{provider_name}/config", response_class=HTMLResponse)
    def update_provider_config(
        request: Request,
        provider_name: str,
        enabled: bool = Form(False),
        model: str = Form(""),
        effort: str = Form(""),
        max_concurrent: int = Form(1),
    ) -> HTMLResponse:
        base_pc = next((p for p in config.providers if p.name == provider_name), None)
        if base_pc is None:
            raise HTTPException(status_code=404, detail=f"Provider '{provider_name}' not found")
        if max_concurrent < 1:
            raise HTTPException(status_code=400, detail="max_concurrent must be at least 1")
        if orchestrator is not None:
            try:
                orchestrator.update_provider_override(
                    provider_name,
                    enabled=enabled,
                    model=model,
                    effort=effort,
                    max_concurrent=max_concurrent,
                )
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            except KeyError as exc:
                raise HTTPException(status_code=404, detail=str(exc)) from exc
        else:
            db.upsert_provider_override(
                ProviderOverride(
                    provider=provider_name,
                    enabled=enabled,
                    model=model.strip() or None,
                    effort=effort.strip() or None,
                    max_concurrent=max_concurrent,
                )
            )
        return templates.TemplateResponse(request, "_providers.html", {"request": request, **_providers_context()})

    @app.post("/controls/providers/{provider_name}/config/reset", response_class=HTMLResponse)
    def reset_provider_config(request: Request, provider_name: str) -> HTMLResponse:
        base_pc = next((p for p in config.providers if p.name == provider_name), None)
        if base_pc is None:
            raise HTTPException(status_code=404, detail=f"Provider '{provider_name}' not found")
        if orchestrator is not None:
            orchestrator.reset_provider_override(provider_name)
        else:
            db.delete_provider_override(provider_name)
        return templates.TemplateResponse(request, "_providers.html", {"request": request, **_providers_context()})

    @app.post("/controls/providers/{provider_name}/sync", response_class=HTMLResponse)
    def sync_provider_auth(request: Request, provider_name: str) -> HTMLResponse:
        if orchestrator is None:
            raise HTTPException(status_code=503, detail="Orchestrator controls unavailable")
        base_pc = next((p for p in config.providers if p.name == provider_name), None)
        if base_pc is None:
            raise HTTPException(status_code=404, detail=f"Provider '{provider_name}' not found")
        orchestrator.sync_provider_auth(provider_name)
        return templates.TemplateResponse(request, "_providers.html", {"request": request, **_providers_context()})

    @app.post("/controls/providers/{provider_name}/disconnect", response_class=HTMLResponse)
    def disconnect_provider_auth(request: Request, provider_name: str) -> HTMLResponse:
        if orchestrator is None:
            raise HTTPException(status_code=503, detail="Orchestrator controls unavailable")
        base_pc = next((p for p in config.providers if p.name == provider_name), None)
        if base_pc is None:
            raise HTTPException(status_code=404, detail=f"Provider '{provider_name}' not found")
        orchestrator.disconnect_provider_auth(provider_name)
        return templates.TemplateResponse(request, "_providers.html", {"request": request, **_providers_context()})

    @app.post("/controls/runs/{run_id}/cancel", response_class=HTMLResponse)
    def cancel_active_run(request: Request, run_id: str) -> HTMLResponse:
        if orchestrator is None:
            raise HTTPException(status_code=503, detail="Orchestrator controls unavailable")
        orchestrator.cancel_run(run_id)
        return templates.TemplateResponse(request, "_runs.html", {"request": request, **_runs_context()})

    @app.post("/controls/tickets/requeue", response_class=HTMLResponse)
    def requeue_ticket(
        request: Request,
        repo: str = Form(...),
        ticket_number: int = Form(...),
    ) -> HTMLResponse:
        if orchestrator is None:
            raise HTTPException(status_code=503, detail="Orchestrator controls unavailable")
        orchestrator.requeue_ticket(repo, ticket_number)
        return templates.TemplateResponse(request, "_queue.html", {"request": request, **_queue_context()})

    # -- Project management controls (ADR-0006, #35-#39) ----------------------

    @app.get("/controls/projects/github-repos")
    def list_github_repos() -> dict[str, list[str]]:
        if orchestrator is None:
            raise HTTPException(status_code=503, detail="Orchestrator controls unavailable")
        try:
            repos = orchestrator.list_available_github_repos()
        except Exception as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        return {"repos": repos}

    @app.post("/controls/projects", response_class=HTMLResponse)
    def create_project(
        request: Request,
        repo: str = Form(...),
        enabled: bool = Form(False),
        docker_image: str = Form(""),
        check_commands: str = Form(""),
        cache_volumes: str = Form(""),
        clone_url: str = Form(""),
    ) -> HTMLResponse:
        if orchestrator is None:
            raise HTTPException(status_code=503, detail="Orchestrator controls unavailable")
        try:
            parsed_checks = _parse_check_commands(check_commands)
            parsed_caches = _parse_cache_volumes(cache_volumes)
            orchestrator.add_project(
                repo=repo,
                enabled=enabled,
                clone_url=clone_url,
                docker_image=docker_image,
                check_commands=parsed_checks,
                cache_volumes=parsed_caches,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return templates.TemplateResponse(request, "_projects.html", {"request": request, **_projects_context()})

    @app.post("/controls/projects/toggle", response_class=HTMLResponse)
    def toggle_project_enabled(request: Request, repo: str = Form(...)) -> HTMLResponse:
        if orchestrator is None:
            raise HTTPException(status_code=503, detail="Orchestrator controls unavailable")
        current = orchestrator.get_effective_project(repo)
        if current is None:
            raise HTTPException(status_code=404, detail=f"Project '{repo}' not found")
        orchestrator.set_project_enabled(repo, not current.enabled)
        return templates.TemplateResponse(request, "_projects.html", {"request": request, **_projects_context()})

    @app.post("/controls/projects/edit", response_class=HTMLResponse)
    def edit_project(
        request: Request,
        repo: str = Form(...),
        enabled: bool = Form(False),
        docker_image: str = Form(""),
        check_commands: str = Form(""),
        cache_volumes: str = Form(""),
        clone_url: str = Form(""),
    ) -> HTMLResponse:
        if orchestrator is None:
            raise HTTPException(status_code=503, detail="Orchestrator controls unavailable")
        try:
            parsed_checks = _parse_check_commands(check_commands)
            parsed_caches = _parse_cache_volumes(cache_volumes)
            orchestrator.update_project(
                repo,
                enabled=enabled,
                clone_url=clone_url,
                docker_image=docker_image,
                check_commands=parsed_checks,
                cache_volumes=parsed_caches,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return templates.TemplateResponse(request, "_projects.html", {"request": request, **_projects_context()})

    @app.post("/controls/projects/reset", response_class=HTMLResponse)
    def reset_project_override(request: Request, repo: str = Form(...)) -> HTMLResponse:
        if orchestrator is None:
            raise HTTPException(status_code=503, detail="Orchestrator controls unavailable")
        try:
            orchestrator.reset_project_override(repo)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return templates.TemplateResponse(request, "_projects.html", {"request": request, **_projects_context()})

    @app.post("/controls/projects/remove", response_class=HTMLResponse)
    def remove_project(request: Request, repo: str = Form(...)) -> HTMLResponse:
        if orchestrator is None:
            raise HTTPException(status_code=503, detail="Orchestrator controls unavailable")
        from localorchestra.orchestrator import ProjectRemovalBlockedError

        try:
            orchestrator.remove_project(repo)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ProjectRemovalBlockedError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return templates.TemplateResponse(request, "_projects.html", {"request": request, **_projects_context()})

    @app.post("/controls/providers/{provider_name}/login/callback")
    def forward_provider_login_callback(
        provider_name: str,
        callback_url: str = Form(...),
    ) -> dict[str, str | int]:
        try:
            status_code, detail = active_login_manager.forward_callback(provider_name, callback_url)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except LookupError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except LoginNodeUnavailableError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        if status_code >= 500:
            raise HTTPException(status_code=502, detail=detail or f"Loopback callback failed (HTTP {status_code})")
        return {"status": status_code, "detail": detail or "Callback forwarded"}

    @app.websocket("/ws/providers/{provider_name}/login")
    async def provider_login_ws(websocket: WebSocket, provider_name: str) -> None:
        await websocket.accept()
        worker_node = websocket.query_params.get("worker_node") or None
        try:
            session = active_login_manager.start_session(provider_name, worker_node_name=worker_node)
        except KeyError as exc:
            await websocket.send_text(f"\r\nError: {exc}\r\n")
            await websocket.close(code=4404, reason=str(exc))
            return
        except LoginConflictError as exc:
            await websocket.send_text(f"\r\nError: {exc}\r\n")
            await websocket.close(code=4409, reason=str(exc))
            return
        except (LoginNodeUnavailableError, ValueError) as exc:
            await websocket.send_text(f"\r\nError: {exc}\r\n")
            await websocket.close(code=4503, reason=str(exc))
            return

        stop_reading = asyncio.Event()

        async def _pump_pty_to_ws() -> None:
            try:
                while not stop_reading.is_set():
                    chunk = await asyncio.to_thread(session.read, 4096, 0.15)
                    if chunk is None:
                        continue
                    if chunk == b"":
                        break
                    await websocket.send_text(chunk.decode("utf-8", errors="replace"))
            except Exception:
                pass
            finally:
                stop_reading.set()

        reader_task = asyncio.create_task(_pump_pty_to_ws())
        try:
            while not stop_reading.is_set():
                recv_task = asyncio.create_task(websocket.receive_text())
                done, pending = await asyncio.wait(
                    {recv_task, reader_task},
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if reader_task in done:
                    recv_task.cancel()
                    break
                msg = recv_task.result()
                try:
                    parsed = json.loads(msg)
                except json.JSONDecodeError:
                    parsed = None
                if isinstance(parsed, dict) and parsed.get("type") == "resize":
                    rows = int(parsed.get("rows", 24))
                    cols = int(parsed.get("cols", 100))
                    session.resize(rows, cols)
                elif isinstance(parsed, dict) and parsed.get("type") == "input":
                    data = str(parsed.get("data", ""))
                    session.write(data.encode("utf-8"))
                else:
                    session.write(msg.encode("utf-8"))
        except WebSocketDisconnect:
            pass
        finally:
            stop_reading.set()
            reader_task.cancel()
            active_login_manager.close_session(provider_name, session)
            if orchestrator is not None:
                await asyncio.to_thread(
                    orchestrator.on_provider_login_complete,
                    provider_name,
                    session.worker_node,
                )
            try:
                await websocket.close()
            except Exception:
                pass

    return app


def _is_overview_providers_request(request: Request, view: str | None = None) -> bool:
    """Resolve whether a Providers partial/control request originated from Overview (/)."""
    if view is not None:
        return view == "overview"
    hx_current_url = request.headers.get("hx-current-url")
    if hx_current_url:
        return (urlsplit(hx_current_url).path or "/") == "/"
    return False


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


def _format_quota_snapshot(snapshot: QuotaSnapshot | None, *, now: datetime) -> dict:
    if snapshot is None:
        return {
            "quota_groups": [],
            "quota_unavailable_reason": None,
            "quota_updated_ago": "",
        }
    updated_ago = _format_relative_age(snapshot.fetched_at, now=now)
    if snapshot.unavailable_reason is not None or not snapshot.groups:
        return {
            "quota_groups": [],
            "quota_unavailable_reason": snapshot.unavailable_reason or "No quota data returned",
            "quota_updated_ago": updated_ago,
        }

    formatted_groups: list[dict] = []
    for grp in snapshot.groups:
        buckets: list[dict] = []
        for b in grp.buckets:
            pct = max(0, min(100, round(b.remaining_fraction * 100)))
            level = "ok" if pct >= 40 else ("warn" if pct >= 15 else "err")
            buckets.append(
                {
                    "id": b.id,
                    "label": b.name or b.window or "Quota",
                    "window": b.window,
                    "remaining_pct": pct,
                    "level": level,
                    "reset_label": _format_reset_countdown(b.reset_time, now=now),
                }
            )
        if buckets:
            formatted_groups.append({"name": grp.name, "buckets": buckets})

    return {
        "quota_groups": formatted_groups,
        "quota_unavailable_reason": None,
        "quota_updated_ago": updated_ago,
    }


def _format_reset_countdown(reset_time: datetime | None, *, now: datetime) -> str:
    if reset_time is None:
        return "Idle (no active window)"
    delta_secs = int((reset_time - now).total_seconds())
    if delta_secs <= 0:
        return "Refreshing soon"
    days, rem = divmod(delta_secs, 86400)
    hours, rem = divmod(rem, 3600)
    mins = rem // 60
    if days > 0:
        return f"Resets in {days}d {hours}h"
    if hours > 0:
        return f"Resets in {hours}h {mins}m"
    return f"Resets in {max(1, mins)}m"


def _format_relative_age(ts: datetime, *, now: datetime) -> str:
    secs = max(0, int((now - ts).total_seconds()))
    if secs < 60:
        return "just now"
    mins = secs // 60
    if mins < 60:
        return f"{mins}m ago"
    hours = mins // 60
    if hours < 24:
        return f"{hours}h ago"
    return f"{hours // 24}d ago"


def _format_run(run: Run) -> dict:
    duration = "-"
    if run.started_at:
        end = run.finished_at or datetime.now(UTC)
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


def _parse_check_commands(raw: str) -> list[str]:
    return [line.strip() for line in raw.splitlines() if line.strip()]


def _parse_cache_volumes(raw: str) -> dict[str, str]:
    volumes: dict[str, str] = {}
    for idx, line in enumerate(raw.splitlines(), start=1):
        stripped = line.strip()
        if not stripped:
            continue
        if "=" not in stripped:
            raise ValueError(
                f"Invalid cache_volumes entry on line {idx}: expected 'cache_name=/container/path'"
            )
        name, path = stripped.split("=", 1)
        name = name.strip()
        path = path.strip()
        if not name or not path or not path.startswith("/"):
            raise ValueError(
                f"Invalid cache_volumes entry on line {idx}: cache name and absolute container path required"
            )
        volumes[name] = path
    return volumes
