"""Integration tests for Multi-Provider Pool, Router, Circuit Breaker, and session snapshots."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

from localorchestra.config import (
    OrchestratorConfig,
    ProjectConfig,
    ProviderConfig,
    ProviderCredentialsConfig,
    WorkerNodeConfig,
)
from localorchestra.db import Database
from localorchestra.models import RunStatus, SessionMount, TaskType, Ticket, TicketState
from localorchestra.orchestrator import Orchestrator
from localorchestra.provider import (
    AgyGeminiAdapter,
    ClaudeAdapter,
    CodexAdapter,
    FakeProvider,
    OpenCodeAdapter,
    build_provider_adapters,
)
from localorchestra.runner import DockerRunner, FakeRunner, FakeTransport, RunnerResult
from localorchestra.tracker import FakeTracker


def test_all_four_provider_adapters_normalize_commands_json_and_rate_limits() -> None:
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
        if isinstance(adapter, AgyGeminiAdapter):
            assert '--print="$(cat /run/prompt.txt)"' in cmd_str

        limited = adapter.parse_result(1, "", "HTTP 429: quota exceeded, retry after 2026-12-01T00:00:00Z")
        assert limited.success is False
        assert limited.rate_limited is True
        assert limited.reset_at == datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc)

        rel_limited = adapter.parse_result(3, "", "RESOURCE_EXHAUSTED (code 429): Resets in 14m20s.")
        assert rel_limited.rate_limited is True
        assert rel_limited.reset_at is not None
        delta_s = (rel_limited.reset_at - datetime.now(timezone.utc)).total_seconds()
        assert 850 <= delta_s <= 865

        # Even if a CLI exits 0 with a JSON error / rate-limit and no summary.json, detect it
        zero_exit_limited = adapter.parse_result(
            0,
            '{"is_error": true, "result": "429 rate limit exceeded"}',
            "",
            missing_summary=True,
        )
        assert zero_exit_limited.success is False
        assert zero_exit_limited.rate_limited is True
        assert zero_exit_limited.parsed_json is not None

        normal_err = adapter.parse_result(1, "", "Test assertion failed")
        assert normal_err.success is False
        assert normal_err.rate_limited is False


def test_router_selects_providers_across_implement_review_and_rework() -> None:
    db = Database(":memory:")
    config = OrchestratorConfig(
        projects=[ProjectConfig(repo="Gelmi/DemoRepo")],
        providers=[
            ProviderConfig(name="claude", cli_command="claude"),
            ProviderConfig(name="agy-gemini", cli_command="agy"),
            ProviderConfig(name="codex", cli_command="codex"),
        ],
        worker_nodes=[WorkerNodeConfig(name="local-lxc")],
        task_preferences={
            TaskType.IMPLEMENT: ["claude", "agy-gemini"],
            TaskType.REVIEW: ["agy-gemini", "claude"],
            TaskType.REWORK: ["codex", "claude"],
        },
    )
    orch = Orchestrator(
        config=config,
        db=db,
        tracker=FakeTracker(),
        providers=build_provider_adapters(config.providers),
        runners={"local-lxc": FakeRunner()},
    )
    ticket = Ticket(repo="Gelmi/DemoRepo", number=1, title="Task routing")

    assert orch.select_provider(TaskType.IMPLEMENT, ticket)[0].name == "claude"  # type: ignore[union-attr]
    assert orch.select_provider(TaskType.REVIEW, ticket)[0].name == "agy-gemini"  # type: ignore[union-attr]
    assert orch.select_provider(TaskType.REWORK, ticket)[0].name == "codex"  # type: ignore[union-attr]
    db.close()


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
            ProviderConfig(name="claude-work", cli_command="claude", max_concurrent=1, cooldown_seconds=1800),
            ProviderConfig(name="agy-gemini", cli_command="agy", max_concurrent=1),
        ],
        worker_nodes=[WorkerNodeConfig(name="local-lxc", max_concurrent=2)],
        task_preferences={
            TaskType.IMPLEMENT: ["claude-work", "agy-gemini"],
        },
    )

    class SequenceRunner(FakeRunner):
        def __init__(self) -> None:
            super().__init__(succeed=True)
            self.fail_first = True

        def execute(self, **kwargs) -> RunnerResult:  # type: ignore[override]
            if self.fail_first:
                self.fail_first = False
                self.executions.append({"run_id": kwargs["run_id"]})
                # Simulate exit 0 without summary.json and JSON rate-limit on stdout
                return RunnerResult(
                    success=False,
                    error="Invalid or missing /run/summary.json",
                    stdout='{"is_error": true, "result": "429 rate limit exceeded"}',
                    returncode=0,
                    workdir=f"/tmp/work/{kwargs['run_id']}",
                    repo_dir=f"/tmp/work/{kwargs['run_id']}/repo",
                )
            return super().execute(**kwargs)

    runner = SequenceRunner()
    adapters = build_provider_adapters(config.providers)
    assert adapters["claude-work"].name == "claude-work"

    orch = Orchestrator(
        config=config,
        db=db,
        tracker=tracker,
        providers=adapters,
        runners={"local-lxc": runner},
    )

    first_runs = orch.tick()
    assert len(first_runs) == 1
    assert first_runs[0].status == RunStatus.FAILED
    assert first_runs[0].provider == "claude-work"
    assert db.is_provider_cooling("claude-work") is True
    assert db.is_claimed("Gelmi/DemoRepo", 101) is False
    assert tracker.tickets[("Gelmi/DemoRepo", 101)].assignee is None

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

    db.set_cooldown("codex", datetime.now(timezone.utc) + timedelta(minutes=15), "quota")
    assert orch.tick() == []
    assert runner.executions == []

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
        session_mount=SessionMount(node_dir=str(node_session), container_dir="/home/runner/.gemini"),
    )

    assert res.success is True
    assert any(
        cmd[:2] == ["sh", "-lc"] and "cp -a" in cmd[2] and str(node_session) in cmd[2]
        for cmd in transport.commands
    )
    docker_cmd = next(c for c in transport.commands if c[0] == "docker" and c[1] == "run")
    cmd_str = " ".join(docker_cmd)
    assert "/tmp/fake-run/session:/home/runner/.gemini" in cmd_str
    assert f"{node_session}:/home/runner/.gemini" not in cmd_str


def test_worker_node_provider_credentials_supply_env_and_session_mount(tmp_path: Path) -> None:
    db = Database(":memory:")
    tracker = FakeTracker()
    tracker.add_ticket(
        Ticket(
            repo="Gelmi/DemoRepo",
            number=103,
            title="Node scoped credentials",
            labels=[TicketState.READY_FOR_AGENT.value],
        ),
        open_blockers=0,
    )
    node_session = tmp_path / "node-gemini"
    node_session.mkdir()
    config = OrchestratorConfig(
        projects=[ProjectConfig(repo="Gelmi/DemoRepo")],
        providers=[
            ProviderConfig(
                name="agy-gemini",
                cli_command="agy",
                session_dir="/global/fallback/gemini",
            )
        ],
        worker_nodes=[
            WorkerNodeConfig(
                name="workstation-1",
                provider_credentials={
                    "agy-gemini": ProviderCredentialsConfig(
                        env={"GEMINI_API_KEY": "node-secret", "GH_TOKEN": "must-not-leak"},
                        session_dir=str(node_session),
                    )
                },
            )
        ],
    )
    runner = FakeRunner()
    orch = Orchestrator(
        config=config,
        db=db,
        tracker=tracker,
        providers=build_provider_adapters(config.providers),
        runners={"workstation-1": runner},
    )

    runs = orch.tick()

    assert len(runs) == 1
    exec_call = runner.executions[0]
    assert exec_call["session_mount"] == SessionMount(
        node_dir=str(node_session),
        container_dir="/home/runner/.gemini",
    )
    assert exec_call["provider_env"] == {"GEMINI_API_KEY": "node-secret"}
    db.close()
