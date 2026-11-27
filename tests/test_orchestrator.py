"""Integration tests at the TicketTracker + Runner seams against real SQLite."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

from localorchestra.config import (
    OrchestratorConfig,
    ProjectConfig,
    ProviderConfig,
    WorkerNodeConfig,
    load_config,
)
from localorchestra.db import Database
from localorchestra.models import RunStatus, Ticket, TicketState
from localorchestra.orchestrator import BOT_ASSIGNEE, Orchestrator
from localorchestra.provider import ClaudeAdapter, FakeProvider
from localorchestra.runner import FakeRunner
from localorchestra.tracker import FakeTracker


def _make_orchestrator(
    *,
    tracker: FakeTracker | None = None,
    runner: FakeRunner | None = None,
    provider: FakeProvider | None = None,
    check_commands: list[str] | None = None,
) -> tuple[Orchestrator, FakeTracker, FakeRunner, Database]:
    db = Database(":memory:")
    t = tracker or FakeTracker()
    r = runner or FakeRunner()
    p = provider or FakeProvider("claude")
    config = OrchestratorConfig(
        projects=[
            ProjectConfig(
                repo="Gelmi/DemoRepo",
                check_commands=check_commands or ["uv run pytest"],
            )
        ],
        providers=[ProviderConfig(name="claude", cli_command="claude", max_concurrent=1)],
        worker_nodes=[WorkerNodeConfig(name="local-lxc", transport="local", priority=1, max_concurrent=1)],
    )
    orch = Orchestrator(
        config=config,
        db=db,
        tracker=t,
        providers={"claude": p},
        runners={"local-lxc": r},
    )
    return orch, t, r, db


def test_dispatches_unblocked_ready_ticket_to_draft_pr() -> None:
    tracker = FakeTracker()
    tracker.add_ticket(
        Ticket(
            repo="Gelmi/DemoRepo",
            number=10,
            title="Add health endpoint",
            body="## Agent Brief\n\nExpose /health returning 200 OK.",
            labels=[TicketState.READY_FOR_AGENT.value],
        ),
        open_blockers=0,
    )
    orch, _, runner, db = _make_orchestrator(tracker=tracker)

    runs = orch.tick()

    assert len(runs) == 1
    run = runs[0]
    assert run.status == RunStatus.SUCCEEDED
    assert run.ticket_number == 10
    assert run.pr_number == 100

    # Branch was pushed outside the container and workdir cleaned up
    assert len(runner.pushed_branches) == 1
    assert runner.pushed_branches[0][1] == "orch/10-add-health-endpoint"
    assert len(runner.cleaned_workdirs) == 1

    # Draft PR opened with Closes #10 and /pr template sections
    assert len(tracker.prs) == 1
    pr = tracker.prs[0]
    assert pr["draft"] is True
    assert pr["closes_issue"] == 10
    assert "## Summary" in pr["body"]
    assert "## Evidence" in pr["body"]
    assert "## Merge Danger" in pr["body"]

    # Ticket was claimed on tracker
    assert tracker.tickets[("Gelmi/DemoRepo", 10)].assignee == BOT_ASSIGNEE
    db.close()


def test_skips_blocked_and_non_ready_tickets() -> None:
    tracker = FakeTracker()
    tracker.add_ticket(
        Ticket(
            repo="Gelmi/DemoRepo",
            number=11,
            title="Blocked feature",
            labels=[TicketState.READY_FOR_AGENT.value],
        ),
        open_blockers=1,
    )
    tracker.add_ticket(
        Ticket(
            repo="Gelmi/DemoRepo",
            number=12,
            title="Needs triage item",
            labels=[TicketState.NEEDS_TRIAGE.value],
        ),
        open_blockers=0,
    )
    tracker.add_ticket(
        Ticket(
            repo="Gelmi/DemoRepo",
            number=13,
            title="Already assigned",
            labels=[TicketState.READY_FOR_AGENT.value],
            assignee="someone-else",
        ),
        open_blockers=0,
    )
    orch, _, runner, db = _make_orchestrator(tracker=tracker)

    runs = orch.tick()

    assert runs == []
    assert runner.executions == []
    db.close()


def test_polling_again_does_not_dispatch_duplicate_run() -> None:
    tracker = FakeTracker()
    tracker.add_ticket(
        Ticket(
            repo="Gelmi/DemoRepo",
            number=20,
            title="Idempotent dispatch",
            labels=[TicketState.READY_FOR_AGENT.value],
        ),
        open_blockers=0,
    )
    orch, _, runner, db = _make_orchestrator(tracker=tracker)

    first_runs = orch.tick()
    second_runs = orch.tick()

    assert len(first_runs) == 1
    assert second_runs == []
    assert len(runner.executions) == 1

    # Even if GitHub assignee were cleared externally while claim exists in SQLite,
    # DB claim still blocks duplicate dispatch.
    tracker.tickets[("Gelmi/DemoRepo", 20)].assignee = None
    third_runs = orch.tick()
    assert third_runs == []
    assert len(runner.executions) == 1
    db.close()


def test_failed_run_releases_claim_and_opens_no_pr() -> None:
    tracker = FakeTracker()
    tracker.add_ticket(
        Ticket(
            repo="Gelmi/DemoRepo",
            number=30,
            title="Failing task",
            labels=[TicketState.READY_FOR_AGENT.value],
        ),
        open_blockers=0,
    )
    runner = FakeRunner(succeed=False)
    orch, _, _, db = _make_orchestrator(tracker=tracker, runner=runner)

    runs = orch.tick()

    assert len(runs) == 1
    assert runs[0].status == RunStatus.FAILED
    assert tracker.prs == []
    assert tracker.tickets[("Gelmi/DemoRepo", 30)].assignee is None
    assert db.is_claimed("Gelmi/DemoRepo", 30) is False
    assert len(runner.cleaned_workdirs) == 1
    db.close()


def test_push_failure_marks_run_failed_and_releases_claim() -> None:
    tracker = FakeTracker()
    tracker.add_ticket(
        Ticket(
            repo="Gelmi/DemoRepo",
            number=31,
            title="Push fails",
            labels=[TicketState.READY_FOR_AGENT.value],
        ),
        open_blockers=0,
    )
    runner = FakeRunner(succeed=True, push_succeed=False)
    orch, _, _, db = _make_orchestrator(tracker=tracker, runner=runner)

    runs = orch.tick()

    assert len(runs) == 1
    assert runs[0].status == RunStatus.FAILED
    assert tracker.prs == []
    assert db.is_claimed("Gelmi/DemoRepo", 31) is False
    db.close()


def test_prompt_injects_conventions_brief_tdd_and_pr_contract() -> None:
    tracker = FakeTracker()
    tracker.add_ticket(
        Ticket(
            repo="Gelmi/DemoRepo",
            number=40,
            title="Add parser",
            body="Must handle empty lines cleanly.",
            labels=[TicketState.READY_FOR_AGENT.value],
        ),
        open_blockers=0,
    )
    orch, _, runner, db = _make_orchestrator(
        tracker=tracker,
        check_commands=["uv run pytest", "uv run ruff check"],
    )

    orch.tick()

    prompt = runner.executions[0]["prompt"]
    assert "AGENTS.md" in prompt
    assert "GLOSSARY.md" in prompt
    assert "docs/adr/" in prompt
    assert "Issue #40: Add parser" in prompt
    assert "Must handle empty lines cleanly." in prompt
    assert "uv run pytest" in prompt
    assert "/run/summary.json" in prompt
    assert "Merge Danger" in prompt
    db.close()


def test_cooldown_prevents_dispatch_until_cleared() -> None:
    tracker = FakeTracker()
    tracker.add_ticket(
        Ticket(
            repo="Gelmi/DemoRepo",
            number=50,
            title="Waiting on quota",
            labels=[TicketState.READY_FOR_AGENT.value],
        ),
        open_blockers=0,
    )
    orch, _, runner, db = _make_orchestrator(tracker=tracker)
    db.set_cooldown("claude", datetime.now(timezone.utc) + timedelta(minutes=30), "429")

    assert orch.tick() == []
    assert runner.executions == []

    db.clear_cooldown("claude")
    runs = orch.tick()
    assert len(runs) == 1
    db.close()


def test_claude_adapter_detects_rate_limits_and_builds_headless_command() -> None:
    adapter = ClaudeAdapter()
    cmd = adapter.build_container_command("/run/prompt.txt")
    joined = " ".join(cmd)
    assert "claude" in joined
    assert "--print" in joined
    assert "/run/prompt.txt" in joined

    res_429 = adapter.parse_result(1, "", "Error: 429 Too Many Requests - rate limit exceeded")
    assert res_429.success is False
    assert res_429.rate_limited is True

    res_err = adapter.parse_result(1, "", "SyntaxError in module")
    assert res_err.success is False
    assert res_err.rate_limited is False


def test_load_config_from_json(tmp_path: Path) -> None:
    cfg_file = tmp_path / "config.json"
    cfg_file.write_text(
        '{"projects": [{"repo": "Gelmi/Demo"}], '
        '"providers": [{"name": "claude", "cli_command": "claude"}], '
        '"worker_nodes": [{"name": "local-lxc", "transport": "local"}]}',
        encoding="utf-8",
    )
    cfg = load_config(cfg_file)
    assert cfg.projects[0].repo == "Gelmi/Demo"
    assert cfg.providers[0].name == "claude"
    assert cfg.worker_nodes[0].name == "local-lxc"
