"""Domain models for LocalOrchestra."""

from __future__ import annotations

import enum
from datetime import datetime
from typing import Any

from pydantic import BaseModel, Field


class TaskType(enum.StrEnum):
    """The kind of work a Run performs."""

    IMPLEMENT = "implement"
    REVIEW = "review"
    REWORK = "rework"


class RunStatus(enum.StrEnum):
    """Lifecycle state of a Run."""

    QUEUED = "queued"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    ABORTED = "aborted"


class TicketState(enum.StrEnum):
    """Triage label mapped to a canonical state."""

    NEEDS_TRIAGE = "needs-triage"
    NEEDS_INFO = "needs-info"
    READY_FOR_AGENT = "ready-for-agent"
    READY_FOR_HUMAN = "ready-for-human"
    WONTFIX = "wontfix"


class CiStatus(enum.StrEnum):
    """Aggregated status of GitHub CI checks for a PR."""

    NONE = "none"
    PENDING = "pending"
    PASSED = "passed"
    FAILED = "failed"


class PrStage(enum.StrEnum):
    """Lifecycle stage of an open PR managed by the Orchestrator."""

    AWAITING_CI = "awaiting_ci"
    AWAITING_REVIEW = "awaiting_review"
    NEEDS_REWORK = "needs_rework"
    READY_FOR_HUMAN = "ready_for_human"
    COMPLETED = "completed"
    MERGED = "merged"
    CLOSED = "closed"


class Ticket(BaseModel):
    """A GitHub issue as seen by the Orchestrator."""

    repo: str
    number: int
    title: str
    body: str = ""
    labels: list[str] = Field(default_factory=list)
    open_blockers: int = 0
    assignee: str | None = None


class RunSummary(BaseModel):
    """Structured output produced by an `implement` or `rework` Runner."""

    branch: str
    commit_sha: str
    title: str
    body: str
    tests_passed: bool = False
    typecheck_passed: bool = False


class ReviewVerdict(BaseModel):
    """Structured two-axis `/code-review` verdict produced by a `review` Runner."""

    passed: bool
    standards: str
    spec: str
    summary: str


class SessionMount(BaseModel):
    """Isolated Provider Auth directory snapshot mounted into a Runner container."""

    node_dir: str
    container_dir: str


class ProviderOverride(BaseModel):
    """Runtime operational override for a Provider persisted in SQLite (ADR-0005)."""

    provider: str
    enabled: bool = True
    model: str | None = None
    effort: str | None = None
    max_concurrent: int = 1


class ProjectRecord(BaseModel):
    """Full Project record persisted in SQLite on top of read-only YAML (ADR-0006)."""

    repo: str
    enabled: bool = True
    clone_url: str | None = None
    docker_image: str | None = None
    check_commands: list[str] = Field(default_factory=list)
    cache_volumes: dict[str, str] = Field(default_factory=dict)
    deleted: bool = False
    updated_at: datetime | None = None


class QuotaBucket(BaseModel):
    """Single rate-limit window reading inside a Provider Quota Snapshot."""

    id: str
    name: str
    window: str = ""
    remaining_fraction: float
    reset_time: datetime | None = None
    description: str = ""


class QuotaGroup(BaseModel):
    """Logical model group inside a Provider Quota Snapshot."""

    name: str
    buckets: list[QuotaBucket] = Field(default_factory=list)


class QuotaSnapshot(BaseModel):
    """Point-in-time reading of a Provider's remaining subscription allowance."""

    provider: str
    fetched_at: datetime
    groups: list[QuotaGroup] = Field(default_factory=list)
    unavailable_reason: str | None = None

    @property
    def available(self) -> bool:
        return self.unavailable_reason is None and bool(self.groups)


class NodeTelemetry(BaseModel):
    """Live health snapshot from a Worker Node."""

    reachable: bool = True
    docker_ready: bool = True
    free_ram_mb: int = 0
    load_avg_1m: float = 0.0
    active_containers: int = 0


class CiCheckResult(BaseModel):
    """Result of polling GitHub PR checks."""

    status: CiStatus
    details: str = ""


class PollResult(BaseModel):
    """Conditional polling result from the Ticket Tracker."""

    not_modified: bool = False
    etag: str | None = None
    tickets: list[Ticket] = Field(default_factory=list)


class PrLifecycle(BaseModel):
    """Persisted post-Draft-PR state for one ticket."""

    repo: str
    ticket_number: int
    pr_number: int
    branch: str
    implement_provider: str
    tried_providers: list[str] = Field(default_factory=list)
    stage: PrStage
    rework_count: int = 0
    feedback: str = ""


class Run(BaseModel):
    """Record of a single Task execution."""

    id: str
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
