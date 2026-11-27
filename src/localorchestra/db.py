"""SQLite persistence for Runs, claims, and Provider cooldowns."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from localorchestra.models import Run, RunStatus, TaskType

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

CREATE TABLE IF NOT EXISTS provider_cooldowns (
    provider TEXT PRIMARY KEY,
    until TEXT NOT NULL,
    reason TEXT
);

CREATE TABLE IF NOT EXISTS claims (
    repo TEXT NOT NULL,
    ticket_number INTEGER NOT NULL,
    run_id TEXT NOT NULL,
    claimed_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    PRIMARY KEY (repo, ticket_number)
);
"""


class Database:
    """Thin wrapper around SQLite for Run lifecycle and Provider state."""

    def __init__(self, path: str | Path = ":memory:") -> None:
        self._conn = sqlite3.connect(str(path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.executescript(_SCHEMA)

    def close(self) -> None:
        self._conn.close()

    # -- Claims ---------------------------------------------------------------

    def try_claim(self, repo: str, ticket_number: int, run_id: str) -> bool:
        """Atomically claim a ticket for a Run. Returns False if already claimed."""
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
        self._conn.execute(
            "DELETE FROM claims WHERE repo = ? AND ticket_number = ?",
            (repo, ticket_number),
        )
        self._conn.commit()

    def is_claimed(self, repo: str, ticket_number: int) -> bool:
        row = self._conn.execute(
            "SELECT 1 FROM claims WHERE repo = ? AND ticket_number = ?",
            (repo, ticket_number),
        ).fetchone()
        return row is not None

    # -- Runs -----------------------------------------------------------------

    def insert_run(self, run: Run) -> None:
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
        self._conn.execute(
            f"UPDATE runs SET {', '.join(sets)} WHERE id = ?", vals
        )
        self._conn.commit()

    def get_run(self, run_id: str) -> Run | None:
        row = self._conn.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
        return _row_to_run(row) if row else None

    def get_active_runs(self) -> list[Run]:
        rows = self._conn.execute(
            "SELECT * FROM runs WHERE status IN ('queued', 'running')"
        ).fetchall()
        return [_row_to_run(r) for r in rows]

    def get_runs_for_ticket(self, repo: str, ticket_number: int) -> list[Run]:
        rows = self._conn.execute(
            "SELECT * FROM runs WHERE repo = ? AND ticket_number = ? ORDER BY attempt",
            (repo, ticket_number),
        ).fetchall()
        return [_row_to_run(r) for r in rows]

    def count_active_runs_on_node(self, worker_node: str) -> int:
        row = self._conn.execute(
            "SELECT COUNT(*) FROM runs WHERE worker_node = ? AND status IN ('queued', 'running')",
            (worker_node,),
        ).fetchone()
        return row[0]

    def count_active_runs_for_provider(self, provider: str) -> int:
        row = self._conn.execute(
            "SELECT COUNT(*) FROM runs WHERE provider = ? AND status IN ('queued', 'running')",
            (provider,),
        ).fetchone()
        return row[0]

    def abort_stale_runs(self) -> list[Run]:
        """Mark all running/queued Runs as aborted (crash recovery)."""
        rows = self._conn.execute(
            "SELECT * FROM runs WHERE status IN ('queued', 'running')"
        ).fetchall()
        stale = [_row_to_run(r) for r in rows]
        if stale:
            now = _now_str()
            self._conn.execute(
                "UPDATE runs SET status = 'aborted', finished_at = ?, error = 'crash recovery' "
                "WHERE status IN ('queued', 'running')",
                (now,),
            )
            # Release all claims for aborted runs
            for run in stale:
                self.release_claim(run.repo, run.ticket_number)
            self._conn.commit()
        return stale

    # -- Provider cooldowns ---------------------------------------------------

    def set_cooldown(self, provider: str, until: datetime, reason: str = "") -> None:
        self._conn.execute(
            "INSERT OR REPLACE INTO provider_cooldowns (provider, until, reason) VALUES (?, ?, ?)",
            (provider, _dt_str(until), reason),
        )
        self._conn.commit()

    def get_cooldown(self, provider: str) -> datetime | None:
        row = self._conn.execute(
            "SELECT until FROM provider_cooldowns WHERE provider = ?", (provider,)
        ).fetchone()
        if row is None:
            return None
        until = datetime.fromisoformat(row["until"])
        if until <= datetime.now(timezone.utc):
            self._conn.execute(
                "DELETE FROM provider_cooldowns WHERE provider = ?", (provider,)
            )
            self._conn.commit()
            return None
        return until

    def clear_cooldown(self, provider: str) -> None:
        self._conn.execute(
            "DELETE FROM provider_cooldowns WHERE provider = ?", (provider,)
        )
        self._conn.commit()

    def is_provider_cooling(self, provider: str) -> bool:
        return self.get_cooldown(provider) is not None


# -- Helpers ------------------------------------------------------------------


def _now_str() -> str:
    return datetime.now(timezone.utc).isoformat()


def _dt_str(dt: datetime | None) -> str | None:
    return dt.isoformat() if dt else None


def _row_to_run(row: sqlite3.Row) -> Run:
    d = dict(row)
    d["task"] = TaskType(d["task"])
    d["status"] = RunStatus(d["status"])
    if d.get("summary_artifact"):
        d["summary_artifact"] = json.loads(d["summary_artifact"])
    # Drop the created_at column which is not in the model
    d.pop("created_at", None)
    return Run.model_validate(d)
