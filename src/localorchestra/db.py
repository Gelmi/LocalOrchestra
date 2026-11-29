"""SQLite persistence for Runs, ticket claims, Provider cooldowns, PR lifecycles, and ETags."""

from __future__ import annotations

import json
import sqlite3
import threading
from datetime import UTC, datetime
from pathlib import Path

from localorchestra.models import (
    PrLifecycle,
    ProjectRecord,
    ProviderOverride,
    PrStage,
    QuotaGroup,
    QuotaSnapshot,
    Run,
    RunStatus,
    TaskType,
    Ticket,
)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    id TEXT PRIMARY KEY,
    repo TEXT NOT NULL,
    ticket_number INTEGER NOT NULL,
    task TEXT NOT NULL,
    provider TEXT NOT NULL,
    worker_node TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'queued',
    branch TEXT NOT NULL DEFAULT '',
    pr_number INTEGER,
    attempt INTEGER NOT NULL DEFAULT 1,
    container_id TEXT,
    started_at TEXT,
    finished_at TEXT,
    error TEXT,
    summary_artifact TEXT,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
);

CREATE INDEX IF NOT EXISTS idx_runs_status ON runs(status);
CREATE INDEX IF NOT EXISTS idx_runs_ticket ON runs(repo, ticket_number);

CREATE TABLE IF NOT EXISTS claims (
    repo TEXT NOT NULL,
    ticket_number INTEGER NOT NULL,
    run_id TEXT NOT NULL,
    claimed_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    PRIMARY KEY (repo, ticket_number)
);

CREATE TABLE IF NOT EXISTS provider_cooldowns (
    provider TEXT PRIMARY KEY,
    until TEXT NOT NULL,
    reason TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS pr_lifecycles (
    repo TEXT NOT NULL,
    ticket_number INTEGER NOT NULL,
    pr_number INTEGER NOT NULL,
    branch TEXT NOT NULL,
    implement_provider TEXT NOT NULL,
    tried_providers TEXT NOT NULL DEFAULT '[]',
    stage TEXT NOT NULL,
    rework_count INTEGER NOT NULL DEFAULT 0,
    feedback TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    PRIMARY KEY (repo, ticket_number)
);

CREATE TABLE IF NOT EXISTS repo_etags (
    repo TEXT PRIMARY KEY,
    etag TEXT NOT NULL,
    tickets_json TEXT NOT NULL DEFAULT '[]',
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
);

CREATE TABLE IF NOT EXISTS escalated_tickets (
    repo TEXT NOT NULL,
    ticket_number INTEGER NOT NULL,
    title TEXT NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    escalated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    PRIMARY KEY (repo, ticket_number)
);

CREATE TABLE IF NOT EXISTS orchestrator_state (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS provider_quotas (
    provider TEXT PRIMARY KEY,
    fetched_at TEXT NOT NULL,
    groups_json TEXT NOT NULL DEFAULT '[]',
    unavailable_reason TEXT
);

CREATE TABLE IF NOT EXISTS provider_overrides (
    provider TEXT PRIMARY KEY,
    enabled INTEGER NOT NULL,
    model TEXT,
    effort TEXT,
    max_concurrent INTEGER NOT NULL,
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
);

CREATE TABLE IF NOT EXISTS provider_auth_state (
    provider TEXT PRIMARY KEY,
    source_node TEXT NOT NULL,
    auth_hash TEXT NOT NULL,
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
);

CREATE TABLE IF NOT EXISTS provider_auth_node_sync (
    provider TEXT NOT NULL,
    worker_node TEXT NOT NULL,
    synced_hash TEXT,
    pending_cleanup INTEGER NOT NULL DEFAULT 0,
    synced_at TEXT,
    PRIMARY KEY (provider, worker_node)
);

CREATE TABLE IF NOT EXISTS projects (
    repo TEXT PRIMARY KEY,
    enabled INTEGER NOT NULL DEFAULT 1,
    clone_url TEXT,
    docker_image TEXT,
    check_commands_json TEXT NOT NULL DEFAULT '[]',
    cache_volumes_json TEXT NOT NULL DEFAULT '{}',
    deleted INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
);

CREATE TABLE IF NOT EXISTS project_poll_status (
    repo TEXT PRIMARY KEY,
    last_error TEXT,
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
);
"""


class Database:
    """Thread-safe SQLite wrapper for Run lifecycle, claims, cooldowns, and ETag cache."""

    def __init__(self, path: str | Path = ":memory:") -> None:
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.executescript(_SCHEMA)

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def try_claim(self, repo: str, ticket_number: int, run_id: str) -> bool:
        """Atomically claim a ticket for a Run. Returns False if already claimed."""
        with self._lock:
            try:
                self._conn.execute(
                    "INSERT INTO claims (repo, ticket_number, run_id) VALUES (?, ?, ?)",
                    (repo, ticket_number, run_id),
                )
                self._conn.commit()
                return True
            except sqlite3.IntegrityError:
                return False

    def release_claim(self, repo: str, ticket_number: int) -> None:
        with self._lock:
            self._conn.execute(
                "DELETE FROM claims WHERE repo = ? AND ticket_number = ?",
                (repo, ticket_number),
            )
            self._conn.commit()

    def is_claimed(self, repo: str, ticket_number: int) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM claims WHERE repo = ? AND ticket_number = ?",
                (repo, ticket_number),
            ).fetchone()
            return row is not None

    def insert_run(self, run: Run) -> None:
        with self._lock:
            self._conn.execute(
                """INSERT INTO runs
                   (id, repo, ticket_number, task, provider, worker_node,
                    status, branch, pr_number, attempt, container_id,
                    started_at, finished_at, error, summary_artifact)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    run.id,
                    run.repo,
                    run.ticket_number,
                    run.task.value,
                    run.provider,
                    run.worker_node,
                    run.status.value,
                    run.branch,
                    run.pr_number,
                    run.attempt,
                    run.container_id,
                    _dt_str(run.started_at),
                    _dt_str(run.finished_at),
                    run.error,
                    json.dumps(run.summary_artifact) if run.summary_artifact else None,
                ),
            )
            self._conn.commit()

    def update_run_status(
        self,
        run_id: str,
        status: RunStatus,
        *,
        container_id: str | None = None,
        branch: str | None = None,
        pr_number: int | None = None,
        error: str | None = None,
        summary_artifact: dict | None = None,
    ) -> None:
        with self._lock:
            now = _now_str()
            sets: list[str] = ["status = ?"]
            vals: list[object] = [status.value]

            if status == RunStatus.RUNNING:
                sets.append("started_at = ?")
                vals.append(now)
            if status in (RunStatus.SUCCEEDED, RunStatus.FAILED, RunStatus.ABORTED):
                sets.append("finished_at = ?")
                vals.append(now)
            if container_id is not None:
                sets.append("container_id = ?")
                vals.append(container_id)
            if branch is not None:
                sets.append("branch = ?")
                vals.append(branch)
            if pr_number is not None:
                sets.append("pr_number = ?")
                vals.append(pr_number)
            if error is not None:
                sets.append("error = ?")
                vals.append(error)
            if summary_artifact is not None:
                sets.append("summary_artifact = ?")
                vals.append(json.dumps(summary_artifact))

            vals.append(run_id)
            self._conn.execute(f"UPDATE runs SET {', '.join(sets)} WHERE id = ?", vals)
            self._conn.commit()

    def get_run(self, run_id: str) -> Run | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
            return _row_to_run(row) if row else None

    def list_recent_runs(self, limit: int = 50) -> list[Run]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM runs ORDER BY created_at DESC, rowid DESC LIMIT ?",
                (limit,),
            ).fetchall()
            return [_row_to_run(r) for r in rows]

    def has_active_run(self, repo: str, ticket_number: int) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM runs WHERE repo = ? AND ticket_number = ? AND status IN ('queued', 'running')",
                (repo, ticket_number),
            ).fetchone()
            return row is not None

    def count_all_active_runs(self) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) FROM runs WHERE status IN ('queued', 'running')"
            ).fetchone()
            return int(row[0])

    def abort_stale_runs(self) -> list[Run]:
        """Mark all queued/running Runs as aborted during crash recovery."""
        active_statuses = (RunStatus.QUEUED.value, RunStatus.RUNNING.value)
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM runs WHERE status IN (?, ?)", active_statuses
            ).fetchall()
            stale = [_row_to_run(r) for r in rows]
            if stale:
                now = _now_str()
                self._conn.execute(
                    "UPDATE runs SET status = ?, finished_at = ?, error = 'crash recovery' "
                    "WHERE status IN (?, ?)",
                    (RunStatus.ABORTED.value, now, *active_statuses),
                )
                self._conn.commit()
            return stale

    def get_orphaned_claims(self) -> list[tuple[str, int]]:
        """Return (repo, ticket_number) claims with no active Run and no active PrLifecycle."""
        with self._lock:
            rows = self._conn.execute(
                """SELECT c.repo, c.ticket_number
                   FROM claims c
                   LEFT JOIN runs r ON r.id = c.run_id AND r.status IN (?, ?)
                   LEFT JOIN pr_lifecycles p ON p.repo = c.repo AND p.ticket_number = c.ticket_number AND p.stage NOT IN ('merged', 'closed')
                   WHERE r.id IS NULL AND p.repo IS NULL""",
                (RunStatus.QUEUED.value, RunStatus.RUNNING.value),
            ).fetchall()
            return [(row["repo"], int(row["ticket_number"])) for row in rows]

    def count_failed_runs(self, repo: str, ticket_number: int, task: TaskType) -> int:
        """Return number of failed Runs for a ticket/task (excluding rate-limit/requeued)."""
        with self._lock:
            row = self._conn.execute(
                """SELECT COUNT(*) FROM runs
                   WHERE repo = ? AND ticket_number = ? AND task = ? AND status = ?
                     AND (error IS NULL OR (error NOT LIKE '%rate limit%' AND error NOT LIKE '[requeued]%'))""",
                (repo, ticket_number, task.value, RunStatus.FAILED.value),
            ).fetchone()
            return int(row[0])

    def reset_failed_runs(self, repo: str, ticket_number: int) -> None:
        """Mark prior failed Runs as requeued so escalation counters start fresh."""
        with self._lock:
            self._conn.execute(
                """UPDATE runs
                   SET error = '[requeued] ' || COALESCE(error, '')
                   WHERE repo = ? AND ticket_number = ? AND status = ?
                     AND (error IS NULL OR error NOT LIKE '[requeued]%')""",
                (repo, ticket_number, RunStatus.FAILED.value),
            )
            self._conn.commit()

    def count_active_runs_on_node(self, worker_node: str) -> int:
        return self._count_active_runs("worker_node", worker_node)

    def count_active_runs_for_provider(self, provider: str) -> int:
        return self._count_active_runs("provider", provider)

    def count_active_runs_for_repo(self, repo: str) -> int:
        return self._count_active_runs("repo", repo)

    def _count_active_runs(self, column: str, value: str) -> int:
        with self._lock:
            row = self._conn.execute(
                f"SELECT COUNT(*) FROM runs WHERE {column} = ? AND status IN ('queued', 'running')",
                (value,),
            ).fetchone()
            return int(row[0])

    # -- Provider cooldowns (Circuit Breaker) ---------------------------------

    def set_cooldown(self, provider: str, until: datetime, reason: str = "") -> None:
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO provider_cooldowns (provider, until, reason) VALUES (?, ?, ?)",
                (provider, _dt_str(until), reason),
            )
            self._conn.commit()

    def get_cooldown(self, provider: str) -> datetime | None:
        with self._lock:
            active = self.list_cooldowns()
            entry = active.get(provider)
            return entry[0] if entry else None

    def clear_cooldown(self, provider: str) -> None:
        with self._lock:
            self._conn.execute(
                "DELETE FROM provider_cooldowns WHERE provider = ?", (provider,)
            )
            self._conn.commit()

    def is_provider_cooling(self, provider: str) -> bool:
        return self.get_cooldown(provider) is not None

    def list_cooldowns(self) -> dict[str, tuple[datetime, str]]:
        """Return active cooldowns mapping provider -> (until, reason), pruning expired ones."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT provider, until, reason FROM provider_cooldowns"
            ).fetchall()
            now = datetime.now(UTC)
            active: dict[str, tuple[datetime, str]] = {}
            expired: list[str] = []
            for row in rows:
                until = datetime.fromisoformat(row["until"])
                if until <= now:
                    expired.append(row["provider"])
                else:
                    active[row["provider"]] = (until, row["reason"] or "")
            for provider in expired:
                self._conn.execute("DELETE FROM provider_cooldowns WHERE provider = ?", (provider,))
            if expired:
                self._conn.commit()
            return active

    # -- PR lifecycles --------------------------------------------------------

    def upsert_pr_lifecycle(self, lifecycle: PrLifecycle) -> None:
        with self._lock:
            self._conn.execute(
                """INSERT OR REPLACE INTO pr_lifecycles
                   (repo, ticket_number, pr_number, branch, implement_provider,
                    tried_providers, stage, rework_count, feedback, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    lifecycle.repo,
                    lifecycle.ticket_number,
                    lifecycle.pr_number,
                    lifecycle.branch,
                    lifecycle.implement_provider,
                    json.dumps(lifecycle.tried_providers),
                    lifecycle.stage.value,
                    lifecycle.rework_count,
                    lifecycle.feedback,
                    _now_str(),
                ),
            )
            self._conn.commit()

    def get_pr_lifecycle(self, repo: str, ticket_number: int) -> PrLifecycle | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM pr_lifecycles WHERE repo = ? AND ticket_number = ?",
                (repo, ticket_number),
            ).fetchone()
            return _row_to_pr_lifecycle(row) if row else None

    def get_active_pr_lifecycles(self, repo: str) -> list[PrLifecycle]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM pr_lifecycles WHERE repo = ? AND stage IN ('awaiting_ci', 'awaiting_review', 'needs_rework') ORDER BY ticket_number",
                (repo,),
            ).fetchall()
            return [_row_to_pr_lifecycle(r) for r in rows]

    def get_open_pr_lifecycles(self, repo: str) -> list[PrLifecycle]:
        """Return PR lifecycles not yet known to be merged or closed."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM pr_lifecycles WHERE repo = ? AND stage NOT IN ('merged', 'closed') ORDER BY ticket_number",
                (repo,),
            ).fetchall()
            return [_row_to_pr_lifecycle(r) for r in rows]

    def list_all_pr_lifecycles(self, limit: int = 100) -> list[PrLifecycle]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM pr_lifecycles ORDER BY updated_at DESC, rowid DESC LIMIT ?",
                (limit,),
            ).fetchall()
            return [_row_to_pr_lifecycle(r) for r in rows]

    # -- Conditional polling ETag cache ---------------------------------------

    def get_repo_poll_cache(self, repo: str) -> tuple[str | None, list[Ticket]]:
        with self._lock:
            row = self._conn.execute(
                "SELECT etag, tickets_json FROM repo_etags WHERE repo = ?", (repo,)
            ).fetchone()
            if row is None:
                return None, []
            raw_list = json.loads(row["tickets_json"])
            return row["etag"], [Ticket.model_validate(item) for item in raw_list]

    def get_cached_tickets_by_repo(self) -> dict[str, list[Ticket]]:
        with self._lock:
            rows = self._conn.execute("SELECT repo, tickets_json FROM repo_etags").fetchall()
            return {
                row["repo"]: [Ticket.model_validate(item) for item in json.loads(row["tickets_json"])]
                for row in rows
            }

    def set_repo_poll_cache(self, repo: str, etag: str, tickets: list[Ticket]) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO repo_etags (repo, etag, tickets_json, updated_at) VALUES (?, ?, ?, ?)",
                (repo, etag, json.dumps([t.model_dump() for t in tickets]), _now_str()),
            )
            self._conn.commit()

    # -- Escalated tickets (ready-for-human without PR) -----------------------

    def record_escalated_ticket(
        self, repo: str, ticket_number: int, title: str, reason: str
    ) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO escalated_tickets (repo, ticket_number, title, reason, escalated_at) VALUES (?, ?, ?, ?, ?)",
                (repo, ticket_number, title, reason, _now_str()),
            )
            self._conn.commit()

    def list_escalated_tickets(self) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT repo, ticket_number, title, reason, escalated_at FROM escalated_tickets ORDER BY escalated_at DESC"
            ).fetchall()
            return [dict(r) for r in rows]

    def clear_escalated_ticket(self, repo: str, ticket_number: int) -> None:
        with self._lock:
            self._conn.execute(
                "DELETE FROM escalated_tickets WHERE repo = ? AND ticket_number = ?",
                (repo, ticket_number),
            )
            self._conn.commit()

    def delete_pr_lifecycle(self, repo: str, ticket_number: int) -> None:
        with self._lock:
            self._conn.execute(
                "DELETE FROM pr_lifecycles WHERE repo = ? AND ticket_number = ?",
                (repo, ticket_number),
            )
            self._conn.commit()

    # -- Provider Quota Snapshots ---------------------------------------------

    def upsert_quota_snapshot(self, snapshot: QuotaSnapshot) -> None:
        with self._lock:
            groups_json = json.dumps([g.model_dump(mode="json") for g in snapshot.groups])
            self._conn.execute(
                """INSERT OR REPLACE INTO provider_quotas
                   (provider, fetched_at, groups_json, unavailable_reason)
                   VALUES (?, ?, ?, ?)""",
                (
                    snapshot.provider,
                    snapshot.fetched_at.isoformat(),
                    groups_json,
                    snapshot.unavailable_reason,
                ),
            )
            self._conn.commit()

    def get_quota_snapshot(self, provider: str) -> QuotaSnapshot | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT provider, fetched_at, groups_json, unavailable_reason FROM provider_quotas WHERE provider = ?",
                (provider,),
            ).fetchone()
            return _row_to_quota_snapshot(row) if row else None

    def list_quota_snapshots(self) -> dict[str, QuotaSnapshot]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT provider, fetched_at, groups_json, unavailable_reason FROM provider_quotas"
            ).fetchall()
            return {row["provider"]: _row_to_quota_snapshot(row) for row in rows}

    def delete_quota_snapshot(self, provider: str) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM provider_quotas WHERE provider = ?", (provider,))
            self._conn.commit()

    # -- Provider runtime config overrides (ADR-0005) -------------------------

    def upsert_provider_override(self, override: ProviderOverride) -> None:
        with self._lock:
            self._conn.execute(
                """INSERT OR REPLACE INTO provider_overrides
                   (provider, enabled, model, effort, max_concurrent, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (
                    override.provider,
                    1 if override.enabled else 0,
                    override.model,
                    override.effort,
                    override.max_concurrent,
                    _now_str(),
                ),
            )
            self._conn.commit()

    def get_provider_override(self, provider: str) -> ProviderOverride | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT provider, enabled, model, effort, max_concurrent FROM provider_overrides WHERE provider = ?",
                (provider,),
            ).fetchone()
            return _row_to_provider_override(row) if row else None

    def list_provider_overrides(self) -> dict[str, ProviderOverride]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT provider, enabled, model, effort, max_concurrent FROM provider_overrides"
            ).fetchall()
            return {row["provider"]: _row_to_provider_override(row) for row in rows}

    def delete_provider_override(self, provider: str) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM provider_overrides WHERE provider = ?", (provider,))
            self._conn.commit()

    # -- Provider Auth sync state across Worker Nodes (ADR-0005) --------------

    def set_provider_auth_state(self, provider: str, source_node: str, auth_hash: str) -> None:
        with self._lock:
            self._conn.execute(
                """INSERT OR REPLACE INTO provider_auth_state
                   (provider, source_node, auth_hash, updated_at)
                   VALUES (?, ?, ?, ?)""",
                (provider, source_node, auth_hash, _now_str()),
            )
            self._conn.commit()

    def get_provider_auth_state(self, provider: str) -> tuple[str, str] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT source_node, auth_hash FROM provider_auth_state WHERE provider = ?",
                (provider,),
            ).fetchone()
            return (str(row["source_node"]), str(row["auth_hash"])) if row else None

    def delete_provider_auth_state(self, provider: str) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM provider_auth_state WHERE provider = ?", (provider,))
            self._conn.commit()

    def set_node_auth_sync(
        self,
        provider: str,
        worker_node: str,
        synced_hash: str | None,
        *,
        pending_cleanup: bool = False,
    ) -> None:
        with self._lock:
            self._conn.execute(
                """INSERT OR REPLACE INTO provider_auth_node_sync
                   (provider, worker_node, synced_hash, pending_cleanup, synced_at)
                   VALUES (?, ?, ?, ?, ?)""",
                (
                    provider,
                    worker_node,
                    synced_hash,
                    1 if pending_cleanup else 0,
                    _now_str(),
                ),
            )
            self._conn.commit()

    def get_node_auth_sync(self, provider: str, worker_node: str) -> tuple[str | None, bool] | None:
        with self._lock:
            row = self._conn.execute(
                """SELECT synced_hash, pending_cleanup
                   FROM provider_auth_node_sync
                   WHERE provider = ? AND worker_node = ?""",
                (provider, worker_node),
            ).fetchone()
            if row is None:
                return None
            return (str(row["synced_hash"]) if row["synced_hash"] is not None else None, bool(row["pending_cleanup"]))

    def list_node_auth_sync(self, provider: str) -> dict[str, tuple[str | None, bool]]:
        with self._lock:
            rows = self._conn.execute(
                """SELECT worker_node, synced_hash, pending_cleanup
                   FROM provider_auth_node_sync
                   WHERE provider = ?""",
                (provider,),
            ).fetchall()
            return {
                str(row["worker_node"]): (
                    str(row["synced_hash"]) if row["synced_hash"] is not None else None,
                    bool(row["pending_cleanup"]),
                )
                for row in rows
            }

    # -- Dynamic Projects registry & poll status (ADR-0006) -------------------

    def upsert_project(self, record: ProjectRecord) -> None:
        with self._lock:
            self._conn.execute(
                """INSERT OR REPLACE INTO projects
                   (repo, enabled, clone_url, docker_image, check_commands_json,
                    cache_volumes_json, deleted, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    record.repo,
                    1 if record.enabled else 0,
                    record.clone_url,
                    record.docker_image,
                    json.dumps(record.check_commands),
                    json.dumps(record.cache_volumes),
                    1 if record.deleted else 0,
                    _now_str(),
                ),
            )
            self._conn.commit()

    def get_project(self, repo: str) -> ProjectRecord | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM projects WHERE repo = ?",
                (repo,),
            ).fetchone()
            return _row_to_project_record(row) if row else None

    def list_project_records(self) -> dict[str, ProjectRecord]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM projects ORDER BY rowid ASC").fetchall()
            return {str(row["repo"]): _row_to_project_record(row) for row in rows}

    def delete_project_record(self, repo: str) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM projects WHERE repo = ?", (repo,))
            self._conn.commit()

    def set_project_poll_error(self, repo: str, error: str | None) -> None:
        with self._lock:
            if error is None:
                self._conn.execute("DELETE FROM project_poll_status WHERE repo = ?", (repo,))
            else:
                self._conn.execute(
                    """INSERT OR REPLACE INTO project_poll_status
                       (repo, last_error, updated_at)
                       VALUES (?, ?, ?)""",
                    (repo, error, _now_str()),
                )
            self._conn.commit()

    def list_project_poll_errors(self) -> dict[str, str]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT repo, last_error FROM project_poll_status WHERE last_error IS NOT NULL"
            ).fetchall()
            return {str(row["repo"]): str(row["last_error"]) for row in rows}

    # -- Orchestrator global state (pause/resume) -----------------------------

    def is_paused(self) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT value FROM orchestrator_state WHERE key = 'paused'"
            ).fetchone()
            return row is not None and row["value"] == "1"

    def set_paused(self, paused: bool) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO orchestrator_state (key, value) VALUES ('paused', ?)",
                ("1" if paused else "0",),
            )
            self._conn.commit()


def _now_str() -> str:
    return datetime.now(UTC).isoformat()


def _dt_str(dt: datetime | None) -> str | None:
    return dt.isoformat() if dt else None


def _row_to_run(row: sqlite3.Row) -> Run:
    d = dict(row)
    d["task"] = TaskType(d["task"])
    d["status"] = RunStatus(d["status"])
    if d.get("summary_artifact"):
        d["summary_artifact"] = json.loads(d["summary_artifact"])
    d.pop("created_at", None)
    return Run.model_validate(d)


def _row_to_pr_lifecycle(row: sqlite3.Row) -> PrLifecycle:
    d = dict(row)
    d["stage"] = PrStage(d["stage"])
    d["tried_providers"] = json.loads(d.get("tried_providers") or "[]")
    d.pop("updated_at", None)
    return PrLifecycle.model_validate(d)


def _row_to_quota_snapshot(row: sqlite3.Row) -> QuotaSnapshot:
    groups_raw = json.loads(row["groups_json"] or "[]")
    return QuotaSnapshot(
        provider=row["provider"],
        fetched_at=datetime.fromisoformat(row["fetched_at"]),
        groups=[QuotaGroup.model_validate(g) for g in groups_raw],
        unavailable_reason=row["unavailable_reason"],
    )


def _row_to_provider_override(row: sqlite3.Row) -> ProviderOverride:
    return ProviderOverride(
        provider=row["provider"],
        enabled=bool(row["enabled"]),
        model=row["model"],
        effort=row["effort"],
        max_concurrent=int(row["max_concurrent"]),
    )


def _row_to_project_record(row: sqlite3.Row) -> ProjectRecord:
    updated_raw = row["updated_at"]
    updated_at = datetime.fromisoformat(updated_raw) if updated_raw else None
    return ProjectRecord(
        repo=str(row["repo"]),
        enabled=bool(row["enabled"]),
        clone_url=row["clone_url"],
        docker_image=row["docker_image"],
        check_commands=list(json.loads(row["check_commands_json"] or "[]")),
        cache_volumes=dict(json.loads(row["cache_volumes_json"] or "{}")),
        deleted=bool(row["deleted"]),
        updated_at=updated_at,
    )
