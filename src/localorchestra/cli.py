"""CLI entrypoint for LocalOrchestra."""

from __future__ import annotations

import argparse
import logging
import signal
import sys
import threading
from pathlib import Path
from types import FrameType

import uvicorn

from localorchestra.config import load_config
from localorchestra.dashboard import create_dashboard_app
from localorchestra.db import Database
from localorchestra.orchestrator import Orchestrator
from localorchestra.provider import build_provider_adapters
from localorchestra.runner import build_runners
from localorchestra.tracker import GitHubTracker


def run_polling_loop(
    orchestrator: Orchestrator,
    poll_interval_seconds: int,
    *,
    stop_event: threading.Event | None = None,
    install_signal_handlers: bool = True,
) -> None:
    """Poll the Orchestrator until SIGTERM/SIGINT or stop_event, then drain active Runs."""
    event = stop_event if stop_event is not None else threading.Event()
    logger = logging.getLogger(__name__)
    previous_handlers: dict[signal.Signals, object] = {}

    def _handle_signal(signum: int, _frame: FrameType | None) -> None:
        sig_name = signal.Signals(signum).name
        logger.info("Received %s; stopping new Run dispatches and draining active Runs.", sig_name)
        event.set()

    if install_signal_handlers and threading.current_thread() is threading.main_thread():
        for sig in (signal.SIGTERM, signal.SIGINT):
            previous_handlers[sig] = signal.getsignal(sig)
            signal.signal(sig, _handle_signal)

    try:
        while not event.is_set():
            orchestrator.tick(wait=False)
            event.wait(poll_interval_seconds)
    except KeyboardInterrupt:
        logger.info("Interrupted; stopping new Run dispatches and draining active Runs.")
    finally:
        for sig, prev in previous_handlers.items():
            signal.signal(sig, prev)  # type: ignore[arg-type]
        logger.info("Shutting down Orchestrator.")
        orchestrator.shutdown()


def run_cli() -> None:
    """Parse args and run the orchestrator."""
    parser = argparse.ArgumentParser(description="LocalOrchestra — autonomous issue-to-PR orchestrator")
    parser.add_argument("--config", "-c", type=Path, default=Path("config.yaml"), help="Path to config file")
    parser.add_argument("--once", action="store_true", help="Run one polling cycle and exit")
    parser.add_argument("--verbose", "-v", action="store_true", help="Enable debug logging")
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)-8s %(name)s: %(message)s",
    )

    if not args.config.exists():
        print(f"Config file not found: {args.config}", file=sys.stderr)
        sys.exit(1)

    config = load_config(args.config)

    # Initialize components
    db = Database(config.db_path)
    tracker = GitHubTracker()

    providers = build_provider_adapters(config.providers)
    runners = build_runners(config.worker_nodes)

    orchestrator = Orchestrator(config, db, tracker, providers, runners)
    orchestrator.recover_on_startup()

    if args.once:
        runs = orchestrator.tick()
        print(f"Dispatched {len(runs)} run(s)")
        return

    server: uvicorn.Server | None = None
    if config.dashboard_enabled:
        app = create_dashboard_app(config, db, runners, orchestrator=orchestrator)
        server = uvicorn.Server(
            uvicorn.Config(
                app,
                host=config.dashboard_bind,
                port=config.dashboard_port,
                log_level="warning",
            )
        )
        threading.Thread(target=server.run, daemon=True).start()
        logging.getLogger().info(
            "Web Dashboard listening on http://%s:%d",
            config.dashboard_bind,
            config.dashboard_port,
        )

    # Start periodic non-blocking Provider Quota Snapshot refresher
    orchestrator.start_quota_poller()

    # Main polling loop (non-blocking dispatch every poll_interval_seconds)
    logging.getLogger().info("LocalOrchestra started. Polling every %ds.", config.poll_interval_seconds)
    try:
        run_polling_loop(orchestrator, config.poll_interval_seconds)
    finally:
        if server is not None:
            server.should_exit = True
        db.close()
