"""ASGI TestClient integration tests for the Embedded Web Dashboard (#8)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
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
    Run,
    RunStatus,
    TaskType,
    Ticket,
)
from localorchestra.runner import FakeRunner


def _make_dashboard_client(tmp_path: Path) -> tuple[TestClient, Database, FakeRunner]:
    db = Database(":memory:")
    log_dir = tmp_path / "run-logs"
    log_dir.mkdir()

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

    # Populate SQLite state
    db.set_repo_poll_cache(
        "Gelmi/DemoRepo",
        '"etag-1"',
        [Ticket(repo="Gelmi/DemoRepo", number=42, title="Add metrics", open_blockers=0)],
    )
    db.try_claim("Gelmi/DemoRepo", 42, "run-12345678")
    now = datetime.now(timezone.utc)
    db.insert_run(
        Run(
            id="run-12345678",
            repo="Gelmi/DemoRepo",
            ticket_number=42,
            task=TaskType.IMPLEMENT,
            provider="claude",
            worker_node="workstation",
            status=RunStatus.SUCCEEDED,
            branch="orch/42-add-metrics",
            pr_number=99,
            started_at=now - timedelta(seconds=75),
            finished_at=now,
        )
    )
    db.upsert_pr_lifecycle(
        PrLifecycle(
            repo="Gelmi/DemoRepo",
            ticket_number=42,
            pr_number=99,
            branch="orch/42-add-metrics",
            implement_provider="claude",
            tried_providers=["claude"],
            stage=PrStage.AWAITING_REVIEW,
            rework_count=0,
        )
    )
    db.set_cooldown("agy-gemini", now + timedelta(minutes=12), "429 quota")
    (log_dir / "run-12345678.log").write_text("returncode=0\n--- STDOUT ---\nAll tests passed\n", encoding="utf-8")

    app = create_dashboard_app(config, db, {"workstation": ws_runner, "local-lxc": lxc_runner})
    return TestClient(app), db, ws_runner


def test_dashboard_renders_all_four_views_with_github_links(tmp_path: Path) -> None:
    client, db, _ = _make_dashboard_client(tmp_path)

    resp = client.get("/")
    assert resp.status_code == 200
    html = resp.text
    assert "LocalOrchestra" in html
    assert "hx-get=\"/partials/queue\"" in html
    assert "hx-get=\"/partials/nodes\"" in html
    assert "hx-get=\"/partials/providers\"" in html
    assert "hx-get=\"/partials/runs\"" in html

    # Check links & rendered details across partials
    q = client.get("/partials/queue")
    assert q.status_code == 200
    assert "https://github.com/Gelmi/DemoRepo/issues/42" in q.text
    assert "https://github.com/Gelmi/DemoRepo/pull/99" in q.text
    assert "awaiting_review" in q.text

    n = client.get("/partials/nodes")
    assert n.status_code == 200
    assert "16384 MB" in n.text
    assert "online" in n.text
    assert "offline" in n.text

    p = client.get("/partials/providers")
    assert p.status_code == 200
    assert "claude" in p.text
    assert "available" in p.text
    assert "cooling (" in p.text

    r = client.get("/partials/runs")
    assert r.status_code == 200
    assert "run-1234" in r.text
    assert "1m 15s" in r.text
    assert "succeeded" in r.text
    assert "/runs/run-12345678/log" in r.text
    db.close()


def test_dashboard_log_viewer_renders_and_escapes_html(tmp_path: Path) -> None:
    client, db, _ = _make_dashboard_client(tmp_path)
    (tmp_path / "run-logs" / "run-12345678.log").write_text("<script>alert(1)</script>\nline2\n", encoding="utf-8")

    page = client.get("/runs/run-12345678/log")
    assert page.status_code == 200
    assert "<script>alert(1)</script>" not in page.text
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in page.text

    partial = client.get("/partials/runs/run-12345678/log")
    assert partial.status_code == 200
    assert "line2" in partial.text

    assert client.get("/runs/nonexistent/log").status_code == 404
    assert client.get("/partials/runs/nonexistent/log").status_code == 404
    db.close()
