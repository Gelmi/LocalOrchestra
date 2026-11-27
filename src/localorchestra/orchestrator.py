"""Orchestrator: polls Frontier, schedules concurrent Runs, and drives PR lifecycles."""

from __future__ import annotations

import logging
import uuid
from concurrent.futures import Future, ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Callable

from localorchestra.config import OrchestratorConfig, ProjectConfig, ProviderConfig, WorkerNodeConfig
from localorchestra.db import Database
from localorchestra.frontier import compute_frontier
from localorchestra.models import (
    CiStatus,
    PrLifecycle,
    PrStage,
    ReviewVerdict,
    Run,
    RunStatus,
    RunSummary,
    TaskType,
    Ticket,
    TicketState,
)
from localorchestra.prompts import build_implement_prompt, build_review_prompt, build_rework_prompt
from localorchestra.provider import ProviderAdapter
from localorchestra.runner import Runner, RunnerResult
from localorchestra.tracker import TicketTracker

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class _ExecutionTarget:
    """Bundled Provider and Worker Node chosen for one Run."""

    provider: ProviderAdapter
    provider_config: ProviderConfig
    worker_node_config: WorkerNodeConfig
    runner: Runner


@dataclass(frozen=True)
class _PreparedRun:
    """Reserved Run slot ready to execute concurrently in a thread pool."""

    run_id: str
    fn: Callable[[], Run | None]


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

    def tick(self) -> list[Run]:
        """Execute one polling cycle, dispatching eligible Runs concurrently up to slot caps."""
        prepared: list[_PreparedRun] = []

        # Phase 1: Prepare & reserve slots atomically (claims, Run rows as RUNNING)
        for project in self.config.projects:
            for lifecycle in self.db.get_active_pr_lifecycles(project.repo):
                job = self._prepare_pr_lifecycle(project, lifecycle)
                if job is not None:
                    prepared.append(job)

            frontier = compute_frontier(self.tracker, self.db, project.repo)
            logger.info("Frontier for %s: %d ticket(s)", project.repo, len(frontier))

            for ticket in frontier:
                job = self._prepare_implement(project, ticket)
                if job is not None:
                    prepared.append(job)

        if not prepared:
            return []

        if len(prepared) == 1:
            single = prepared[0].fn()
            return [single] if single else []

        # Phase 2: Execute prepared Runs concurrently
        completed: dict[str, Run] = {}
        max_workers = max(1, min(len(prepared), self.config.max_concurrent_runs))
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            futures: dict[Future[Run | None], str] = {
                pool.submit(job.fn): job.run_id for job in prepared
            }
            for fut in as_completed(futures):
                run = fut.result()
                if run is not None:
                    completed[futures[fut]] = run

        return [completed[job.run_id] for job in prepared if job.run_id in completed]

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

        branch_name = f"orch/{ticket.number}-{_slugify(ticket.title)}"
        self._reserve_run(
            run_id=run_id,
            ticket=ticket,
            task=TaskType.IMPLEMENT,
            target=target,
            branch_name=branch_name,
        )

        def execute_job() -> Run | None:
            prompt = build_implement_prompt(ticket, check_commands=project.check_commands)
            result, run = self._execute_reserved_run(
                run_id=run_id,
                project=project,
                ticket=ticket,
                task=TaskType.IMPLEMENT,
                target=target,
                branch_name=branch_name,
                prompt=prompt,
                timeout_seconds=self.config.implement_timeout_seconds,
                checkout_existing=False,
                summary_model=RunSummary,
                release_on_failure=True,
            )
            if result is None or run is None:
                return run

            assert isinstance(result.summary, RunSummary)
            if not target.runner.push_branch(result.repo_dir, result.branch):
                return self._fail_run(run_id, ticket, f"Failed to push branch {result.branch}", release_claim=True)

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

        return _PreparedRun(run_id=run_id, fn=execute_job)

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
        attempt = lifecycle.rework_count + 1
        self._reserve_run(
            run_id=run_id,
            ticket=ticket,
            task=TaskType.REVIEW,
            target=target,
            branch_name=lifecycle.branch,
            pr_number=lifecycle.pr_number,
            attempt=attempt,
        )

        def execute_job() -> Run | None:
            result, run = self._execute_reserved_run(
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
                release_on_failure=False,
            )
            if result is None or run is None:
                return run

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

        return _PreparedRun(run_id=run_id, fn=execute_job)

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
        self._reserve_run(
            run_id=run_id,
            ticket=ticket,
            task=TaskType.REWORK,
            target=target,
            branch_name=lifecycle.branch,
            pr_number=lifecycle.pr_number,
            attempt=attempt,
        )

        def execute_job() -> Run | None:
            prompt = build_rework_prompt(
                ticket,
                feedback=lifecycle.feedback,
                attempt=attempt,
                check_commands=project.check_commands,
            )
            result, run = self._execute_reserved_run(
                run_id=run_id,
                project=project,
                ticket=ticket,
                task=TaskType.REWORK,
                target=target,
                branch_name=lifecycle.branch,
                prompt=prompt,
                timeout_seconds=self.config.implement_timeout_seconds,
                checkout_existing=True,
                summary_model=RunSummary,
                release_on_failure=False,
                escalate_model=True,
            )
            if result is None or run is None:
                if run and run.status == RunStatus.FAILED and not self.db.is_provider_cooling(target.provider.name):
                    self._record_rework_attempt(project, ticket, lifecycle, attempt, target.provider.name, PrStage.NEEDS_REWORK)
                return run

            assert isinstance(result.summary, RunSummary)
            if not target.runner.push_branch(result.repo_dir, lifecycle.branch):
                self._record_rework_attempt(project, ticket, lifecycle, attempt, target.provider.name, PrStage.NEEDS_REWORK)
                return self._fail_run(
                    run_id, ticket, f"Failed to push rework branch {lifecycle.branch}", release_claim=False
                )

            self._complete_run(run_id, lifecycle.branch, lifecycle.pr_number, result.summary.model_dump())
            self._record_rework_attempt(project, ticket, lifecycle, attempt, target.provider.name, PrStage.AWAITING_CI)
            return self.db.get_run(run_id)

        return _PreparedRun(run_id=run_id, fn=execute_job)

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
        self.tracker.swap_label(
            project.repo,
            ticket.number,
            TicketState.READY_FOR_AGENT,
            TicketState.READY_FOR_HUMAN,
        )
        self.tracker.add_comment(
            project.repo,
            ticket.number,
            (
                f"LocalOrchestra stopped after {lifecycle.rework_count} rework cycle(s) on PR #{lifecycle.pr_number} "
                f"and moved this ticket to `ready-for-human`.\n\nLast feedback:\n{lifecycle.feedback}"
            ),
        )
        self._release_ticket(ticket)
        logger.warning(
            "Ticket %s#%d escalated to ready-for-human after %d rework cycles",
            project.repo, ticket.number, lifecycle.rework_count,
        )

    # -- Shared Run reservation, execution & target selection -----------------

    def _reserve_run(
        self,
        *,
        run_id: str,
        ticket: Ticket,
        task: TaskType,
        target: _ExecutionTarget,
        branch_name: str,
        pr_number: int | None = None,
        attempt: int = 1,
    ) -> None:
        run = Run(
            id=run_id,
            repo=ticket.repo,
            ticket_number=ticket.number,
            task=task,
            provider=target.provider.name,
            worker_node=target.worker_node_config.name,
            branch=branch_name,
            pr_number=pr_number,
            attempt=attempt,
        )
        self.db.insert_run(run)
        self.db.update_run_status(run_id, RunStatus.RUNNING)

    def _execute_reserved_run(
        self,
        *,
        run_id: str,
        project: ProjectConfig,
        ticket: Ticket,
        task: TaskType,
        target: _ExecutionTarget,
        branch_name: str,
        prompt: str,
        timeout_seconds: int,
        checkout_existing: bool,
        summary_model: type[RunSummary] | type[ReviewVerdict],
        release_on_failure: bool = True,
        escalate_model: bool = False,
    ) -> tuple[RunnerResult | None, Run | None]:
        docker_image = project.docker_image or self.config.universal_docker_image
        session_mount = target.provider.resolve_session_mount(
            target.provider_config, target.worker_node_config
        )
        model_override = target.provider_config.rework_model if escalate_model else None
        effort_override = target.provider_config.rework_effort if escalate_model else None

        logger.info(
            "Dispatching %s Run %s for %s#%d on %s via %s",
            task.value, run_id[:8], ticket.repo, ticket.number,
            target.worker_node_config.name, target.provider.name,
        )

        result = target.runner.execute(
            run_id=run_id,
            project=project,
            branch_name=branch_name,
            prompt=prompt,
            provider_cmd=target.provider.build_container_command(
                "/run/prompt.txt",
                model_override=model_override,
                effort_override=effort_override,
            ),
            provider_env=target.provider.build_env(target.worker_node_config),
            docker_image=docker_image,
            timeout_seconds=timeout_seconds,
            session_mount=session_mount,
            checkout_existing=checkout_existing,
            summary_model=summary_model,
        )

        try:
            if not result.success or result.summary is None:
                parsed = target.provider.parse_result(
                    result.returncode,
                    result.stdout,
                    result.stderr,
                    missing_summary=result.summary is None,
                )
                if parsed.rate_limited:
                    until = parsed.reset_at or (
                        datetime.now(timezone.utc)
                        + timedelta(seconds=target.provider_config.cooldown_seconds)
                    )
                    self.db.set_cooldown(target.provider.name, until, parsed.error or "rate limited")
                    logger.warning(
                        "Provider %s rate-limited; cooling down until %s",
                        target.provider.name, until.isoformat(),
                    )
                failed_run = self._fail_run(
                    run_id,
                    ticket,
                    result.error or parsed.error,
                    release_claim=release_on_failure,
                )
                return None, failed_run
            return result, self.db.get_run(run_id)
        finally:
            if result.workdir:
                target.runner.cleanup_workdir(result.workdir)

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
        config_by_name = {pc.name: pc for pc in self.config.providers}
        forced = _extract_provider_override(ticket) if allow_override else None
        if forced is not None:
            return self._check_provider_eligible(forced, config_by_name)

        ranked_names = self.config.task_preferences.get(task) or [
            pc.name for pc in self.config.providers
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
        for node in self.config.worker_nodes:
            if self.db.count_active_runs_on_node(node.name) >= node.max_concurrent:
                continue
            runner = self.runners.get(node.name)
            if runner:
                return node, runner
        return None, None

    def _release_ticket(self, ticket: Ticket) -> None:
        self.db.release_claim(ticket.repo, ticket.number)
        try:
            self.tracker.remove_assignee(ticket.repo, ticket.number, self.tracker.assignee_name)
        except Exception:
            pass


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
