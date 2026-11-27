"""Frontier calculation with conditional ETag caching."""

from __future__ import annotations

from localorchestra.db import Database
from localorchestra.models import PrStage, Ticket
from localorchestra.tracker import TicketTracker


def compute_frontier(
    tracker: TicketTracker,
    db: Database,
    repo: str,
) -> list[Ticket]:
    """Return tickets that are ready-for-agent, unblocked, and unclaimed.

    Uses conditional ETag polling so `304 Not Modified` avoids re-parsing
    unchanged repository state while still re-verifying blocker counts.
    """
    cached_etag, cached_tickets = db.get_repo_poll_cache(repo)
    poll = tracker.list_ready_tickets_conditional(repo, etag=cached_etag)

    if poll.not_modified:
        candidates = cached_tickets
    else:
        candidates = poll.tickets
        if poll.etag:
            db.set_repo_poll_cache(repo, poll.etag, candidates)

    frontier: list[Ticket] = []
    for ticket in candidates:
        if ticket.assignee is not None:
            continue
        if db.is_claimed(repo, ticket.number) or db.has_active_run(repo, ticket.number):
            continue
        lifecycle = db.get_pr_lifecycle(repo, ticket.number)
        if lifecycle is not None and lifecycle.stage != PrStage.READY_FOR_HUMAN:
            continue
        if tracker.get_open_blocker_count(repo, ticket.number) > 0:
            continue

        ticket.open_blockers = 0
        frontier.append(ticket)

    return frontier
