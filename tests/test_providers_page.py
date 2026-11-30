"""Integration tests for the dedicated /providers Web Dashboard tab (#43)."""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from pathlib import Path

from fastapi.testclient import TestClient

from localorchestra.auth_login import LoginSessionManager
from localorchestra.config import (
    OrchestratorConfig,
    ProjectConfig,
    ProviderConfig,
    WorkerNodeConfig,
)
from localorchestra.dashboard import create_dashboard_app
from localorchestra.db import Database
from localorchestra.models import (
    NodeTelemetry,
    QuotaBucket,
    QuotaGroup,
    QuotaSnapshot,
    Run,
    RunStatus,
    SessionMount,
    TaskType,
)
from localorchestra.orchestrator import Orchestrator
from localorchestra.provider import build_provider_adapters
from localorchestra.runner import FakeRunner, Runner
from localorchestra.tracker import FakeTracker


class _FakeInteractiveLoginSession:
    """In-memory InteractiveLoginSession for deterministic WebSocket PTY tests."""

    def __init__(
        self,
        provider_name: str,
        node: WorkerNodeConfig,
        runner: Runner,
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
        self._chunks: list[bytes] = [f"Login ready for {provider_name} on {node.name}\r\n".encode()]

    def read(self, max_bytes: int = 4096, timeout: float = 0.2) -> bytes | None:
        if self.closed:
            return b""
        if self._chunks:
            return self._chunks.pop(0)
        return None

    def write(self, data: bytes) -> None:
        self.written.append(data)

    def resize(self, rows: int, cols: int) -> None:
        self.resizes.append((rows, cols))

    def close(self) -> None:
        self.closed = True

    def is_alive(self) -> bool:
        return not self.closed


def _extract_nav_link(html: str, href: str) -> str:
    match = re.search(rf'<a\s+href="{re.escape(href)}"[^>]*>.*?</a>', html, re.DOTALL)
    assert match is not None, f"Navigation link for {href!r} not found"
    return match.group(0)


def _setup_providers_dashboard(
    tmp_path: Path,
) -> tuple[TestClient, Orchestrator, Database, dict[str, FakeRunner]]:
    db = Database(":memory:")
    config = OrchestratorConfig(
        projects=[ProjectConfig(repo="Gelmi/DemoRepo")],
        providers=[
            ProviderConfig(
                name="claude",
                cli_command="claude",
                model="claude-sonnet-4-5",
                effort="high",
                max_concurrent=2,
                enabled=True,
            ),
            ProviderConfig(
                name="agy-gemini",
                cli_command="agy",
                model="gemini-3-pro",
                max_concurrent=1,
                enabled=True,
            ),
            ProviderConfig(
                name="codex",
                cli_command="codex",
                model="gpt-5-codex",
                max_concurrent=1,
                enabled=False,
            ),
            ProviderConfig(
                name="opencode",
                cli_command="opencode",
                max_concurrent=1,
                enabled=False,
            ),
        ],
        worker_nodes=[
            WorkerNodeConfig(name="workstation", transport="ssh", address="192.168.1.50", priority=1),
            WorkerNodeConfig(name="local-lxc", transport="local", priority=10),
        ],
        log_dir=str(tmp_path / "logs"),
        quota_poll_interval_seconds=0,
    )
    ws_runner = FakeRunner(telemetry=NodeTelemetry(reachable=True, docker_ready=True, free_ram_mb=16384))
    lxc_runner = FakeRunner(telemetry=NodeTelemetry(reachable=True, docker_ready=True, free_ram_mb=4096))
    runners: dict[str, Runner] = {"workstation": ws_runner, "local-lxc": lxc_runner}

    # claude: enabled + authenticated across both Worker Nodes
    lxc_runner.auth_dirs["~/.localorchestra/auth/claude"] = {".credentials.json": '{"token": "claude-tok"}'}
    # codex: disabled + authenticated on local-lxc only (workstation pending)
    lxc_runner.auth_dirs["~/.localorchestra/auth/codex"] = {"auth.json": '{"token": "codex-tok"}'}

    orch = Orchestrator(
        config=config,
        db=db,
        tracker=FakeTracker(),
        providers=build_provider_adapters(config.providers),
        runners=runners,
    )
    app = create_dashboard_app(config, db, runners, orchestrator=orch)
    return TestClient(app), orch, db, {"workstation": ws_runner, "local-lxc": lxc_runner}


def test_top_nav_includes_providers_tab_with_active_styling_and_keeps_overview_intact(
    tmp_path: Path,
) -> None:
    client, orch, db, _runners = _setup_providers_dashboard(tmp_path)
    try:
        home = client.get("/")
        assert home.status_code == 200
        assert "md-top-nav__link--active" in _extract_nav_link(home.text, "/")
        assert "md-top-nav__link--active" not in _extract_nav_link(home.text, "/providers")
        assert "md-top-nav__link--active" not in _extract_nav_link(home.text, "/projects")
        # Overview keeps Providers & Quotas card without management modals (#44)
        assert 'id="providers-panel"' in home.text
        assert 'id="provider-auth-modal"' not in home.text
        assert 'id="provider-config-modal"' not in home.text

        providers_page = client.get("/providers")
        assert providers_page.status_code == 200
        providers_link = _extract_nav_link(providers_page.text, "/providers")
        assert "Providers" in providers_link
        assert "md-top-nav__link--active" in providers_link
        assert "md-top-nav__link--active" not in _extract_nav_link(providers_page.text, "/")
        assert "md-top-nav__link--active" not in _extract_nav_link(providers_page.text, "/projects")

        projects_page = client.get("/projects")
        assert projects_page.status_code == 200
        assert "md-top-nav__link--active" in _extract_nav_link(projects_page.text, "/projects")
        assert "md-top-nav__link--active" not in _extract_nav_link(projects_page.text, "/providers")
    finally:
        orch.shutdown()
        db.close()


def test_providers_page_renders_all_provider_states_quotas_and_htmx_safe_modals(
    tmp_path: Path,
) -> None:
    client, orch, db, runners = _setup_providers_dashboard(tmp_path)
    try:
        now = datetime.now(UTC)

        # Sync claude across both Worker Nodes
        orch.sync_provider_auth("claude", source_worker_node="local-lxc")
        # Sync codex while workstation is offline so workstation shows pending
        runners["workstation"].telemetry = NodeTelemetry(reachable=False, docker_ready=False)
        orch.sync_provider_auth("codex", source_worker_node="local-lxc")
        runners["workstation"].telemetry = NodeTelemetry(reachable=True, docker_ready=True, free_ram_mb=16384)

        # Active Run slot on claude
        db.insert_run(
            Run(
                id="run-slot-1",
                repo="Gelmi/DemoRepo",
                ticket_number=10,
                task=TaskType.IMPLEMENT,
                provider="claude",
                worker_node="workstation",
                status=RunStatus.RUNNING,
            )
        )
        # Cooldown on agy-gemini
        db.set_cooldown("agy-gemini", now + timedelta(minutes=15), "429 quota exceeded")
        # Quota Snapshots
        db.upsert_quota_snapshot(
            QuotaSnapshot(
                provider="claude",
                fetched_at=now - timedelta(minutes=3),
                groups=[
                    QuotaGroup(
                        name="Claude Subscription",
                        buckets=[
                            QuotaBucket(
                                id="claude-5h",
                                name="5-Hour Window",
                                window="5h",
                                remaining_fraction=0.78,
                                reset_time=now + timedelta(hours=2),
                            ),
                        ],
                    )
                ],
            )
        )
        db.upsert_quota_snapshot(
            QuotaSnapshot(
                provider="agy-gemini",
                fetched_at=now,
                unavailable_reason="Quota endpoint returned 401",
            )
        )

        resp = client.get("/providers")
        assert resp.status_code == 200
        html = resp.text

        # All four configured Providers appear (enabled, disabled, authenticated, unauthenticated)
        for name in ("claude", "agy-gemini", "codex", "opencode"):
            assert f'<span class="md-provider-item__name">{name}</span>' in html

        # Statuses, settings, Worker Node sync status, cooldown, and Quota Snapshots
        assert "claude-sonnet-4-5" in html
        assert "effort:high" in html
        assert "Slots 1/2" in html
        assert "authenticated" in html
        assert "not authenticated" in html
        assert "2/2 nodes" in html
        assert "workstation pending" in html
        assert "available" in html
        assert "cooling (" in html
        assert "disabled" in html
        assert "Claude Subscription" in html
        assert "78% remaining" in html
        assert "Quota Snapshot updated 3m ago" in html
        assert "Quota endpoint returned 401" in html

        # HTMX polling refreshes #providers-panel without enclosing the modals
        panel_match = re.search(
            r'<section[^>]*id="providers-panel"[^>]*>(.*?)</section>',
            html,
            re.DOTALL,
        )
        assert panel_match is not None
        panel_tag_end = html.index(">", html.index('id="providers-panel"'))
        panel_open_tag = html[html.rindex("<section", 0, panel_tag_end) : panel_tag_end + 1]
        assert 'hx-get="/partials/providers"' in panel_open_tag
        assert 'hx-trigger="every 5s"' in panel_open_tag
        assert 'hx-swap="innerHTML"' in panel_open_tag

        panel_inner = panel_match.group(1)
        assert 'id="provider-config-modal"' not in panel_inner
        assert 'id="provider-auth-modal"' not in panel_inner
        assert 'id="provider-config-modal"' in html
        assert 'id="provider-auth-modal"' in html
        # Worker Node selector and remote callback forwarder are present in the auth modal
        assert '<option value="workstation">workstation (ssh)</option>' in html
        assert '<option value="local-lxc">local-lxc (local)</option>' in html
        assert 'id="auth-callback-form"' in html
        assert 'id="auth-callback-url"' in html
    finally:
        orch.shutdown()
        db.close()


def test_providers_page_configure_reset_clear_cooldown_and_quota_refresh_controls(
    tmp_path: Path,
) -> None:
    client, orch, db, _runners = _setup_providers_dashboard(tmp_path)
    try:
        now = datetime.now(UTC)
        db.set_cooldown("agy-gemini", now + timedelta(minutes=20), "429 quota")

        # Stub probe_quota deterministically on enabled adapters so Refresh & Refresh All return Quota Snapshots
        def _fake_probe(provider_name: str, pct: float):
            def _probe(provider_config, worker_node, runner, **kwargs):
                return QuotaSnapshot(
                    provider=provider_name,
                    fetched_at=datetime.now(UTC),
                    groups=[
                        QuotaGroup(
                            name=f"{provider_name} Plan",
                            buckets=[
                                QuotaBucket(
                                    id=f"{provider_name}-5h",
                                    name="5-Hour Window",
                                    window="5h",
                                    remaining_fraction=pct,
                                    reset_time=datetime.now(UTC) + timedelta(hours=3),
                                )
                            ],
                        )
                    ],
                )

            return _probe

        orch.providers["claude"].probe_quota = _fake_probe("claude", 0.85)  # type: ignore[method-assign]
        orch.providers["agy-gemini"].probe_quota = _fake_probe("agy-gemini", 0.42)  # type: ignore[method-assign]

        # Starting from /providers, all action endpoints are wired into the rendered page
        page = client.get("/providers")
        assert page.status_code == 200
        assert "/controls/providers/refresh-all-quotas" in page.text
        assert "/controls/providers/claude/refresh-quota" in page.text
        assert "/controls/providers/agy-gemini/clear-cooldown" in page.text
        assert 'onclick="window.openProviderConfigModal(this)"' in page.text
        assert "/controls/providers/\" + encodeURIComponent(activeProvider) + \"/config" in page.text
        assert "/config/reset" in page.text

        # Clear cooldown on agy-gemini
        clear_resp = client.post("/controls/providers/agy-gemini/clear-cooldown")
        assert clear_resp.status_code == 200
        assert "cooling (" not in clear_resp.text
        assert db.is_provider_cooling("agy-gemini") is False

        # Refresh single Provider Quota Snapshot (claude)
        refresh_one = client.post("/controls/providers/claude/refresh-quota")
        assert refresh_one.status_code == 200
        assert "claude Plan" in refresh_one.text
        assert "85% remaining" in refresh_one.text

        # Refresh All Quota Snapshots updates all enabled Providers
        refresh_all = client.post("/controls/providers/refresh-all-quotas")
        assert refresh_all.status_code == 200
        assert "claude Plan" in refresh_all.text
        assert "agy-gemini Plan" in refresh_all.text
        assert "42% remaining" in refresh_all.text

        # Configure operational overrides (enable codex & customize claude)
        cfg_claude = client.post(
            "/controls/providers/claude/config",
            data={"enabled": "true", "model": "claude-opus-4-5", "effort": "max", "max_concurrent": "4"},
        )
        assert cfg_claude.status_code == 200
        assert "claude-opus-4-5" in cfg_claude.text
        assert "effort:max" in cfg_claude.text
        assert "Slots 0/4" in cfg_claude.text
        assert "customized" in cfg_claude.text

        cfg_codex = client.post(
            "/controls/providers/codex/config",
            data={"enabled": "true", "model": "o3", "effort": "medium", "max_concurrent": "2"},
        )
        assert cfg_codex.status_code == 200
        assert "o3" in cfg_codex.text
        assert "effort:medium" in cfg_codex.text
        assert "/controls/providers/codex/refresh-quota" in cfg_codex.text

        # Re-loading GET /providers reflects all persisted overrides & Quota Snapshots
        reloaded = client.get("/providers")
        assert reloaded.status_code == 200
        assert "claude-opus-4-5" in reloaded.text
        assert "Slots 0/4" in reloaded.text
        assert "agy-gemini Plan" in reloaded.text
        assert "42% remaining" in reloaded.text

        # Reset claude back to YAML defaults
        reset_resp = client.post("/controls/providers/claude/config/reset")
        assert reset_resp.status_code == 200
        assert "claude-sonnet-4-5" in reset_resp.text
        assert "effort:high" in reset_resp.text
        assert "Slots 0/2" in reset_resp.text
    finally:
        orch.shutdown()
        db.close()


def test_providers_page_auth_modal_websocket_callback_sync_and_disconnect_flow(
    tmp_path: Path,
) -> None:
    client, orch, db, runners = _setup_providers_dashboard(tmp_path)
    try:
        created: list[_FakeInteractiveLoginSession] = []

        def factory(
            provider_name: str,
            node: WorkerNodeConfig,
            runner: Runner,
            container_name: str,
            docker_image: str,
            login_cmd: list[str],
            mount: SessionMount,
        ) -> _FakeInteractiveLoginSession:
            sess = _FakeInteractiveLoginSession(
                provider_name, node, runner, container_name, docker_image, login_cmd, mount
            )
            created.append(sess)
            return sess

        orch.login_manager = LoginSessionManager(
            orch.config,
            orch.runners,
            adapters=orch.providers,
            session_factory=factory,  # type: ignore[arg-type]
        )
        # Re-create app with the fake login manager attached via orchestrator
        app = create_dashboard_app(orch.config, db, orch.runners, orchestrator=orch)
        client = TestClient(app)

        # Page exposes Authenticate button, WebSocket endpoint, and callback helper
        page = client.get("/providers")
        assert page.status_code == 200
        assert 'onclick="window.openProviderAuthModal(this.dataset.provider)"' in page.text
        assert "/ws/providers/" in page.text
        assert "/login/callback" in page.text

        # Authenticate agy-gemini targeting explicit Worker Node "workstation" via WebSocket PTY
        with client.websocket_connect("/ws/providers/agy-gemini/login?worker_node=workstation") as ws:
            banner = ws.receive_text()
            assert "Login ready for agy-gemini on workstation" in banner
            ws.send_json({"type": "resize", "rows": 28, "cols": 110})
            ws.send_json({"type": "input", "data": "\n"})

            # Forward remote OAuth callback URL while session is active
            cb = client.post(
                "/controls/providers/agy-gemini/login/callback",
                data={"callback_url": "http://localhost:8085/callback?code=oauth-ok"},
            )
            assert cb.status_code == 200
            assert cb.json()["status"] == 200
            assert runners["workstation"].forwarded_callbacks == [
                (created[0].container_name, "http://localhost:8085/callback?code=oauth-ok")
            ]

            # Simulate CLI writing credentials before closing login container
            runners["workstation"].auth_dirs["~/.localorchestra/auth/agy-gemini"] = {
                "oauth_creds.json": '{"access_token": "tok"}'
            }
            ws.close()

        assert len(created) == 1
        assert created[0].closed is True
        assert (28, 110) in created[0].resizes

        # Post-login sync copied Provider Auth to local-lxc as well
        after_login = client.get("/providers")
        assert after_login.status_code == 200
        assert "2/2 nodes" in after_login.text
        assert "/controls/providers/agy-gemini/sync" in after_login.text
        assert "/controls/providers/agy-gemini/disconnect" in after_login.text

        # Trigger explicit Sync on codex (previously only on local-lxc)
        sync_resp = client.post("/controls/providers/codex/sync")
        assert sync_resp.status_code == 200
        assert runners["workstation"].has_auth_dir("~/.localorchestra/auth/codex") is True

        # Trigger Disconnect on agy-gemini and verify auth + Quota Snapshot are cleared
        db.upsert_quota_snapshot(
            QuotaSnapshot(
                provider="agy-gemini",
                fetched_at=datetime.now(UTC),
                groups=[
                    QuotaGroup(
                        name="Gemini",
                        buckets=[QuotaBucket(id="g-5h", name="5h", remaining_fraction=0.9)],
                    )
                ],
            )
        )
        disc_resp = client.post("/controls/providers/agy-gemini/disconnect")
        assert disc_resp.status_code == 200
        assert runners["workstation"].has_auth_dir("~/.localorchestra/auth/agy-gemini") is False
        assert runners["local-lxc"].has_auth_dir("~/.localorchestra/auth/agy-gemini") is False
        assert db.get_quota_snapshot("agy-gemini") is None

        # Verify GET /providers reflects disconnected state
        final_page = client.get("/providers")
        assert final_page.status_code == 200
        assert "/controls/providers/agy-gemini/disconnect" not in final_page.text
    finally:
        orch.shutdown()
        db.close()


def test_providers_page_renders_empty_state_when_no_providers_configured(tmp_path: Path) -> None:
    db = Database(":memory:")
    try:
        config = OrchestratorConfig(
            projects=[],
            providers=[],
            worker_nodes=[WorkerNodeConfig(name="local-lxc")],
            log_dir=str(tmp_path / "logs"),
        )
        app = create_dashboard_app(config, db, {"local-lxc": FakeRunner()})
        client = TestClient(app)

        resp = client.get("/providers")
        assert resp.status_code == 200
        assert "No Providers configured." in resp.text
        assert "md-top-nav__link--active" in _extract_nav_link(resp.text, "/providers")
    finally:
        db.close()
