"""LocalOrchestra — Autonomous issue-to-PR orchestrator."""

def main() -> None:
    """CLI entrypoint."""
    from localorchestra.cli import run_cli
    run_cli()
