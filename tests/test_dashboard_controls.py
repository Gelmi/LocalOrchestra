"""ASGI + Orchestrator integration tests for Dashboard Controls and Packaging (#9)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

from fastapi.testclient import TestClient

from localorchestra.config import (
    OrchestratorConfig,
    ProjectConfig,
    ProviderConfig,
    WorkerNodeConfig,
    load_config,
)
from localorchestra.dashboard import create_dashboard_app
from localorchestra.db import Database
from localorchestra.models import (
    PrLifecycle,
    PrStage,
    Run,
    RunStatus,
    TaskType,
    Ticket,
    TicketState,
)
from localorchestra.orchestrator import Orchestrator
from localorchestra.provider import ClaudeAdapter, FakeProvider
from localorchestra.runner import FakeRunner, RunnerResult
from localorchestra.tracker import FakeTracker

_REPO_ROOT = Path(__file__).resolve().parent.parent


def _setup_app(tmp_path: Path) -> tuple[TestClient, Orchestrator, Database, FakeTracker, FakeRunner]:
    db = Database(":memory:")
    tracker = FakeTracker()
    runner = FakeRunner()
    config = OrchestratorConfig(
        projects=[ProjectConfig(repo="Gelmi/DemoRepo")],
        providers=[ProviderConfig(name="claude", cli_command="claude", max_concurrent=2)],
        worker_nodes=[WorkerNodeConfig(name="local-lxc", max_concurrent=2)],
        log_dir=str(tmp_path / "logs"),
    )
    orch = Orchestrator(
        config=config,
        db=db,
        tracker=tracker,
        providers={"claude": ClaudeAdapter()},
        runners={"local-lxc": runner},
    )
    app = create_dashboard_app(config, db, {"local-lxc": runner}, orchestrator=orch)
    return TestClient(app), orch, db, tracker, runner


def test_dashboard_pause_and_resume_halt_and_resume_dispatching(tmp_path: Path) -> None:
    client, orch, db, tracker, runner = _setup_app(tmp_path)
    tracker.add_ticket(
        Ticket(repo="Gelmi/DemoRepo", number=1, title="Queued work", labels=[TicketState.READY_FOR_AGENT.value])
    )

    # Seed an already-running Run to verify pause never kills in-flight work
    db.insert_run(
        Run(
            id="already-running-1",
            repo="Gelmi/DemoRepo",
            ticket_number=99,
            task=TaskType.IMPLEMENT,
            provider="claude",
            worker_node="local-lxc",
            status=RunStatus.RUNNING,
        )
    )

    pause_resp = client.post("/controls/pause")
    assert pause_resp.status_code == 200
    assert "PAUSED" in pause_resp.text
    assert db.is_paused() is True

    # New dispatching is halted while already-running Run remains RUNNING
    assert orch.tick() == []
    assert runner.executions == []
    assert db.get_run("already-running-1").status == RunStatus.RUNNING  # type: ignore[union-attr]

    resume_resp = client.post("/controls/pause")
    assert resume_resp.status_code == 200
    assert "RUNNING" in resume_resp.text
    assert db.is_paused() is False

    runs = orch.tick()
    assert len(runs) == 1
    assert runs[0].ticket_number == 1
    db.close()


def test_dashboard_clear_cooldown_makes_provider_immediately_eligible(tmp_path: Path) -> None:
    client, orch, db, tracker, _ = _setup_app(tmp_path)
    tracker.add_ticket(
        Ticket(repo="Gelmi/DemoRepo", number=2, title="Blocked by cooldown", labels=[TicketState.READY_FOR_AGENT.value])
    )
    db.set_cooldown("claude", datetime.now(UTC) + timedelta(minutes=30), "429")
    assert orch.tick() == []

    resp = client.post("/controls/providers/claude/clear-cooldown")
    assert resp.status_code == 200
    assert "available" in resp.text
    assert db.is_provider_cooling("claude") is False

    runs = orch.tick()
    assert len(runs) == 1
    assert runs[0].provider == "claude"
    db.close()


def test_dashboard_cancel_active_run_and_requeue_ticket(tmp_path: Path) -> None:
    client, orch, db, tracker, runner = _setup_app(tmp_path)
    t3 = Ticket(
        repo="Gelmi/DemoRepo",
        number=3,
        title="Active run to cancel",
        labels=[TicketState.READY_FOR_AGENT.value],
        assignee=tracker.assignee_name,
    )
    tracker.add_ticket(t3)
    db.try_claim("Gelmi/DemoRepo", 3, "run-cancel-3")
    db.insert_run(
        Run(
            id="run-cancel-3",
            repo="Gelmi/DemoRepo",
            ticket_number=3,
            task=TaskType.IMPLEMENT,
            provider="claude",
            worker_node="local-lxc",
            status=RunStatus.RUNNING,
        )
    )
    runner.orphaned_containers = {"run-cancel-3"}

    cancel_resp = client.post("/controls/runs/run-cancel-3/cancel")
    assert cancel_resp.status_code == 200
    assert "aborted" in cancel_resp.text
    assert db.get_run("run-cancel-3").status == RunStatus.ABORTED  # type: ignore[union-attr]
    assert "run-cancel-3" in runner.cleaned_orphans
    assert db.is_claimed("Gelmi/DemoRepo", 3) is False
    assert tracker.tickets[("Gelmi/DemoRepo", 3)].assignee is None

    # Escalated ticket (#4) requeued from ready-for-human returns to Frontier
    t4 = Ticket(
        repo="Gelmi/DemoRepo",
        number=4,
        title="Escalated ticket",
        labels=[TicketState.READY_FOR_HUMAN.value],
        assignee=tracker.assignee_name,
    )
    tracker.add_ticket(t4)
    db.record_escalated_ticket("Gelmi/DemoRepo", 4, "Escalated ticket", "max retries")
    db.upsert_pr_lifecycle(
        PrLifecycle(
            repo="Gelmi/DemoRepo",
            ticket_number=4,
            pr_number=55,
            branch="orch/4-escalated",
            implement_provider="claude",
            tried_providers=["claude"],
            stage=PrStage.READY_FOR_HUMAN,
            rework_count=3,
        )
    )

    req_resp = client.post("/controls/tickets/requeue", data={"repo": "Gelmi/DemoRepo", "ticket_number": "4"})
    assert req_resp.status_code == 200
    assert TicketState.READY_FOR_AGENT.value in tracker.tickets[("Gelmi/DemoRepo", 4)].labels
    assert TicketState.READY_FOR_HUMAN.value not in tracker.tickets[("Gelmi/DemoRepo", 4)].labels
    assert tracker.tickets[("Gelmi/DemoRepo", 4)].assignee is None
    assert db.list_escalated_tickets() == []

    # Cancelled (#3) and requeued PR-backed (#4) tickets are both dispatched on the next tick
    tick_runs = orch.tick()
    assert {r.ticket_number: r.task for r in tick_runs} == {
        3: TaskType.IMPLEMENT,
        4: TaskType.REWORK,
    }
    assert all(r.status == RunStatus.SUCCEEDED for r in tick_runs)
    db.close()


def test_cancel_run_during_execution_stays_aborted_without_escalating(tmp_path: Path) -> None:
    import threading

    db = Database(":memory:")
    tracker = FakeTracker()
    tracker.add_ticket(
        Ticket(
            repo="Gelmi/DemoRepo",
            number=5,
            title="Cancel while running",
            labels=[TicketState.READY_FOR_AGENT.value],
        )
    )
    config = OrchestratorConfig(
        projects=[ProjectConfig(repo="Gelmi/DemoRepo")],
        providers=[ProviderConfig(name="claude", cli_command="claude")],
        worker_nodes=[WorkerNodeConfig(name="local-lxc")],
    )
    started = threading.Event()
    release_worker = threading.Event()

    class BlockingRunner(FakeRunner):
        def execute(self, **kwargs):  # type: ignore[override]
            started.set()
            release_worker.wait(timeout=5)
            return RunnerResult(success=False, returncode=137, error="container killed")

    runner = BlockingRunner()
    orch = Orchestrator(
        config=config,
        db=db,
        tracker=tracker,
        providers={"claude": FakeProvider("claude")},
        runners={"local-lxc": runner},
    )

    runs_out: list[Run] = []
    worker = threading.Thread(target=lambda: runs_out.extend(orch.tick()))
    worker.start()
    try:
        assert started.wait(timeout=5)
        active = [r for r in db.list_recent_runs() if r.status == RunStatus.RUNNING]
        assert len(active) == 1
        cancelled = orch.cancel_run(active[0].id)
        assert cancelled is not None and cancelled.status == RunStatus.ABORTED
    finally:
        release_worker.set()
        worker.join(timeout=5)

    final_run = db.get_run(active[0].id)
    assert final_run is not None
    assert final_run.status == RunStatus.ABORTED
    assert db.list_escalated_tickets() == []
    assert db.is_claimed("Gelmi/DemoRepo", 5) is False
    db.close()


def test_requeue_pre_pr_escalated_ticket_resets_failure_budget(tmp_path: Path) -> None:
    db = Database(":memory:")
    tracker = FakeTracker()
    tracker.add_ticket(
        Ticket(
            repo="Gelmi/DemoRepo",
            number=6,
            title="Pre-PR stalled ticket",
            labels=[TicketState.READY_FOR_HUMAN.value],
        )
    )
    for idx in range(3):
        db.insert_run(
            Run(
                id=f"old-fail-{idx}",
                repo="Gelmi/DemoRepo",
                ticket_number=6,
                task=TaskType.IMPLEMENT,
                provider="claude",
                worker_node="local-lxc",
                status=RunStatus.FAILED,
                error="boom",
            )
        )
    db.record_escalated_ticket("Gelmi/DemoRepo", 6, "Pre-PR stalled ticket", "failed 3 times")

    config = OrchestratorConfig(
        projects=[ProjectConfig(repo="Gelmi/DemoRepo")],
        providers=[ProviderConfig(name="claude", cli_command="claude")],
        worker_nodes=[WorkerNodeConfig(name="local-lxc")],
    )
    runner = FakeRunner(succeed=False)
    orch = Orchestrator(
        config=config,
        db=db,
        tracker=tracker,
        providers={"claude": FakeProvider("claude")},
        runners={"local-lxc": runner},
    )

    assert orch.requeue_ticket("Gelmi/DemoRepo", 6) is True
    assert db.count_failed_runs("Gelmi/DemoRepo", 6, TaskType.IMPLEMENT) == 0

    runs = orch.tick()
    assert len(runs) == 1
    assert runs[0].status == RunStatus.FAILED
    # One failure after requeue should NOT immediately re-escalate (budget is fresh = 3)
    assert db.list_escalated_tickets() == []
    assert TicketState.READY_FOR_AGENT.value in tracker.tickets[("Gelmi/DemoRepo", 6)].labels
    db.close()


def test_requeue_awaiting_review_pr_preserves_lifecycle_and_dispatches_review() -> None:
    db = Database(":memory:")
    tracker = FakeTracker()
    tracker.add_ticket(
        Ticket(
            repo="Gelmi/DemoRepo",
            number=7,
            title="PR already open in review",
            labels=[TicketState.READY_FOR_AGENT.value],
        )
    )
    db.upsert_pr_lifecycle(
        PrLifecycle(
            repo="Gelmi/DemoRepo",
            ticket_number=7,
            pr_number=77,
            branch="orch/7-existing-pr",
            implement_provider="claude",
            tried_providers=["claude"],
            stage=PrStage.AWAITING_REVIEW,
            rework_count=1,
        )
    )
    config = OrchestratorConfig(
        projects=[ProjectConfig(repo="Gelmi/DemoRepo")],
        providers=[ProviderConfig(name="claude", cli_command="claude")],
        worker_nodes=[WorkerNodeConfig(name="local-lxc")],
    )
    runner = FakeRunner(succeed=True)
    orch = Orchestrator(
        config=config,
        db=db,
        tracker=tracker,
        providers={"claude": FakeProvider("claude")},
        runners={"local-lxc": runner},
    )

    assert orch.requeue_ticket("Gelmi/DemoRepo", 7) is True
    lifecycle = db.get_pr_lifecycle("Gelmi/DemoRepo", 7)
    assert lifecycle is not None
    assert lifecycle.pr_number == 77
    assert lifecycle.stage == PrStage.AWAITING_REVIEW
    assert lifecycle.rework_count == 0
    assert lifecycle.tried_providers == []

    runs = orch.tick()
    assert len(runs) == 1
    assert runs[0].task == TaskType.REVIEW
    assert runs[0].pr_number == 77
    db.close()


def test_runner_dockerfile_and_lxc_systemd_packaging_present_and_valid(tmp_path: Path) -> None:
    dockerfile = (_REPO_ROOT / "deploy" / "runner" / "Dockerfile").read_text(encoding="utf-8")
    assert "USER runner" in dockerfile
    assert "/home/runner/.gemini" in dockerfile
    assert "/home/runner/.codex" in dockerfile
    assert "/home/runner/.local/share/opencode" in dockerfile
    assert "AGY_INSTALL_URL" in dockerfile
    assert "git" in dockerfile
    assert "uv" in dockerfile
    assert "GITHUB_TOKEN" not in dockerfile
    assert "GH_TOKEN" not in dockerfile

    service = (_REPO_ROOT / "deploy" / "lxc" / "localorchestra.service").read_text(encoding="utf-8")
    assert "ExecStart=" in service
    assert "localorchestra" in service

    # Example YAML configs parse cleanly through load_config
    (tmp_path / "config.yaml").write_text(
        (_REPO_ROOT / "deploy" / "lxc" / "config.example.yaml").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    (tmp_path / "projects.yaml").write_text(
        (_REPO_ROOT / "deploy" / "lxc" / "projects.example.yaml").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    cfg = load_config(tmp_path / "config.yaml")
    assert len(cfg.projects) == 2
    assert len(cfg.providers) == 4
    assert len(cfg.worker_nodes) == 2


def test_merged_and_closed_prs_are_reconciled_and_removed_from_dashboard_queue(tmp_path: Path) -> None:
    client, orch, db, tracker, _ = _setup_app(tmp_path)
    try:
        db.try_claim("Gelmi/DemoRepo", 18, "run-18")
        db.upsert_pr_lifecycle(
            PrLifecycle(
                repo="Gelmi/DemoRepo",
                ticket_number=18,
                pr_number=20,
                branch="orch/18-health",
                implement_provider="claude",
                tried_providers=["claude"],
                stage=PrStage.COMPLETED,
                rework_count=0,
            )
        )
        db.upsert_pr_lifecycle(
            PrLifecycle(
                repo="Gelmi/DemoRepo",
                ticket_number=19,
                pr_number=21,
                branch="orch/19-closed",
                implement_provider="claude",
                tried_providers=["claude"],
                stage=PrStage.AWAITING_REVIEW,
                rework_count=0,
            )
        )

        # Before merge/close, PR #20 appears in Review-Ready PRs
        q_before = client.get("/partials/queue")
        assert q_before.status_code == 200
        assert "PR #20" in q_before.text
        assert "PR #21" in q_before.text

        # Once merged/closed on GitHub, reconciliation transitions them out of the Queue (even if paused)
        tracker.set_pr_state("Gelmi/DemoRepo", 20, "MERGED")
        tracker.set_pr_state("Gelmi/DemoRepo", 21, "CLOSED")
        db.set_paused(True)
        assert orch.tick() == []

        lc20 = db.get_pr_lifecycle("Gelmi/DemoRepo", 18)
        lc21 = db.get_pr_lifecycle("Gelmi/DemoRepo", 19)
        assert lc20 is not None and lc20.stage == PrStage.MERGED
        assert lc21 is not None and lc21.stage == PrStage.CLOSED
        assert db.is_claimed("Gelmi/DemoRepo", 18) is False

        q_after = client.get("/partials/queue")
        assert q_after.status_code == 200
        assert "PR #20" not in q_after.text
        assert "PR #21" not in q_after.text
    finally:
        orch.shutdown()
        db.close()
