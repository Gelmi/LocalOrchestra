"""Guardrail tests for the GitHub Actions continuous deploy workflow (#42)."""

from __future__ import annotations

from pathlib import Path

import yaml

CI_WORKFLOW = Path(__file__).resolve().parent.parent / ".github" / "workflows" / "ci.yml"


def test_deploy_job_gates_on_checks_and_never_runs_on_pr() -> None:
    """The LXC deploy job must require checks, run on self-hosted LXC, and exclude PRs."""
    data = yaml.safe_load(CI_WORKFLOW.read_text(encoding="utf-8"))

    # PyYAML parses bare `on:` as boolean True
    triggers = data.get("on", data.get(True))
    assert "workflow_dispatch" in triggers

    deploy = data["jobs"]["deploy"]
    assert deploy["needs"] == "checks"
    assert deploy["runs-on"] == ["self-hosted", "linux", "localorchestra-lxc"]
    assert deploy["concurrency"] == {
        "group": "deploy-proxmox-lxc",
        "cancel-in-progress": False,
    }
    condition = deploy["if"]
    assert "pull_request" not in condition
    assert "refs/heads/main" in condition
    assert "workflow_dispatch" in condition
    assert any("/opt/localorchestra/deploy/lxc/upgrade.sh" in step.get("run", "") for step in deploy["steps"])
