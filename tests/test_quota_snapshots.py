"""Unit and integration tests for Provider Quota Snapshots (#25, #26, #27, #28)."""

from __future__ import annotations

import json
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

from fastapi.testclient import TestClient

from localorchestra.config import (
    OrchestratorConfig,
    ProjectConfig,
    ProviderConfig,
    ProviderCredentialsConfig,
    WorkerNodeConfig,
)
from localorchestra.dashboard import create_dashboard_app
from localorchestra.db import Database
from localorchestra.models import (
    QuotaBucket,
    QuotaGroup,
    QuotaSnapshot,
    SessionMount,
    Ticket,
    TicketState,
)
from localorchestra.orchestrator import Orchestrator
from localorchestra.provider import (
    AgyGeminiAdapter,
    ClaudeAdapter,
    CodexAdapter,
    FakeProvider,
    OpenCodeAdapter,
    parse_agy_quota_json,
    parse_claude_quota_json,
    parse_codex_quota_jsonrpc,
    parse_opencode_quota_json,
)
from localorchestra.runner import DockerRunner, FakeRunner, FakeTransport, ProbeResult
from localorchestra.tracker import FakeTracker


def test_quota_snapshot_sqlite_roundtrip() -> None:
    db = Database(":memory:")
    now = datetime(2026, 11, 28, 22, 0, tzinfo=UTC)
    snap = QuotaSnapshot(
        provider="agy-gemini",
        fetched_at=now,
        groups=[
            QuotaGroup(
                name="Gemini Models",
                buckets=[
                    QuotaBucket(
                        id="gemini-5h",
                        name="Five Hour Limit Remaining",
                        window="5h",
                        remaining_fraction=0.62,
                        reset_time=now + timedelta(hours=3),
                    )
                ],
            )
        ],
    )
    db.upsert_quota_snapshot(snap)
    loaded = db.get_quota_snapshot("agy-gemini")
    assert loaded is not None
    assert loaded.available is True
    assert loaded.provider == "agy-gemini"
    assert len(loaded.groups) == 1
    assert loaded.groups[0].buckets[0].remaining_fraction == 0.62
    assert loaded.groups[0].buckets[0].reset_time == now + timedelta(hours=3)

    all_snaps = db.list_quota_snapshots()
    assert "agy-gemini" in all_snaps
    db.close()


def test_docker_runner_run_probe_strips_github_tokens_mounts_session_and_handles_timeout() -> None:
    transport = FakeTransport()
    runner = DockerRunner(transport, WorkerNodeConfig(name="local-dev"))

    res = runner.run_probe(
        probe_id="probe-1",
        cmd=["agy", "--output-format", "json", "--print=/usage"],
        provider_env={"GEMINI_API_KEY": "ok-key", "GH_TOKEN": "secret-gh", "GITHUB_TOKEN": "secret-gh2"},
        docker_image="localorchestra-runner:latest",
        timeout_seconds=20,
        session_mount=SessionMount(node_dir="~/.localorchestra-agy-gemini", container_dir="/home/runner/.gemini"),
        stdin_data='{"jsonrpc":"2.0"}\n',
    )
    assert res.returncode == 0
    env_content = transport.written_files["/tmp/fake-run/provider.env"]
    assert "GEMINI_API_KEY=ok-key" in env_content
    assert "GH_TOKEN" not in env_content
    assert "GITHUB_TOKEN" not in env_content
    assert transport.written_files["/tmp/fake-run/probe_stdin.txt"] == '{"jsonrpc":"2.0"}\n'
    docker_cmd = next(c for c in transport.commands if c[:2] == ["docker", "run"])
    assert "--rm" in docker_cmd
    assert "/tmp/fake-run/session:/home/runner/.gemini" in " ".join(docker_cmd)
    assert "/tmp/fake-run/probe_stdin.txt:/run/probe_stdin.txt:ro" in " ".join(docker_cmd)
    assert any(c[:2] == ["rm", "-rf"] for c in transport.commands)

    timeout_transport = FakeTransport(timeout_on_docker=True)
    timeout_runner = DockerRunner(timeout_transport, WorkerNodeConfig(name="local-dev"))
    timed_out = timeout_runner.run_probe(
        probe_id="probe-timeout",
        cmd=["agy", "--output-format", "json", "--print=/usage"],
        provider_env={},
        docker_image="localorchestra-runner:latest",
        timeout_seconds=5,
    )
    assert timed_out.returncode == -1
    assert "timed out" in timed_out.error
    assert any(c[:3] == ["docker", "rm", "-f"] for c in timeout_transport.commands)


def test_agy_gemini_quota_probe_parses_verified_json_and_epoch0_idle() -> None:
    sample_stdout = json.dumps(
        {
            "conversation_id": "",
            "status": "SUCCESS",
            "duration_seconds": 0,
            "num_turns": 0,
            "command": {
                "name": "usage",
                "data": {
                    "groups": [
                        {
                            "name": "Gemini Models",
                            "buckets": [
                                {
                                    "id": "gemini-weekly",
                                    "name": "Weekly Limit Remaining",
                                    "window": "weekly",
                                    "remaining_fraction": 0.6505,
                                    "reset_time": "2026-12-04T20:26:44Z",
                                },
                                {
                                    "id": "gemini-5h",
                                    "name": "Five Hour Limit Remaining",
                                    "window": "5h",
                                    "remaining_fraction": 0.6244,
                                    "reset_time": "2026-11-29T01:31:49Z",
                                },
                            ],
                        },
                        {
                            "name": "Claude and GPT models",
                            "buckets": [
                                {
                                    "id": "3p-5h",
                                    "name": "Five Hour Limit Remaining",
                                    "window": "5h",
                                    "remaining_fraction": 1,
                                    "reset_time": "1970-01-01T00:00:00Z",
                                }
                            ],
                        },
                    ]
                },
            },
        }
    )

    runner = FakeRunner()
    runner.probe_results["agy"] = ProbeResult(returncode=0, stdout=sample_stdout)
    adapter = AgyGeminiAdapter()
    pc = ProviderConfig(name="agy-gemini", cli_command="agy", session_dir="~/.localorchestra-agy-gemini")

    snap = adapter.probe_quota(pc, WorkerNodeConfig(name="local-dev"), runner, docker_image="img:latest")
    assert snap.available is True
    assert len(snap.groups) == 2
    assert snap.groups[0].name == "Gemini Models"
    assert snap.groups[0].buckets[0].remaining_fraction == 0.6505
    assert snap.groups[0].buckets[0].reset_time == datetime(2026, 12, 4, 20, 26, 44, tzinfo=UTC)
    # Epoch-0 reset_time is normalized to None (idle window)
    assert snap.groups[1].buckets[0].reset_time is None

    bad = parse_agy_quota_json("agy-gemini", "not-json")
    assert bad.available is False
    assert bad.unavailable_reason is not None


def test_codex_quota_probe_normalizes_jsonrpc_and_handles_api_key_fallback() -> None:
    adapter = CodexAdapter()
    node = WorkerNodeConfig(name="local-dev")

    # Without session_dir (OPENAI_API_KEY mode) -> graceful Unavailable
    no_sess_pc = ProviderConfig(name="codex", cli_command="codex")
    unavail = adapter.probe_quota(no_sess_pc, node, FakeRunner(), docker_image="img:latest")
    assert unavail.available is False
    assert "OPENAI_API_KEY" in (unavail.unavailable_reason or "")

    # With session_dir -> JSON-RPC account/rateLimits/read normalized to % remaining
    now = datetime(2026, 11, 28, 22, 0, tzinfo=UTC)
    reset_ts = int((now + timedelta(hours=4)).timestamp())
    rpc_stdout = "\n".join(
        [
            json.dumps({"jsonrpc": "2.0", "id": 1, "result": {"userAgent": "codex/1.0"}}),
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "result": {
                        "rateLimits": {
                            "planType": "plus",
                            "primary": {"usedPercent": 28, "windowDurationMins": 300, "resetsAt": reset_ts},
                            "secondary": {"usedPercent": 45, "windowDurationMins": 10080, "resetsAt": reset_ts + 86400},
                        }
                    },
                }
            ),
        ]
    )
    runner = FakeRunner()
    runner.probe_results["codex app-server"] = ProbeResult(returncode=0, stdout=rpc_stdout)
    sess_pc = ProviderConfig(name="codex", cli_command="codex", session_dir="~/.codex")
    snap = adapter.probe_quota(sess_pc, node, runner, docker_image="img:latest")
    assert snap.available is True
    assert snap.groups[0].name == "Codex (plus)"
    assert abs(snap.groups[0].buckets[0].remaining_fraction - 0.72) < 1e-6
    assert snap.groups[0].buckets[0].window == "5h"
    assert abs(snap.groups[0].buckets[1].remaining_fraction - 0.55) < 1e-6
    assert snap.groups[0].buckets[1].window == "weekly"
    assert runner.probes[0]["stdin_data"] is not None
    assert "account/rateLimits/read" in runner.probes[0]["stdin_data"]

    err_snap = parse_codex_quota_jsonrpc(
        "codex",
        json.dumps({"jsonrpc": "2.0", "id": 2, "error": {"code": -32000, "message": "unauthenticated"}}),
    )
    assert err_snap.available is False
    assert "unauthenticated" in (err_snap.unavailable_reason or "")


def test_claude_and_opencode_quota_probes_success_errors_and_secret_redaction() -> None:
    secret_token = "sk-ant-oat01-super-secret-token-value"
    runner = FakeRunner()
    runner.node_files["~/.claude/.credentials.json"] = json.dumps(
        {"claudeAiOauth": {"accessToken": secret_token}}
    )

    # 1. Claude success
    claude_payload = json.dumps(
        {
            "five_hour": {"utilization": 30.0, "resets_at": "2026-11-29T01:00:00Z"},
            "seven_day": {"utilization": 85.0, "resets_at": "2026-12-04T00:00:00Z"},
        }
    )
    claude_ok = ClaudeAdapter(http_get=lambda url, hdrs, t: (200, claude_payload))
    snap = claude_ok.probe_quota(
        ProviderConfig(name="claude", cli_command="claude", session_dir="~/.claude"),
        WorkerNodeConfig(name="local-dev"),
        runner,
        docker_image="img:latest",
    )
    assert snap.available is True
    assert abs(snap.groups[0].buckets[0].remaining_fraction - 0.70) < 1e-6
    assert abs(snap.groups[0].buckets[1].remaining_fraction - 0.15) < 1e-6

    # 2. Claude setup-token 403 & 429 & API-key fallback & secret redaction
    node_setup = WorkerNodeConfig(
        name="local-dev",
        provider_credentials={"claude": ProviderCredentialsConfig(env={"CLAUDE_CODE_OAUTH_TOKEN": secret_token})},
    )
    claude_403 = ClaudeAdapter(http_get=lambda url, hdrs, t: (403, "forbidden"))
    s403 = claude_403.probe_quota(ProviderConfig(name="claude", cli_command="claude"), node_setup, runner, docker_image="img:latest")
    assert s403.available is False
    assert "user:profile" in (s403.unavailable_reason or "")
    assert secret_token not in (s403.unavailable_reason or "")

    claude_429 = ClaudeAdapter(http_get=lambda url, hdrs, t: (429, "rate limited"))
    s429 = claude_429.probe_quota(ProviderConfig(name="claude", cli_command="claude"), node_setup, runner, docker_image="img:latest")
    assert "429" in (s429.unavailable_reason or "")

    def _boom(url: str, hdrs: dict[str, str], timeout: int) -> tuple[int, str]:
        raise RuntimeError(f"failed with Bearer {secret_token}")

    claude_err = ClaudeAdapter(http_get=_boom)
    serr = claude_err.probe_quota(ProviderConfig(name="claude", cli_command="claude"), node_setup, runner, docker_image="img:latest")
    assert secret_token not in (serr.unavailable_reason or "")
    assert "[redacted]" in (serr.unavailable_reason or "")

    node_apikey = WorkerNodeConfig(
        name="local-dev",
        provider_credentials={"claude": ProviderCredentialsConfig(env={"ANTHROPIC_API_KEY": "sk-ant-api-key"})},
    )
    s_api = claude_ok.probe_quota(ProviderConfig(name="claude", cli_command="claude"), node_apikey, runner, docker_image="img:latest")
    assert s_api.available is False
    assert "ANTHROPIC_API_KEY" in (s_api.unavailable_reason or "")

    # 3. OpenCode Go success & BYO API key fallback
    go_secret = "oc-go-secret-key-99999"
    oc_payload = json.dumps(
        {
            "rolling": {"used_percent": 20, "reset_at": "2026-11-29T00:00:00Z"},
            "weekly": {"used": 40, "limit": 100, "reset_at": "2026-12-05T00:00:00Z"},
        }
    )
    oc_ok = OpenCodeAdapter(http_get=lambda url, hdrs, t: (200, oc_payload))
    node_oc = WorkerNodeConfig(
        name="local-dev",
        provider_credentials={"opencode": ProviderCredentialsConfig(env={"OPENCODE_GO_API_KEY": go_secret})},
    )
    oc_snap = oc_ok.probe_quota(ProviderConfig(name="opencode", cli_command="opencode"), node_oc, runner, docker_image="img:latest")
    assert oc_snap.available is True
    assert abs(oc_snap.groups[0].buckets[0].remaining_fraction - 0.80) < 1e-6
    assert abs(oc_snap.groups[0].buckets[1].remaining_fraction - 0.60) < 1e-6

    oc_byo = oc_ok.probe_quota(
        ProviderConfig(name="opencode", cli_command="opencode"),
        WorkerNodeConfig(name="local-dev"),
        runner,
        docker_image="img:latest",
    )
    assert oc_byo.available is False
    assert "OpenCode Go" in (oc_byo.unavailable_reason or "")

    assert parse_claude_quota_json("claude", "{}").available is False
    assert parse_opencode_quota_json("opencode", "{}").available is False


def test_orchestrator_quota_refresh_deduplication_post_run_poller_and_dashboard_controls(tmp_path: Path) -> None:
    db = Database(":memory:")
    tracker = FakeTracker()
    runner = FakeRunner()

    gate = threading.Event()
    entered = threading.Event()

    class SlowQuotaProvider(FakeProvider):
        def probe_quota(self, *args, **kwargs):  # type: ignore[override]
            self.quota_probe_count += 1
            entered.set()
            gate.wait(timeout=2)
            return QuotaSnapshot(
                provider=self.name,
                fetched_at=datetime.now(UTC),
                groups=[
                    QuotaGroup(
                        name="Gemini Models",
                        buckets=[
                            QuotaBucket(
                                id="g-5h",
                                name="Five Hour Limit",
                                window="5h",
                                remaining_fraction=0.77,
                                reset_time=datetime.now(UTC) + timedelta(hours=2),
                            )
                        ],
                    )
                ],
            )

    agy = SlowQuotaProvider("agy-gemini")
    disabled_prov = FakeProvider("claude")
    config = OrchestratorConfig(
        projects=[ProjectConfig(repo="Gelmi/DemoRepo")],
        providers=[
            ProviderConfig(name="agy-gemini", cli_command="agy", enabled=True),
            ProviderConfig(name="claude", cli_command="claude", enabled=False),
        ],
        worker_nodes=[WorkerNodeConfig(name="local-dev")],
        quota_poll_interval_seconds=0,
        log_dir=str(tmp_path / "logs"),
    )
    orch = Orchestrator(
        config=config,
        db=db,
        tracker=tracker,
        providers={"agy-gemini": agy, "claude": disabled_prov},
        runners={"local-dev": runner},
    )

    try:
        # 1. Disabled Provider is never probed
        assert orch.refresh_provider_quota("claude") is None
        assert disabled_prov.quota_probe_count == 0

        # 2. Concurrent probe deduplication: second call while in-flight does not double-probe
        t1 = threading.Thread(target=orch.refresh_provider_quota, args=("agy-gemini",))
        t1.start()
        assert entered.wait(timeout=2)
        orch.refresh_provider_quota("agy-gemini")
        gate.set()
        t1.join(timeout=2)
        assert agy.quota_probe_count == 1
        assert db.get_quota_snapshot("agy-gemini") is not None

        # 3. Dashboard manual Refresh & Refresh All endpoints
        app = create_dashboard_app(config, db, {"local-dev": runner}, orchestrator=orch)
        client = TestClient(app)

        r_single = client.post("/controls/providers/agy-gemini/refresh-quota")
        assert r_single.status_code == 200
        assert "77% remaining" in r_single.text
        assert agy.quota_probe_count == 2

        r_all = client.post("/controls/providers/refresh-all-quotas")
        assert r_all.status_code == 200
        assert agy.quota_probe_count == 3
        assert disabled_prov.quota_probe_count == 0

        # Without orchestrator wired -> 503
        no_orch_client = TestClient(create_dashboard_app(config, db, {"local-dev": runner}))
        assert no_orch_client.post("/controls/providers/agy-gemini/refresh-quota").status_code == 503
        assert no_orch_client.post("/controls/providers/refresh-all-quotas").status_code == 503

        # 4. Post-Run async refresh fires after a Run finishes
        before_run = agy.quota_probe_count
        tracker.add_ticket(
            Ticket(
                repo="Gelmi/DemoRepo",
                number=10,
                title="Trigger post-run quota refresh",
                labels=[TicketState.READY_FOR_AGENT.value],
            )
        )
        runs = orch.tick()
        assert len(runs) == 1
        deadline = time.monotonic() + 2.0
        while agy.quota_probe_count <= before_run and time.monotonic() < deadline:
            time.sleep(0.02)
        assert agy.quota_probe_count == before_run + 1

        # 5. Periodic background poller runs when interval > 0 and stops cleanly on shutdown
        orch.config.quota_poll_interval_seconds = 1
        before_poll = agy.quota_probe_count
        orch.start_quota_poller()
        deadline = time.monotonic() + 2.0
        while agy.quota_probe_count <= before_poll and time.monotonic() < deadline:
            time.sleep(0.02)
        assert agy.quota_probe_count >= before_poll + 1
    finally:
        orch.shutdown()
        db.close()
