"""Tests for Dashboard-managed Provider Auth, overrides, login PTY, callback forwarding, sync, and disconnect."""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from localorchestra.config import (
    OrchestratorConfig,
    ProviderConfig,
    ProviderCredentialsConfig,
    WorkerNodeConfig,
)
from localorchestra.dashboard import create_dashboard_app
from localorchestra.db import Database
from localorchestra.models import SessionMount
from localorchestra.orchestrator import Orchestrator
from localorchestra.provider import ClaudeAdapter, build_provider_adapters
from localorchestra.runner import DockerRunner, FakeRunner, LocalTransport
from localorchestra.tracker import FakeTracker


def test_auth_base_default_and_explicit_session_dir_precedence() -> None:
    adapter = ClaudeAdapter()
    node = WorkerNodeConfig(name="local-lxc")
    assert node.auth_base == "~/.localorchestra/auth"

    pc = ProviderConfig(name="claude", cli_command="claude")
    auth_mount = adapter.resolve_auth_mount(pc, node)
    assert auth_mount == SessionMount(
        node_dir="~/.localorchestra/auth/claude",
        container_dir="/home/runner/.claude",
    )

    # Without files present on runner, resolve_session_mount returns None (safe fallback)
    runner = FakeRunner()
    assert adapter.resolve_session_mount(pc, node, runner=runner) is None

    # Once Provider Auth exists at auth_base/<provider>, resolve_session_mount returns it
    runner.auth_dirs["~/.localorchestra/auth/claude"] = {".credentials.json": "{}"}
    assert adapter.resolve_session_mount(pc, node, runner=runner) == auth_mount

    # Explicit Provider session_dir overrides auth_base
    explicit_pc = ProviderConfig(name="claude", cli_command="claude", session_dir="/custom/claude")
    assert adapter.resolve_session_mount(explicit_pc, node, runner=FakeRunner()) == SessionMount(
        node_dir="/custom/claude",
        container_dir="/home/runner/.claude",
    )

    # Per-Worker-Node session_dir overrides both Provider session_dir and auth_base
    node_override = WorkerNodeConfig(
        name="workstation",
        provider_credentials={"claude": ProviderCredentialsConfig(session_dir="/node/claude")},
    )
    assert adapter.resolve_session_mount(explicit_pc, node_override, runner=FakeRunner()) == SessionMount(
        node_dir="/node/claude",
        container_dir="/home/runner/.claude",
    )


def test_docker_runner_has_auth_dir_checks_non_empty_directory(tmp_path: Path) -> None:
    auth_dir = tmp_path / "claude"
    node = WorkerNodeConfig(name="local-test", auth_base=str(tmp_path))
    runner = DockerRunner(LocalTransport(), node)

    assert runner.has_auth_dir(str(auth_dir)) is False

    auth_dir.mkdir()
    assert runner.has_auth_dir(str(auth_dir)) is False

    (auth_dir / ".credentials.json").write_text('{"ok": true}', encoding="utf-8")
    assert runner.has_auth_dir(str(auth_dir)) is True


def test_dashboard_renders_provider_auth_badges() -> None:
    config = OrchestratorConfig(
        providers=[
            ProviderConfig(name="claude", cli_command="claude"),
            ProviderConfig(name="codex", cli_command="codex"),
        ],
        worker_nodes=[WorkerNodeConfig(name="local-lxc")],
        quota_poll_interval_seconds=0,
    )
    db = Database(":memory:")
    runner = FakeRunner()
    runner.auth_dirs["~/.localorchestra/auth/claude"] = {".credentials.json": "{}"}
    runners = {"local-lxc": runner}
    orch = Orchestrator(
        config,
        db,
        FakeTracker(),
        build_provider_adapters(config.providers),
        runners,
    )

    app = create_dashboard_app(config, db, runners, orchestrator=orch)
    client = TestClient(app)

    resp = client.get("/partials/providers")
    assert resp.status_code == 200
    assert "authenticated" in resp.text
    assert "not authenticated" in resp.text
    assert orch.get_provider_auth_status("claude")["authenticated"] is True
    assert orch.get_provider_auth_status("codex")["authenticated"] is False


def test_provider_config_overrides_persist_and_reset_via_dashboard(tmp_path: Path) -> None:
    db_path = tmp_path / "orch.db"
    config = OrchestratorConfig(
        providers=[
            ProviderConfig(
                name="claude",
                cli_command="claude",
                model="claude-sonnet-4-5",
                effort="medium",
                max_concurrent=1,
                enabled=True,
            ),
            ProviderConfig(
                name="codex",
                cli_command="codex",
                max_concurrent=1,
                enabled=False,
            ),
        ],
        worker_nodes=[WorkerNodeConfig(name="local-lxc")],
        quota_poll_interval_seconds=0,
    )
    db = Database(db_path)
    runners = {"local-lxc": FakeRunner()}
    orch = Orchestrator(
        config,
        db,
        FakeTracker(),
        build_provider_adapters(config.providers),
        runners,
    )
    app = create_dashboard_app(config, db, runners, orchestrator=orch)
    client = TestClient(app)

    # Reject invalid max_concurrent
    bad = client.post(
        "/controls/providers/claude/config",
        data={"enabled": "true", "model": "claude-opus-4-5", "effort": "high", "max_concurrent": "0"},
    )
    assert bad.status_code == 400

    # Save override on claude and enable codex
    resp = client.post(
        "/controls/providers/claude/config",
        data={"enabled": "true", "model": "claude-opus-4-5", "effort": "high", "max_concurrent": "3"},
    )
    assert resp.status_code == 200
    assert "claude-opus-4-5" in resp.text
    assert "effort:high" in resp.text
    assert "Slots 0/3" in resp.text
    assert "customized" in resp.text

    eff = orch.get_effective_provider_config("claude")
    assert eff is not None
    assert eff.model == "claude-opus-4-5"
    assert eff.effort == "high"
    assert eff.max_concurrent == 3
    assert orch.providers["claude"]._model == "claude-opus-4-5"
    assert orch.providers["claude"]._effort == "high"

    # Enable previously disabled codex -> adapter is dynamically instantiated
    en_resp = client.post(
        "/controls/providers/codex/config",
        data={"enabled": "true", "model": "o3", "effort": "", "max_concurrent": "2"},
    )
    assert en_resp.status_code == 200
    assert "codex" in orch.providers
    assert orch.providers["codex"]._model == "o3"

    # Simulate restart with fresh Orchestrator against same SQLite DB -> overrides survive
    db2 = Database(db_path)
    orch2 = Orchestrator(
        config,
        db2,
        FakeTracker(),
        build_provider_adapters(config.providers),
        runners,
    )
    eff2 = orch2.get_effective_provider_config("claude")
    assert eff2 is not None
    assert eff2.model == "claude-opus-4-5"
    assert eff2.max_concurrent == 3
    assert "codex" in orch2.providers

    # Reset claude back to config.yaml default
    reset_resp = client.post("/controls/providers/claude/config/reset")
    assert reset_resp.status_code == 200
    eff_reset = orch.get_effective_provider_config("claude")
    assert eff_reset is not None
    assert eff_reset.model == "claude-sonnet-4-5"
    assert eff_reset.effort == "medium"
    assert eff_reset.max_concurrent == 1
    assert orch.providers["claude"]._model == "claude-sonnet-4-5"
    db.close()
    db2.close()


class _FakeInteractiveLoginSession:
    """In-memory InteractiveLoginSession for deterministic WebSocket PTY tests."""

    def __init__(
        self,
        provider_name: str,
        node: WorkerNodeConfig,
        runner: FakeRunner,
        container_name: str,
        docker_image: str,
        login_cmd: list[str],
        mount: SessionMount,
    ) -> None:
        self.provider_name = provider_name
        self.worker_node = node.name
        self.container_name = container_name
        self.login_cmd = list(login_cmd)
        self.mount = mount
        self.docker_image = docker_image
        self.runner = runner
        self.written: list[bytes] = []
        self.resizes: list[tuple[int, int]] = []
        self.closed = False
        self._chunks: list[bytes] = [f"Login ready for {provider_name}: {' '.join(login_cmd)}\r\n".encode()]

    def read(self, max_bytes: int = 4096, timeout: float = 0.2) -> bytes | None:
        if self.closed:
            return b""
        if self._chunks:
            return self._chunks.pop(0)
        return None

    def write(self, data: bytes) -> None:
        self.written.append(data)
        if b"quit" in data:
            self._chunks.append(b"bye\r\n")
            self.closed = True

    def resize(self, rows: int, cols: int) -> None:
        self.resizes.append((rows, cols))

    def close(self) -> None:
        self.closed = True

    def is_alive(self) -> bool:
        return not self.closed


def test_login_session_manager_allowlist_node_selection_and_single_session_lock() -> None:
    from localorchestra.auth_login import LoginConflictError, LoginSessionManager
    from localorchestra.provider import AgyGeminiAdapter, CodexAdapter, OpenCodeAdapter

    assert ClaudeAdapter().login_args() == ["claude"]
    assert AgyGeminiAdapter().login_args() == ["agy"]
    assert CodexAdapter().login_args() == ["codex", "login", "--device-auth"]
    assert OpenCodeAdapter().login_args() == ["opencode", "auth", "login"]

    config = OrchestratorConfig(
        providers=[
            ProviderConfig(name="claude", cli_command="claude"),
            ProviderConfig(name="codex", cli_command="codex"),
        ],
        worker_nodes=[
            WorkerNodeConfig(name="workstation", transport="ssh", address="10.0.0.2", priority=1),
            WorkerNodeConfig(name="local-lxc", transport="local", priority=20),
        ],
        quota_poll_interval_seconds=0,
    )
    runners = {"workstation": FakeRunner(), "local-lxc": FakeRunner()}
    created: list[_FakeInteractiveLoginSession] = []

    def factory(*args):
        sess = _FakeInteractiveLoginSession(*args)
        created.append(sess)
        return sess

    mgr = LoginSessionManager(config, runners, session_factory=factory)

    # Defaults to local Worker Node even when SSH workstation has lower priority number
    sess = mgr.start_session("codex")
    assert sess.worker_node == "local-lxc"
    assert sess.login_cmd == ["codex", "login", "--device-auth"]
    assert sess.mount == SessionMount(
        node_dir="~/.localorchestra/auth/codex",
        container_dir="/home/runner/.codex",
    )

    # Concurrent login for the same Provider raises LoginConflictError
    try:
        mgr.start_session("codex")
        raise AssertionError("Expected LoginConflictError")
    except LoginConflictError:
        pass

    # Explicit worker_node selector works for another Provider
    sess2 = mgr.start_session("claude", worker_node_name="workstation")
    assert sess2.worker_node == "workstation"
    assert sess2.login_cmd == ["claude"]

    mgr.close_all()
    assert all(s.closed for s in created)


def test_dashboard_websocket_login_streams_pty_and_cleans_up() -> None:
    from localorchestra.auth_login import LoginSessionManager

    config = OrchestratorConfig(
        providers=[ProviderConfig(name="codex", cli_command="codex")],
        worker_nodes=[WorkerNodeConfig(name="local-lxc")],
        quota_poll_interval_seconds=0,
    )
    db = Database(":memory:")
    runners = {"local-lxc": FakeRunner()}
    created: list[_FakeInteractiveLoginSession] = []

    def factory(*args):
        sess = _FakeInteractiveLoginSession(*args)
        created.append(sess)
        return sess

    orch = Orchestrator(
        config,
        db,
        FakeTracker(),
        build_provider_adapters(config.providers),
        runners,
    )
    orch.login_manager = LoginSessionManager(
        config, runners, adapters=orch.providers, session_factory=factory
    )
    app = create_dashboard_app(config, db, runners, orchestrator=orch)
    client = TestClient(app)

    # Providers management page contains Authenticate button and modal
    providers_page = client.get("/providers")
    assert providers_page.status_code == 200
    assert "Authenticate" in providers_page.text
    assert "provider-auth-modal" in providers_page.text

    with client.websocket_connect("/ws/providers/codex/login") as ws:
        banner = ws.receive_text()
        assert "codex login --device-auth" in banner
        ws.send_json({"type": "resize", "rows": 30, "cols": 120})
        ws.send_json({"type": "input", "data": "hello\n"})
        ws.close()

    assert len(created) == 1
    assert created[0].closed is True
    assert (30, 120) in created[0].resizes
    assert b"hello\n" in created[0].written
    assert orch.login_manager.get_active_session("codex") is None
    orch.shutdown()


def test_remote_oauth_callback_forwarder_validates_ssrf_and_forwards_to_active_container() -> None:
    from localorchestra.auth_login import LoginSessionManager, validate_loopback_callback_url

    # Valid loopback URLs
    assert (
        validate_loopback_callback_url("http://localhost:8085/callback?code=abc&state=123")
        == "http://localhost:8085/callback?code=abc&state=123"
    )
    assert (
        validate_loopback_callback_url("http://127.0.0.1:1455/auth/callback?code=xyz")
        == "http://127.0.0.1:1455/auth/callback?code=xyz"
    )
    assert (
        validate_loopback_callback_url("http://[::1]:9000/cb")
        == "http://[::1]:9000/cb"
    )

    # Reject SSRF / non-loopback / bad schemes / missing port / credentials
    for bad_url in (
        "",
        "https://localhost:8085/callback",
        "http://169.254.169.254:80/latest/meta-data",
        "http://example.com:8085/callback",
        "http://localhost/callback",
        "http://user:pass@localhost:8085/callback",
        "file:///etc/passwd",
        "http://localhost:8085/cb\r\nX-Injected: 1",
    ):
        try:
            validate_loopback_callback_url(bad_url)
            raise AssertionError(f"Expected ValueError for {bad_url!r}")
        except ValueError:
            pass

    config = OrchestratorConfig(
        providers=[ProviderConfig(name="agy-gemini", cli_command="agy")],
        worker_nodes=[WorkerNodeConfig(name="local-lxc")],
        quota_poll_interval_seconds=0,
    )
    db = Database(":memory:")
    runner = FakeRunner()
    runners = {"local-lxc": runner}
    orch = Orchestrator(
        config, db, FakeTracker(), build_provider_adapters(config.providers), runners
    )
    orch.login_manager = LoginSessionManager(
        config,
        runners,
        adapters=orch.providers,
        session_factory=lambda *args: _FakeInteractiveLoginSession(*args),
    )
    app = create_dashboard_app(config, db, runners, orchestrator=orch)
    client = TestClient(app)

    # No active login session -> 409
    no_sess = client.post(
        "/controls/providers/agy-gemini/login/callback",
        data={"callback_url": "http://localhost:8085/callback?code=abc"},
    )
    assert no_sess.status_code == 409

    # Bad URL -> 400
    bad = client.post(
        "/controls/providers/agy-gemini/login/callback",
        data={"callback_url": "http://evil.example:8085/callback"},
    )
    assert bad.status_code == 400

    # Active login session -> forwarded to container loopback
    sess = orch.login_manager.start_session("agy-gemini")
    ok = client.post(
        "/controls/providers/agy-gemini/login/callback",
        data={"callback_url": "http://localhost:8085/callback?code=secret123"},
    )
    assert ok.status_code == 200
    assert ok.json()["status"] == 200
    assert runner.forwarded_callbacks == [
        (sess.container_name, "http://localhost:8085/callback?code=secret123")
    ]
    orch.shutdown()


def test_docker_runner_export_import_and_remove_auth_archive_roundtrip(tmp_path: Path) -> None:
    src = tmp_path / "src_auth"
    dst = tmp_path / "dst_auth"
    src.mkdir()
    (src / ".credentials.json").write_text('{"token": "secret"}', encoding="utf-8")
    (src / "sub").mkdir()
    (src / "sub" / "state.txt").write_text("ok", encoding="utf-8")

    runner = DockerRunner(LocalTransport(), WorkerNodeConfig(name="local-test"))
    archive = runner.export_auth_archive(str(src))
    assert archive is not None and len(archive) > 0

    assert runner.import_auth_archive(str(dst), archive) is True
    assert (dst / ".credentials.json").read_text(encoding="utf-8") == '{"token": "secret"}'
    assert (dst / "sub" / "state.txt").read_text(encoding="utf-8") == "ok"

    assert runner.remove_auth_dir(str(dst)) is True
    assert not dst.exists()


def test_provider_auth_sync_post_login_offline_pending_and_prerun_autosync() -> None:
    from localorchestra.models import NodeTelemetry

    config = OrchestratorConfig(
        providers=[ProviderConfig(name="claude", cli_command="claude")],
        worker_nodes=[
            WorkerNodeConfig(name="workstation", transport="ssh", address="10.0.0.2", priority=1),
            WorkerNodeConfig(name="local-lxc", transport="local", priority=20),
        ],
        quota_poll_interval_seconds=0,
    )
    db = Database(":memory:")
    local_runner = FakeRunner()
    local_runner.auth_dirs["~/.localorchestra/auth/claude"] = {".credentials.json": '{"access": "tok1"}'}
    ws_runner = FakeRunner(telemetry=NodeTelemetry(reachable=False, docker_ready=False))
    runners = {"local-lxc": local_runner, "workstation": ws_runner}
    orch = Orchestrator(
        config, db, FakeTracker(), build_provider_adapters(config.providers), runners
    )

    # Post-login sync while workstation is offline -> local synced, workstation pending
    res = orch.sync_provider_auth("claude", source_worker_node="local-lxc")
    assert res["synced"] == ["local-lxc"]
    assert res["pending"] == ["workstation"]
    assert res["auth_hash"] is not None

    status = orch.get_provider_auth_status("claude")
    assert status["authenticated"] is True
    assert status["synced_nodes"] == 1
    assert status["total_nodes"] == 2
    assert status["pending_nodes"] == ["workstation"]

    # Dashboard shows pending badge
    app = create_dashboard_app(config, db, runners, orchestrator=orch)
    client = TestClient(app)
    html = client.get("/partials/providers").text
    assert "workstation pending" in html

    # Workstation comes back online -> pre-Run auto-sync transfers Provider Auth
    ws_runner.telemetry = NodeTelemetry(reachable=True, docker_ready=True, free_ram_mb=8192)
    assert orch.ensure_provider_auth_synced_for_node("claude", "workstation") is True
    assert ws_runner.auth_dirs["~/.localorchestra/auth/claude"] == {".credentials.json": '{"access": "tok1"}'}

    status2 = orch.get_provider_auth_status("claude")
    assert status2["synced_nodes"] == 2
    assert status2["pending_nodes"] == []

    # Manual sync route works and shows 2/2 nodes
    sync_resp = client.post("/controls/providers/claude/sync")
    assert sync_resp.status_code == 200
    assert "2/2 nodes" in sync_resp.text
    orch.shutdown()


def test_disconnect_provider_auth_cleans_online_marks_offline_and_clears_quota() -> None:
    from datetime import UTC, datetime

    from localorchestra.models import NodeTelemetry, QuotaBucket, QuotaGroup, QuotaSnapshot

    config = OrchestratorConfig(
        providers=[ProviderConfig(name="claude", cli_command="claude")],
        worker_nodes=[
            WorkerNodeConfig(name="workstation", transport="ssh", address="10.0.0.2", priority=1),
            WorkerNodeConfig(name="local-lxc", transport="local", priority=20),
        ],
        quota_poll_interval_seconds=0,
    )
    db = Database(":memory:")
    local_runner = FakeRunner()
    local_runner.auth_dirs["~/.localorchestra/auth/claude"] = {".credentials.json": '{"access": "tok1"}'}
    ws_runner = FakeRunner()
    ws_runner.auth_dirs["~/.localorchestra/auth/claude"] = {".credentials.json": '{"access": "tok1"}'}
    runners = {"local-lxc": local_runner, "workstation": ws_runner}
    orch = Orchestrator(
        config, db, FakeTracker(), build_provider_adapters(config.providers), runners
    )

    orch.sync_provider_auth("claude", source_worker_node="local-lxc")
    db.upsert_quota_snapshot(
        QuotaSnapshot(
            provider="claude",
            fetched_at=datetime.now(UTC),
            groups=[
                QuotaGroup(
                    name="Claude",
                    buckets=[QuotaBucket(id="5h", name="5h", remaining_fraction=0.8)],
                )
            ],
        )
    )

    # Workstation goes offline right before Disconnect
    ws_runner.telemetry = NodeTelemetry(reachable=False, docker_ready=False)

    app = create_dashboard_app(config, db, runners, orchestrator=orch)
    client = TestClient(app)

    resp = client.post("/controls/providers/claude/disconnect")
    assert resp.status_code == 200
    assert "not authenticated" in resp.text
    assert local_runner.has_auth_dir("~/.localorchestra/auth/claude") is False
    assert db.get_quota_snapshot("claude") is None
    assert db.get_provider_auth_state("claude") is None

    # Workstation still had stale dir while offline and is marked pending_cleanup
    ws_sync = db.get_node_auth_sync("claude", "workstation")
    assert ws_sync == (None, True)
    assert ws_runner.has_auth_dir("~/.localorchestra/auth/claude") is True

    # Workstation returns online -> pre-Run hook wipes stale Provider Auth
    ws_runner.telemetry = NodeTelemetry(reachable=True, docker_ready=True, free_ram_mb=8192)
    assert orch.ensure_provider_auth_synced_for_node("claude", "workstation") is True
    assert ws_runner.has_auth_dir("~/.localorchestra/auth/claude") is False
    assert db.get_node_auth_sync("claude", "workstation") == (None, False)
    orch.shutdown()
