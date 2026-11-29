"""Orchestrator: polls Frontier, coordinates concurrent Runs, and drives PR lifecycles."""

from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
import threading
import uuid
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from itertools import zip_longest
from pathlib import Path

from localorchestra.auth_login import LoginSessionManager
from localorchestra.config import (
    OrchestratorConfig,
    ProjectConfig,
    ProviderConfig,
    WorkerNodeConfig,
    apply_provider_override,
    resolve_effective_projects,
)
from localorchestra.db import Database
from localorchestra.frontier import compute_frontier
from localorchestra.models import (
    CiStatus,
    PrLifecycle,
    ProjectRecord,
    ProviderOverride,
    PrStage,
    QuotaSnapshot,
    ReviewVerdict,
    Run,
    RunStatus,
    RunSummary,
    TaskType,
    Ticket,
    TicketState,
)
from localorchestra.prompts import build_implement_prompt, build_review_prompt, build_rework_prompt
from localorchestra.provider import ProviderAdapter, build_provider_adapters
from localorchestra.runner import Runner, RunnerResult
from localorchestra.tracker import TicketTracker

logger = logging.getLogger(__name__)


class ProjectRemovalBlockedError(RuntimeError):
    """Raised when attempting to remove a Project that still has active Runs."""


@dataclass(frozen=True)
class _ExecutionTarget:
    """Bundled Provider and Worker Node chosen for one Run."""

    provider: ProviderAdapter
    provider_config: ProviderConfig
    worker_node_config: WorkerNodeConfig
    runner: Runner


@dataclass(frozen=True)
class _RunContext:
    """Shared reservation context passed between Run preparation and execution."""

    run_id: str
    project: ProjectConfig
    ticket: Ticket
    task: TaskType
    target: _ExecutionTarget
    branch_name: str
    prompt: str
    timeout_seconds: int
    checkout_existing: bool
    summary_model: type[RunSummary] | type[ReviewVerdict]
    pr_number: int | None = None
    attempt: int = 1
    release_on_failure: bool = True
    escalate_model: bool = False


@dataclass(frozen=True)
class _PreparedRun:
    """Reserved Run ready to execute concurrently in a thread pool."""

    run_id: str
    execute: Callable[[], Run | None]


class Orchestrator:
    """Core orchestration loop across Frontier dispatch, CI checks, review, and rework."""

    def __init__(
        self,
        config: OrchestratorConfig,
        db: Database,
        tracker: TicketTracker,
        providers: dict[str, ProviderAdapter],
        runners: dict[str, Runner],
    ) -> None:
        self.config = config
        self.db = db
        self.tracker = tracker
        self.providers = providers
        self.runners = runners
        self._daemon_pool: ThreadPoolExecutor | None = None
        self._inflight: list[Future[Run | None]] = []
        self._quota_lock = threading.Lock()
        self._quota_inflight: set[str] = set()
        self._quota_stop_event = threading.Event()
        self._quota_thread: threading.Thread | None = None
        self._quota_pool: ThreadPoolExecutor | None = None
        self._shutting_down = False
        self.login_manager = LoginSessionManager(config, runners, adapters=providers)
        for pc in self.get_effective_provider_configs():
            self._sync_provider_adapter(pc)

    def get_effective_projects(self, *, enabled_only: bool = False) -> list[ProjectConfig]:
        """Return effective Projects merging read-only YAML with SQLite overrides/tombstones."""
        projects = resolve_effective_projects(
            self.config.projects, self.db.list_project_records()
        )
        if enabled_only:
            return [p for p in projects if p.enabled]
        return projects

    def get_effective_project(self, repo: str) -> ProjectConfig | None:
        """Return a single effective Project by `owner/repo`, or None if absent/deleted."""
        return next((p for p in self.get_effective_projects() if p.repo == repo), None)

    def list_available_github_repos(self, limit: int = 100) -> list[str]:
        """Return accessible GitHub repositories excluding already-registered active Projects."""
        active_repos = {p.repo for p in self.get_effective_projects()}
        return [
            repo
            for repo in self.tracker.list_accessible_repos(limit=limit)
            if repo not in active_repos
        ]

    def add_project(
        self,
        *,
        repo: str,
        enabled: bool = True,
        clone_url: str | None = None,
        docker_image: str | None = None,
        check_commands: list[str] | None = None,
        cache_volumes: dict[str, str] | None = None,
    ) -> ProjectConfig:
        """Validate GitHub access and persist a new (or resurrected) Project in SQLite."""
        clean_repo = _normalize_repo_name(repo)
        if self.get_effective_project(clean_repo) is not None:
            raise ValueError(f"Project '{clean_repo}' is already registered")

        self.tracker.validate_repo_access(clean_repo)

        record = ProjectRecord(
            repo=clean_repo,
            enabled=enabled,
            clone_url=_clean_optional(clone_url),
            docker_image=_clean_optional(docker_image),
            check_commands=[c.strip() for c in (check_commands or []) if c.strip()],
            cache_volumes={k.strip(): v.strip() for k, v in (cache_volumes or {}).items() if k.strip()},
            deleted=False,
        )
        self.db.upsert_project(record)
        self.db.set_project_poll_error(clean_repo, None)
        effective = self.get_effective_project(clean_repo)
        assert effective is not None
        return effective

    def set_project_enabled(self, repo: str, enabled: bool) -> ProjectConfig:
        """Pause or resume a Project by persisting its full record with updated `enabled` state."""
        current = self.get_effective_project(repo)
        if current is None:
            raise KeyError(f"Unknown Project: {repo}")
        self.db.upsert_project(
            ProjectRecord(
                repo=current.repo,
                enabled=enabled,
                clone_url=current.clone_url,
                docker_image=current.docker_image,
                check_commands=list(current.check_commands),
                cache_volumes=dict(current.cache_volumes),
                deleted=False,
            )
        )
        effective = self.get_effective_project(repo)
        assert effective is not None
        return effective

    def update_project(
        self,
        repo: str,
        *,
        enabled: bool,
        clone_url: str | None = None,
        docker_image: str | None = None,
        check_commands: list[str] | None = None,
        cache_volumes: dict[str, str] | None = None,
    ) -> ProjectConfig:
        """Update an existing Project's Runner configuration in SQLite without calling `gh`."""
        current = self.get_effective_project(repo)
        if current is None:
            raise KeyError(f"Unknown Project: {repo}")
        self.db.upsert_project(
            ProjectRecord(
                repo=current.repo,
                enabled=enabled,
                clone_url=_clean_optional(clone_url),
                docker_image=_clean_optional(docker_image),
                check_commands=[c.strip() for c in (check_commands or []) if c.strip()],
                cache_volumes={k.strip(): v.strip() for k, v in (cache_volumes or {}).items() if k.strip()},
                deleted=False,
            )
        )
        effective = self.get_effective_project(current.repo)
        assert effective is not None
        return effective

    def reset_project_override(self, repo: str) -> ProjectConfig:
        """Remove a YAML-seeded Project's SQLite override and restore its read-only YAML config."""
        base = next((p for p in self.config.projects if p.repo == repo), None)
        if base is None:
            raise KeyError(f"Project '{repo}' is not YAML-seeded")
        self.db.delete_project_record(repo)
        return base

    def remove_project(self, repo: str) -> None:
        """Remove a Project safely (blocking if Runs are active; tombstoning YAML-seeded entries)."""
        current = self.get_effective_project(repo)
        if current is None:
            raise KeyError(f"Unknown Project: {repo}")
        active_runs = self.db.count_active_runs_for_repo(repo)
        if active_runs > 0:
            raise ProjectRemovalBlockedError(
                f"Cannot remove Project '{repo}' while {active_runs} active Run(s) are in progress"
            )
        is_yaml = any(p.repo == repo for p in self.config.projects)
        if is_yaml:
            self.db.upsert_project(ProjectRecord(repo=repo, enabled=False, deleted=True))
        else:
            self.db.delete_project_record(repo)
        self.db.set_project_poll_error(repo, None)

    def get_effective_provider_config(self, provider_name: str) -> ProviderConfig | None:
        """Return ProviderConfig with any SQLite operational override applied."""
        base = next((p for p in self.config.providers if p.name == provider_name), None)
        if base is None:
            return None
        return apply_provider_override(base, self.db.get_provider_override(provider_name))

    def get_effective_provider_configs(self) -> list[ProviderConfig]:
        """Return all configured ProviderConfigs with SQLite operational overrides applied."""
        overrides = self.db.list_provider_overrides()
        return [apply_provider_override(pc, overrides.get(pc.name)) for pc in self.config.providers]

    def _sync_provider_adapter(self, effective: ProviderConfig) -> None:
        adapter = self.providers.get(effective.name)
        if adapter is not None:
            adapter._model = effective.model
            adapter._effort = effective.effort
        elif effective.enabled:
            built = build_provider_adapters([effective])
            if effective.name in built:
                self.providers[effective.name] = built[effective.name]

    def update_provider_override(
        self,
        provider_name: str,
        *,
        enabled: bool,
        model: str | None,
        effort: str | None,
        max_concurrent: int,
    ) -> ProviderConfig:
        """Persist an operational Provider override in SQLite and apply it immediately."""
        base = next((p for p in self.config.providers if p.name == provider_name), None)
        if base is None:
            raise KeyError(f"Unknown Provider: {provider_name}")
        if max_concurrent < 1:
            raise ValueError("max_concurrent must be at least 1")
        clean_model = model.strip() if model and model.strip() else None
        clean_effort = effort.strip() if effort and effort.strip() else None
        override = ProviderOverride(
            provider=provider_name,
            enabled=enabled,
            model=clean_model,
            effort=clean_effort,
            max_concurrent=max_concurrent,
        )
        self.db.upsert_provider_override(override)
        effective = apply_provider_override(base, override)
        self._sync_provider_adapter(effective)
        return effective

    def reset_provider_override(self, provider_name: str) -> ProviderConfig:
        """Remove a Provider's SQLite override and revert to config.yaml defaults."""
        base = next((p for p in self.config.providers if p.name == provider_name), None)
        if base is None:
            raise KeyError(f"Unknown Provider: {provider_name}")
        self.db.delete_provider_override(provider_name)
        self._sync_provider_adapter(base)
        return base

    def recover_on_startup(self) -> list[Run]:
        """Abort stale running/queued Runs, remove matching orphaned containers, and release stuck claims."""
        aborted = self.db.abort_stale_runs()
        stale_ids = {r.id for r in aborted}

        if stale_ids:
            for node_name, runner in self.runners.items():
                try:
                    removed = runner.cleanup_orphaned_containers(stale_ids)
                    if removed:
                        logger.info("Removed %d orphaned container(s) on %s", len(removed), node_name)
                except Exception as exc:
                    logger.warning("Orphan cleanup failed on %s: %s", node_name, exc)

        tickets_to_release: set[tuple[str, int]] = set(self.db.get_orphaned_claims())
        for run in aborted:
            if self.db.get_pr_lifecycle(run.repo, run.ticket_number) is None:
                tickets_to_release.add((run.repo, run.ticket_number))

        for repo, ticket_number in tickets_to_release:
            self._release_ticket_claim(repo, ticket_number)

        self.reconcile_pr_lifecycles()
        return aborted

    def reconcile_pr_lifecycles(self) -> int:
        """Transition any merged or closed PR lifecycles out of the active Queue."""
        reconciled = 0
        for project in self.get_effective_projects(enabled_only=True):
            for lifecycle in self.db.get_open_pr_lifecycles(project.repo):
                try:
                    state = self.tracker.get_pr_state(project.repo, lifecycle.pr_number)
                except Exception as exc:
                    logger.warning(
                        "Failed to check PR #%d state on %s: %s",
                        lifecycle.pr_number,
                        project.repo,
                        exc,
                    )
                    continue
                if state == "MERGED":
                    lifecycle.stage = PrStage.MERGED
                    self.db.upsert_pr_lifecycle(lifecycle)
                    self.db.release_claim(lifecycle.repo, lifecycle.ticket_number)
                    self.db.clear_escalated_ticket(lifecycle.repo, lifecycle.ticket_number)
                    reconciled += 1
                    logger.info("PR #%d on %s merged; removed from Queue", lifecycle.pr_number, project.repo)
                elif state == "CLOSED":
                    lifecycle.stage = PrStage.CLOSED
                    self.db.upsert_pr_lifecycle(lifecycle)
                    self.db.release_claim(lifecycle.repo, lifecycle.ticket_number)
                    reconciled += 1
                    logger.info("PR #%d on %s closed; removed from Queue", lifecycle.pr_number, project.repo)
        return reconciled

    def cancel_run(self, run_id: str) -> Run | None:
        """Stop an active Run's container on its Worker Node and mark it aborted."""
        run = self.db.get_run(run_id)
        if run is None or run.status not in (RunStatus.QUEUED, RunStatus.RUNNING):
            return run

        self.db.update_run_status(run.id, RunStatus.ABORTED, error="cancelled from dashboard")
        runner = self.runners.get(run.worker_node)
        if runner is not None:
            try:
                runner.cleanup_orphaned_containers({run.id})
            except Exception as exc:
                logger.warning("Failed to stop container for Run %s: %s", run.id[:8], exc)

        if self.db.get_pr_lifecycle(run.repo, run.ticket_number) is None:
            self._release_ticket_claim(run.repo, run.ticket_number)
        return self.db.get_run(run.id)

    def requeue_ticket(self, repo: str, ticket_number: int) -> bool:
        """Return an escalated or stuck ticket back to the Frontier."""
        self.db.clear_escalated_ticket(repo, ticket_number)
        self.db.reset_failed_runs(repo, ticket_number)
        self._release_ticket_claim(repo, ticket_number)
        lifecycle = self.db.get_pr_lifecycle(repo, ticket_number)
        if lifecycle is not None and lifecycle.stage not in (
            PrStage.COMPLETED,
            PrStage.MERGED,
            PrStage.CLOSED,
        ):
            if lifecycle.stage == PrStage.READY_FOR_HUMAN:
                lifecycle.stage = PrStage.NEEDS_REWORK
            lifecycle.rework_count = 0
            lifecycle.tried_providers = []
            self.db.upsert_pr_lifecycle(lifecycle)

        ticket = self.tracker.get_ticket(repo, ticket_number)
        if ticket is not None and TicketState.READY_FOR_HUMAN.value in ticket.labels:
            self.tracker.swap_label(
                repo, ticket_number, TicketState.READY_FOR_HUMAN, TicketState.READY_FOR_AGENT
            )
        return True

    def tick(self, *, wait: bool = True) -> list[Run]:
        """Poll all repositories fairly, reserve slots, and execute Runs concurrently.

        When `wait=True` (default), blocks until the dispatched batch finishes and
        returns completed Runs. When `wait=False` (used by the 60s daemon loop),
        submits Runs to a background pool without blocking the next poll interval.
        """
        self._prune_finished_futures()
        self.reconcile_pr_lifecycles()
        if self.db.is_paused():
            logger.info("Orchestrator is paused; skipping new Run dispatch")
            return []
        prepared = self._collect_and_prepare()

        if not prepared:
            return []

        if not wait:
            if self._daemon_pool is None:
                self._daemon_pool = ThreadPoolExecutor(
                    max_workers=max(1, self.config.max_concurrent_runs)
                )
            for item in prepared:
                self._inflight.append(self._daemon_pool.submit(item.execute))
            return []

        if len(prepared) == 1:
            single = prepared[0].execute()
            return [single] if single else []

        completed: dict[str, Run] = {}
        max_workers = max(1, min(len(prepared), self.config.max_concurrent_runs))
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            futures: dict[Future[Run | None], str] = {
                pool.submit(item.execute): item.run_id for item in prepared
            }
            for fut in as_completed(futures):
                run = fut.result()
                if run is not None:
                    completed[futures[fut]] = run

        return [completed[item.run_id] for item in prepared if item.run_id in completed]

    def shutdown(self) -> None:
        """Wait for any background daemon Runs and close the pool."""
        self._shutting_down = True
        self.login_manager.close_all()
        self._quota_stop_event.set()
        if self._quota_thread is not None:
            self._quota_thread.join(timeout=5)
            self._quota_thread = None
        for fut in self._inflight:
            fut.result()
        self._inflight.clear()
        if self._daemon_pool is not None:
            self._daemon_pool.shutdown(wait=True)
            self._daemon_pool = None
        with self._quota_lock:
            pool = self._quota_pool
            self._quota_pool = None
        if pool is not None:
            pool.shutdown(wait=True)

    # -- Provider Quota Snapshot probing & periodic refresh -------------------

    def start_quota_poller(self) -> None:
        """Start a non-blocking background thread that refreshes enabled Provider Quota Snapshots."""
        interval = self.config.quota_poll_interval_seconds
        if interval <= 0:
            return
        with self._quota_lock:
            if self._quota_thread is not None and self._quota_thread.is_alive():
                return
            self._quota_stop_event.clear()

            def _loop() -> None:
                while not self._quota_stop_event.is_set():
                    try:
                        self.refresh_all_provider_quotas()
                    except Exception as exc:
                        logger.warning("Background quota refresh failed: %s", exc)
                    if self._quota_stop_event.wait(interval):
                        break

            self._quota_thread = threading.Thread(
                target=_loop,
                name="localorchestra-quota-poller",
                daemon=True,
            )
            self._quota_thread.start()

    def refresh_provider_quota(self, provider_name: str) -> QuotaSnapshot | None:
        """Probe and persist a fresh Quota Snapshot for one enabled Provider (deduplicated)."""
        pc = self.get_effective_provider_config(provider_name)
        adapter = self.providers.get(provider_name)
        if pc is None or adapter is None or not pc.enabled:
            return None

        with self._quota_lock:
            if provider_name in self._quota_inflight:
                try:
                    return self.db.get_quota_snapshot(provider_name)
                except sqlite3.ProgrammingError:
                    return None
            self._quota_inflight.add(provider_name)

        try:
            node_config, runner = self._select_probe_node()
            snapshot = adapter.probe_quota(
                pc,
                node_config,
                runner,
                docker_image=self.config.universal_docker_image,
                timeout_seconds=self.config.quota_probe_timeout_seconds,
            )
            try:
                self.db.upsert_quota_snapshot(snapshot)
            except sqlite3.ProgrammingError:
                logger.debug("Skipping quota snapshot persist for %s (database closed)", provider_name)
            return snapshot
        except Exception as exc:
            logger.warning("Quota probe failed for Provider %s: %s", provider_name, exc)
            fallback = QuotaSnapshot(
                provider=provider_name,
                fetched_at=datetime.now(UTC),
                unavailable_reason=f"Quota probe failed: {exc}",
            )
            try:
                self.db.upsert_quota_snapshot(fallback)
            except sqlite3.ProgrammingError:
                pass
            return fallback
        finally:
            with self._quota_lock:
                self._quota_inflight.discard(provider_name)

    def refresh_all_provider_quotas(self) -> dict[str, QuotaSnapshot]:
        """Probe and persist Quota Snapshots for all enabled Providers concurrently."""
        enabled_names = [
            pc.name for pc in self.get_effective_provider_configs() if pc.enabled and pc.name in self.providers
        ]
        if not enabled_names:
            return {}
        if len(enabled_names) == 1:
            snap = self.refresh_provider_quota(enabled_names[0])
            return {enabled_names[0]: snap} if snap is not None else {}

        snapshots: dict[str, QuotaSnapshot] = {}
        with ThreadPoolExecutor(max_workers=min(4, len(enabled_names))) as pool:
            futs = {pool.submit(self.refresh_provider_quota, name): name for name in enabled_names}
            for fut in as_completed(futs):
                name = futs[fut]
                try:
                    snap = fut.result()
                    if snap is not None:
                        snapshots[name] = snap
                except Exception as exc:
                    logger.warning("Quota refresh error for %s: %s", name, exc)
        return snapshots

    def refresh_provider_quota_async(self, provider_name: str) -> None:
        """Schedule a non-blocking post-Run Quota Snapshot refresh for a Provider."""
        with self._quota_lock:
            if self._shutting_down:
                return
            if self._quota_pool is None:
                self._quota_pool = ThreadPoolExecutor(
                    max_workers=2, thread_name_prefix="quota-refresh"
                )
            pool = self._quota_pool
        try:
            pool.submit(self.refresh_provider_quota, provider_name)
        except RuntimeError:
            pass

    def on_provider_login_complete(self, provider_name: str, source_worker_node: str) -> None:
        """Post-login hook: sync Provider Auth to online Worker Nodes and refresh Quota Snapshot."""
        try:
            self.sync_provider_auth(provider_name, source_worker_node=source_worker_node)
        except Exception as exc:
            logger.warning("Post-login Provider Auth sync failed for %s: %s", provider_name, exc)
        self.refresh_provider_quota_async(provider_name)

    def _resolve_provider_adapter_for_auth(
        self, provider_name: str
    ) -> tuple[ProviderConfig | None, ProviderAdapter | None]:
        pc = self.get_effective_provider_config(provider_name)
        if pc is None:
            return None, None
        adapter = self.providers.get(provider_name)
        if adapter is None:
            built = build_provider_adapters([pc.model_copy(update={"enabled": True})])
            adapter = built.get(provider_name)
        return pc, adapter

    def sync_provider_auth(
        self,
        provider_name: str,
        *,
        source_worker_node: str | None = None,
    ) -> dict:
        """Export Provider Auth from source Worker Node and sync to all reachable Worker Nodes."""
        pc, adapter = self._resolve_provider_adapter_for_auth(provider_name)
        if pc is None or adapter is None:
            return {"synced": [], "pending": [], "auth_hash": None}

        nodes = sorted(self.config.worker_nodes, key=lambda n: n.priority)
        node_by_name = {n.name: n for n in nodes}

        state = self.db.get_provider_auth_state(provider_name)
        candidate_sources: list[str] = []
        if source_worker_node and source_worker_node in node_by_name:
            candidate_sources.append(source_worker_node)
        if state is not None and state[0] in node_by_name and state[0] not in candidate_sources:
            candidate_sources.append(state[0])
        for n in nodes:
            if n.name not in candidate_sources:
                candidate_sources.append(n.name)

        src_node: WorkerNodeConfig | None = None
        archive: bytes | None = None
        for cand_name in candidate_sources:
            cand_node = node_by_name[cand_name]
            cand_runner = self.runners.get(cand_name)
            if cand_runner is None:
                continue
            mount = adapter.resolve_auth_mount(pc, cand_node)
            if mount is None:
                continue
            if not cand_runner.get_telemetry().reachable:
                continue
            exported = cand_runner.export_auth_archive(mount.node_dir)
            if exported:
                src_node = cand_node
                archive = exported
                break

        if src_node is None or archive is None:
            return {"synced": [], "pending": [n.name for n in nodes], "auth_hash": None}

        auth_hash = hashlib.sha256(archive).hexdigest()[:16]
        self.db.set_provider_auth_state(provider_name, src_node.name, auth_hash)
        self.db.set_node_auth_sync(provider_name, src_node.name, auth_hash, pending_cleanup=False)

        synced: list[str] = [src_node.name]
        pending: list[str] = []
        for target_node in nodes:
            if target_node.name == src_node.name:
                continue
            target_runner = self.runners.get(target_node.name)
            target_mount = adapter.resolve_auth_mount(pc, target_node)
            if target_runner is None or target_mount is None:
                pending.append(target_node.name)
                continue
            if not target_runner.get_telemetry().reachable:
                pending.append(target_node.name)
                continue
            if target_runner.import_auth_archive(target_mount.node_dir, archive):
                self.db.set_node_auth_sync(provider_name, target_node.name, auth_hash, pending_cleanup=False)
                synced.append(target_node.name)
            else:
                pending.append(target_node.name)

        return {"synced": synced, "pending": pending, "auth_hash": auth_hash}

    def ensure_provider_auth_synced_for_node(
        self, provider_name: str, worker_node_name: str
    ) -> bool:
        """Before dispatching a Run, apply pending cleanup or auto-sync stale Provider Auth."""
        pc, adapter = self._resolve_provider_adapter_for_auth(provider_name)
        if pc is None or adapter is None:
            return False
        target_node = next((n for n in self.config.worker_nodes if n.name == worker_node_name), None)
        target_runner = self.runners.get(worker_node_name)
        if target_node is None or target_runner is None:
            return False
        target_mount = adapter.resolve_auth_mount(pc, target_node)
        if target_mount is None:
            return False

        node_sync = self.db.get_node_auth_sync(provider_name, worker_node_name)
        if node_sync is not None and node_sync[1]:
            if target_runner.remove_auth_dir(target_mount.node_dir):
                self.db.set_node_auth_sync(provider_name, worker_node_name, None, pending_cleanup=False)

        state = self.db.get_provider_auth_state(provider_name)
        if state is None:
            return True
        source_node_name, expected_hash = state
        if worker_node_name == source_node_name:
            return True
        current_sync = self.db.get_node_auth_sync(provider_name, worker_node_name)
        if current_sync is not None and current_sync[0] == expected_hash and not current_sync[1]:
            return True

        source_node = next((n for n in self.config.worker_nodes if n.name == source_node_name), None)
        source_runner = self.runners.get(source_node_name)
        if source_node is None or source_runner is None:
            return False
        source_mount = adapter.resolve_auth_mount(pc, source_node)
        if source_mount is None:
            return False
        archive = source_runner.export_auth_archive(source_mount.node_dir)
        if not archive:
            return False
        if target_runner.import_auth_archive(target_mount.node_dir, archive):
            self.db.set_node_auth_sync(provider_name, worker_node_name, expected_hash, pending_cleanup=False)
            return True
        return False

    def disconnect_provider_auth(self, provider_name: str) -> dict:
        """Remove Provider Auth on all online Worker Nodes, mark offline nodes for cleanup, and clear Quota Snapshot."""
        self.login_manager.close_session(provider_name)
        pc, adapter = self._resolve_provider_adapter_for_auth(provider_name)
        cleaned: list[str] = []
        pending_cleanup: list[str] = []
        if pc is not None and adapter is not None:
            for node in sorted(self.config.worker_nodes, key=lambda n: n.priority):
                runner = self.runners.get(node.name)
                mount = adapter.resolve_auth_mount(pc, node)
                if runner is None or mount is None:
                    self.db.set_node_auth_sync(provider_name, node.name, None, pending_cleanup=True)
                    pending_cleanup.append(node.name)
                    continue
                if runner.get_telemetry().reachable and runner.remove_auth_dir(mount.node_dir):
                    self.db.set_node_auth_sync(provider_name, node.name, None, pending_cleanup=False)
                    cleaned.append(node.name)
                else:
                    self.db.set_node_auth_sync(provider_name, node.name, None, pending_cleanup=True)
                    pending_cleanup.append(node.name)
        self.db.delete_provider_auth_state(provider_name)
        self.db.delete_quota_snapshot(provider_name)
        return {"cleaned": cleaned, "pending_cleanup": pending_cleanup}

    def get_provider_auth_status(self, provider_name: str) -> dict:
        """Check Provider Auth presence and Worker Node sync summary."""
        pc, adapter = self._resolve_provider_adapter_for_auth(provider_name)
        total_nodes = len(self.config.worker_nodes)
        if pc is None or adapter is None:
            return {
                "authenticated": False,
                "auth_dir": None,
                "worker_node": None,
                "synced_nodes": 0,
                "total_nodes": total_nodes,
                "pending_nodes": [],
            }
        node_config, runner = self._select_probe_node()
        mount = adapter.resolve_auth_mount(pc, node_config)
        authenticated = False
        if mount is not None and runner is not None:
            authenticated = runner.has_auth_dir(mount.node_dir)

        state = self.db.get_provider_auth_state(provider_name)
        node_sync_map = self.db.list_node_auth_sync(provider_name)
        synced_nodes = 0
        pending_nodes: list[str] = []
        if state is not None:
            _, expected_hash = state
            for nc in sorted(self.config.worker_nodes, key=lambda n: n.priority):
                entry = node_sync_map.get(nc.name)
                if entry is not None and entry[0] == expected_hash and not entry[1]:
                    synced_nodes += 1
                else:
                    pending_nodes.append(nc.name)
            if not authenticated and synced_nodes > 0:
                authenticated = True
        elif authenticated:
            synced_nodes = 1

        return {
            "authenticated": authenticated,
            "auth_dir": mount.node_dir if mount else None,
            "worker_node": node_config.name if node_config else None,
            "synced_nodes": synced_nodes,
            "total_nodes": total_nodes,
            "pending_nodes": pending_nodes,
        }

    def _select_probe_node(self) -> tuple[WorkerNodeConfig | None, Runner | None]:
        """Select highest-priority reachable Worker Node for running a quota probe."""
        fallback_node: WorkerNodeConfig | None = None
        for node in sorted(self.config.worker_nodes, key=lambda n: n.priority):
            if fallback_node is None:
                fallback_node = node
            runner = self.runners.get(node.name)
            if runner is None:
                continue
            try:
                telemetry = runner.get_telemetry()
            except Exception:
                continue
            if telemetry.reachable and telemetry.docker_ready:
                return node, runner
        return fallback_node, None

    def _prune_finished_futures(self) -> None:
        still_running: list[Future[Run | None]] = []
        for fut in self._inflight:
            if fut.done():
                try:
                    fut.result()
                except Exception as exc:
                    logger.exception("Background Run failed unexpectedly: %s", exc)
            else:
                still_running.append(fut)
        self._inflight = still_running

    def _collect_and_prepare(self) -> list[_PreparedRun]:
        """Gather active PR lifecycles and Frontier tickets across all repos fairly."""
        prepared: list[_PreparedRun] = []

        active_projects = self.get_effective_projects(enabled_only=True)

        # 1. Active PR lifecycles across all enabled Projects
        for project in active_projects:
            for lifecycle in self.db.get_active_pr_lifecycles(project.repo):
                item = self._prepare_pr_lifecycle(project, lifecycle)
                if item is not None:
                    prepared.append(item)

        # 2. Compute Frontier for every enabled Project and interleave round-robin for fairness
        per_repo_tickets: list[list[tuple[ProjectConfig, Ticket]]] = []
        for project in active_projects:
            try:
                frontier = compute_frontier(self.tracker, self.db, project.repo)
            except Exception as exc:
                logger.warning("Failed to poll Frontier for %s: %s", project.repo, exc)
                self.db.set_project_poll_error(project.repo, str(exc))
                continue
            self.db.set_project_poll_error(project.repo, None)
            logger.info("Frontier for %s: %d ticket(s)", project.repo, len(frontier))
            per_repo_tickets.append([(project, t) for t in frontier])

        for group in zip_longest(*per_repo_tickets):
            for entry in group:
                if entry is None:
                    continue
                project, ticket = entry
                item = self._prepare_implement(project, ticket)
                if item is not None:
                    prepared.append(item)

        return prepared

    # -- Initial implement Run ------------------------------------------------

    def _prepare_implement(self, project: ProjectConfig, ticket: Ticket) -> _PreparedRun | None:
        target = self._select_target(TaskType.IMPLEMENT, ticket)
        if target is None:
            return None

        run_id = str(uuid.uuid4())
        if not self.db.try_claim(ticket.repo, ticket.number, run_id):
            return None

        try:
            self.tracker.set_assignee(ticket.repo, ticket.number, self.tracker.assignee_name)
        except Exception as e:
            self.db.release_claim(ticket.repo, ticket.number)
            logger.warning("Failed to claim assignee on %s#%d: %s", ticket.repo, ticket.number, e)
            return None

        ctx = _RunContext(
            run_id=run_id,
            project=project,
            ticket=ticket,
            task=TaskType.IMPLEMENT,
            target=target,
            branch_name=f"orch/{ticket.number}-{_slugify(ticket.title)}",
            prompt=build_implement_prompt(ticket, check_commands=project.check_commands),
            timeout_seconds=self.config.implement_timeout_seconds,
            checkout_existing=False,
            summary_model=RunSummary,
            release_on_failure=True,
        )

        def on_success(result: RunnerResult) -> Run | None:
            assert isinstance(result.summary, RunSummary)
            if not target.runner.push_branch(result.repo_dir, result.branch):
                reason = target.runner.last_push_error
                err_msg = f"Failed to push branch {result.branch}" + (f": {reason[:300]}" if reason else "")
                failed = self._fail_run(run_id, ticket, err_msg, release_claim=True)
                on_failure(failed)
                return failed

            pr_number = self.tracker.create_draft_pr(
                project.repo,
                head=result.branch,
                title=result.summary.title,
                body=result.summary.body,
                closes_issue=ticket.number,
            )
            self._complete_run(run_id, result.branch, pr_number, result.summary.model_dump())
            self.db.upsert_pr_lifecycle(
                PrLifecycle(
                    repo=project.repo,
                    ticket_number=ticket.number,
                    pr_number=pr_number,
                    branch=result.branch,
                    implement_provider=target.provider.name,
                    tried_providers=[target.provider.name],
                    stage=PrStage.AWAITING_CI,
                )
            )
            logger.info("Run %s succeeded: Draft PR #%d for %s#%d", run_id[:8], pr_number, ticket.repo, ticket.number)
            return self.db.get_run(run_id)

        def on_failure(failed_run: Run | None) -> None:
            if (
                failed_run
                and failed_run.status == RunStatus.FAILED
                and not self.db.is_provider_cooling(target.provider.name)
                and self.db.count_failed_runs(ticket.repo, ticket.number, TaskType.IMPLEMENT)
                >= self.config.max_rework_cycles
            ):
                self._escalate_stalled_ticket(
                    project,
                    ticket,
                    f"Implement failed {self.config.max_rework_cycles} times. Last error:\n{failed_run.error}",
                )

        return self._reserve_and_wrap(ctx, on_success, on_failure=on_failure)

    # -- Post-Draft-PR lifecycle (CI -> Review -> Rework -> Ready / Human) ----

    def _prepare_pr_lifecycle(
        self, project: ProjectConfig, lifecycle: PrLifecycle
    ) -> _PreparedRun | None:
        if lifecycle.stage == PrStage.AWAITING_CI:
            ci = self.tracker.get_pr_ci_status(project.repo, lifecycle.pr_number)
            if ci.status == CiStatus.PENDING:
                return None
            if ci.status == CiStatus.FAILED:
                lifecycle.stage = PrStage.NEEDS_REWORK
                lifecycle.feedback = f"GitHub CI checks failed:\n{ci.details}"
            else:
                lifecycle.stage = PrStage.AWAITING_REVIEW
            self.db.upsert_pr_lifecycle(lifecycle)

        ticket = self.tracker.get_ticket(project.repo, lifecycle.ticket_number)
        if ticket is None:
            return None

        if lifecycle.stage == PrStage.AWAITING_REVIEW:
            return self._prepare_cold_review(project, ticket, lifecycle)
        if lifecycle.stage == PrStage.NEEDS_REWORK:
            return self._prepare_rework(project, ticket, lifecycle)
        return None

    def _prepare_cold_review(
        self, project: ProjectConfig, ticket: Ticket, lifecycle: PrLifecycle
    ) -> _PreparedRun | None:
        target = self._select_target(
            TaskType.REVIEW,
            ticket,
            exclude_providers=[lifecycle.implement_provider],
            allow_override=False,
        )
        if target is None:
            return None

        run_id = str(uuid.uuid4())
        ctx = _RunContext(
            run_id=run_id,
            project=project,
            ticket=ticket,
            task=TaskType.REVIEW,
            target=target,
            branch_name=lifecycle.branch,
            prompt=build_review_prompt(ticket),
            timeout_seconds=self.config.review_timeout_seconds,
            checkout_existing=True,
            summary_model=ReviewVerdict,
            pr_number=lifecycle.pr_number,
            attempt=lifecycle.rework_count + 1,
            release_on_failure=False,
        )

        def on_success(result: RunnerResult) -> Run | None:
            assert isinstance(result.summary, ReviewVerdict)
            verdict = result.summary
            review_comment = (
                "## Automated Code Review\n\n"
                f"### Standards\n{verdict.standards}\n\n"
                f"### Spec\n{verdict.spec}\n\n"
                f"**Verdict:** {'PASS' if verdict.passed else 'FAIL'} — {verdict.summary}"
            )
            self.tracker.add_pr_comment(project.repo, lifecycle.pr_number, review_comment)
            self._complete_run(run_id, lifecycle.branch, lifecycle.pr_number, verdict.model_dump())

            if verdict.passed:
                self.tracker.mark_pr_ready(project.repo, lifecycle.pr_number)
                lifecycle.stage = PrStage.COMPLETED
                self.db.upsert_pr_lifecycle(lifecycle)
                logger.info("PR #%d passed cold review; marked Ready for Review", lifecycle.pr_number)
            else:
                lifecycle.stage = PrStage.NEEDS_REWORK
                lifecycle.feedback = (
                    f"Standards:\n{verdict.standards}\n\nSpec:\n{verdict.spec}\n\nSummary: {verdict.summary}"
                )
                self.db.upsert_pr_lifecycle(lifecycle)
                logger.info("PR #%d failed cold review; queued for rework", lifecycle.pr_number)

            return self.db.get_run(run_id)

        def on_failure(failed_run: Run | None) -> None:
            if (
                failed_run
                and failed_run.status == RunStatus.FAILED
                and not self.db.is_provider_cooling(target.provider.name)
                and self.db.count_failed_runs(ticket.repo, ticket.number, TaskType.REVIEW)
                >= self.config.max_rework_cycles
            ):
                lifecycle.feedback = f"Cold review failed/timed out {self.config.max_rework_cycles} times: {failed_run.error}"
                self._escalate_to_human(project, ticket, lifecycle)

        return self._reserve_and_wrap(ctx, on_success, on_failure=on_failure)

    def _prepare_rework(
        self, project: ProjectConfig, ticket: Ticket, lifecycle: PrLifecycle
    ) -> _PreparedRun | None:
        if lifecycle.rework_count >= self.config.max_rework_cycles:
            self._escalate_to_human(project, ticket, lifecycle)
            return None

        target = self._select_target(
            TaskType.REWORK,
            ticket,
            exclude_providers=lifecycle.tried_providers,
        )
        if target is None:
            return None

        attempt = lifecycle.rework_count + 1
        run_id = str(uuid.uuid4())
        ctx = _RunContext(
            run_id=run_id,
            project=project,
            ticket=ticket,
            task=TaskType.REWORK,
            target=target,
            branch_name=lifecycle.branch,
            prompt=build_rework_prompt(
                ticket,
                feedback=lifecycle.feedback,
                attempt=attempt,
                check_commands=project.check_commands,
            ),
            timeout_seconds=self.config.implement_timeout_seconds,
            checkout_existing=True,
            summary_model=RunSummary,
            pr_number=lifecycle.pr_number,
            attempt=attempt,
            release_on_failure=False,
            escalate_model=True,
        )

        def on_success(result: RunnerResult) -> Run | None:
            assert isinstance(result.summary, RunSummary)
            if not target.runner.push_branch(result.repo_dir, lifecycle.branch):
                reason = target.runner.last_push_error
                err_msg = f"Failed to push rework branch {lifecycle.branch}" + (
                    f": {reason[:300]}" if reason else ""
                )
                self._record_rework_attempt(project, ticket, lifecycle, attempt, target.provider.name, PrStage.NEEDS_REWORK)
                return self._fail_run(run_id, ticket, err_msg, release_claim=False)

            self._complete_run(run_id, lifecycle.branch, lifecycle.pr_number, result.summary.model_dump())
            self._record_rework_attempt(project, ticket, lifecycle, attempt, target.provider.name, PrStage.AWAITING_CI)
            return self.db.get_run(run_id)

        def on_failure(run: Run | None) -> None:
            if run and run.status == RunStatus.FAILED and not self.db.is_provider_cooling(target.provider.name):
                self._record_rework_attempt(project, ticket, lifecycle, attempt, target.provider.name, PrStage.NEEDS_REWORK)

        return self._reserve_and_wrap(ctx, on_success, on_failure=on_failure)

    def _record_rework_attempt(
        self,
        project: ProjectConfig,
        ticket: Ticket,
        lifecycle: PrLifecycle,
        attempt: int,
        provider_name: str,
        next_stage: PrStage,
    ) -> None:
        lifecycle.rework_count = attempt
        if provider_name not in lifecycle.tried_providers:
            lifecycle.tried_providers.append(provider_name)
        if next_stage == PrStage.NEEDS_REWORK and lifecycle.rework_count >= self.config.max_rework_cycles:
            self._escalate_to_human(project, ticket, lifecycle)
            return
        lifecycle.stage = next_stage
        self.db.upsert_pr_lifecycle(lifecycle)

    def _escalate_to_human(
        self, project: ProjectConfig, ticket: Ticket, lifecycle: PrLifecycle
    ) -> None:
        lifecycle.stage = PrStage.READY_FOR_HUMAN
        self.db.upsert_pr_lifecycle(lifecycle)
        self._escalate_stalled_ticket(
            project,
            ticket,
            (
                f"LocalOrchestra stopped after {lifecycle.rework_count} rework cycle(s) on PR #{lifecycle.pr_number} "
                f"and moved this ticket to `ready-for-human`.\n\nLast feedback:\n{lifecycle.feedback}"
            ),
        )

    def _escalate_stalled_ticket(
        self, project: ProjectConfig, ticket: Ticket, reason: str
    ) -> None:
        self.db.record_escalated_ticket(project.repo, ticket.number, ticket.title, reason)
        self.tracker.swap_label(
            project.repo,
            ticket.number,
            TicketState.READY_FOR_AGENT,
            TicketState.READY_FOR_HUMAN,
        )
        self.tracker.add_comment(project.repo, ticket.number, reason)
        self._release_ticket(ticket)
        logger.warning("Ticket %s#%d moved to ready-for-human", project.repo, ticket.number)

    # -- Shared Run reservation, execution & target selection -----------------

    def _reserve_and_wrap(
        self,
        ctx: _RunContext,
        on_success: Callable[[RunnerResult], Run | None],
        *,
        on_failure: Callable[[Run | None], None] | None = None,
    ) -> _PreparedRun:
        run = Run(
            id=ctx.run_id,
            repo=ctx.ticket.repo,
            ticket_number=ctx.ticket.number,
            task=ctx.task,
            provider=ctx.target.provider.name,
            worker_node=ctx.target.worker_node_config.name,
            branch=ctx.branch_name,
            pr_number=ctx.pr_number,
            attempt=ctx.attempt,
        )
        self.db.insert_run(run)
        self.db.update_run_status(ctx.run_id, RunStatus.RUNNING)

        def execute() -> Run | None:
            result: RunnerResult | None = None
            try:
                result, failed_run = self._execute_reserved_run(ctx)
                if result is None:
                    if on_failure and (failed_run is None or failed_run.status != RunStatus.ABORTED):
                        on_failure(failed_run)
                    return failed_run
                return on_success(result)
            except Exception as exc:
                logger.exception("Unexpected error in Run %s: %s", ctx.run_id[:8], exc)
                failed = self._fail_run(
                    ctx.run_id,
                    ctx.ticket,
                    f"Unhandled runner exception: {exc}",
                    release_claim=ctx.release_on_failure,
                )
                if on_failure:
                    on_failure(failed)
                return failed
            finally:
                if result and result.workdir:
                    ctx.target.runner.cleanup_workdir(result.workdir)
                self.refresh_provider_quota_async(ctx.target.provider.name)

        return _PreparedRun(run_id=ctx.run_id, execute=execute)

    def _execute_reserved_run(
        self, ctx: _RunContext
    ) -> tuple[RunnerResult | None, Run | None]:
        docker_image = ctx.project.docker_image or self.config.universal_docker_image
        self.ensure_provider_auth_synced_for_node(
            ctx.target.provider.name, ctx.target.worker_node_config.name
        )
        session_mount = ctx.target.provider.resolve_session_mount(
            ctx.target.provider_config,
            ctx.target.worker_node_config,
            runner=ctx.target.runner,
        )
        model_override = ctx.target.provider_config.rework_model if ctx.escalate_model else None
        effort_override = ctx.target.provider_config.rework_effort if ctx.escalate_model else None

        logger.info(
            "Dispatching %s Run %s for %s#%d on %s via %s",
            ctx.task.value, ctx.run_id[:8], ctx.ticket.repo, ctx.ticket.number,
            ctx.target.worker_node_config.name, ctx.target.provider.name,
        )
        self._append_run_log_event(
            ctx.run_id,
            {
                "event": "run_started",
                "run_id": ctx.run_id,
                "repo": ctx.ticket.repo,
                "ticket": ctx.ticket.number,
                "task": ctx.task.value,
                "provider": ctx.target.provider.name,
                "worker_node": ctx.target.worker_node_config.name,
            },
        )

        result = ctx.target.runner.execute(
            run_id=ctx.run_id,
            project=ctx.project,
            branch_name=ctx.branch_name,
            prompt=ctx.prompt,
            provider_cmd=ctx.target.provider.build_container_command(
                "/run/prompt.txt",
                model_override=model_override,
                effort_override=effort_override,
            ),
            provider_env=ctx.target.provider.build_env(ctx.target.worker_node_config),
            docker_image=docker_image,
            timeout_seconds=ctx.timeout_seconds,
            session_mount=session_mount,
            checkout_existing=ctx.checkout_existing,
            summary_model=ctx.summary_model,
        )
        self._write_run_log(ctx.run_id, result)

        current_run = self.db.get_run(ctx.run_id)
        if current_run is not None and current_run.status == RunStatus.ABORTED:
            if result.workdir:
                ctx.target.runner.cleanup_workdir(result.workdir)
            return None, current_run

        if not result.success or result.summary is None:
            try:
                parsed = ctx.target.provider.parse_result(
                    result.returncode,
                    result.stdout,
                    result.stderr,
                    missing_summary=result.summary is None,
                )
                if parsed.rate_limited:
                    until = parsed.reset_at or (
                        datetime.now(UTC)
                        + timedelta(seconds=ctx.target.provider_config.cooldown_seconds)
                    )
                    self.db.set_cooldown(ctx.target.provider.name, until, parsed.error or "rate limited")
                    logger.warning(
                        "Provider %s rate-limited; cooling down until %s",
                        ctx.target.provider.name, until.isoformat(),
                    )
                failed_run = self._fail_run(
                    ctx.run_id,
                    ctx.ticket,
                    result.error or parsed.error,
                    release_claim=ctx.release_on_failure,
                )
                return None, failed_run
            finally:
                if result.workdir:
                    ctx.target.runner.cleanup_workdir(result.workdir)

        return result, self.db.get_run(ctx.run_id)

    def _append_run_log_event(self, run_id: str, payload: dict) -> None:
        if not self.config.log_dir:
            return
        try:
            log_path = Path(self.config.log_dir) / f"{run_id}.log"
            log_path.parent.mkdir(parents=True, exist_ok=True)
            line = json.dumps({"ts": datetime.now(UTC).isoformat(), **payload})
            with log_path.open("a", encoding="utf-8") as fh:
                fh.write(line + "\n")
        except OSError as exc:
            logger.warning("Could not write Run log for %s: %s", run_id[:8], exc)

    def _write_run_log(self, run_id: str, result: RunnerResult) -> None:
        self._append_run_log_event(
            run_id,
            {
                "event": "run_finished",
                "returncode": result.returncode,
                "success": result.success,
                "error": result.error or None,
                "stdout": result.stdout or None,
                "stderr": result.stderr or None,
            },
        )

    def _complete_run(
        self, run_id: str, branch: str, pr_number: int, summary_artifact: dict
    ) -> None:
        self.db.update_run_status(
            run_id,
            RunStatus.SUCCEEDED,
            branch=branch,
            pr_number=pr_number,
            summary_artifact=summary_artifact,
        )

    def _fail_run(
        self, run_id: str, ticket: Ticket, error: str, *, release_claim: bool
    ) -> Run | None:
        self.db.update_run_status(run_id, RunStatus.FAILED, error=error)
        if release_claim:
            self._release_ticket(ticket)
        logger.error("Run %s failed: %s", run_id[:8], error)
        return self.db.get_run(run_id)

    def _select_target(
        self,
        task: TaskType,
        ticket: Ticket,
        *,
        exclude_providers: list[str] | None = None,
        allow_override: bool = True,
    ) -> _ExecutionTarget | None:
        if self.db.count_all_active_runs() >= self.config.max_concurrent_runs:
            logger.info("Global max_concurrent_runs (%d) reached", self.config.max_concurrent_runs)
            return None

        provider, provider_config = self.select_provider(
            task,
            ticket,
            exclude_providers=exclude_providers,
            allow_override=allow_override,
        )
        if provider is None or provider_config is None:
            logger.warning("No available Provider for %s on %s#%d", task.value, ticket.repo, ticket.number)
            return None

        worker_node_config, runner = self._select_worker_node()
        if worker_node_config is None or runner is None:
            logger.warning("No available Worker Node for %s#%d", ticket.repo, ticket.number)
            return None

        return _ExecutionTarget(
            provider=provider,
            provider_config=provider_config,
            worker_node_config=worker_node_config,
            runner=runner,
        )

    def select_provider(
        self,
        task: TaskType,
        ticket: Ticket,
        *,
        exclude_providers: list[str] | None = None,
        allow_override: bool = True,
    ) -> tuple[ProviderAdapter | None, ProviderConfig | None]:
        """Select an eligible Provider, honoring overrides and progressive exclusion."""
        effective_configs = self.get_effective_provider_configs()
        config_by_name = {pc.name: pc for pc in effective_configs}
        forced = _extract_provider_override(ticket) if allow_override else None
        if forced is not None:
            return self._check_provider_eligible(forced, config_by_name)

        ranked_names = self.config.task_preferences.get(task) or [
            pc.name for pc in effective_configs
        ]
        excluded = set(exclude_providers or ())

        if excluded:
            for name in ranked_names:
                if name in excluded:
                    continue
                adapter, pc = self._check_provider_eligible(name, config_by_name)
                if adapter is not None:
                    return adapter, pc

        for name in reversed(exclude_providers or ()):
            if name in ranked_names:
                adapter, pc = self._check_provider_eligible(name, config_by_name)
                if adapter is not None:
                    return adapter, pc

        for name in ranked_names:
            adapter, pc = self._check_provider_eligible(name, config_by_name)
            if adapter is not None:
                return adapter, pc
        return None, None

    def _check_provider_eligible(
        self, name: str, config_by_name: dict[str, ProviderConfig]
    ) -> tuple[ProviderAdapter | None, ProviderConfig | None]:
        pc = config_by_name.get(name)
        adapter = self.providers.get(name)
        if pc is None or adapter is None or not pc.enabled:
            return None, None
        if self.db.is_provider_cooling(name):
            return None, None
        if self.db.count_active_runs_for_provider(name) >= pc.max_concurrent:
            return None, None
        return adapter, pc

    def _select_worker_node(self) -> tuple[WorkerNodeConfig | None, Runner | None]:
        for node in sorted(self.config.worker_nodes, key=lambda n: n.priority):
            if self.db.count_active_runs_on_node(node.name) >= node.max_concurrent:
                continue
            runner = self.runners.get(node.name)
            if runner is None:
                continue
            telemetry = runner.get_telemetry()
            if not node.can_accept(telemetry):
                logger.info("Worker Node %s skipped by telemetry gate (%s)", node.name, telemetry)
                continue
            return node, runner
        return None, None

    def _release_ticket(self, ticket: Ticket) -> None:
        self._release_ticket_claim(ticket.repo, ticket.number)

    def _release_ticket_claim(self, repo: str, ticket_number: int) -> None:
        self.db.release_claim(repo, ticket_number)
        try:
            self.tracker.remove_assignee(repo, ticket_number, self.tracker.assignee_name)
        except Exception as exc:
            logger.warning("Failed to clear assignee on %s#%d: %s", repo, ticket_number, exc)


def _extract_provider_override(ticket: Ticket) -> str | None:
    for label in ticket.labels:
        if label.startswith("provider:"):
            return label.split(":", 1)[1].strip() or None
    return None


def _slugify(text: str, max_len: int = 40) -> str:
    slug = text.lower()
    slug = "".join(c if c.isalnum() or c == "-" else "-" for c in slug)
    slug = "-".join(part for part in slug.split("-") if part)
    return slug[:max_len].rstrip("-")


def _normalize_repo_name(repo: str) -> str:
    clean = repo.strip().strip("/")
    parts = clean.split("/")
    if len(parts) != 2 or not parts[0] or not parts[1] or any(any(ch.isspace() for ch in p) for p in parts):
        raise ValueError("Project repo must be in 'owner/repo' format")
    return f"{parts[0]}/{parts[1]}"


def _clean_optional(value: str | None) -> str | None:
    if value is None:
        return None
    stripped = value.strip()
    return stripped or None
