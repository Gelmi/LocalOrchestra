"""Integration tests for Multi-Provider Pool, Router, Circuit Breaker, and session snapshots."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

from localorchestra.config import (
    OrchestratorConfig,
    ProjectConfig,
    ProviderConfig,
    WorkerNodeConfig,
)
from localorchestra.db import Database
from localorchestra.models import RunStatus, TaskType, Ticket, TicketState
from localorchestra.orchestrator import Orchestrator
from localorchestra.provider import (
    AgyGeminiAdapter,
    ClaudeAdapter,
    CodexAdapter,
    FakeProvider,
    OpenCodeAdapter,
)
from localorchestra.runner import DockerRunner, FakeRunner, FakeTransport
from localorchestra.tracker import FakeTracker


def test_all_four_provider_adapters_normalize_commands_and_rate_limits() -> None:
    adapters = [
        ClaudeAdapter(),
        AgyGeminiAdapter(model="gemini-3-pro", effort="high"),
        CodexAdapter(model="gpt-5-codex"),
        OpenCodeAdapter(model="anthropic/claude-sonnet-4"),
    ]
    expected_bins = ["claude", "agy", "codex", "opencode"]

    for adapter, expected_bin in zip(adapters, expected_bins, strict=True):
        cmd_str = " ".join(adapter.build_container_command("/run/prompt.txt"))
        assert expected_bin in cmd_str
        assert "/run/prompt.txt" in cmd_str

        limited = adapter.parse_result(1, "", "HTTP 429: quota exceeded, retry after 2026-12-01T00:00:00Z")
        assert limited.success is False
        assert limited.rate_limited is True
        assert limited.reset_at == datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc)

        normal_err = adapter.parse_result(1, "", "Test assertion failed")
        assert normal_err.success is False
        assert normal_err.rate_limited is False


def test_router_respects_task_matrix_slots_and_cooldown_fallback() -> None:
    db = Database(":memory:")
    tracker = FakeTracker()
    tracker.add_ticket(
        Ticket(
            repo="Gelmi/DemoRepo",
            number=101,
            title="Route with fallback",
            body="Implement feature.",
            labels=[TicketState.READY_FOR_AGENT.value],
        ),
        open_blockers=0,
    )

    config = OrchestratorConfig(
        projects=[ProjectConfig(repo="Gelmi/DemoRepo")],
        providers=[
            ProviderConfig(name="claude", cli_command="claude", max_concurrent=1, cooldown_seconds=1800),
            ProviderConfig(name="agy-gemini", cli_command="agy", max_concurrent=1),
            ProviderConfig(name="codex", cli_command="codex", max_concurrent=1),
        ],
        worker_nodes=[WorkerNodeConfig(name="local-lxc", max_concurrent=2)],
        task_preferences={
            TaskType.IMPLEMENT: ["claude", "agy-gemini", "codex"],
            TaskType.REVIEW: ["agy-gemini", "claude"],
        },
    )

    # First tick: claude fails with rate_limit -> triggers cooldown & releases claim
    claude_limited = FakeProvider("claude", succeed=False, rate_limited=True)
    agy_ok = FakeProvider("agy-gemini", succeed=True)
    codex_ok = FakeProvider("codex", succeed=True)

    # FakeRunner returns failure matching claude_limited on first execution, then succeeds
    class SequenceRunner(FakeRunner):
        def __init__(self) -> None:
            super().__init__(succeed=True)
            self.fail_first = True

        def execute(self, **kwargs):  # type: ignore[override]
            if self.fail_first:
                self.fail_first = False
                self.executions.append({"run_id": kwargs["run_id"], "provider_cmd": kwargs["provider_cmd"]})
                return type(super().execute(**kwargs))(
                    success=False,
                    error="429 rate limit",
                    stderr="Error: 429 rate limit exceeded",
                    returncode=1,
                    workdir=f"/tmp/work/{kwargs['run_id']}",
                    repo_dir=f"/tmp/work/{kwargs['run_id']}/repo",
                )
            return super().execute(**kwargs)

    runner = SequenceRunner()
    orch = Orchestrator(
        config=config,
        db=db,
        tracker=tracker,
        providers={"claude": claude_limited, "agy-gemini": agy_ok, "codex": codex_ok},
        runners={"local-lxc": runner},
    )

    first_runs = orch.tick()
    assert len(first_runs) == 1
    assert first_runs[0].status == RunStatus.FAILED
    assert first_runs[0].provider == "claude"
    assert db.is_provider_cooling("claude") is True
    assert db.is_claimed("Gelmi/DemoRepo", 101) is False
    assert tracker.tickets[("Gelmi/DemoRepo", 101)].assignee is None

    # Second tick: claude is cooling -> agy-gemini automatically picks up ticket #101
    second_runs = orch.tick()
    assert len(second_runs) == 1
    assert second_runs[0].status == RunStatus.SUCCEEDED
    assert second_runs[0].provider == "agy-gemini"
    assert second_runs[0].pr_number == 100
    db.close()


def test_provider_label_override_forces_provider_and_defers_when_cooling() -> None:
    db = Database(":memory:")
    tracker = FakeTracker()
    tracker.add_ticket(
        Ticket(
            repo="Gelmi/DemoRepo",
            number=102,
            title="Force codex",
            labels=[TicketState.READY_FOR_AGENT.value, "provider:codex"],
        ),
        open_blockers=0,
    )
    config = OrchestratorConfig(
        projects=[ProjectConfig(repo="Gelmi/DemoRepo")],
        providers=[
            ProviderConfig(name="claude", cli_command="claude"),
            ProviderConfig(name="codex", cli_command="codex"),
        ],
        worker_nodes=[WorkerNodeConfig(name="local-lxc", max_concurrent=1)],
        task_preferences={TaskType.IMPLEMENT: ["claude", "codex"]},
    )
    runner = FakeRunner()
    orch = Orchestrator(
        config=config,
        db=db,
        tracker=tracker,
        providers={"claude": FakeProvider("claude"), "codex": FakeProvider("codex")},
        runners={"local-lxc": runner},
    )

    # Put forced provider 'codex' in cooldown -> must defer cleanly, NOT fall back to claude
    db.set_cooldown("codex", datetime.now(timezone.utc) + timedelta(minutes=15), "quota")
    assert orch.tick() == []
    assert runner.executions == []

    # Clear cooldown -> codex runs despite claude ranking higher in matrix
    db.clear_cooldown("codex")
    runs = orch.tick()
    assert len(runs) == 1
    assert runs[0].provider == "codex"
    db.close()


def test_session_directory_mounts_isolated_per_run_snapshot(tmp_path: Path) -> None:
    node_session = tmp_path / "gemini-auth"
    node_session.mkdir()
    (node_session / "oauth_creds.json").write_text('{"token":"abc"}', encoding="utf-8")

    transport = FakeTransport(
        container_summary={
            "branch": "orch/9-session",
            "commit_sha": "beef123",
            "title": "Test session",
            "body": "Body",
            "tests_passed": True,
            "typecheck_passed": True,
        }
    )
    node = WorkerNodeConfig(name="local-lxc")
    project = ProjectConfig(repo="Gelmi/DemoRepo")
    runner = DockerRunner(transport, node)

    res = runner.execute(
        run_id="run-sess-1",
        project=project,
        branch_name="orch/9-session",
        prompt="Run prompt",
        provider_cmd=["agy", "--print"],
        provider_env={},
        docker_image="localorchestra-runner:latest",
        timeout_seconds=600,
        session_dir_mount=(str(node_session), "/root/.gemini"),
    )

    assert res.success is True
    # Snapshot copied to workdir/session and mounted instead of the shared node directory
    assert any(
        cmd[:2] == ["cp", "-a"] and str(node_session) in cmd[2]
        for cmd in transport.commands
    )
    docker_cmd = next(c for c in transport.commands if c[0] == "docker" and c[1] == "run")
    cmd_str = " ".join(docker_cmd)
    assert "/tmp/fake-run/session:/root/.gemini" in cmd_str
    assert f"{node_session}:/root/.gemini" not in cmd_str


def test_orchestrator_forwards_provider_session_dir_to_runner(tmp_path: Path) -> None:
    db = Database(":memory:")
    tracker = FakeTracker()
    tracker.add_ticket(
        Ticket(
            repo="Gelmi/DemoRepo",
            number=103,
            title="Use session snapshot",
            labels=[TicketState.READY_FOR_AGENT.value],
        ),
        open_blockers=0,
    )
    session_dir = tmp_path / "gemini-session"
    session_dir.mkdir()
    config = OrchestratorConfig(
        projects=[ProjectConfig(repo="Gelmi/DemoRepo")],
        providers=[
            ProviderConfig(
                name="agy-gemini",
                cli_command="agy",
                session_dir=str(session_dir),
            )
        ],
        worker_nodes=[WorkerNodeConfig(name="local-lxc")],
    )
    runner = FakeRunner()
    orch = Orchestrator(
        config=config,
        db=db,
        tracker=tracker,
        providers={"agy-gemini": AgyGeminiAdapter()},
        runners={"local-lxc": runner},
    )

    runs = orch.tick()

    assert len(runs) == 1
    assert runner.executions[0]["session_dir_mount"] == (str(session_dir), "/root/.gemini")
    db.close()
