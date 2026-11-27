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
    2. All its `blocked_by` dependencies are closed (open_blockers == 0)
    3. It is not currently claimed by an active Run
    4. It has no assignee (not already being worked on)
    """
    candidates = tracker.list_ready_tickets(repo)
    frontier: list[Ticket] = []

    for ticket in candidates:
        # Skip tickets already assigned (claimed manually or by us)
        if ticket.assignee is not None:
            continue

        # Skip tickets already claimed in our DB
        if db.is_claimed(repo, ticket.number):
            continue

        # Check blocking dependencies
        open_blockers = tracker.get_open_blocker_count(repo, ticket.number)
        if open_blockers > 0:
            continue

        ticket.open_blockers = 0
        frontier.append(ticket)

    return frontier
