"""Integration tests for Dashboard-Managed Projects (ADR-0006, #35-#39)."""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from localorchestra.config import (
    OrchestratorConfig,
    ProjectConfig,
    ProviderConfig,
    WorkerNodeConfig,
    resolve_effective_projects,
)
from localorchestra.dashboard import create_dashboard_app
from localorchestra.db import Database
from localorchestra.models import (
    PrLifecycle,
    ProjectRecord,
    PrStage,
    Run,
    RunStatus,
    TaskType,
    Ticket,
    TicketState,
)
from localorchestra.orchestrator import Orchestrator
from localorchestra.provider import ClaudeAdapter
from localorchestra.runner import FakeRunner
from localorchestra.tracker import FakeTracker


def _setup_app(
    tmp_path: Path,
    *,
    yaml_projects: list[ProjectConfig] | None = None,
) -> tuple[TestClient, Orchestrator, Database, FakeTracker, FakeRunner]:
    db = Database(":memory:")
    tracker = FakeTracker()
    runner = FakeRunner()
    projects = (
        yaml_projects
        if yaml_projects is not None
        else [
            ProjectConfig(
                repo="Gelmi/DemoRepo",
                check_commands=["uv run pytest"],
                cache_volumes={"uv-cache": "/home/runner/.cache/uv"},
            )
        ]
    )
    config = OrchestratorConfig(
        projects=projects,
        providers=[ProviderConfig(name="claude", cli_command="claude", max_concurrent=2)],
        worker_nodes=[WorkerNodeConfig(name="local-lxc", max_concurrent=2)],
        log_dir=str(tmp_path / "logs"),
    )
    orch = Orchestrator(
        config=config,
        db=db,
        tracker=tracker,
        providers={"claude": ClaudeAdapter()},
        runners={"local-lxc": runner},
    )
    app = create_dashboard_app(config, db, {"local-lxc": runner}, orchestrator=orch)
    return TestClient(app), orch, db, tracker, runner


# -- Slice 1 (#35): /projects page & SQLite overlay ---------------------------


def test_resolve_effective_projects_merges_yaml_overrides_and_tombstones() -> None:
    yaml_projects = [
        ProjectConfig(repo="Gelmi/Alpha", check_commands=["pytest"]),
        ProjectConfig(repo="Gelmi/Beta", docker_image="python:3.13"),
        ProjectConfig(repo="Gelmi/Gamma"),
    ]
    db_records = {
        "Gelmi/Alpha": ProjectRecord(
            repo="Gelmi/Alpha",
            enabled=False,
            check_commands=["uv run pytest"],
        ),
        "Gelmi/Beta": ProjectRecord(repo="Gelmi/Beta", deleted=True),
        "Gelmi/Delta": ProjectRecord(repo="Gelmi/Delta", docker_image="node:22"),
    }

    effective = resolve_effective_projects(yaml_projects, db_records)
    assert [p.repo for p in effective] == ["Gelmi/Alpha", "Gelmi/Gamma", "Gelmi/Delta"]
    assert effective[0].enabled is False
    assert effective[0].check_commands == ["uv run pytest"]
    assert effective[1].enabled is True
    assert effective[2].docker_image == "node:22"


def test_projects_page_navigation_and_operational_summary(tmp_path: Path) -> None:
    client, orch, db, tracker, _runner = _setup_app(tmp_path)
    db.upsert_project(
        ProjectRecord(
            repo="Gelmi/CustomRepo",
            enabled=False,
            docker_image="custom-runner:v1",
            check_commands=["pnpm test", "pnpm lint"],
        )
    )
    db.set_repo_poll_cache(
        "Gelmi/DemoRepo",
        '"etag-1"',
        [Ticket(repo="Gelmi/DemoRepo", number=10, title="Ready task", labels=[TicketState.READY_FOR_AGENT.value])],
    )
    db.insert_run(
        Run(
            id="run-active-1",
            repo="Gelmi/DemoRepo",
            ticket_number=11,
            task=TaskType.IMPLEMENT,
            provider="claude",
            worker_node="local-lxc",
            status=RunStatus.RUNNING,
        )
    )
    db.set_project_poll_error("Gelmi/DemoRepo", "gh api 502 Bad Gateway")

    home = client.get("/")
    assert home.status_code == 200
    assert 'href="/projects"' in home.text

    page = client.get("/projects")
    assert page.status_code == 200
    assert "Gelmi/DemoRepo" in page.text
    assert "YAML" in page.text
    assert "Active" in page.text
    assert "Poll error: gh api 502 Bad Gateway" in page.text
    assert "Gelmi/CustomRepo" in page.text
    assert "Custom" in page.text
    assert "Paused" in page.text
    assert "custom-runner:v1" in page.text

    partial = client.get("/partials/projects")
    assert partial.status_code == 200
    assert "Gelmi/DemoRepo" in partial.text


def test_orchestrator_polls_dynamic_sqlite_projects_and_records_poll_errors(tmp_path: Path) -> None:
    client, orch, db, tracker, _runner = _setup_app(tmp_path, yaml_projects=[])
    db.upsert_project(ProjectRecord(repo="Gelmi/DynamicRepo", enabled=True))
    tracker.add_ticket(
        Ticket(
            repo="Gelmi/DynamicRepo",
            number=5,
            title="Dynamic issue",
            labels=[TicketState.READY_FOR_AGENT.value],
        )
    )

    runs = orch.tick(wait=True)
    assert len(runs) == 1
    assert runs[0].repo == "Gelmi/DynamicRepo"
    assert db.list_project_poll_errors() == {}

    # Simulate a poll error on a second Project and verify it is recorded without breaking the loop
    db.upsert_project(ProjectRecord(repo="Gelmi/BrokenRepo", enabled=True))
    orig_conditional = tracker.list_ready_tickets_conditional

    def flaky_poll(repo: str, etag: str | None = None):
        if repo == "Gelmi/BrokenRepo":
            raise RuntimeError("HTTP 403 Forbidden")
        return orig_conditional(repo, etag)

    tracker.list_ready_tickets_conditional = flaky_poll  # type: ignore[method-assign]
    orch.tick(wait=True)
    assert db.list_project_poll_errors().get("Gelmi/BrokenRepo") == "HTTP 403 Forbidden"

    # When polling recovers, the error is cleared
    tracker.list_ready_tickets_conditional = orig_conditional  # type: ignore[method-assign]
    orch.tick(wait=True)
    assert "Gelmi/BrokenRepo" not in db.list_project_poll_errors()


# -- Slice 2 (#36): Add Project with gh validation & GitHub picker ------------


def test_add_project_validates_gh_access_and_filters_github_picker(tmp_path: Path) -> None:
    client, orch, db, tracker, _runner = _setup_app(tmp_path)
    tracker.accessible_repos = ["Gelmi/DemoRepo", "Gelmi/NewFrontend", "Gelmi/BackendApi"]

    # Picker excludes already-active Gelmi/DemoRepo
    picker = client.get("/controls/projects/github-repos")
    assert picker.status_code == 200
    assert picker.json() == {"repos": ["Gelmi/NewFrontend", "Gelmi/BackendApi"]}

    # Adding an inaccessible repo is blocked with 400
    bad = client.post(
        "/controls/projects",
        data={"repo": "Gelmi/DoesNotExist", "enabled": "true"},
    )
    assert bad.status_code == 400
    assert "Cannot access GitHub repository" in bad.json()["detail"]
    assert orch.get_effective_project("Gelmi/DoesNotExist") is None

    # Adding a valid repo persists to SQLite and refreshes the Projects partial
    ok = client.post(
        "/controls/projects",
        data={
            "repo": "Gelmi/NewFrontend",
            "enabled": "true",
            "docker_image": "node-runner:22",
            "check_commands": "pnpm test\npnpm typecheck",
            "cache_volumes": "pnpm-store=/home/runner/.local/share/pnpm/store",
            "clone_url": "https://github.com/Gelmi/NewFrontend.git",
        },
    )
    assert ok.status_code == 200
    assert "Gelmi/NewFrontend" in ok.text
    assert "node-runner:22" in ok.text

    effective = orch.get_effective_project("Gelmi/NewFrontend")
    assert effective is not None
    assert effective.enabled is True
    assert effective.check_commands == ["pnpm test", "pnpm typecheck"]
    assert effective.cache_volumes == {"pnpm-store": "/home/runner/.local/share/pnpm/store"}
    assert effective.clone_url == "https://github.com/Gelmi/NewFrontend.git"

    # Picker now excludes the newly registered Project too
    picker_after = client.get("/controls/projects/github-repos")
    assert picker_after.json() == {"repos": ["Gelmi/BackendApi"]}


def test_add_project_resurrects_tombstoned_yaml_project(tmp_path: Path) -> None:
    client, orch, db, tracker, _runner = _setup_app(tmp_path)
    tracker.accessible_repos = ["Gelmi/DemoRepo"]
    db.upsert_project(ProjectRecord(repo="Gelmi/DemoRepo", deleted=True))
    assert orch.get_effective_project("Gelmi/DemoRepo") is None

    resp = client.post(
        "/controls/projects",
        data={
            "repo": "Gelmi/DemoRepo",
            "enabled": "true",
            "check_commands": "pytest -q",
        },
    )
    assert resp.status_code == 200
    restored = orch.get_effective_project("Gelmi/DemoRepo")
    assert restored is not None
    assert restored.enabled is True
    assert restored.check_commands == ["pytest -q"]


# -- Slice 3 (#37): Pause and Resume Project ----------------------------------


def test_pause_project_drains_inflight_and_skips_frontier_and_pr_lifecycle(tmp_path: Path) -> None:
    client, orch, db, tracker, runner = _setup_app(tmp_path)
    tracker.add_ticket(
        Ticket(repo="Gelmi/DemoRepo", number=1, title="New Frontier task", labels=[TicketState.READY_FOR_AGENT.value])
    )
    # Seed an in-flight Run and an open PR lifecycle waiting for review
    db.insert_run(
        Run(
            id="inflight-1",
            repo="Gelmi/DemoRepo",
            ticket_number=2,
            task=TaskType.IMPLEMENT,
            provider="claude",
            worker_node="local-lxc",
            status=RunStatus.RUNNING,
        )
    )
    db.upsert_pr_lifecycle(
        PrLifecycle(
            repo="Gelmi/DemoRepo",
            ticket_number=3,
            pr_number=30,
            branch="orch/3-feature",
            implement_provider="claude",
            tried_providers=["claude"],
            stage=PrStage.AWAITING_REVIEW,
        )
    )

    # Pause via Dashboard control
    pause_resp = client.post("/controls/projects/toggle", data={"repo": "Gelmi/DemoRepo"})
    assert pause_resp.status_code == 200
    assert "Paused" in pause_resp.text
    assert "Resume" in pause_resp.text

    # In-flight Run stays RUNNING (drain, never aborted)
    inflight = db.get_run("inflight-1")
    assert inflight is not None and inflight.status == RunStatus.RUNNING

    # Orchestrator tick skips Frontier polling and PR review/rework completely
    runs = orch.tick(wait=True)
    assert runs == []
    assert tracker.poll_calls == []
    assert [r.id for r in db.list_recent_runs()] == ["inflight-1"]

    # Resume via Dashboard control and verify polling + dispatch resumes
    resume_resp = client.post("/controls/projects/toggle", data={"repo": "Gelmi/DemoRepo"})
    assert resume_resp.status_code == 200
    assert "Active" in resume_resp.text
    assert "Pause" in resume_resp.text

    resumed_runs = orch.tick(wait=True)
    assert len(resumed_runs) >= 1
    assert any(repo == "Gelmi/DemoRepo" for repo, _ in tracker.poll_calls)


# -- Slice 4 (#38): Edit Project & Reset YAML override ------------------------


def test_edit_project_and_reset_yaml_override(tmp_path: Path) -> None:
    client, orch, db, _tracker, _runner = _setup_app(tmp_path)

    # Invalid cache_volumes is rejected with 400
    bad = client.post(
        "/controls/projects/edit",
        data={
            "repo": "Gelmi/DemoRepo",
            "enabled": "true",
            "cache_volumes": "missing-equals-sign",
        },
    )
    assert bad.status_code == 400
    assert "cache_volumes" in bad.json()["detail"]

    # Valid edit creates SQLite override on top of YAML-seeded Project
    ok = client.post(
        "/controls/projects/edit",
        data={
            "repo": "Gelmi/DemoRepo",
            "enabled": "true",
            "docker_image": "custom-python:3.13",
            "check_commands": "uv run pytest -q\nuv run ruff check",
            "cache_volumes": "uv-cache=/home/runner/.cache/uv\nruff-cache=/home/runner/.cache/ruff",
            "clone_url": "git@github.com:Gelmi/DemoRepo.git",
        },
    )
    assert ok.status_code == 200
    assert "Override" in ok.text
    assert 'data-has-override="true"' in ok.text

    effective = orch.get_effective_project("Gelmi/DemoRepo")
    assert effective is not None
    assert effective.docker_image == "custom-python:3.13"
    assert effective.check_commands == ["uv run pytest -q", "uv run ruff check"]
    assert effective.cache_volumes == {
        "uv-cache": "/home/runner/.cache/uv",
        "ruff-cache": "/home/runner/.cache/ruff",
    }
    assert effective.clone_url == "git@github.com:Gelmi/DemoRepo.git"

    # Reset reverts to read-only YAML defaults
    reset_resp = client.post("/controls/projects/reset", data={"repo": "Gelmi/DemoRepo"})
    assert reset_resp.status_code == 200
    assert "YAML" in reset_resp.text
    assert 'data-has-override="false"' in reset_resp.text

    reverted = orch.get_effective_project("Gelmi/DemoRepo")
    assert reverted is not None
    assert reverted.docker_image is None
    assert reverted.check_commands == ["uv run pytest"]
    assert reverted.cache_volumes == {"uv-cache": "/home/runner/.cache/uv"}
    assert reverted.clone_url is None
    assert db.get_project("Gelmi/DemoRepo") is None


# -- Slice 5 (#39): Remove Project safely with active-Run guard & tombstone ---


def test_remove_project_blocks_active_run_and_tombstones_yaml_project(tmp_path: Path) -> None:
    client, orch, db, tracker, _runner = _setup_app(tmp_path)
    tracker.accessible_repos = ["Gelmi/CustomOnly"]
    orch.add_project(repo="Gelmi/CustomOnly", enabled=True)

    # Seed an active Run on YAML-seeded Gelmi/DemoRepo
    db.insert_run(
        Run(
            id="active-run-guard",
            repo="Gelmi/DemoRepo",
            ticket_number=1,
            task=TaskType.IMPLEMENT,
            provider="claude",
            worker_node="local-lxc",
            status=RunStatus.RUNNING,
        )
    )

    # UI disables Remove when active_runs > 0, and endpoint rejects with 409
    page = client.get("/projects")
    assert "Cannot remove while 1 active Run(s) are in progress" in page.text

    blocked = client.post("/controls/projects/remove", data={"repo": "Gelmi/DemoRepo"})
    assert blocked.status_code == 409
    assert "active Run(s)" in blocked.json()["detail"]
    assert orch.get_effective_project("Gelmi/DemoRepo") is not None

    # Finish the Run; removal now succeeds via SQLite tombstone and preserves Run history
    db.update_run_status("active-run-guard", RunStatus.SUCCEEDED)
    removed_yaml = client.post("/controls/projects/remove", data={"repo": "Gelmi/DemoRepo"})
    assert removed_yaml.status_code == 200
    assert "Gelmi/DemoRepo" not in removed_yaml.text
    assert orch.get_effective_project("Gelmi/DemoRepo") is None

    rec = db.get_project("Gelmi/DemoRepo")
    assert rec is not None and rec.deleted is True
    # Historical Run is preserved
    assert db.get_run("active-run-guard") is not None

    # Removing a custom SQLite-only Project deletes its row cleanly
    removed_custom = client.post("/controls/projects/remove", data={"repo": "Gelmi/CustomOnly"})
    assert removed_custom.status_code == 200
    assert "Gelmi/CustomOnly" not in removed_custom.text
    assert db.get_project("Gelmi/CustomOnly") is None
    assert orch.get_effective_projects() == []
