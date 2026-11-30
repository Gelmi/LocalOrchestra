"""Integration tests for Overview Providers & Quotas observability scope (#44)."""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from pathlib import Path

from fastapi.testclient import TestClient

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
)
from localorchestra.orchestrator import Orchestrator
from localorchestra.provider import build_provider_adapters
from localorchestra.runner import FakeRunner, Runner
from localorchestra.tracker import FakeTracker


def _extract_providers_panel(html: str) -> str:
    match = re.search(
        r'<section[^>]*id="providers-panel"[^>]*>(.*?)</section>',
        html,
        re.DOTALL,
    )
    assert match is not None, "providers-panel section not found"
    return match.group(1)


def _setup_overview_dashboard(
    tmp_path: Path,
    *,
    authenticate_enabled: bool = True,
) -> tuple[TestClient, Orchestrator, Database, dict[str, FakeRunner]]:
    """Build a Dashboard with all 4 Provider visibility states:

    - claude: enabled + authenticated (available)
    - agy-gemini: enabled + authenticated + cooling (paused with cooldown)
    - codex: disabled + authenticated (must be hidden on Overview)
    - opencode: enabled + not authenticated (must be hidden on Overview)
    """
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
                model="opencode-go",
                max_concurrent=1,
                enabled=True,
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

    if authenticate_enabled:
        lxc_runner.auth_dirs["~/.localorchestra/auth/claude"] = {".credentials.json": '{"token": "c"}'}
        lxc_runner.auth_dirs["~/.localorchestra/auth/agy-gemini"] = {"oauth_creds.json": '{"token": "a"}'}
    # Disabled provider still has Provider Auth on disk to verify enabled check is enforced too
    lxc_runner.auth_dirs["~/.localorchestra/auth/codex"] = {"auth.json": '{"token": "x"}'}

    orch = Orchestrator(
        config=config,
        db=db,
        tracker=FakeTracker(),
        providers=build_provider_adapters(config.providers),
        runners=runners,
    )
    if authenticate_enabled:
        orch.sync_provider_auth("claude", source_worker_node="local-lxc")
        orch.sync_provider_auth("agy-gemini", source_worker_node="local-lxc")

    app = create_dashboard_app(config, db, runners, orchestrator=orch)
    return TestClient(app), orch, db, {"workstation": ws_runner, "local-lxc": lxc_runner}


def test_overview_filters_to_enabled_and_authenticated_providers_including_cooling(
    tmp_path: Path,
) -> None:
    client, orch, db, _runners = _setup_overview_dashboard(tmp_path)
    try:
        now = datetime.now(UTC)
        db.set_cooldown("agy-gemini", now + timedelta(minutes=15), "429 quota exceeded")
        # Even if an unauthenticated provider has a cooldown, it must stay hidden on Overview
        db.set_cooldown("opencode", now + timedelta(minutes=10), "429")
        db.upsert_quota_snapshot(
            QuotaSnapshot(
                provider="agy-gemini",
                fetched_at=now - timedelta(minutes=1),
                groups=[
                    QuotaGroup(
                        name="Gemini Models",
                        buckets=[
                            QuotaBucket(
                                id="g-5h",
                                name="5-Hour Window",
                                window="5h",
                                remaining_fraction=0.05,
                                reset_time=now + timedelta(hours=1, minutes=30),
                            )
                        ],
                    )
                ],
            )
        )

        home = client.get("/")
        assert home.status_code == 200
        assert 'hx-get="/partials/providers?view=overview"' in home.text

        panel_html = _extract_providers_panel(home.text)
        for view_html in (panel_html, client.get("/partials/providers?view=overview").text):
            assert '<span class="md-provider-item__name">claude</span>' in view_html
            assert '<span class="md-provider-item__name">agy-gemini</span>' in view_html
            assert "cooling (" in view_html
            assert "Gemini Models" in view_html
            assert "5% remaining" in view_html
            # Disabled (codex) and unauthenticated (opencode) are hidden
            assert '<span class="md-provider-item__name">codex</span>' not in view_html
            assert '<span class="md-provider-item__name">opencode</span>' not in view_html
            assert "not authenticated" not in view_html
            assert ">disabled<" not in view_html

        # Full /providers management view still shows all four configured Providers
        manage_partial = client.get("/partials/providers").text
        for name in ("claude", "agy-gemini", "codex", "opencode"):
            assert f'<span class="md-provider-item__name">{name}</span>' in manage_partial
    finally:
        orch.shutdown()
        db.close()


def test_overview_removes_management_controls_and_modals_while_keeping_observability_controls(
    tmp_path: Path,
) -> None:
    client, orch, db, _runners = _setup_overview_dashboard(tmp_path)
    try:
        db.set_cooldown("agy-gemini", datetime.now(UTC) + timedelta(minutes=10), "429")

        home = client.get("/")
        assert home.status_code == 200
        # Modals and modal scripts must be completely absent from Overview
        assert 'id="provider-auth-modal"' not in home.text
        assert 'id="provider-config-modal"' not in home.text
        assert "openProviderAuthModal" not in home.text
        assert "openProviderConfigModal" not in home.text

        panel_html = _extract_providers_panel(home.text)
        overview_partial = client.get("/partials/providers?view=overview").text

        for view_html in (panel_html, overview_partial):
            # Management controls removed
            assert "Authenticate" not in view_html
            assert "Disconnect" not in view_html
            assert ">Sync<" not in view_html
            assert "/sync" not in view_html
            assert "/disconnect" not in view_html
            assert "Configure" not in view_html
            assert "openProviderAuthModal" not in view_html
            assert "openProviderConfigModal" not in view_html

            # Operational / observability controls retained
            assert "Refresh All" in view_html
            assert "/controls/providers/refresh-all-quotas" in view_html
            assert "/controls/providers/claude/refresh-quota" in view_html
            assert "/controls/providers/agy-gemini/refresh-quota" in view_html
            assert "/controls/providers/agy-gemini/clear-cooldown" in view_html
            assert "Clear" in view_html
            # Discreet Manage link in card header pointing to /providers
            header_match = re.search(
                r'<div class="md-card__header">(.*?)</div>\s*<div class="md-provider-list">',
                view_html,
                re.DOTALL,
            )
            assert header_match is not None
            header_html = header_match.group(1)
            assert 'href="/providers"' in header_html
            assert "Manage" in header_html

        # /providers keeps all management controls & modals and omits Overview's Manage link
        providers_page = client.get("/providers")
        assert providers_page.status_code == 200
        assert 'id="provider-auth-modal"' in providers_page.text
        assert 'id="provider-config-modal"' in providers_page.text
        providers_panel = _extract_providers_panel(providers_page.text)
        assert "Authenticate" in providers_panel
        assert "Disconnect" in providers_panel
        assert "Sync" in providers_panel
        assert "Configure" in providers_panel
        assert 'href="/providers"' not in providers_panel
    finally:
        orch.shutdown()
        db.close()


def test_overview_empty_state_shows_configure_providers_cta_to_providers_page(
    tmp_path: Path,
) -> None:
    # Configured Providers exist, but none are both enabled and authenticated
    client, orch, db, _runners = _setup_overview_dashboard(tmp_path, authenticate_enabled=False)
    try:
        home = client.get("/")
        assert home.status_code == 200
        panel_html = _extract_providers_panel(home.text)
        partial_html = client.get("/partials/providers?view=overview").text

        for view_html in (panel_html, partial_html):
            assert "md-empty-state" in view_html
            assert "Configure Providers" in view_html
            cta_match = re.search(
                r'<div class="md-empty-state">.*?<a\s+[^>]*href="/providers"[^>]*>.*?Configure Providers.*?</a>.*?</div>',
                view_html,
                re.DOTALL,
            )
            assert cta_match is not None, "Empty state CTA linking to /providers not found"
            assert '<span class="md-provider-item__name">' not in view_html

        # Meanwhile /providers still displays all configured Providers for setup
        providers_page = client.get("/providers")
        assert providers_page.status_code == 200
        assert '<span class="md-provider-item__name">claude</span>' in providers_page.text
        assert "Configure Providers" not in providers_page.text
    finally:
        orch.shutdown()
        db.close()


def test_shared_htmx_actions_preserve_overview_and_providers_view_context(
    tmp_path: Path,
) -> None:
    client, orch, db, _runners = _setup_overview_dashboard(tmp_path)
    try:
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
                                    reset_time=datetime.now(UTC) + timedelta(hours=2),
                                )
                            ],
                        )
                    ],
                )

            return _probe

        orch.providers["claude"].probe_quota = _fake_probe("claude", 0.88)  # type: ignore[method-assign]
        orch.providers["agy-gemini"].probe_quota = _fake_probe("agy-gemini", 0.35)  # type: ignore[method-assign]
        orch.providers["opencode"].probe_quota = _fake_probe("opencode", 0.99)  # type: ignore[method-assign]

        db.set_cooldown("agy-gemini", datetime.now(UTC) + timedelta(minutes=20), "429")

        # 1. Overview wires ?view=overview into all three shared HTMX action endpoints
        home_panel = _extract_providers_panel(client.get("/").text)
        assert 'hx-post="/controls/providers/refresh-all-quotas?view=overview"' in home_panel
        assert 'hx-post="/controls/providers/claude/refresh-quota?view=overview"' in home_panel
        assert 'hx-post="/controls/providers/agy-gemini/clear-cooldown?view=overview"' in home_panel

        def _assert_overview_scoped(html: str) -> None:
            assert '<span class="md-provider-item__name">claude</span>' in html
            assert '<span class="md-provider-item__name">agy-gemini</span>' in html
            assert '<span class="md-provider-item__name">codex</span>' not in html
            assert '<span class="md-provider-item__name">opencode</span>' not in html
            assert "Authenticate" not in html
            assert "Disconnect" not in html
            assert ">Sync<" not in html
            assert "Configure" not in html
            assert 'href="/providers"' in html
            assert "Manage" in html
            assert 'hx-post="/controls/providers/refresh-all-quotas?view=overview"' in html
            assert 'hx-post="/controls/providers/claude/refresh-quota?view=overview"' in html

        def _assert_manage_scoped(html: str) -> None:
            for name in ("claude", "agy-gemini", "codex", "opencode"):
                assert f'<span class="md-provider-item__name">{name}</span>' in html
            assert "Authenticate" in html
            assert "Disconnect" in html
            assert "Sync" in html
            assert "Configure" in html
            assert 'href="/providers"' not in html
            assert "?view=overview" not in html

        # 2. Triggering Refresh, Refresh All, and Clear cooldown from Overview preserves Overview scope
        ov_refresh_one = client.post("/controls/providers/claude/refresh-quota?view=overview")
        assert ov_refresh_one.status_code == 200
        assert "88% remaining" in ov_refresh_one.text
        _assert_overview_scoped(ov_refresh_one.text)

        ov_refresh_all = client.post("/controls/providers/refresh-all-quotas?view=overview")
        assert ov_refresh_all.status_code == 200
        assert "35% remaining" in ov_refresh_all.text
        _assert_overview_scoped(ov_refresh_all.text)

        ov_clear = client.post("/controls/providers/agy-gemini/clear-cooldown?view=overview")
        assert ov_clear.status_code == 200
        assert db.is_provider_cooling("agy-gemini") is False
        assert "cooling (" not in ov_clear.text
        _assert_overview_scoped(ov_clear.text)

        # HX-Current-URL header pointing to / also preserves Overview scope
        db.set_cooldown("agy-gemini", datetime.now(UTC) + timedelta(minutes=20), "429")
        ov_hdr_clear = client.post(
            "/controls/providers/agy-gemini/clear-cooldown",
            headers={"HX-Current-URL": "http://testserver/"},
        )
        assert ov_hdr_clear.status_code == 200
        _assert_overview_scoped(ov_hdr_clear.text)

        # 3. Triggering the same actions from /providers returns the full management partial
        db.set_cooldown("agy-gemini", datetime.now(UTC) + timedelta(minutes=20), "429")
        manage_panel = _extract_providers_panel(client.get("/providers").text)
        assert 'hx-post="/controls/providers/refresh-all-quotas"' in manage_panel
        assert 'hx-post="/controls/providers/claude/refresh-quota"' in manage_panel
        assert 'hx-post="/controls/providers/agy-gemini/clear-cooldown"' in manage_panel
        assert "?view=overview" not in manage_panel

        providers_hdr = {"HX-Current-URL": "http://testserver/providers"}
        mg_refresh_one = client.post("/controls/providers/claude/refresh-quota", headers=providers_hdr)
        assert mg_refresh_one.status_code == 200
        assert "88% remaining" in mg_refresh_one.text
        _assert_manage_scoped(mg_refresh_one.text)

        mg_refresh_all = client.post("/controls/providers/refresh-all-quotas", headers=providers_hdr)
        assert mg_refresh_all.status_code == 200
        assert "35% remaining" in mg_refresh_all.text
        _assert_manage_scoped(mg_refresh_all.text)

        mg_clear = client.post("/controls/providers/agy-gemini/clear-cooldown", headers=providers_hdr)
        assert mg_clear.status_code == 200
        assert db.is_provider_cooling("agy-gemini") is False
        assert "cooling (" not in mg_clear.text
        _assert_manage_scoped(mg_clear.text)
    finally:
        orch.shutdown()
        db.close()
