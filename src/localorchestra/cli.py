"""CLI entrypoint for LocalOrchestra."""

from __future__ import annotations

import argparse
import logging
import sys
import time
from pathlib import Path

from localorchestra.config import load_config
from localorchestra.db import Database
from localorchestra.orchestrator import Orchestrator
from localorchestra.provider import ClaudeAdapter
from localorchestra.runner import DockerRunner, LocalTransport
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

    # Build provider adapters (V1: only Claude)
    providers = {}
    for pc in config.providers:
        if pc.name == "claude":
            providers["claude"] = ClaudeAdapter()
        # Other adapters will be added in ticket #3

    # Build runners (V1: only local)
    runners = {}
    for nc in config.worker_nodes:
        if nc.transport == "local":
            transport = LocalTransport()
            runners[nc.name] = DockerRunner(transport, nc)

    orchestrator = Orchestrator(config, db, tracker, providers, runners)

    if args.once:
        runs = orchestrator.tick()
        print(f"Dispatched {len(runs)} run(s)")
        return

    # Main polling loop
    logging.getLogger().info("LocalOrchestra started. Polling every %ds.", config.poll_interval_seconds)
    try:
        while True:
            orchestrator.tick()
            time.sleep(config.poll_interval_seconds)
    except KeyboardInterrupt:
        logging.getLogger().info("Shutting down.")
    finally:
        db.close()
