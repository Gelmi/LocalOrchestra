"""Integration tests for Remote SSH Worker Nodes, Telemetry, and Priority Scheduling (#6)."""

from __future__ import annotations

import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest
from pydantic import ValidationError

from localorchestra.config import (
    OrchestratorConfig,
    ProjectConfig,
    ProviderConfig,
    ProviderCredentialsConfig,
    WorkerNodeConfig,
)
from localorchestra.db import Database
from localorchestra.models import NodeTelemetry, RunStatus, SessionMount, Ticket, TicketState
from localorchestra.orchestrator import Orchestrator
from localorchestra.provider import AgyGeminiAdapter, ClaudeAdapter
from localorchestra.runner import (
    DockerRunner,
    FakeRunner,
    SshTransport,
    _parse_telemetry_line,
    build_runners,
)
from localorchestra.tracker import FakeTracker


def test_ssh_worker_node_config_requires_address() -> None:
    with pytest.raises(ValidationError):
        WorkerNodeConfig(name="remote-ws", transport="ssh")

    cfg = WorkerNodeConfig(name="remote-ws", transport="ssh", address="192.168.1.50", ssh_user="gelmi")
    runners = build_runners([cfg, WorkerNodeConfig(name="local-lxc", transport="local")])
    assert set(runners.keys()) == {"remote-ws", "local-lxc"}


def test_priority_scheduling_prefers_external_node_and_falls_back_when_offline() -> None:
    db = Database(":memory:")
    tracker = FakeTracker()
    tracker.add_ticket(
        Ticket(repo="Gelmi/DemoRepo", number=1, title="First", labels=[TicketState.READY_FOR_AGENT.value])
    )
    tracker.add_ticket(
        Ticket(repo="Gelmi/DemoRepo", number=2, title="Second", labels=[TicketState.READY_FOR_AGENT.value])
    )

    ws_runner = FakeRunner(
        telemetry=NodeTelemetry(reachable=True, free_ram_mb=16384, load_avg_1m=0.8, active_containers=0)
    )
    lxc_runner = FakeRunner(
        telemetry=NodeTelemetry(reachable=True, free_ram_mb=4096, load_avg_1m=0.2, active_containers=0)
    )

    config = OrchestratorConfig(
        max_concurrent_runs=1,
        projects=[ProjectConfig(repo="Gelmi/DemoRepo")],
        providers=[ProviderConfig(name="claude", cli_command="claude", max_concurrent=2)],
        worker_nodes=[
            WorkerNodeConfig(name="local-lxc", transport="local", priority=20, max_concurrent=2, min_free_ram_mb=1024),
            WorkerNodeConfig(
                name="workstation",
                transport="ssh",
                address="192.168.1.50",
                priority=1,
                max_concurrent=2,
                min_free_ram_mb=4096,
                max_load_avg=4.0,
            ),
        ],
    )
    orch = Orchestrator(
        config=config,
        db=db,
        tracker=tracker,
        providers={"claude": ClaudeAdapter()},
        runners={"workstation": ws_runner, "local-lxc": lxc_runner},
    )

    # Tick 1: workstation is healthy & higher priority (1 < 20) -> runs #1
    runs1 = orch.tick()
    assert len(runs1) == 1
    assert runs1[0].worker_node == "workstation"
    assert runs1[0].status == RunStatus.SUCCEEDED

    # Workstation goes offline -> falls back automatically to local-lxc (Tick 2: #1 review, Tick 3: #2 implement)
    ws_runner.telemetry = NodeTelemetry(reachable=False)
    runs2 = orch.tick()
    assert len(runs2) == 1
    assert runs2[0].worker_node == "local-lxc"

    runs3 = orch.tick()
    assert len(runs3) == 1
    assert runs3[0].ticket_number == 2
    assert runs3[0].worker_node == "local-lxc"
    db.close()


def test_node_selection_skips_low_ram_high_load_and_saturated_containers() -> None:
    db = Database(":memory:")
    tracker = FakeTracker()
    tracker.add_ticket(
        Ticket(repo="Gelmi/DemoRepo", number=10, title="Gated", labels=[TicketState.READY_FOR_AGENT.value])
    )

    low_ram = FakeRunner(telemetry=NodeTelemetry(reachable=True, free_ram_mb=512, load_avg_1m=0.1))
    high_load = FakeRunner(telemetry=NodeTelemetry(reachable=True, free_ram_mb=8192, load_avg_1m=6.5))
    full_containers = FakeRunner(
        telemetry=NodeTelemetry(reachable=True, free_ram_mb=8192, load_avg_1m=0.5, active_containers=2)
    )
    healthy = FakeRunner(telemetry=NodeTelemetry(reachable=True, free_ram_mb=8192, load_avg_1m=0.5, active_containers=0))

    config = OrchestratorConfig(
        projects=[ProjectConfig(repo="Gelmi/DemoRepo")],
        providers=[ProviderConfig(name="claude", cli_command="claude")],
        worker_nodes=[
            WorkerNodeConfig(name="n-low-ram", priority=1, min_free_ram_mb=2048),
            WorkerNodeConfig(name="n-high-load", priority=2, max_load_avg=4.0),
            WorkerNodeConfig(name="n-full", priority=3, max_concurrent=2),
            WorkerNodeConfig(name="n-healthy", priority=4, min_free_ram_mb=2048, max_load_avg=4.0),
        ],
    )
    orch = Orchestrator(
        config=config,
        db=db,
        tracker=tracker,
        providers={"claude": ClaudeAdapter()},
        runners={
            "n-low-ram": low_ram,
            "n-high-load": high_load,
            "n-full": full_containers,
            "n-healthy": healthy,
        },
    )

    runs = orch.tick()
    assert len(runs) == 1
    assert runs[0].worker_node == "n-healthy"
    db.close()


def test_ssh_transport_command_shaping_telemetry_and_remote_session_isolation() -> None:
    transport = SshTransport(
        "192.168.1.50",
        fallback_address="100.64.0.10",
        user="gelmi",
        port=2222,
        key_path="~/.ssh/id_ed25519",
    )

    # Verify telemetry parser with valid marker & malformed MOTD banner -> unreachable
    parsed = _parse_telemetry_line("Welcome banner\nORCH_TEL:12288|1.25|2\n")
    assert parsed == NodeTelemetry(
        reachable=True, docker_ready=True, free_ram_mb=12288, load_avg_1m=1.25, active_containers=2
    )
    malformed = _parse_telemetry_line("MOTD without telemetry marker\n")
    assert malformed.reachable is False

    # Verify fallback to Tailscale when LAN times out
    def lan_timeout_tailscale_ok(cmd: list[str], **kwargs):
        if "gelmi@192.168.1.50" in cmd:
            raise subprocess.TimeoutExpired(cmd, 10)
        return subprocess.CompletedProcess(cmd, 0, stdout="ORCH_TEL:8192|0.5|1\n", stderr="")

    with patch("subprocess.run", side_effect=lan_timeout_tailscale_ok):
        tel = transport.get_telemetry()
        assert tel.reachable is True
        assert tel.free_ram_mb == 8192
        assert tel.active_containers == 1

    # Verify remote Worker Node creates mirror, clones locally, and expands ~/ remotely via $HOME
    calls: list[list[str]] = []

    def fake_ssh_run(cmd: list[str], **kwargs):
        calls.append(cmd)
        remote_cmd = cmd[-1]
        if "mktemp" in remote_cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout="/tmp/orch-ssh-1\n", stderr="")
        if "cat /tmp/orch-ssh-1/summary.json" in remote_cmd:
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout='{"branch":"orch/1-ssh","commit_sha":"123","title":"SSH","body":"Body","tests_passed":true,"typecheck_passed":true}',
                stderr="",
            )
        return subprocess.CompletedProcess(cmd, 0, stdout="HEAD\n", stderr="")

    node_cfg = WorkerNodeConfig(
        name="ws-ssh",
        transport="ssh",
        address="192.168.1.50",
        ssh_user="gelmi",
        mirror_base="/srv/orch/repos",
        cache_base="/srv/orch/caches",
        provider_credentials={
            "agy-gemini": ProviderCredentialsConfig(session_dir="~/.gemini")
        },
    )
    runner = DockerRunner(transport, node_cfg)
    project = ProjectConfig(repo="Gelmi/DemoRepo", cache_volumes={"uv": "/root/.cache/uv"})

    with patch("subprocess.run", side_effect=fake_ssh_run):
        res = runner.execute(
            run_id="ssh-run-1",
            project=project,
            branch_name="orch/1-ssh",
            prompt="Implement over SSH",
            provider_cmd=AgyGeminiAdapter().build_container_command("/run/prompt.txt"),
            provider_env={},
            docker_image="localorchestra-runner:latest",
            timeout_seconds=600,
            session_mount=SessionMount(node_dir="~/.gemini", container_dir="/home/runner/.gemini"),
        )

    assert res.success is True
    assert any("BatchMode=yes" in c for c in calls)
    # ~/ expands via "$HOME"/.gemini inside remote sh -lc (never Orchestrator's local $HOME)
    assert any('"$HOME"/.gemini' in c[-1] and "cp -a" in c[-1] for c in calls)
