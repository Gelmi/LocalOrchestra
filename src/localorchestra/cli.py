"""CLI entrypoint for LocalOrchestra."""

from __future__ import annotations

import argparse
import logging
import sys
import threading
import time
from pathlib import Path

import uvicorn

from localorchestra.config import load_config
from localorchestra.dashboard import create_dashboard_app
from localorchestra.db import Database
from localorchestra.orchestrator import Orchestrator
from localorchestra.provider import build_provider_adapters
from localorchestra.runner import build_runners
from localorchestra.tracker import GitHubTracker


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
        while True:
            orchestrator.tick(wait=False)
            time.sleep(config.poll_interval_seconds)
    except KeyboardInterrupt:
        logging.getLogger().info("Shutting down.")
        orchestrator.shutdown()
    finally:
        db.close()
