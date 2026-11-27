"""Integration tests for Crash Recovery, Per-Task Timeouts, and Orphan Container Cleanup (#7)."""

from __future__ import annotations

import subprocess
from pathlib import Path

from localorchestra.config import (
    OrchestratorConfig,
    ProjectConfig,
    ProviderConfig,
    WorkerNodeConfig,
)
from localorchestra.db import Database
from localorchestra.models import (
    NodeTelemetry,
    PrLifecycle,
    PrStage,
    Run,
    RunStatus,
    TaskType,
    Ticket,
    TicketState,
)
from localorchestra.orchestrator import Orchestrator
from localorchestra.provider import ClaudeAdapter
from localorchestra.runner import DockerRunner, FakeRunner, FakeTransport
from localorchestra.tracker import FakeTracker


def test_task_timeouts_capture_logs_kill_container_and_write_log_file(tmp_path: Path) -> None:
    class TimeoutLogTransport(FakeTransport):
        def exec(self, cmd: list[str], *, cwd: str | None = None, timeout: int = 60):
            if cmd[:2] == ["docker", "logs"]:
                self.commands.append(cmd)
                return subprocess.CompletedProcess(cmd, 0, stdout="partial stdout\n", stderr="partial stderr\n")
            return super().exec(cmd, cwd=cwd, timeout=timeout)

    transport = TimeoutLogTransport(timeout_on_docker=True)
    node = WorkerNodeConfig(name="local-lxc")
    docker_runner = DockerRunner(transport, node)

    db = Database(":memory:")
    tracker = FakeTracker()
    tracker.add_ticket(
        Ticket(repo="Gelmi/DemoRepo", number=301, title="Slow task", labels=[TicketState.READY_FOR_AGENT.value])
    )
    config = OrchestratorConfig(
        implement_timeout_seconds=1800,
        review_timeout_seconds=600,
        projects=[ProjectConfig(repo="Gelmi/DemoRepo")],
        providers=[ProviderConfig(name="claude", cli_command="claude")],
        worker_nodes=[node],
        log_dir=str(tmp_path / "run-logs"),
    )
    orch = Orchestrator(
        config=config,
        db=db,
        tracker=tracker,
        providers={"claude": ClaudeAdapter()},
        runners={"local-lxc": docker_runner},
    )

    runs = orch.tick()
    assert len(runs) == 1
    run = runs[0]
    assert run.status == RunStatus.FAILED
    assert "timed out after 1800s" in (run.error or "")

    # Verify container was tagged, logs fetched before rm -f, and log persisted to disk
    docker_run = next(c for c in transport.commands if c[:2] == ["docker", "run"])
    assert f"orchestrator-run-id={run.id}" in docker_run
    assert ["docker", "logs", f"orch-{run.id}"] in transport.commands
    assert ["docker", "rm", "-f", f"orch-{run.id}"] in transport.commands

    log_file = tmp_path / "run-logs" / f"{run.id}.log"
    assert log_file.exists()
    content = log_file.read_text(encoding="utf-8")
    assert "partial stdout" in content
    assert "partial stderr" in content
    db.close()


def test_review_timeout_uses_review_timeout_seconds(tmp_path: Path) -> None:
    db = Database(":memory:")
    tracker = FakeTracker()
    tracker.add_ticket(
        Ticket(repo="Gelmi/DemoRepo", number=302, title="Review timeout check", labels=[TicketState.READY_FOR_AGENT.value])
    )
    runner = FakeRunner()
    config = OrchestratorConfig(
        implement_timeout_seconds=1800,
        review_timeout_seconds=600,
        projects=[ProjectConfig(repo="Gelmi/DemoRepo")],
        providers=[ProviderConfig(name="claude", cli_command="claude")],
        worker_nodes=[WorkerNodeConfig(name="local-lxc")],
        log_dir=str(tmp_path / "logs"),
    )
    orch = Orchestrator(
        config=config,
        db=db,
        tracker=tracker,
        providers={"claude": ClaudeAdapter()},
        runners={"local-lxc": runner},
    )

    orch.tick()  # implement (1800s)
    orch.tick()  # review (600s)

    assert runner.executions[0]["timeout_seconds"] == 1800
    assert runner.executions[1]["timeout_seconds"] == 600
    db.close()


def test_docker_runner_cleanup_orphaned_containers_handles_reachable_and_unreachable() -> None:
    class OrphanTransport(FakeTransport):
        def exec(self, cmd: list[str], *, cwd: str | None = None, timeout: int = 60):
            self.commands.append(cmd)
            if cmd[:3] == ["docker", "ps", "-a"]:
                return subprocess.CompletedProcess(
                    cmd,
                    0,
                    stdout="cid-1|stale-run-1\ncid-2|other-run-2\n",
                    stderr="",
                )
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    transport = OrphanTransport()
    runner = DockerRunner(transport, WorkerNodeConfig(name="local-lxc"))
    removed = runner.cleanup_orphaned_containers({"stale-run-1"})
    assert removed == ["stale-run-1"]
    assert ["docker", "rm", "-f", "cid-1"] in transport.commands
    assert ["docker", "rm", "-f", "cid-2"] not in transport.commands

    # Unreachable node skips cleanup gracefully
    offline_transport = OrphanTransport(telemetry=NodeTelemetry(reachable=False))
    offline_runner = DockerRunner(offline_transport, WorkerNodeConfig(name="offline-ws"))
    assert offline_runner.cleanup_orphaned_containers({"stale-run-1"}) == []


def test_startup_crash_recovery_aborts_stale_runs_cleans_orphans_and_avoids_duplicate_prs(
    tmp_path: Path,
) -> None:
    db = Database(":memory:")
    tracker = FakeTracker()

    # Ticket #401 crashed during implement (no PR yet) -> should return to Frontier
    t401 = Ticket(
        repo="Gelmi/DemoRepo",
        number=401,
        title="Interrupted implement",
        labels=[TicketState.READY_FOR_AGENT.value],
        assignee="localorchestra-bot",
    )
    tracker.add_ticket(t401)
    db.try_claim("Gelmi/DemoRepo", 401, "stale-impl-401")
    db.insert_run(
        Run(
            id="stale-impl-401",
            repo="Gelmi/DemoRepo",
            ticket_number=401,
            task=TaskType.IMPLEMENT,
            provider="claude",
            worker_node="local-lxc",
            status=RunStatus.RUNNING,
        )
    )

    # Ticket #402 crashed during cold review (Draft PR #100 already exists) -> must resume review, NOT open duplicate PR
    t402 = Ticket(
        repo="Gelmi/DemoRepo",
        number=402,
        title="Interrupted review",
        labels=[TicketState.READY_FOR_AGENT.value],
        assignee="localorchestra-bot",
    )
    tracker.add_ticket(t402)
    pr_num = tracker.create_draft_pr("Gelmi/DemoRepo", head="orch/402-interrupted-review", title="PR 402", body="Body", closes_issue=402)
    db.try_claim("Gelmi/DemoRepo", 402, "stale-rev-402")
    db.insert_run(
        Run(
            id="stale-rev-402",
            repo="Gelmi/DemoRepo",
            ticket_number=402,
            task=TaskType.REVIEW,
            provider="claude",
            worker_node="local-lxc",
            status=RunStatus.RUNNING,
            pr_number=pr_num,
        )
    )
    db.upsert_pr_lifecycle(
        PrLifecycle(
            repo="Gelmi/DemoRepo",
            ticket_number=402,
            pr_number=pr_num,
            branch="orch/402-interrupted-review",
            implement_provider="claude",
            tried_providers=["claude"],
            stage=PrStage.AWAITING_REVIEW,
        )
    )

    runner = FakeRunner()
    runner.orphaned_containers = {"stale-impl-401", "stale-rev-402"}
    config = OrchestratorConfig(
        projects=[ProjectConfig(repo="Gelmi/DemoRepo")],
        providers=[ProviderConfig(name="claude", cli_command="claude", max_concurrent=4)],
        worker_nodes=[WorkerNodeConfig(name="local-lxc", max_concurrent=4)],
        log_dir=str(tmp_path / "logs"),
    )
    orch = Orchestrator(
        config=config,
        db=db,
        tracker=tracker,
        providers={"claude": ClaudeAdapter()},
        runners={"local-lxc": runner},
    )

    aborted = orch.recover_on_startup()
    assert {r.id for r in aborted} == {"stale-impl-401", "stale-rev-402"}
    assert db.get_run("stale-impl-401").status == RunStatus.ABORTED  # type: ignore[union-attr]
    assert db.get_run("stale-rev-402").status == RunStatus.ABORTED  # type: ignore[union-attr]
    assert set(runner.cleaned_orphans) == {"stale-impl-401", "stale-rev-402"}

    # #401 was released back to Frontier; #402 still holds its lifecycle
    assert db.is_claimed("Gelmi/DemoRepo", 401) is False
    assert tracker.tickets[("Gelmi/DemoRepo", 401)].assignee is None

    # Next tick runs implement for #401 and review for #402 without opening a duplicate PR for #402
    runs = orch.tick()
    by_ticket = {r.ticket_number: r for r in runs}
    assert by_ticket[401].task == TaskType.IMPLEMENT
    assert by_ticket[402].task == TaskType.REVIEW
    assert len([pr for pr in tracker.prs if pr["closes_issue"] == 402]) == 1
    db.close()


def test_timeout_still_terminates_container_when_docker_logs_fails() -> None:
    class FailingLogsTransport(FakeTransport):
        def exec(self, cmd: list[str], *, cwd: str | None = None, timeout: int = 60):
            if cmd[:2] == ["docker", "logs"]:
                raise subprocess.TimeoutExpired(cmd, timeout)
            return super().exec(cmd, cwd=cwd, timeout=timeout)

    transport = FailingLogsTransport(timeout_on_docker=True)
    runner = DockerRunner(transport, WorkerNodeConfig(name="local-lxc"))
    res = runner.execute(
        run_id="run-logs-fail",
        project=ProjectConfig(repo="Gelmi/DemoRepo"),
        branch_name="orch/99-fail",
        prompt="Work",
        provider_cmd=["claude", "--print"],
        provider_env={},
        docker_image="localorchestra-runner:latest",
        timeout_seconds=5,
    )
    assert res.success is False
    assert ["docker", "rm", "-f", "orch-run-logs-fail"] in transport.commands


def test_startup_recovery_ignores_containers_when_no_stale_runs_and_cleans_orphaned_claims() -> None:
    db = Database(":memory:")
    tracker = FakeTracker()
    tracker.add_ticket(
        Ticket(
            repo="Gelmi/DemoRepo",
            number=403,
            title="Orphan claim",
            labels=[TicketState.READY_FOR_AGENT.value],
            assignee="localorchestra-bot",
        )
    )
    # Claim without corresponding active Run row
    db.try_claim("Gelmi/DemoRepo", 403, "missing-run-403")

    runner = FakeRunner()
    runner.orphaned_containers = {"unrelated-container"}
    orch = Orchestrator(
        config=OrchestratorConfig(
            projects=[ProjectConfig(repo="Gelmi/DemoRepo")],
            providers=[ProviderConfig(name="claude", cli_command="claude")],
            worker_nodes=[WorkerNodeConfig(name="local-lxc")],
        ),
        db=db,
        tracker=tracker,
        providers={"claude": ClaudeAdapter()},
        runners={"local-lxc": runner},
    )

    assert orch.recover_on_startup() == []
    # Unrelated container untouched when no stale runs exist
    assert runner.cleaned_orphans == []
    assert "unrelated-container" in runner.orphaned_containers
    # Orphaned claim released
    assert db.is_claimed("Gelmi/DemoRepo", 403) is False
    assert tracker.tickets[("Gelmi/DemoRepo", 403)].assignee is None
    db.close()


def test_review_timeouts_escalate_to_ready_for_human_after_max_cycles(tmp_path: Path) -> None:
    db = Database(":memory:")
    tracker = FakeTracker()
    tracker.add_ticket(
        Ticket(repo="Gelmi/DemoRepo", number=404, title="Review timeouts", labels=[TicketState.READY_FOR_AGENT.value])
    )
    runner = FakeRunner()
    orch = Orchestrator(
        config=OrchestratorConfig(
            max_rework_cycles=2,
            projects=[ProjectConfig(repo="Gelmi/DemoRepo")],
            providers=[ProviderConfig(name="claude", cli_command="claude")],
            worker_nodes=[WorkerNodeConfig(name="local-lxc")],
            log_dir=str(tmp_path / "logs"),
        ),
        db=db,
        tracker=tracker,
        providers={"claude": ClaudeAdapter()},
        runners={"local-lxc": runner},
    )

    orch.tick()  # implement succeeds -> AWAITING_REVIEW on next tick
    runner._succeed = False  # review fails/times out on every attempt
    orch.tick()  # review fail 1
    orch.tick()  # review fail 2 -> escalates to ready-for-human

    ticket = tracker.tickets[("Gelmi/DemoRepo", 404)]
    assert TicketState.READY_FOR_HUMAN.value in ticket.labels
    assert TicketState.READY_FOR_AGENT.value not in ticket.labels
    db.close()
