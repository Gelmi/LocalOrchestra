"""TicketTracker interface and GitHub implementation.

All `gh` CLI calls live behind this seam so the Orchestrator loop can be
tested against a deterministic in-memory FakeTracker.
"""

from __future__ import annotations

import json
import logging
import subprocess
from abc import ABC, abstractmethod

from localorchestra.models import CiCheckResult, CiStatus, Ticket, TicketState

logger = logging.getLogger(__name__)


class TicketTracker(ABC):
    """Read/write interface to the Ticket Tracker and Git Host."""

    @property
    @abstractmethod
    def assignee_name(self) -> str:
        """Identifier used when claiming tickets on the Ticket Tracker."""

    @abstractmethod
    def list_ready_tickets(self, repo: str) -> list[Ticket]:
        """Return all open `ready-for-agent` tickets in *repo*."""

    @abstractmethod
    def get_ticket(self, repo: str, number: int) -> Ticket | None:
        """Fetch a single ticket by number."""

    @abstractmethod
    def get_open_blocker_count(self, repo: str, number: int) -> int:
        """Return the number of open blocking dependencies for a ticket."""

    @abstractmethod
    def set_assignee(self, repo: str, number: int, assignee: str) -> None:
        """Claim a ticket by setting its assignee."""

    @abstractmethod
    def remove_assignee(self, repo: str, number: int, assignee: str) -> None:
        """Release a ticket claim."""

    @abstractmethod
    def add_comment(self, repo: str, number: int, body: str) -> None:
        """Post a comment on an issue."""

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
    def get_pr_ci_status(self, repo: str, pr_number: int) -> CiCheckResult:
        """Return aggregated CI check status for a PR."""

    @abstractmethod
    def add_pr_comment(self, repo: str, pr_number: int, body: str) -> None:
        """Post a comment on a Pull Request."""

    @abstractmethod
    def mark_pr_ready(self, repo: str, pr_number: int) -> None:
        """Promote a Draft PR to Ready for Review (never merges)."""


class GitHubTracker(TicketTracker):
    """Implementation that shells out to `gh` CLI."""

    def __init__(self, assignee: str = "@me") -> None:
        self._assignee = assignee

    @property
    def assignee_name(self) -> str:
        return self._assignee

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
        return [
            Ticket(
                repo=repo,
                number=item["number"],
                title=item["title"],
                body=item.get("body", ""),
                labels=item.get("labels", []),
                assignee=item.get("assignee"),
            )
            for item in items
        ]

    def get_ticket(self, repo: str, number: int) -> Ticket | None:
        raw = self._gh(
            "issue",
            "view",
            str(number),
            "-R", repo,
            "--json", "number,title,body,labels,assignees",
            "--jq",
            "{number, title, body, labels: [.labels[].name], assignee: (.assignees[0].login // null)}",
        )
        item = json.loads(raw)
        return Ticket(
            repo=repo,
            number=item["number"],
            title=item["title"],
            body=item.get("body", ""),
            labels=item.get("labels", []),
            assignee=item.get("assignee"),
        )

    def get_open_blocker_count(self, repo: str, number: int) -> int:
        raw = self._gh(
            "api",
            f"repos/{repo}/issues/{number}",
            "--jq", ".issue_dependencies_summary.blocked_by",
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
        pr_body = f"Closes #{closes_issue}\n\n{body}" if closes_issue else body
        raw = self._gh(
            "pr", "create",
            "-R", repo,
            "--head", head,
            "--title", title,
            "--body", pr_body,
            "--draft",
        )
        url = raw.strip().rstrip("/")
        return int(url.split("/")[-1])

    def get_pr_ci_status(self, repo: str, pr_number: int) -> CiCheckResult:
        cmd = [
            "gh", "pr", "checks", str(pr_number),
            "-R", repo,
            "--json", "name,state,bucket",
        ]
        result = subprocess.run(cmd, capture_output=True, text=True)
        # gh pr checks returns exit code 8 when checks are pending
        if result.returncode not in (0, 8):
            if "no checks reported" in (result.stderr or "").lower():
                return CiCheckResult(status=CiStatus.NONE)
            raise subprocess.CalledProcessError(
                result.returncode, cmd, output=result.stdout, stderr=result.stderr
            )
        checks = json.loads(result.stdout) if result.stdout.strip() else []
        if not checks:
            return CiCheckResult(status=CiStatus.NONE)
        failed = [c["name"] for c in checks if c.get("bucket") in ("fail", "cancel")]
        if failed:
            return CiCheckResult(
                status=CiStatus.FAILED,
                details=f"Failed checks: {', '.join(failed)}",
            )
        if any(c.get("bucket") == "pending" for c in checks):
            return CiCheckResult(status=CiStatus.PENDING)
        return CiCheckResult(status=CiStatus.PASSED)

    def add_pr_comment(self, repo: str, pr_number: int, body: str) -> None:
        self._gh("pr", "comment", str(pr_number), "-R", repo, "--body", body)

    def mark_pr_ready(self, repo: str, pr_number: int) -> None:
        self._gh("pr", "ready", str(pr_number), "-R", repo)

    @staticmethod
    def _gh(*args: str) -> str:
        cmd = ["gh", *args]
        logger.debug("gh: %s", " ".join(cmd))
        result = subprocess.run(cmd, capture_output=True, text=True, check=True)
        return result.stdout


class FakeTracker(TicketTracker):
    """Deterministic in-memory tracker for tests at the TicketTracker seam."""

    def __init__(self, assignee: str = "localorchestra-bot") -> None:
        self._assignee = assignee
        self.tickets: dict[tuple[str, int], Ticket] = {}
        self.blockers: dict[tuple[str, int], int] = {}
        self.comments: list[tuple[str, int, str]] = []
        self.pr_comments: list[tuple[str, int, str]] = []
        self.ci_results: dict[tuple[str, int], CiCheckResult] = {}
        self.prs: list[dict] = []
        self.ready_prs: set[int] = set()
        self._next_pr = 100

    @property
    def assignee_name(self) -> str:
        return self._assignee

    def add_ticket(self, ticket: Ticket, open_blockers: int = 0) -> None:
        self.tickets[(ticket.repo, ticket.number)] = ticket
        self.blockers[(ticket.repo, ticket.number)] = open_blockers

    def list_ready_tickets(self, repo: str) -> list[Ticket]:
        return [
            t
            for (r, _), t in self.tickets.items()
            if r == repo and TicketState.READY_FOR_AGENT.value in t.labels
        ]

    def get_ticket(self, repo: str, number: int) -> Ticket | None:
        return self.tickets.get((repo, number))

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
            if add.value not in t.labels:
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
                "merged": False,
            }
        )
        return pr_num

    def set_ci_result(self, repo: str, pr_number: int, result: CiCheckResult) -> None:
        self.ci_results[(repo, pr_number)] = result

    def get_pr_ci_status(self, repo: str, pr_number: int) -> CiCheckResult:
        return self.ci_results.get((repo, pr_number), CiCheckResult(status=CiStatus.NONE))

    def add_pr_comment(self, repo: str, pr_number: int, body: str) -> None:
        self.pr_comments.append((repo, pr_number, body))

    def mark_pr_ready(self, repo: str, pr_number: int) -> None:
        self.ready_prs.add(pr_number)
        for pr in self.prs:
            if pr["number"] == pr_number:
                pr["draft"] = False
