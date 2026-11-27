"""TicketTracker interface and GitHub implementation.

The TicketTracker is the boundary through which the Orchestrator reads tickets
and writes status transitions.  All `gh` CLI calls are isolated behind this
interface so the rest of the codebase can be tested with a fake tracker.
"""

from __future__ import annotations

import json
import logging
import subprocess
from abc import ABC, abstractmethod

from localorchestra.models import Ticket, TicketState

logger = logging.getLogger(__name__)


class TicketTracker(ABC):
    """Read/write interface to the Ticket Tracker."""

    @abstractmethod
    def list_ready_tickets(self, repo: str) -> list[Ticket]:
        """Return all open `ready-for-agent` tickets in *repo*."""

    @abstractmethod
    def get_open_blocker_count(self, repo: str, number: int) -> int:
        """Return the number of *open* blocking dependencies for a ticket."""

    @abstractmethod
    def set_assignee(self, repo: str, number: int, assignee: str) -> None:
        """Claim a ticket by setting its assignee."""

    @abstractmethod
    def remove_assignee(self, repo: str, number: int, assignee: str) -> None:
        """Release a ticket claim."""

    @abstractmethod
    def add_comment(self, repo: str, number: int, body: str) -> None:
        """Post a comment on a ticket."""

    @abstractmethod
    def swap_label(
        self, repo: str, number: int, remove: TicketState, add: TicketState
    ) -> None:
        """Atomically swap one triage label for another."""

    @abstractmethod
    def create_draft_pr(
        self,
        repo: str,
        *,
        head: str,
        title: str,
        body: str,
        closes_issue: int | None = None,
    ) -> int:
        """Create a Draft Pull Request and return its number."""

    @abstractmethod
    def mark_pr_ready(self, repo: str, pr_number: int) -> None:
        """Promote a Draft PR to Ready for Review."""


class GitHubTracker(TicketTracker):
    """Implementation that shells out to `gh` CLI."""

    BOT_ASSIGNEE = "localorchestra[bot]"

    def __init__(self, assignee: str | None = None) -> None:
        self._assignee = assignee or self.BOT_ASSIGNEE

    def list_ready_tickets(self, repo: str) -> list[Ticket]:
        raw = self._gh(
            "issue",
            "list",
            "-R", repo,
            "--state", "open",
            "--label", TicketState.READY_FOR_AGENT.value,
            "--json", "number,title,body,labels,assignees",
            "--jq",
            "[.[] | {number, title, body, labels: [.labels[].name], assignee: (.assignees[0].login // null)}]",
        )
        items = json.loads(raw) if raw.strip() else []
        tickets: list[Ticket] = []
        for item in items:
            tickets.append(
                Ticket(
                    repo=repo,
                    number=item["number"],
                    title=item["title"],
                    body=item.get("body", ""),
                    labels=item.get("labels", []),
                    assignee=item.get("assignee"),
                )
            )
        return tickets

    def get_open_blocker_count(self, repo: str, number: int) -> int:
        raw = self._gh(
            "issue",
            "view",
            str(number),
            "-R", repo,
            "--json", "blockedBy",
            "--jq",
            '[.blockedBy.nodes[] | select(.state == "OPEN")] | length',
        )
        try:
            return int(raw.strip())
        except (ValueError, AttributeError):
            return 0

    def set_assignee(self, repo: str, number: int, assignee: str) -> None:
        self._gh("issue", "edit", str(number), "-R", repo, "--add-assignee", assignee)

    def remove_assignee(self, repo: str, number: int, assignee: str) -> None:
        self._gh("issue", "edit", str(number), "-R", repo, "--remove-assignee", assignee)

    def add_comment(self, repo: str, number: int, body: str) -> None:
        self._gh("issue", "comment", str(number), "-R", repo, "--body", body)

    def swap_label(
        self, repo: str, number: int, remove: TicketState, add: TicketState
    ) -> None:
        self._gh(
            "issue", "edit", str(number),
            "-R", repo,
            "--remove-label", remove.value,
            "--add-label", add.value,
        )

    def create_draft_pr(
        self,
        repo: str,
        *,
        head: str,
        title: str,
        body: str,
        closes_issue: int | None = None,
    ) -> int:
        pr_body = body
        if closes_issue:
            pr_body = f"Closes #{closes_issue}\n\n{body}"
        raw = self._gh(
            "pr", "create",
            "-R", repo,
            "--head", head,
            "--title", title,
            "--body", pr_body,
            "--draft",
        )
        # gh pr create outputs the PR URL; extract the number
        url = raw.strip().rstrip("/")
        return int(url.split("/")[-1])

    def mark_pr_ready(self, repo: str, pr_number: int) -> None:
        self._gh("pr", "ready", str(pr_number), "-R", repo)

    # -- helpers --------------------------------------------------------------

    @staticmethod
    def _gh(*args: str) -> str:
        cmd = ["gh", *args]
        logger.debug("gh: %s", " ".join(cmd))
        result = subprocess.run(cmd, capture_output=True, text=True, check=True)
        return result.stdout


# ---------------------------------------------------------------------------
# In-memory fake for tests
# ---------------------------------------------------------------------------


class FakeTracker(TicketTracker):
    """Deterministic in-memory tracker for tests at the TicketTracker seam."""

    def __init__(self) -> None:
        self.tickets: dict[tuple[str, int], Ticket] = {}
        self.blockers: dict[tuple[str, int], int] = {}  # (repo, number) -> open count
        self.comments: list[tuple[str, int, str]] = []
        self.prs: list[dict] = []
        self.ready_prs: set[int] = set()
        self._next_pr = 100

    def add_ticket(self, ticket: Ticket, open_blockers: int = 0) -> None:
        self.tickets[(ticket.repo, ticket.number)] = ticket
        self.blockers[(ticket.repo, ticket.number)] = open_blockers

    def list_ready_tickets(self, repo: str) -> list[Ticket]:
        return [
            t
            for (r, _), t in self.tickets.items()
            if r == repo and TicketState.READY_FOR_AGENT.value in t.labels
        ]

    def get_open_blocker_count(self, repo: str, number: int) -> int:
        return self.blockers.get((repo, number), 0)

    def set_assignee(self, repo: str, number: int, assignee: str) -> None:
        t = self.tickets.get((repo, number))
        if t:
            t.assignee = assignee

    def remove_assignee(self, repo: str, number: int, assignee: str) -> None:
        t = self.tickets.get((repo, number))
        if t and t.assignee == assignee:
            t.assignee = None

    def add_comment(self, repo: str, number: int, body: str) -> None:
        self.comments.append((repo, number, body))

    def swap_label(
        self, repo: str, number: int, remove: TicketState, add: TicketState
    ) -> None:
        t = self.tickets.get((repo, number))
        if t:
            if remove.value in t.labels:
                t.labels.remove(remove.value)
            t.labels.append(add.value)

    def create_draft_pr(
        self,
        repo: str,
        *,
        head: str,
        title: str,
        body: str,
        closes_issue: int | None = None,
    ) -> int:
        pr_num = self._next_pr
        self._next_pr += 1
        self.prs.append(
            {
                "repo": repo,
                "number": pr_num,
                "head": head,
                "title": title,
                "body": body,
                "closes_issue": closes_issue,
                "draft": True,
            }
        )
        return pr_num

    def mark_pr_ready(self, repo: str, pr_number: int) -> None:
        self.ready_prs.add(pr_number)
