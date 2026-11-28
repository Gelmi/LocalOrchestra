"""Integration tests at the TicketTracker + Runner seams against real SQLite."""

from __future__ import annotations

from pathlib import Path

from localorchestra.config import (
    OrchestratorConfig,
    ProjectConfig,
    ProviderConfig,
    WorkerNodeConfig,
    load_config,
)
from localorchestra.db import Database
from localorchestra.models import Run, RunStatus, TaskType, Ticket, TicketState
from localorchestra.orchestrator import Orchestrator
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
        worker_nodes=[WorkerNodeConfig(name="local-lxc", transport="local", max_concurrent=1)],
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

    assert len(runner.pushed_branches) == 1
    assert runner.pushed_branches[0][1] == "orch/10-add-health-endpoint"
    assert len(runner.cleaned_workdirs) == 1

    assert len(tracker.prs) == 1
    pr = tracker.prs[0]
    assert pr["draft"] is True
    assert pr["closes_issue"] == 10
    assert "## Summary" in pr["body"]
    assert "## Evidence" in pr["body"]
    assert "## Merge Danger" in pr["body"]

    assert tracker.tickets[("Gelmi/DemoRepo", 10)].assignee == tracker.assignee_name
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


def test_polling_skips_claimed_or_actively_running_tickets() -> None:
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
    tracker.add_ticket(
        Ticket(
            repo="Gelmi/DemoRepo",
            number=21,
            title="Already running in background",
            labels=[TicketState.READY_FOR_AGENT.value],
        ),
        open_blockers=0,
    )
    orch, _, runner, db = _make_orchestrator(tracker=tracker)
    orch.config.providers[0].max_concurrent = 2
    orch.config.worker_nodes[0].max_concurrent = 2

    # Pre-seed ticket #21 as actively running (without a claim row) to test active-Run guard
    db.insert_run(
        Run(
            id="active-run-21",
            repo="Gelmi/DemoRepo",
            ticket_number=21,
            task=TaskType.IMPLEMENT,
            provider="claude",
            worker_node="local-lxc",
            status=RunStatus.RUNNING,
        )
    )

    first_runs = orch.tick()
    # Only ticket #20 ran implement once; #21 was skipped because of its active Run
    assert len(first_runs) == 1
    assert first_runs[0].ticket_number == 20
    assert first_runs[0].task == TaskType.IMPLEMENT

    # Subsequent ticks advance #20 through review -> completed, never dispatching a duplicate implement
    second_runs = orch.tick()
    assert [r.task for r in second_runs] == [TaskType.REVIEW]
    assert orch.tick() == []

    # Clearing assignee externally still does not bypass SQLite claim
    tracker.tickets[("Gelmi/DemoRepo", 20)].assignee = None
    assert orch.tick() == []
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


def test_missing_summary_artifact_fails_run_without_opening_pr() -> None:
    tracker = FakeTracker()
    tracker.add_ticket(
        Ticket(
            repo="Gelmi/DemoRepo",
            number=32,
            title="Missing artifact",
            labels=[TicketState.READY_FOR_AGENT.value],
        ),
        open_blockers=0,
    )
    runner = FakeRunner(succeed=True, missing_summary=True)
    orch, _, _, db = _make_orchestrator(tracker=tracker, runner=runner)

    runs = orch.tick()

    assert len(runs) == 1
    assert runs[0].status == RunStatus.FAILED
    assert tracker.prs == []
    assert runner.pushed_branches == []
    assert db.is_claimed("Gelmi/DemoRepo", 32) is False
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
    assert "fake push failure" in (runs[0].error or "")
    assert tracker.prs == []
    assert db.is_claimed("Gelmi/DemoRepo", 31) is False

    # Repeated push failures escalate to ready-for-human after max_rework_cycles instead of looping forever
    orch.tick()
    orch.tick()
    ticket = tracker.tickets[("Gelmi/DemoRepo", 31)]
    assert TicketState.READY_FOR_HUMAN.value in ticket.labels
    assert TicketState.READY_FOR_AGENT.value not in ticket.labels
    assert len(db.list_escalated_tickets()) == 1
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


def test_claude_adapter_builds_headless_command() -> None:
    adapter = ClaudeAdapter()
    cmd = adapter.build_container_command("/run/prompt.txt")
    joined = " ".join(cmd)
    assert "claude" in joined
    assert "--print" in joined
    assert "/run/prompt.txt" in joined

    res_err = adapter.parse_result(1, "", "SyntaxError in module")
    assert res_err.success is False
    assert "SyntaxError" in res_err.error


def test_load_config_from_yaml(tmp_path: Path) -> None:
    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text(
        """
projects:
  - repo: Gelmi/Demo
    check_commands: ["uv run pytest"]
providers:
  - name: claude
    cli_command: claude
worker_nodes:
  - name: local-lxc
    transport: local
""".strip(),
        encoding="utf-8",
    )
    cfg = load_config(cfg_file)
    assert cfg.projects[0].repo == "Gelmi/Demo"
    assert cfg.projects[0].check_commands == ["uv run pytest"]
    assert cfg.providers[0].name == "claude"
    assert cfg.worker_nodes[0].name == "local-lxc"
