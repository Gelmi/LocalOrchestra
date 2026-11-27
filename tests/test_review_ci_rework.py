"""Integration tests for cold cross-provider review, CI wait, and rework loop (#4)."""

from __future__ import annotations

from localorchestra.config import (
    OrchestratorConfig,
    ProjectConfig,
    ProviderConfig,
    WorkerNodeConfig,
)
from localorchestra.db import Database
from localorchestra.models import (
    CiCheckResult,
    CiStatus,
    PrWorkflowState,
    ReviewVerdict,
    RunStatus,
    TaskType,
    Ticket,
    TicketState,
)
from localorchestra.orchestrator import Orchestrator
from localorchestra.provider import AgyGeminiAdapter, ClaudeAdapter, CodexAdapter
from localorchestra.runner import FakeRunner
from localorchestra.tracker import FakeTracker


def _setup_multi_provider_orch(
    *,
    runner: FakeRunner | None = None,
    only_one_provider: bool = False,
) -> tuple[Orchestrator, FakeTracker, FakeRunner, Database]:
    db = Database(":memory:")
    tracker = FakeTracker()
    r = runner or FakeRunner()
    providers_cfg = [ProviderConfig(name="claude", cli_command="claude")]
    adapters = {"claude": ClaudeAdapter()}
    if not only_one_provider:
        providers_cfg.extend(
            [
                ProviderConfig(name="agy-gemini", cli_command="agy"),
                ProviderConfig(name="codex", cli_command="codex"),
            ]
        )
        adapters["agy-gemini"] = AgyGeminiAdapter()
        adapters["codex"] = CodexAdapter()

    config = OrchestratorConfig(
        projects=[ProjectConfig(repo="Gelmi/DemoRepo", check_commands=["uv run pytest"])],
        providers=providers_cfg,
        worker_nodes=[WorkerNodeConfig(name="local-lxc", max_concurrent=2)],
        # Even if claude is listed first for REVIEW, cross-provider rule must avoid implement_provider
        task_preferences={
            TaskType.IMPLEMENT: ["claude", "agy-gemini"],
            TaskType.REVIEW: ["claude", "agy-gemini", "codex"],
            TaskType.REWORK: ["claude", "codex", "agy-gemini"],
        },
        max_rework_cycles=3,
    )
    orch = Orchestrator(
        config=config,
        db=db,
        tracker=tracker,
        providers=adapters,
        runners={"local-lxc": r},
    )
    return orch, tracker, r, db


def test_ci_pending_waits_ci_fail_triggers_rework_and_pass_promotes_ready_pr() -> None:
    orch, tracker, runner, db = _setup_multi_provider_orch()
    tracker.add_ticket(
        Ticket(
            repo="Gelmi/DemoRepo",
            number=201,
            title="Full lifecycle",
            body="## Agent Brief\n\nDeliver end-to-end feature.",
            labels=[TicketState.READY_FOR_AGENT.value],
        )
    )

    # Tick 1: implement opens Draft PR #100
    runs = orch.tick()
    assert len(runs) == 1
    assert runs[0].task == TaskType.IMPLEMENT
    assert runs[0].provider == "claude"
    assert tracker.prs[0]["draft"] is True

    # Tick 2: CI pending -> waits, no review or rework dispatched
    tracker.set_ci_result("Gelmi/DemoRepo", 100, CiCheckResult(status=CiStatus.PENDING))
    assert orch.tick() == []

    # Tick 3: CI failed -> goes straight to rework (zero review runs spent!)
    tracker.set_ci_result(
        "Gelmi/DemoRepo",
        100,
        CiCheckResult(status=CiStatus.FAILED, details="Failed checks: pytest"),
    )
    rework_runs = orch.tick()
    assert len(rework_runs) == 1
    assert rework_runs[0].task == TaskType.REWORK
    assert rework_runs[0].provider == "codex"  # escalated away from claude
    assert "Failed checks: pytest" in runner.executions[-1]["prompt"]
    assert runner.executions[-1]["checkout_existing"] is True

    # Tick 4: CI passed -> cold cross-provider review (avoids claude)
    tracker.set_ci_result("Gelmi/DemoRepo", 100, CiCheckResult(status=CiStatus.PASSED))
    review_runs = orch.tick()
    assert len(review_runs) == 1
    assert review_runs[0].task == TaskType.REVIEW
    assert review_runs[0].provider == "agy-gemini"  # cross-provider!
    assert runner.executions[-1]["summary_model"] is ReviewVerdict

    # Review passed: two-axis comment posted, PR marked Ready (never merged per ADR-0002)
    assert len(tracker.pr_comments) == 1
    assert "### Standards" in tracker.pr_comments[0][2]
    assert "### Spec" in tracker.pr_comments[0][2]
    assert 100 in tracker.ready_prs
    assert tracker.prs[0]["draft"] is False
    assert tracker.prs[0]["merged"] is False

    wf = db.get_pr_workflow("Gelmi/DemoRepo", 201)
    assert wf is not None and wf.state == PrWorkflowState.COMPLETED
    db.close()


def test_cold_review_falls_back_when_only_one_provider_available() -> None:
    orch, tracker, _, db = _setup_multi_provider_orch(only_one_provider=True)
    tracker.add_ticket(
        Ticket(
            repo="Gelmi/DemoRepo",
            number=202,
            title="Single provider fallback",
            labels=[TicketState.READY_FOR_AGENT.value],
        )
    )

    orch.tick()  # implement with claude
    review_runs = orch.tick()  # CI=NONE -> cold review falls back to claude

    assert len(review_runs) == 1
    assert review_runs[0].task == TaskType.REVIEW
    assert review_runs[0].provider == "claude"
    assert 100 in tracker.ready_prs
    db.close()


def test_three_failed_rework_cycles_escalate_to_ready_for_human() -> None:
    failing_review = FakeRunner(
        review_verdict=ReviewVerdict(
            passed=False,
            standards="Duplicated helper in handler.",
            spec="Missing edge-case check.",
            summary="FAIL",
        )
    )
    orch, tracker, _, db = _setup_multi_provider_orch(runner=failing_review)
    tracker.add_ticket(
        Ticket(
            repo="Gelmi/DemoRepo",
            number=203,
            title="Stubborn defect",
            labels=[TicketState.READY_FOR_AGENT.value],
        )
    )

    # Tick 1: implement
    orch.tick()

    # Cycles 1, 2, 3: review fails -> rework executes
    for expected_attempt in (1, 2, 3):
        rev = orch.tick()
        assert [r.task for r in rev] == [TaskType.REVIEW]
        rew = orch.tick()
        assert [r.task for r in rew] == [TaskType.REWORK]
        assert rew[0].attempt == expected_attempt
        assert rew[0].status == RunStatus.SUCCEEDED

    # 4th review fails -> hits max_rework_cycles=3 -> next tick escalates to ready-for-human
    rev4 = orch.tick()
    assert [r.task for r in rev4] == [TaskType.REVIEW]
    assert orch.tick() == []

    ticket = tracker.tickets[("Gelmi/DemoRepo", 203)]
    assert TicketState.READY_FOR_HUMAN.value in ticket.labels
    assert TicketState.READY_FOR_AGENT.value not in ticket.labels
    assert ticket.assignee is None
    assert db.is_claimed("Gelmi/DemoRepo", 203) is False
    assert any("3 rework cycle(s)" in c[2] for c in tracker.comments)

    wf = db.get_pr_workflow("Gelmi/DemoRepo", 203)
    assert wf is not None and wf.state == PrWorkflowState.READY_FOR_HUMAN
    # Subsequent ticks do nothing
    assert orch.tick() == []
    db.close()
