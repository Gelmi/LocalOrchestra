"""TicketTracker interface and GitHub implementation.

All `gh` CLI calls live behind this seam so the Orchestrator loop can be
tested against a deterministic in-memory FakeTracker.
"""

from __future__ import annotations

import json
import logging
import subprocess
import threading
from abc import ABC, abstractmethod

from localorchestra.models import CiCheckResult, CiStatus, PollResult, Ticket, TicketState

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

    def list_ready_tickets_conditional(
        self, repo: str, etag: str | None = None
    ) -> PollResult:
        """Conditional poll with ETag support; subclasses may override for 304 caching."""
        return PollResult(not_modified=False, etag=None, tickets=self.list_ready_tickets(repo))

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

    def get_pr_state(self, repo: str, pr_number: int) -> str:
        """Return Git Host PR state (`OPEN`, `MERGED`, or `CLOSED`)."""
        return "OPEN"

    def validate_repo_access(self, repo: str) -> None:
        """Verify that *repo* (`owner/repo`) exists and is accessible on the Git Host."""
        del repo
        return None

    def list_accessible_repos(self, limit: int = 100) -> list[str]:
        """Return `owner/repo` identifiers accessible to the authenticated Git Host account."""
        return []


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

    def list_ready_tickets_conditional(
        self, repo: str, etag: str | None = None
    ) -> PollResult:
        """Poll GitHub REST issues endpoint with If-None-Match ETag caching and pagination."""
        endpoint: str | None = (
            f"repos/{repo}/issues?state=open&labels={TicketState.READY_FOR_AGENT.value}&per_page=100"
        )
        tickets: list[Ticket] = []
        first_etag: str | None = None
        page_index = 0

        while endpoint is not None:
            cmd = ["gh", "api", "-i", endpoint]
            if etag and page_index == 0:
                cmd.extend(["-H", f"If-None-Match: {etag}"])
            result = subprocess.run(cmd, capture_output=True, text=True)
            status_code, headers, body_block = _parse_http_response(result.stdout or "")

            if status_code == 304 and page_index == 0:
                return PollResult(not_modified=True, etag=etag, tickets=[])

            if result.returncode != 0:
                raise subprocess.CalledProcessError(
                    result.returncode, cmd, output=result.stdout, stderr=result.stderr
                )

            if page_index == 0:
                first_etag = headers.get("etag")

            items = json.loads(body_block) if body_block.strip() else []
            tickets.extend(_ticket_from_rest_issue(repo, item) for item in items if "pull_request" not in item)
            endpoint = _extract_next_link(headers.get("link", ""))
            page_index += 1

        return PollResult(not_modified=False, etag=first_etag, tickets=tickets)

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

    def get_pr_state(self, repo: str, pr_number: int) -> str:
        raw = self._gh(
            "pr", "view", str(pr_number),
            "-R", repo,
            "--json", "state",
            "--jq", ".state",
        )
        return raw.strip().upper() or "OPEN"

    def validate_repo_access(self, repo: str) -> None:
        cmd = ["gh", "repo", "view", repo, "--json", "nameWithOwner"]
        logger.debug("gh: %s", " ".join(cmd))
        result = subprocess.run(cmd, capture_output=True, text=True)
        if result.returncode != 0:
            detail = (result.stderr or result.stdout or "").strip()
            raise ValueError(
                f"Cannot access GitHub repository '{repo}': {detail or f'gh exited with code {result.returncode}'}"
            )

    def list_accessible_repos(self, limit: int = 100) -> list[str]:
        cmd = [
            "gh",
            "repo",
            "list",
            "--limit",
            str(limit),
            "--json",
            "nameWithOwner",
            "--jq",
            ".[].nameWithOwner",
        ]
        logger.debug("gh: %s", " ".join(cmd))
        result = subprocess.run(cmd, capture_output=True, text=True)
        if result.returncode != 0:
            detail = (result.stderr or result.stdout or "").strip()
            raise RuntimeError(
                f"Failed to list GitHub repositories: {detail or f'gh exited with code {result.returncode}'}"
            )
        return [line.strip() for line in result.stdout.splitlines() if line.strip()]

    @staticmethod
    def _gh(*args: str) -> str:
        cmd = ["gh", *args]
        logger.debug("gh: %s", " ".join(cmd))
        result = subprocess.run(cmd, capture_output=True, text=True, check=True)
        return result.stdout


def _parse_http_response(raw: str) -> tuple[int, dict[str, str], str]:
    """Parse HTTP status code, lowercase headers, and body from `gh api -i` output."""
    header_block, sep, body_block = raw.partition("\r\n\r\n")
    if not sep:
        header_block, _, body_block = raw.partition("\n\n")
    lines = header_block.splitlines()
    status_code = 0
    if lines:
        parts = lines[0].split()
        if len(parts) >= 2 and parts[1].isdigit():
            status_code = int(parts[1])
    headers: dict[str, str] = {}
    for line in lines[1:]:
        if ":" in line:
            k, v = line.split(":", 1)
            headers[k.strip().lower()] = v.strip()
    return status_code, headers, body_block


def _extract_next_link(link_header: str) -> str | None:
    """Extract the `rel="next"` path from a GitHub Link header."""
    for part in link_header.split(","):
        if 'rel="next"' in part:
            start = part.find("<")
            end = part.find(">", start + 1)
            if start != -1 and end != -1:
                return part[start + 1 : end]
    return None


def _ticket_from_rest_issue(repo: str, item: dict) -> Ticket:
    return Ticket(
        repo=repo,
        number=item["number"],
        title=item["title"],
        body=item.get("body") or "",
        labels=[lbl["name"] for lbl in item.get("labels", [])],
        assignee=(item["assignees"][0]["login"] if item.get("assignees") else None),
    )


class FakeTracker(TicketTracker):
    """Thread-safe deterministic in-memory tracker for tests at the TicketTracker seam."""

    def __init__(self, assignee: str = "localorchestra-bot") -> None:
        self._lock = threading.RLock()
        self._assignee = assignee
        self.tickets: dict[tuple[str, int], Ticket] = {}
        self.blockers: dict[tuple[str, int], int] = {}
        self.comments: list[tuple[str, int, str]] = []
        self.pr_comments: list[tuple[str, int, str]] = []
        self.ci_results: dict[tuple[str, int], CiCheckResult] = {}
        self.pr_states: dict[tuple[str, int], str] = {}
        self.prs: list[dict] = []
        self.ready_prs: set[int] = set()
        self.repo_etags: dict[str, str] = {}
        self.poll_calls: list[tuple[str, str | None]] = []
        self.parsed_calls: int = 0
        self.accessible_repos: list[str] | None = None
        self._next_pr = 100

    @property
    def assignee_name(self) -> str:
        return self._assignee

    def add_ticket(self, ticket: Ticket, open_blockers: int = 0) -> None:
        with self._lock:
            self.tickets[(ticket.repo, ticket.number)] = ticket
            self.blockers[(ticket.repo, ticket.number)] = open_blockers
            self.repo_etags[ticket.repo] = f'"{len(self.tickets)}-{ticket.number}"'

    def close_ticket(self, repo: str, number: int, unblocking: list[int] | None = None) -> None:
        with self._lock:
            self.tickets.pop((repo, number), None)
            for target_num in unblocking or ():
                if (repo, target_num) in self.blockers:
                    self.blockers[(repo, target_num)] = max(0, self.blockers[(repo, target_num)] - 1)
            self.repo_etags[repo] = f'"closed-{number}-{len(self.tickets)}"'

    def list_ready_tickets(self, repo: str) -> list[Ticket]:
        with self._lock:
            self.parsed_calls += 1
            return [
                t.model_copy(deep=True)
                for (r, _), t in self.tickets.items()
                if r == repo and TicketState.READY_FOR_AGENT.value in t.labels
            ]

    def list_ready_tickets_conditional(
        self, repo: str, etag: str | None = None
    ) -> PollResult:
        with self._lock:
            self.poll_calls.append((repo, etag))
            current_etag = self.repo_etags.get(repo, f'"empty-{repo}"')
            if etag is not None and etag == current_etag:
                return PollResult(not_modified=True, etag=current_etag, tickets=[])
            tickets = self.list_ready_tickets(repo)
            return PollResult(not_modified=False, etag=current_etag, tickets=tickets)

    def get_ticket(self, repo: str, number: int) -> Ticket | None:
        with self._lock:
            t = self.tickets.get((repo, number))
            return t.model_copy(deep=True) if t else None

    def get_open_blocker_count(self, repo: str, number: int) -> int:
        with self._lock:
            return self.blockers.get((repo, number), 0)

    def set_assignee(self, repo: str, number: int, assignee: str) -> None:
        with self._lock:
            t = self.tickets.get((repo, number))
            if t:
                t.assignee = assignee
                self.repo_etags[repo] = f'"assigned-{number}-{assignee}"'

    def remove_assignee(self, repo: str, number: int, assignee: str) -> None:
        with self._lock:
            t = self.tickets.get((repo, number))
            if t and t.assignee == assignee:
                t.assignee = None
                self.repo_etags[repo] = f'"unassigned-{number}"'

    def add_comment(self, repo: str, number: int, body: str) -> None:
        with self._lock:
            self.comments.append((repo, number, body))

    def swap_label(
        self, repo: str, number: int, remove: TicketState, add: TicketState
    ) -> None:
        with self._lock:
            t = self.tickets.get((repo, number))
            if t:
                if remove.value in t.labels:
                    t.labels.remove(remove.value)
                if add.value not in t.labels:
                    t.labels.append(add.value)
                self.repo_etags[repo] = f'"label-{number}-{add.value}"'

    def create_draft_pr(
        self,
        repo: str,
        *,
        head: str,
        title: str,
        body: str,
        closes_issue: int | None = None,
    ) -> int:
        with self._lock:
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
        with self._lock:
            self.ci_results[(repo, pr_number)] = result

    def get_pr_ci_status(self, repo: str, pr_number: int) -> CiCheckResult:
        with self._lock:
            return self.ci_results.get((repo, pr_number), CiCheckResult(status=CiStatus.NONE))

    def add_pr_comment(self, repo: str, pr_number: int, body: str) -> None:
        with self._lock:
            self.pr_comments.append((repo, pr_number, body))

    def mark_pr_ready(self, repo: str, pr_number: int) -> None:
        with self._lock:
            self.ready_prs.add(pr_number)
            for pr in self.prs:
                if pr["number"] == pr_number:
                    pr["draft"] = False

    def set_pr_state(self, repo: str, pr_number: int, state: str) -> None:
        with self._lock:
            normalized = state.upper()
            self.pr_states[(repo, pr_number)] = normalized
            for pr in self.prs:
                if pr["repo"] == repo and pr["number"] == pr_number:
                    pr["state"] = normalized
                    if normalized == "MERGED":
                        pr["merged"] = True

    def get_pr_state(self, repo: str, pr_number: int) -> str:
        with self._lock:
            if (repo, pr_number) in self.pr_states:
                return self.pr_states[(repo, pr_number)]
            for pr in self.prs:
                if pr["repo"] == repo and pr["number"] == pr_number:
                    if pr.get("merged"):
                        return "MERGED"
                    return str(pr.get("state") or "OPEN").upper()
            return "OPEN"

    def validate_repo_access(self, repo: str) -> None:
        with self._lock:
            if self.accessible_repos is not None and repo not in self.accessible_repos:
                raise ValueError(f"Cannot access GitHub repository '{repo}': repository not found")

    def list_accessible_repos(self, limit: int = 100) -> list[str]:
        with self._lock:
            return list((self.accessible_repos or [])[:limit])
