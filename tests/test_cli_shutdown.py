"""Tests for graceful SIGTERM drain in the Orchestrator CLI daemon (#40)."""

from __future__ import annotations

import os
import signal
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from localorchestra.cli import run_polling_loop


class _FakeOrchestrator:
    """Minimal Orchestrator stub tracking tick dispatches and in-flight Run drain."""

    def __init__(self, *, run_duration: float = 0.0) -> None:
        self.tick_calls = 0
        self.shutdown_called = False
        self.run_completed = threading.Event()
        self.run_started = threading.Event()
        self._run_duration = run_duration
        self._pool: ThreadPoolExecutor | None = None
        self._inflight: list[Any] = []

    def tick(self, *, wait: bool = True) -> list[Any]:
        del wait
        self.tick_calls += 1
        if self._run_duration > 0 and self._pool is None:
            self._pool = ThreadPoolExecutor(max_workers=1)

            def _active_run() -> None:
                self.run_started.set()
                time.sleep(self._run_duration)
                self.run_completed.set()

            self._inflight.append(self._pool.submit(_active_run))
        return []

    def shutdown(self) -> None:
        self.shutdown_called = True
        for fut in self._inflight:
            fut.result()
        self._inflight.clear()
        if self._pool is not None:
            self._pool.shutdown(wait=True)
            self._pool = None


def test_sigterm_wakes_polling_loop_immediately() -> None:
    """SIGTERM interrupts poll_interval_seconds sleep immediately and invokes shutdown."""
    orch = _FakeOrchestrator()
    started = time.monotonic()

    def _send_sigterm() -> None:
        time.sleep(0.05)
        os.kill(os.getpid(), signal.SIGTERM)

    sender = threading.Thread(target=_send_sigterm, daemon=True)
    sender.start()

    run_polling_loop(orch, poll_interval_seconds=60)  # type: ignore[arg-type]
    elapsed = time.monotonic() - started

    sender.join(timeout=2)
    assert elapsed < 2.0, f"Expected immediate SIGTERM wakeup, took {elapsed:.2f}s"
    assert orch.tick_calls == 1
    assert orch.shutdown_called is True


def test_sigterm_drains_inflight_run_before_exiting() -> None:
    """On SIGTERM, the daemon stops dispatching new ticks and waits for active Runs to finish."""
    orch = _FakeOrchestrator(run_duration=0.25)

    def _send_sigterm_once_running() -> None:
        assert orch.run_started.wait(timeout=2.0)
        os.kill(os.getpid(), signal.SIGTERM)

    sender = threading.Thread(target=_send_sigterm_once_running, daemon=True)
    sender.start()

    run_polling_loop(orch, poll_interval_seconds=60)  # type: ignore[arg-type]

    sender.join(timeout=2)
    assert orch.tick_calls == 1
    assert orch.shutdown_called is True
    assert orch.run_completed.is_set()


def test_systemd_unit_sets_graceful_stop_timeout() -> None:
    """The Proxmox LXC systemd unit must allow active Runs to drain before SIGKILL."""
    unit_path = Path(__file__).resolve().parent.parent / "deploy" / "lxc" / "localorchestra.service"
    content = unit_path.read_text(encoding="utf-8")
    assert "TimeoutStopSec=2100" in content
