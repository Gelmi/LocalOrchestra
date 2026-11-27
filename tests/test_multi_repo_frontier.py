"""Integration tests for Multi-Repo Registry, ETag 304 polling, and Concurrent Frontier (#5)."""

from __future__ import annotations

import threading
import time
from pathlib import Path

from localorchestra.config import (
    OrchestratorConfig,
    ProjectConfig,
    ProviderConfig,
    WorkerNodeConfig,
    load_config,
)
from localorchestra.db import Database
from localorchestra.models import RunStatus, Ticket, TicketState
from localorchestra.orchestrator import Orchestrator
from localorchestra.provider import AgyGeminiAdapter, ClaudeAdapter
from localorchestra.runner import FakeRunner
from localorchestra.tracker import FakeTracker


def test_multi_repo_registry_loads_overrides_and_universal_fallback(tmp_path: Path) -> None:
    projects_yaml = tmp_path / "projects.yaml"
    projects_yaml.write_text(
        """
projects:
  - repo: Gelmi/Frontend
    docker_image: node22-runner:latest
    check_commands: ["pnpm test", "pnpm typecheck"]
  - repo: Gelmi/Backend
""".strip(),
        encoding="utf-8",
    )
    cfg_yaml = tmp_path / "config.yaml"
    cfg_yaml.write_text(
        """
universal_docker_image: universal-runner:v1
projects_file: projects.yaml
providers:
  - name: claude
    cli_command: claude
    max_concurrent: 2
worker_nodes:
  - name: local-lxc
    max_concurrent: 2
""".strip(),
        encoding="utf-8",
    )
    cfg = load_config(cfg_yaml)
    assert [p.repo for p in cfg.projects] == ["Gelmi/Frontend", "Gelmi/Backend"]

    db = Database(":memory:")
    tracker = FakeTracker()
    tracker.add_ticket(
        Ticket(
            repo="Gelmi/Frontend",
            number=1,
            title="UI fix",
            labels=[TicketState.READY_FOR_AGENT.value],
        )
    )
    tracker.add_ticket(
        Ticket(
            repo="Gelmi/Backend",
            number=2,
            title="API fix",
            labels=[TicketState.READY_FOR_AGENT.value],
        )
    )
    runner = FakeRunner()
    orch = Orchestrator(
        config=cfg,
        db=db,
        tracker=tracker,
        providers={"claude": ClaudeAdapter()},
        runners={"local-lxc": runner},
    )

    runs = orch.tick()
    assert len(runs) == 2

    by_project = {e["project"]: e for e in runner.executions}
    assert by_project["Gelmi/Frontend"]["docker_image"] == "node22-runner:latest"
    assert "pnpm typecheck" in by_project["Gelmi/Frontend"]["prompt"]
    assert by_project["Gelmi/Backend"]["docker_image"] == "universal-runner:v1"
    db.close()


def test_conditional_etag_polling_handles_304_without_reparsing() -> None:
    db = Database(":memory:")
    tracker = FakeTracker()
    tracker.add_ticket(
        Ticket(
            repo="Gelmi/DemoRepo",
            number=1,
            title="Blocked until #2 closes",
            labels=[TicketState.READY_FOR_AGENT.value],
        ),
        open_blockers=1,
    )
    config = OrchestratorConfig(
        projects=[ProjectConfig(repo="Gelmi/DemoRepo")],
        providers=[ProviderConfig(name="claude", cli_command="claude")],
        worker_nodes=[WorkerNodeConfig(name="local-lxc")],
    )
    orch = Orchestrator(
        config=config,
        db=db,
        tracker=tracker,
        providers={"claude": ClaudeAdapter()},
        runners={"local-lxc": FakeRunner()},
    )

    # First poll: parses response and caches ETag
    assert orch.tick() == []
    assert tracker.parsed_calls == 1
    first_etag = tracker.poll_calls[-1][1]
    assert first_etag is None

    # Second poll with unchanged repo: sends cached ETag and gets 304 -> zero extra parses!
    assert orch.tick() == []
    assert tracker.parsed_calls == 1
    assert tracker.poll_calls[-1][1] is not None

    # Close blocker -> ETag changes -> re-parses and unblocked ticket runs!
    tracker.close_ticket("Gelmi/DemoRepo", 99, unblocking=[1])
    runs = orch.tick()
    assert len(runs) == 1
    assert runs[0].ticket_number == 1
    assert tracker.parsed_calls == 2
    db.close()


def test_concurrent_dispatch_across_repos_and_same_repo_respects_limits() -> None:
    db = Database(":memory:")
    tracker = FakeTracker()
    tracker.add_ticket(
        Ticket(repo="Gelmi/RepoA", number=1, title="A1", labels=[TicketState.READY_FOR_AGENT.value])
    )
    tracker.add_ticket(
        Ticket(repo="Gelmi/RepoA", number=2, title="A2", labels=[TicketState.READY_FOR_AGENT.value])
    )
    tracker.add_ticket(
        Ticket(repo="Gelmi/RepoB", number=3, title="B1", labels=[TicketState.READY_FOR_AGENT.value])
    )
    # Dependent ticket in RepoA must NOT start concurrently with A1
    tracker.add_ticket(
        Ticket(repo="Gelmi/RepoA", number=4, title="A4 blocked", labels=[TicketState.READY_FOR_AGENT.value]),
        open_blockers=1,
    )

    class ConcurrentTrackingRunner(FakeRunner):
        def __init__(self) -> None:
            super().__init__(succeed=True)
            self._lock = threading.Lock()
            self.active = 0
            self.peak = 0

        def execute(self, **kwargs):  # type: ignore[override]
            with self._lock:
                self.active += 1
                self.peak = max(self.peak, self.active)
            time.sleep(0.05)
            try:
                return super().execute(**kwargs)
            finally:
                with self._lock:
                    self.active -= 1

    runner = ConcurrentTrackingRunner()
    config = OrchestratorConfig(
        max_concurrent_runs=2,
        projects=[ProjectConfig(repo="Gelmi/RepoA"), ProjectConfig(repo="Gelmi/RepoB")],
        providers=[
            ProviderConfig(name="claude", cli_command="claude", max_concurrent=2),
            ProviderConfig(name="agy-gemini", cli_command="agy", max_concurrent=2),
        ],
        worker_nodes=[WorkerNodeConfig(name="local-lxc", max_concurrent=3)],
    )
    orch = Orchestrator(
        config=config,
        db=db,
        tracker=tracker,
        providers={"claude": ClaudeAdapter(), "agy-gemini": AgyGeminiAdapter()},
        runners={"local-lxc": runner},
    )

    # First tick interleaves RepoA #1 and RepoB #3 fairly (max_concurrent_runs=2) in parallel
    runs_tick1 = orch.tick()
    assert len(runs_tick1) == 2
    assert {(r.repo, r.ticket_number) for r in runs_tick1} == {
        ("Gelmi/RepoA", 1),
        ("Gelmi/RepoB", 3),
    }
    assert all(r.status == RunStatus.SUCCEEDED for r in runs_tick1)
    assert runner.peak == 2

    # Second tick advances RepoA #1 and RepoB #3 reviews (filling max_concurrent_runs=2)
    runs_tick2 = orch.tick()
    assert len(runs_tick2) == 2
    assert all(r.task.value == "review" for r in runs_tick2)

    # Third tick picks up RepoA #2 while blocked #4 still waits
    runs_tick3 = orch.tick()
    assert [(r.repo, r.ticket_number) for r in runs_tick3] == [("Gelmi/RepoA", 2)]
    assert runs_tick3[0].task.value == "implement"
    db.close()


def test_unhandled_runner_exception_does_not_abort_sibling_runs() -> None:
    db = Database(":memory:")
    tracker = FakeTracker()
    tracker.add_ticket(
        Ticket(repo="Gelmi/RepoA", number=1, title="Exploding", labels=[TicketState.READY_FOR_AGENT.value])
    )
    tracker.add_ticket(
        Ticket(repo="Gelmi/RepoB", number=2, title="Healthy", labels=[TicketState.READY_FOR_AGENT.value])
    )

    class ExplodingRunner(FakeRunner):
        def execute(self, **kwargs):  # type: ignore[override]
            if kwargs["project"].repo == "Gelmi/RepoA":
                raise RuntimeError("boom")
            return super().execute(**kwargs)

    config = OrchestratorConfig(
        max_concurrent_runs=2,
        projects=[ProjectConfig(repo="Gelmi/RepoA"), ProjectConfig(repo="Gelmi/RepoB")],
        providers=[ProviderConfig(name="claude", cli_command="claude", max_concurrent=2)],
        worker_nodes=[WorkerNodeConfig(name="local-lxc", max_concurrent=2)],
    )
    orch = Orchestrator(
        config=config,
        db=db,
        tracker=tracker,
        providers={"claude": ClaudeAdapter()},
        runners={"local-lxc": ExplodingRunner()},
    )

    runs = orch.tick()
    by_repo = {r.repo: r for r in runs}
    assert by_repo["Gelmi/RepoA"].status == RunStatus.FAILED
    assert db.is_claimed("Gelmi/RepoA", 1) is False
    assert by_repo["Gelmi/RepoB"].status == RunStatus.SUCCEEDED
    db.close()


def test_nonblocking_daemon_tick_submits_and_shuts_down_cleanly() -> None:
    db = Database(":memory:")
    tracker = FakeTracker()
    tracker.add_ticket(
        Ticket(repo="Gelmi/DemoRepo", number=1, title="Async tick", labels=[TicketState.READY_FOR_AGENT.value])
    )
    config = OrchestratorConfig(
        projects=[ProjectConfig(repo="Gelmi/DemoRepo")],
        providers=[ProviderConfig(name="claude", cli_command="claude")],
        worker_nodes=[WorkerNodeConfig(name="local-lxc")],
    )
    runner = FakeRunner()
    orch = Orchestrator(
        config=config,
        db=db,
        tracker=tracker,
        providers={"claude": ClaudeAdapter()},
        runners={"local-lxc": runner},
    )

    assert orch.tick(wait=False) == []
    orch.shutdown()
    assert len(runner.executions) == 1
    assert len(tracker.prs) == 1
    db.close()
