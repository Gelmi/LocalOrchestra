"""Domain models for LocalOrchestra."""

from __future__ import annotations

import enum
from datetime import datetime
from typing import Any

from pydantic import BaseModel, Field


# ---------------------------------------------------------------------------
# Enums
# ---------------------------------------------------------------------------


class TaskType(str, enum.Enum):
    """The kind of work a Run performs."""

    EXPLORE = "explore"
    IMPLEMENT = "implement"
    REVIEW = "review"
    REWORK = "rework"


class RunStatus(str, enum.Enum):
    """Lifecycle state of a Run."""

    QUEUED = "queued"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    ABORTED = "aborted"


class TicketState(str, enum.Enum):
    """Triage label mapped to a canonical state."""

    NEEDS_TRIAGE = "needs-triage"
    NEEDS_INFO = "needs-info"
    READY_FOR_AGENT = "ready-for-agent"
    READY_FOR_HUMAN = "ready-for-human"
    WONTFIX = "wontfix"


# ---------------------------------------------------------------------------
# Ticket (read from the Ticket Tracker)
# ---------------------------------------------------------------------------


class Ticket(BaseModel):
    """A GitHub issue as seen by the Orchestrator."""

    repo: str  # owner/repo
    number: int
    title: str
    body: str = ""
    labels: list[str] = Field(default_factory=list)
    open_blockers: int = 0
    assignee: str | None = None


# ---------------------------------------------------------------------------
# Run (persisted in SQLite)
# ---------------------------------------------------------------------------


class Run(BaseModel):
    """Record of a single Task execution."""

    id: str  # uuid
    repo: str
    ticket_number: int
    task: TaskType
    provider: str
    worker_node: str
    status: RunStatus = RunStatus.QUEUED
    branch: str = ""
    pr_number: int | None = None
    attempt: int = 1
    container_id: str | None = None
    started_at: datetime | None = None
    finished_at: datetime | None = None
    error: str | None = None
    summary_artifact: dict[str, Any] | None = None


# ---------------------------------------------------------------------------
# Run summary artifact (written by the Runner, read by the Orchestrator)
# ---------------------------------------------------------------------------


class RunSummary(BaseModel):
    """Structured output produced by the Runner inside the container."""

    branch: str
    commit_sha: str
    title: str  # PR title
    body: str  # PR body in /pr format
    tests_passed: bool = False
    typecheck_passed: bool = False
