"""Orchestrator: the main loop that polls, dispatches, and delivers PRs."""

from __future__ import annotations

import logging
import uuid

from localorchestra.config import OrchestratorConfig, ProjectConfig, ProviderConfig, WorkerNodeConfig
from localorchestra.db import Database
from localorchestra.frontier import compute_frontier
from localorchestra.models import Run, RunStatus, TaskType, Ticket
from localorchestra.prompts import build_implement_prompt
from localorchestra.provider import ProviderAdapter
from localorchestra.runner import Runner, RunnerResult
from localorchestra.tracker import TicketTracker

logger = logging.getLogger(__name__)

BOT_ASSIGNEE = "localorchestra-bot"


class Orchestrator:
    """Core orchestration loop.

    Responsibilities:
    - Poll the Ticket Tracker for Frontier tickets
    - Claim a ticket atomically (DB + assignee)
    - Select a Provider and Worker Node
    - Dispatch a Run via the Runner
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

        provider, provider_config = self._select_provider(TaskType.IMPLEMENT)
        if provider is None or provider_config is None:
            logger.warning("No available Provider for implement task")
            return None

        worker_node_config, runner = self._select_worker_node()
        if worker_node_config is None or runner is None:
            logger.warning("No available Worker Node")
            return None

        if not self.db.try_claim(ticket.repo, ticket.number, run_id):
            logger.info("Ticket %s#%d already claimed, skipping", ticket.repo, ticket.number)
            return None

        try:
            self.tracker.set_assignee(ticket.repo, ticket.number, BOT_ASSIGNEE)
        except Exception as e:
            logger.warning("Failed to set assignee on %s#%d: %s", ticket.repo, ticket.number, e)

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
        timeout = self.config.implement_timeout_seconds
        docker_image = project.docker_image or self.config.universal_docker_image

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
            timeout_seconds=timeout,
        )

        try:
            if not result.success:
                parsed = provider.parse_result(result.returncode, result.stdout, result.stderr)
                err = parsed.error or result.error
                self.db.update_run_status(run_id, RunStatus.FAILED, error=err)
                self._release_ticket(ticket)
                logger.error("Run %s failed: %s", run_id[:8], err)
                return self.db.get_run(run_id)

            # ADR-0004: Push branch outside the Runner container
            if not runner.push_branch(result.repo_dir, result.branch):
                err = f"Failed to push branch {result.branch}"
                self.db.update_run_status(run_id, RunStatus.FAILED, error=err)
                self._release_ticket(ticket)
                logger.error("Run %s failed: %s", run_id[:8], err)
                return self.db.get_run(run_id)

            pr_number = self._open_draft_pr(project, ticket, result)
            self.db.update_run_status(
                run_id,
                RunStatus.SUCCEEDED,
                branch=result.branch,
                pr_number=pr_number,
                summary_artifact=result.summary,
            )

            logger.info(
                "Run %s succeeded: PR #%d for %s#%d",
                run_id[:8], pr_number, ticket.repo, ticket.number,
            )
            return self.db.get_run(run_id)
        finally:
            if result.workdir:
                runner.cleanup_workdir(result.workdir)

    def _select_provider(
        self, task: TaskType
    ) -> tuple[ProviderAdapter | None, ProviderConfig | None]:
        """Pick the first available Provider for a Task."""
        for pc in self.config.providers:
            if not pc.enabled:
                continue
            if self.db.is_provider_cooling(pc.name):
                continue
            if self.db.count_active_runs_for_provider(pc.name) >= pc.max_concurrent:
                continue
            adapter = self.providers.get(pc.name)
            if adapter:
                return adapter, pc
        return None, None

    def _select_worker_node(self) -> tuple[WorkerNodeConfig | None, Runner | None]:
        """Pick the first available Worker Node by priority."""
        sorted_nodes = sorted(self.config.worker_nodes, key=lambda n: n.priority)
        for node in sorted_nodes:
            if self.db.count_active_runs_on_node(node.name) >= node.max_concurrent:
                continue
            runner = self.runners.get(node.name)
            if runner:
                return node, runner
        return None, None

    def _open_draft_pr(
        self, project: ProjectConfig, ticket: Ticket, result: RunnerResult
    ) -> int:
        """Open a Draft PR using the RunnerResult summary."""
        summary = result.summary or {}
        title = summary.get("title", f"Implement #{ticket.number}: {ticket.title}")
        body = summary.get("body", f"Implements #{ticket.number}.")

        return self.tracker.create_draft_pr(
            project.repo,
            head=result.branch,
            title=title,
            body=body,
            closes_issue=ticket.number,
        )

    def _release_ticket(self, ticket: Ticket) -> None:
        """Release claim on a ticket."""
        self.db.release_claim(ticket.repo, ticket.number)
        try:
            self.tracker.remove_assignee(ticket.repo, ticket.number, BOT_ASSIGNEE)
        except Exception:
            pass


def _slugify(text: str, max_len: int = 40) -> str:
    """Turn a title into a branch-safe slug."""
    slug = text.lower()
    slug = "".join(c if c.isalnum() or c == "-" else "-" for c in slug)
    slug = "-".join(part for part in slug.split("-") if part)
    return slug[:max_len].rstrip("-")
