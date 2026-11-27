"""Orchestrator: the main loop that polls, routes, dispatches, and delivers PRs."""

from __future__ import annotations

import logging
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

from localorchestra.config import OrchestratorConfig, ProjectConfig, ProviderConfig, WorkerNodeConfig
from localorchestra.db import Database
from localorchestra.frontier import compute_frontier
from localorchestra.models import Run, RunStatus, TaskType, Ticket
from localorchestra.prompts import build_implement_prompt
from localorchestra.provider import ProviderAdapter
from localorchestra.runner import Runner, RunnerResult
from localorchestra.tracker import TicketTracker

logger = logging.getLogger(__name__)


class Orchestrator:
    """Core orchestration loop.

    Responsibilities:
    - Poll the Ticket Tracker for Frontier tickets
    - Claim a ticket atomically (DB + assignee)
    - Route each Task to the best available Provider & Worker Node
    - Enforce Circuit Breaker cooldowns on rate-limit errors
    - Push the branch outside the container and open a Draft PR via the TicketTracker
    """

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
        """Execute one polling cycle. Returns Runs created this cycle."""
        created_runs: list[Run] = []

        for project in self.config.projects:
            frontier = compute_frontier(self.tracker, self.db, project.repo)
            logger.info("Frontier for %s: %d ticket(s)", project.repo, len(frontier))

            for ticket in frontier:
                run = self._dispatch_ticket(project, ticket)
                if run:
                    created_runs.append(run)

        return created_runs

    def _dispatch_ticket(self, project: ProjectConfig, ticket: Ticket) -> Run | None:
        """Claim, execute, push, and open Draft PR for a single ticket."""
        run_id = str(uuid.uuid4())

        provider, provider_config = self._select_provider(TaskType.IMPLEMENT, ticket)
        if provider is None or provider_config is None:
            logger.warning("No available Provider for %s#%d", ticket.repo, ticket.number)
            return None

        worker_node_config, runner = self._select_worker_node()
        if worker_node_config is None or runner is None:
            logger.warning("No available Worker Node")
            return None

        if not self.db.try_claim(ticket.repo, ticket.number, run_id):
            logger.info("Ticket %s#%d already claimed, skipping", ticket.repo, ticket.number)
            return None

        try:
            self.tracker.set_assignee(ticket.repo, ticket.number, self.tracker.assignee_name)
        except Exception as e:
            self.db.release_claim(ticket.repo, ticket.number)
            logger.warning("Failed to claim assignee on %s#%d: %s", ticket.repo, ticket.number, e)
            return None

        branch_name = f"orch/{ticket.number}-{_slugify(ticket.title)}"
        run = Run(
            id=run_id,
            repo=ticket.repo,
            ticket_number=ticket.number,
            task=TaskType.IMPLEMENT,
            provider=provider.name,
            worker_node=worker_node_config.name,
            branch=branch_name,
        )
        self.db.insert_run(run)
        self.db.update_run_status(run_id, RunStatus.RUNNING)

        prompt = build_implement_prompt(ticket, check_commands=project.check_commands)
        docker_image = project.docker_image or self.config.universal_docker_image

        session_mount: tuple[str, str] | None = None
        if provider_config.session_dir:
            container_dir = (
                provider_config.container_session_dir
                or provider.default_container_session_dir
            )
            if container_dir:
                session_mount = (
                    str(Path(provider_config.session_dir).expanduser()),
                    container_dir,
                )

        logger.info(
            "Dispatching Run %s for %s#%d on %s via %s",
            run_id[:8], ticket.repo, ticket.number, worker_node_config.name, provider.name,
        )

        result = runner.execute(
            run_id=run_id,
            project=project,
            branch_name=branch_name,
            prompt=prompt,
            provider_cmd=provider.build_container_command("/run/prompt.txt"),
            provider_env=provider.build_env(),
            docker_image=docker_image,
            timeout_seconds=self.config.implement_timeout_seconds,
            session_dir_mount=session_mount,
        )

        try:
            if not result.success or result.summary is None:
                parsed = provider.parse_result(result.returncode, result.stdout, result.stderr)
                if parsed.rate_limited:
                    until = parsed.reset_at or (
                        datetime.now(timezone.utc) + timedelta(seconds=provider_config.cooldown_seconds)
                    )
                    self.db.set_cooldown(provider.name, until, parsed.error or "rate limited")
                    logger.warning(
                        "Provider %s rate-limited; cooling down until %s",
                        provider.name,
                        until.isoformat(),
                    )
                return self._fail_run(run_id, ticket, result.error or parsed.error)

            # ADR-0004: Push branch outside the Runner container
            if not runner.push_branch(result.repo_dir, result.branch):
                return self._fail_run(run_id, ticket, f"Failed to push branch {result.branch}")

            pr_number = self._open_draft_pr(project, ticket, result)
            self.db.update_run_status(
                run_id,
                RunStatus.SUCCEEDED,
                branch=result.branch,
                pr_number=pr_number,
                summary_artifact=result.summary.model_dump(),
            )

            logger.info(
                "Run %s succeeded: PR #%d for %s#%d",
                run_id[:8], pr_number, ticket.repo, ticket.number,
            )
            return self.db.get_run(run_id)
        finally:
            if result.workdir:
                runner.cleanup_workdir(result.workdir)

    def _fail_run(self, run_id: str, ticket: Ticket, error: str) -> Run | None:
        """Record failure, release claim, and log error."""
        self.db.update_run_status(run_id, RunStatus.FAILED, error=error)
        self._release_ticket(ticket)
        logger.error("Run %s failed: %s", run_id[:8], error)
        return self.db.get_run(run_id)

    def _select_provider(
        self, task: TaskType, ticket: Ticket
    ) -> tuple[ProviderAdapter | None, ProviderConfig | None]:
        """Select an eligible Provider using `provider:*` override or Task matrix."""
        config_by_name = {pc.name: pc for pc in self.config.providers}
        forced = _extract_provider_override(ticket)
        if forced is not None:
            return self._check_provider_eligible(forced, config_by_name)

        ranked_names = self.config.task_preferences.get(task) or [
            pc.name for pc in self.config.providers
        ]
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
        """Pick the first available Worker Node."""
        for node in self.config.worker_nodes:
            if self.db.count_active_runs_on_node(node.name) >= node.max_concurrent:
                continue
            runner = self.runners.get(node.name)
            if runner:
                return node, runner
        return None, None

    def _open_draft_pr(
        self, project: ProjectConfig, ticket: Ticket, result: RunnerResult
    ) -> int:
        """Open a Draft PR using the validated RunSummary artifact."""
        assert result.summary is not None
        return self.tracker.create_draft_pr(
            project.repo,
            head=result.branch,
            title=result.summary.title,
            body=result.summary.body,
            closes_issue=ticket.number,
        )

    def _release_ticket(self, ticket: Ticket) -> None:
        """Release claim on a ticket."""
        self.db.release_claim(ticket.repo, ticket.number)
        try:
            self.tracker.remove_assignee(ticket.repo, ticket.number, self.tracker.assignee_name)
        except Exception:
            pass


def _extract_provider_override(ticket: Ticket) -> str | None:
    """Return forced Provider name if ticket has a `provider:<name>` label."""
    for label in ticket.labels:
        if label.startswith("provider:"):
            return label.split(":", 1)[1].strip() or None
    return None


def _slugify(text: str, max_len: int = 40) -> str:
    """Turn a title into a branch-safe slug."""
    slug = text.lower()
    slug = "".join(c if c.isalnum() or c == "-" else "-" for c in slug)
    slug = "-".join(part for part in slug.split("-") if part)
    return slug[:max_len].rstrip("-")
