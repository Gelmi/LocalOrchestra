"""Frontier calculation: select eligible tickets from the Ticket Tracker."""

from __future__ import annotations

from localorchestra.db import Database
from localorchestra.models import Ticket
from localorchestra.tracker import TicketTracker


def compute_frontier(
    tracker: TicketTracker,
    db: Database,
    repo: str,
) -> list[Ticket]:
    """Return tickets that are ready-for-agent, unblocked, and unclaimed.

    A ticket is in the Frontier when:
    1. It carries the `ready-for-agent` label
    2. It has no assignee on the Ticket Tracker
    3. It has no active claim or queued/running Run in SQLite
    4. All its `blocked_by` dependencies are closed (open_blockers == 0)
    """
    candidates = tracker.list_ready_tickets(repo)
    frontier: list[Ticket] = []

    for ticket in candidates:
        if ticket.assignee is not None:
            continue
        if db.is_claimed(repo, ticket.number) or db.has_active_run(repo, ticket.number):
            continue
        if tracker.get_open_blocker_count(repo, ticket.number) > 0:
            continue

        ticket.open_blockers = 0
        frontier.append(ticket)

    return frontier
