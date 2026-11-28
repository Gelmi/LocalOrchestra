"""ASGI TestClient integration tests for the Embedded Web Dashboard (#8)."""

from __future__ import annotations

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
    PrLifecycle,
    PrStage,
    QuotaBucket,
    QuotaGroup,
    QuotaSnapshot,
    Run,
    RunStatus,
    TaskType,
    Ticket,
)
from localorchestra.runner import FakeRunner


def _make_dashboard_client(tmp_path: Path, *, seed_data: bool = True) -> tuple[TestClient, Database]:
    db = Database(":memory:")
    log_dir = tmp_path / "run-logs"
    log_dir.mkdir(exist_ok=True)

    config = OrchestratorConfig(
        projects=[ProjectConfig(repo="Gelmi/DemoRepo")],
        providers=[
            ProviderConfig(name="claude", cli_command="claude", model="sonnet-4", max_concurrent=2),
            ProviderConfig(name="agy-gemini", cli_command="agy", model="gemini-3-pro", max_concurrent=1),
        ],
        worker_nodes=[
            WorkerNodeConfig(name="workstation", transport="ssh", address="192.168.1.50", priority=1, max_concurrent=2),
            WorkerNodeConfig(name="local-lxc", transport="local", priority=10, max_concurrent=1),
        ],
        log_dir=str(log_dir),
    )

    ws_runner = FakeRunner(telemetry=NodeTelemetry(reachable=True, free_ram_mb=16384, load_avg_1m=0.75))
    lxc_runner = FakeRunner(telemetry=NodeTelemetry(reachable=False, docker_ready=False))

    if seed_data:
        db.set_repo_poll_cache(
            "Gelmi/DemoRepo",
            '"etag-1"',
            [
                Ticket(repo="Gelmi/DemoRepo", number=41, title="Eligible item", open_blockers=0),
                Ticket(repo="Gelmi/DemoRepo", number=42, title="Active item", open_blockers=0),
                Ticket(repo="Gelmi/DemoRepo", number=43, title="Blocked item", open_blockers=2),
            ],
        )
        db.try_claim("Gelmi/DemoRepo", 42, "run-active")
        now = datetime.now(UTC)
        db.insert_run(
            Run(
                id="run-12345678",
                repo="Gelmi/DemoRepo",
                ticket_number=40,
                task=TaskType.IMPLEMENT,
                provider="claude",
                worker_node="workstation",
                status=RunStatus.SUCCEEDED,
                branch="orch/40-ready",
                pr_number=99,
                started_at=now - timedelta(seconds=75),
                finished_at=now,
            )
        )
        db.insert_run(
            Run(
                id="run-active",
                repo="Gelmi/DemoRepo",
                ticket_number=42,
                task=TaskType.IMPLEMENT,
                provider="claude",
                worker_node="workstation",
                status=RunStatus.RUNNING,
                started_at=now - timedelta(seconds=10),
            )
        )
        db.upsert_pr_lifecycle(
            PrLifecycle(
                repo="Gelmi/DemoRepo",
                ticket_number=40,
                pr_number=99,
                branch="orch/40-ready",
                implement_provider="claude",
                tried_providers=["claude"],
                stage=PrStage.COMPLETED,
                rework_count=0,
            )
        )
        db.record_escalated_ticket("Gelmi/DemoRepo", 44, "Stalled implement", "3 failures")
        db.set_cooldown("agy-gemini", now + timedelta(minutes=12), "429 quota")
        (log_dir / "run-12345678.log").write_text('{"event":"run_finished","returncode":0}\n', encoding="utf-8")
        (log_dir / "run-active.log").write_text('{"event":"run_started"}\n', encoding="utf-8")

    app = create_dashboard_app(config, db, {"workstation": ws_runner, "local-lxc": lxc_runner})
    return TestClient(app), db


def test_dashboard_renders_categorized_queue_nodes_providers_and_runs(tmp_path: Path) -> None:
    client, db = _make_dashboard_client(tmp_path)

    resp = client.get("/")
    assert resp.status_code == 200
    assert 'hx-get="/partials/queue"' in resp.text

    q = client.get("/partials/queue")
    assert q.status_code == 200
    assert "Review-Ready PRs" in q.text
    assert "https://github.com/Gelmi/DemoRepo/pull/99" in q.text
    assert "Ready for Human" in q.text
    assert "https://github.com/Gelmi/DemoRepo/issues/44" in q.text
    assert "Eligible (Frontier)" in q.text
    assert "Eligible item" in q.text
    assert "Blocked" in q.text
    assert "Blocked item" in q.text
    assert "Active item" in q.text

    n = client.get("/partials/nodes")
    assert n.status_code == 200
    assert "16384 MB" in n.text
    assert "online" in n.text
    assert "offline" in n.text

    p = client.get("/partials/providers")
    assert p.status_code == 200
    assert "available" in p.text
    assert "cooling (" in p.text

    r = client.get("/partials/runs")
    assert r.status_code == 200
    assert "run-1234" in r.text
    assert "1m 15s" in r.text
    assert "succeeded" in r.text
    assert "running" in r.text
    assert "/runs/run-12345678/log" in r.text
    db.close()


def test_dashboard_empty_state_and_live_log_polling_stop_behavior(tmp_path: Path) -> None:
    empty_client, empty_db = _make_dashboard_client(tmp_path, seed_data=False)
    assert empty_client.get("/").status_code == 200
    assert "No active tickets" in empty_client.get("/partials/queue").text
    assert "No Runs recorded yet." in empty_client.get("/partials/runs").text
    empty_db.close()

    client, db = _make_dashboard_client(tmp_path, seed_data=True)
    (tmp_path / "run-logs" / "run-12345678.log").write_text("<script>alert(1)</script>\nline2\n", encoding="utf-8")

    # Active run returns 200 and keeps polling every 2s
    active_page = client.get("/runs/run-active/log")
    assert active_page.status_code == 200
    assert 'hx-trigger="every 2s"' in active_page.text
    active_partial = client.get("/partials/runs/run-active/log")
    assert active_partial.status_code == 200
    assert "run_started" in active_partial.text

    # Finished run escapes HTML and returns HTMX stop-polling 286 on partial
    done_page = client.get("/runs/run-12345678/log")
    assert done_page.status_code == 200
    assert "<script>alert(1)</script>" not in done_page.text
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in done_page.text
    done_partial = client.get("/partials/runs/run-12345678/log")
    assert done_partial.status_code == 286
    assert "line2" in done_partial.text

    assert client.get("/runs/nonexistent/log").status_code == 404
    assert client.get("/partials/runs/nonexistent/log").status_code == 404
    db.close()


def test_health_endpoint_returns_ok_json(tmp_path: Path) -> None:
    client, db = _make_dashboard_client(tmp_path, seed_data=False)
    try:
        resp = client.get("/health")
        assert resp.status_code == 200
        assert resp.headers["content-type"].startswith("application/json")
        assert resp.json() == {"status": "ok"}
    finally:
        db.close()


def test_dashboard_material3_static_css_top_app_bar_and_theme_toggle(tmp_path: Path) -> None:
    client, db = _make_dashboard_client(tmp_path, seed_data=True)
    try:
        css = client.get("/static/material3.css")
        assert css.status_code == 200
        assert "--md-sys-color-primary: #0b57d0" in css.text
        assert '[data-theme="dark"]' in css.text
        assert "--md-sys-color-primary: #a8c7fa" in css.text

        page = client.get("/")
        assert page.status_code == 200
        assert 'href="/static/material3.css"' in page.text
        assert "Material+Symbols+Outlined" in page.text
        assert "md-top-app-bar" in page.text
        assert "theme-toggle-btn" in page.text
        assert "localorchestra-theme" in page.text
        assert "md-card" in page.text

        log_page = client.get("/runs/run-12345678/log")
        assert log_page.status_code == 200
        assert "md-top-app-bar" in log_page.text
        assert "theme-toggle-btn" in log_page.text
        assert "md-log-surface" in log_page.text
        assert "Back to Dashboard" in log_page.text
    finally:
        db.close()


def test_dashboard_renders_provider_quota_snapshots_and_unavailable_states(tmp_path: Path) -> None:
    client, db = _make_dashboard_client(tmp_path, seed_data=True)
    try:
        now = datetime.now(UTC)
        db.upsert_quota_snapshot(
            QuotaSnapshot(
                provider="agy-gemini",
                fetched_at=now - timedelta(minutes=2),
                groups=[
                    QuotaGroup(
                        name="Gemini Models",
                        buckets=[
                            QuotaBucket(
                                id="gemini-weekly",
                                name="Weekly Limit Remaining",
                                window="weekly",
                                remaining_fraction=0.65,
                                reset_time=now + timedelta(days=5, hours=3),
                            ),
                            QuotaBucket(
                                id="gemini-5h",
                                name="Five Hour Limit Remaining",
                                window="5h",
                                remaining_fraction=0.12,
                                reset_time=now + timedelta(hours=2, minutes=15),
                            ),
                        ],
                    ),
                    QuotaGroup(
                        name="Claude and GPT models",
                        buckets=[
                            QuotaBucket(
                                id="3p-5h",
                                name="Five Hour Limit Remaining",
                                window="5h",
                                remaining_fraction=1.0,
                                reset_time=None,
                            ),
                        ],
                    ),
                ],
            )
        )
        db.upsert_quota_snapshot(
            QuotaSnapshot(
                provider="claude",
                fetched_at=now,
                unavailable_reason="Pay-as-you-go ANTHROPIC_API_KEY does not expose subscription quota windows",
            )
        )

        resp = client.get("/partials/providers")
        assert resp.status_code == 200
        assert "Gemini Models" in resp.text
        assert "65% remaining" in resp.text
        assert "12% remaining" in resp.text
        assert "md-progress__bar--ok" in resp.text
        assert "md-progress__bar--err" in resp.text
        assert "Idle (no active window)" in resp.text
        assert "Quota Snapshot updated 2m ago" in resp.text
        assert "Unavailable" in resp.text
        assert "ANTHROPIC_API_KEY" in resp.text
        assert "/controls/providers/agy-gemini/refresh-quota" in resp.text
        assert "/controls/providers/refresh-all-quotas" in resp.text
    finally:
        db.close()
