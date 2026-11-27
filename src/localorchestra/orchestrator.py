"""Orchestrator: polls Frontier, routes Runs, and drives the PR review/rework lifecycle."""

from __future__ import annotations

import logging
import uuid
from datetime import datetime, timedelta, timezone

from localorchestra.config import OrchestratorConfig, ProjectConfig, ProviderConfig, WorkerNodeConfig
from localorchestra.db import Database
from localorchestra.frontier import compute_frontier
from localorchestra.models import (
    CiStatus,
    PrWorkflow,
    PrWorkflowState,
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
        """Execute one polling cycle: advance active PR workflows, then dispatch Frontier."""
        created_runs: list[Run] = []

        for project in self.config.projects:
            for wf in self.db.get_active_pr_workflows(project.repo):
                run = self._advance_pr_workflow(project, wf)
                if run:
                    created_runs.append(run)

            frontier = compute_frontier(self.tracker, self.db, project.repo)
            logger.info("Frontier for %s: %d ticket(s)", project.repo, len(frontier))

            for ticket in frontier:
                run = self._dispatch_implement(project, ticket)
                if run:
                    created_runs.append(run)

        return created_runs

    # -- Initial implement Run ------------------------------------------------

    def _dispatch_implement(self, project: ProjectConfig, ticket: Ticket) -> Run | None:
        run_id = str(uuid.uuid4())
        provider, provider_config = self.select_provider(TaskType.IMPLEMENT, ticket)
        if provider is None or provider_config is None:
            logger.warning("No available Provider for %s#%d", ticket.repo, ticket.number)
            return None

        worker_node_config, runner = self._select_worker_node()
        if worker_node_config is None or runner is None:
            logger.warning("No available Worker Node")
            return None

        if not self.db.try_claim(ticket.repo, ticket.number, run_id):
            return None

        try:
            self.tracker.set_assignee(ticket.repo, ticket.number, self.tracker.assignee_name)
        except Exception as e:
            self.db.release_claim(ticket.repo, ticket.number)
            logger.warning("Failed to claim assignee on %s#%d: %s", ticket.repo, ticket.number, e)
            return None

        branch_name = f"orch/{ticket.number}-{_slugify(ticket.title)}"
        prompt = build_implement_prompt(ticket, check_commands=project.check_commands)
        result, run = self._execute_run(
            run_id=run_id,
            project=project,
            ticket=ticket,
            task=TaskType.IMPLEMENT,
            provider=provider,
            provider_config=provider_config,
            worker_node_config=worker_node_config,
            runner=runner,
            branch_name=branch_name,
            prompt=prompt,
            timeout_seconds=self.config.implement_timeout_seconds,
            checkout_existing=False,
            summary_model=RunSummary,
        )
        if result is None or run is None:
            return run

        assert isinstance(result.summary, RunSummary)
        if not runner.push_branch(result.repo_dir, result.branch):
            return self._fail_run(run_id, ticket, f"Failed to push branch {result.branch}", release_claim=True)

        pr_number = self.tracker.create_draft_pr(
            project.repo,
            head=result.branch,
            title=result.summary.title,
            body=result.summary.body,
            closes_issue=ticket.number,
        )
        self.db.update_run_status(
            run_id,
            RunStatus.SUCCEEDED,
            branch=result.branch,
            pr_number=pr_number,
            summary_artifact=result.summary.model_dump(),
        )
        self.db.upsert_pr_workflow(
            PrWorkflow(
                repo=project.repo,
                ticket_number=ticket.number,
                pr_number=pr_number,
                branch=result.branch,
                implement_provider=provider.name,
                last_provider=provider.name,
                state=PrWorkflowState.AWAITING_CI,
            )
        )
        logger.info("Run %s succeeded: Draft PR #%d for %s#%d", run_id[:8], pr_number, ticket.repo, ticket.number)
        return self.db.get_run(run_id)

    # -- Post-Draft-PR lifecycle (CI -> Review -> Rework -> Ready / Human) ----

    def _advance_pr_workflow(self, project: ProjectConfig, wf: PrWorkflow) -> Run | None:
        if wf.state == PrWorkflowState.AWAITING_CI:
            ci = self.tracker.get_pr_ci_status(project.repo, wf.pr_number)
            if ci.status == CiStatus.PENDING:
                return None
            if ci.status == CiStatus.FAILED:
                wf.state = PrWorkflowState.NEEDS_REWORK
                wf.feedback = f"GitHub CI checks failed:\n{ci.details}"
                self.db.upsert_pr_workflow(wf)
            else:
                wf.state = PrWorkflowState.AWAITING_REVIEW
                self.db.upsert_pr_workflow(wf)

        ticket = self.tracker.get_ticket(project.repo, wf.ticket_number)
        if ticket is None:
            return None

        if wf.state == PrWorkflowState.AWAITING_REVIEW:
            return self._run_cold_review(project, ticket, wf)
        if wf.state == PrWorkflowState.NEEDS_REWORK:
            return self._run_rework(project, ticket, wf)
        return None

    def _run_cold_review(
        self, project: ProjectConfig, ticket: Ticket, wf: PrWorkflow
    ) -> Run | None:
        provider, provider_config = self.select_provider(
            TaskType.REVIEW, ticket, exclude_provider=wf.implement_provider
        )
        if provider is None or provider_config is None:
            logger.warning("No available Provider for cold review on %s#%d", ticket.repo, ticket.number)
            return None

        worker_node_config, runner = self._select_worker_node()
        if worker_node_config is None or runner is None:
            return None

        run_id = str(uuid.uuid4())
        prompt = build_review_prompt(ticket)
        result, run = self._execute_run(
            run_id=run_id,
            project=project,
            ticket=ticket,
            task=TaskType.REVIEW,
            provider=provider,
            provider_config=provider_config,
            worker_node_config=worker_node_config,
            runner=runner,
            branch_name=wf.branch,
            prompt=prompt,
            timeout_seconds=self.config.review_timeout_seconds,
            checkout_existing=True,
            summary_model=ReviewVerdict,
            pr_number=wf.pr_number,
            attempt=wf.rework_count + 1,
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
        self.tracker.add_pr_comment(project.repo, wf.pr_number, review_comment)
        self.db.update_run_status(
            run_id,
            RunStatus.SUCCEEDED,
            branch=wf.branch,
            pr_number=wf.pr_number,
            summary_artifact=verdict.model_dump(),
        )

        if verdict.passed:
            self.tracker.mark_pr_ready(project.repo, wf.pr_number)
            wf.state = PrWorkflowState.COMPLETED
            wf.last_provider = provider.name
            self.db.upsert_pr_workflow(wf)
            logger.info("PR #%d passed cold review; marked Ready for Review", wf.pr_number)
        else:
            wf.state = PrWorkflowState.NEEDS_REWORK
            wf.last_provider = provider.name
            wf.feedback = review_comment
            self.db.upsert_pr_workflow(wf)
            logger.info("PR #%d failed cold review; queued for rework", wf.pr_number)

        return self.db.get_run(run_id)

    def _run_rework(
        self, project: ProjectConfig, ticket: Ticket, wf: PrWorkflow
    ) -> Run | None:
        if wf.rework_count >= self.config.max_rework_cycles:
            self._escalate_to_human(project, ticket, wf)
            return None

        # Escalate by preferring a different Provider than the one that ran last when available
        provider, provider_config = self.select_provider(
            TaskType.REWORK, ticket, exclude_provider=wf.last_provider
        )
        if provider is None or provider_config is None:
            logger.warning("No available Provider for rework on %s#%d", ticket.repo, ticket.number)
            return None

        worker_node_config, runner = self._select_worker_node()
        if worker_node_config is None or runner is None:
            return None

        attempt = wf.rework_count + 1
        run_id = str(uuid.uuid4())
        prompt = build_rework_prompt(
            ticket,
            feedback=wf.feedback,
            attempt=attempt,
            check_commands=project.check_commands,
        )
        result, run = self._execute_run(
            run_id=run_id,
            project=project,
            ticket=ticket,
            task=TaskType.REWORK,
            provider=provider,
            provider_config=provider_config,
            worker_node_config=worker_node_config,
            runner=runner,
            branch_name=wf.branch,
            prompt=prompt,
            timeout_seconds=self.config.implement_timeout_seconds,
            checkout_existing=True,
            summary_model=RunSummary,
            pr_number=wf.pr_number,
            attempt=attempt,
            release_on_failure=False,
        )
        if result is None or run is None:
            # Non-rate-limit rework execution failure counts as a failed rework attempt
            if run and run.status == RunStatus.FAILED and not self.db.is_provider_cooling(provider.name):
                wf.rework_count = attempt
                wf.last_provider = provider.name
                if wf.rework_count >= self.config.max_rework_cycles:
                    self._escalate_to_human(project, ticket, wf)
                else:
                    self.db.upsert_pr_workflow(wf)
            return run

        assert isinstance(result.summary, RunSummary)
        if not runner.push_branch(result.repo_dir, wf.branch):
            wf.rework_count = attempt
            self.db.upsert_pr_workflow(wf)
            return self._fail_run(
                run_id, ticket, f"Failed to push rework branch {wf.branch}", release_claim=False
            )

        self.db.update_run_status(
            run_id,
            RunStatus.SUCCEEDED,
            branch=wf.branch,
            pr_number=wf.pr_number,
            summary_artifact=result.summary.model_dump(),
        )
        wf.rework_count = attempt
        wf.last_provider = provider.name
        wf.state = PrWorkflowState.AWAITING_CI
        self.db.upsert_pr_workflow(wf)
        return self.db.get_run(run_id)

    def _escalate_to_human(
        self, project: ProjectConfig, ticket: Ticket, wf: PrWorkflow
    ) -> None:
        wf.state = PrWorkflowState.READY_FOR_HUMAN
        self.db.upsert_pr_workflow(wf)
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
                f"LocalOrchestra stopped after {wf.rework_count} rework cycle(s) on PR #{wf.pr_number} "
                f"and moved this ticket to `ready-for-human`.\n\nLast feedback:\n{wf.feedback}"
            ),
        )
        self._release_ticket(ticket)
        logger.warning(
            "Ticket %s#%d escalated to ready-for-human after %d rework cycles",
            project.repo, ticket.number, wf.rework_count,
        )

    # -- Shared Run execution & Provider/Node selection -----------------------

    def _execute_run(
        self,
        *,
        run_id: str,
        project: ProjectConfig,
        ticket: Ticket,
        task: TaskType,
        provider: ProviderAdapter,
        provider_config: ProviderConfig,
        worker_node_config: WorkerNodeConfig,
        runner: Runner,
        branch_name: str,
        prompt: str,
        timeout_seconds: int,
        checkout_existing: bool,
        summary_model: type[RunSummary] | type[ReviewVerdict],
        pr_number: int | None = None,
        attempt: int = 1,
        release_on_failure: bool = True,
    ) -> tuple[RunnerResult | None, Run | None]:
        run = Run(
            id=run_id,
            repo=ticket.repo,
            ticket_number=ticket.number,
            task=task,
            provider=provider.name,
            worker_node=worker_node_config.name,
            branch=branch_name,
            pr_number=pr_number,
            attempt=attempt,
        )
        self.db.insert_run(run)
        self.db.update_run_status(run_id, RunStatus.RUNNING)

        docker_image = project.docker_image or self.config.universal_docker_image
        session_mount = provider.resolve_session_mount(provider_config, worker_node_config)

        logger.info(
            "Dispatching %s Run %s for %s#%d on %s via %s",
            task.value, run_id[:8], ticket.repo, ticket.number,
            worker_node_config.name, provider.name,
        )

        result = runner.execute(
            run_id=run_id,
            project=project,
            branch_name=branch_name,
            prompt=prompt,
            provider_cmd=provider.build_container_command("/run/prompt.txt"),
            provider_env=provider.build_env(worker_node_config),
            docker_image=docker_image,
            timeout_seconds=timeout_seconds,
            session_mount=session_mount,
            checkout_existing=checkout_existing,
            summary_model=summary_model,
        )

        try:
            if not result.success or result.summary is None:
                parsed = provider.parse_result(
                    result.returncode,
                    result.stdout,
                    result.stderr,
                    missing_summary=result.summary is None,
                )
                if parsed.rate_limited:
                    until = parsed.reset_at or (
                        datetime.now(timezone.utc) + timedelta(seconds=provider_config.cooldown_seconds)
                    )
                    self.db.set_cooldown(provider.name, until, parsed.error or "rate limited")
                    logger.warning(
                        "Provider %s rate-limited; cooling down until %s",
                        provider.name, until.isoformat(),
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
                runner.cleanup_workdir(result.workdir)

    def _fail_run(
        self, run_id: str, ticket: Ticket, error: str, *, release_claim: bool
    ) -> Run | None:
        self.db.update_run_status(run_id, RunStatus.FAILED, error=error)
        if release_claim:
            self._release_ticket(ticket)
        logger.error("Run %s failed: %s", run_id[:8], error)
        return self.db.get_run(run_id)

    def select_provider(
        self,
        task: TaskType,
        ticket: Ticket,
        *,
        exclude_provider: str | None = None,
    ) -> tuple[ProviderAdapter | None, ProviderConfig | None]:
        """Select an eligible Provider, honoring `provider:*` overrides and optional exclusion."""
        config_by_name = {pc.name: pc for pc in self.config.providers}
        forced = _extract_provider_override(ticket)
        if forced is not None:
            return self._check_provider_eligible(forced, config_by_name)

        ranked_names = self.config.task_preferences.get(task) or [
            pc.name for pc in self.config.providers
        ]

        # First pass: prefer Providers different from exclude_provider (cross-provider / escalation)
        if exclude_provider:
            for name in ranked_names:
                if name == exclude_provider:
                    continue
                adapter, pc = self._check_provider_eligible(name, config_by_name)
                if adapter is not None:
                    return adapter, pc

        # Second pass: allow exclude_provider as fallback if no alternative is eligible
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
