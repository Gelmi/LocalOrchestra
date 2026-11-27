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

    active_etag = cached_etag if poll.not_modified else poll.etag
    candidates = cached_tickets if poll.not_modified else poll.tickets

    frontier: list[Ticket] = []
    blockers_changed = False
    for ticket in candidates:
        if ticket.assignee is not None:
            continue
        if db.is_claimed(repo, ticket.number) or db.has_active_run(repo, ticket.number):
            continue
        lifecycle = db.get_pr_lifecycle(repo, ticket.number)
        if lifecycle is not None and lifecycle.stage != PrStage.READY_FOR_HUMAN:
            continue
        blocker_count = tracker.get_open_blocker_count(repo, ticket.number)
        if ticket.open_blockers != blocker_count:
            ticket.open_blockers = blocker_count
            blockers_changed = True
        if blocker_count > 0:
            continue

        frontier.append(ticket)

    if active_etag and (not poll.not_modified or blockers_changed):
        db.set_repo_poll_cache(repo, active_etag, candidates)

    return frontier
