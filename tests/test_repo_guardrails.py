"""Deterministic repository guardrails for non-root paths, docs, CI, and push errors."""

from __future__ import annotations

from pathlib import Path

from localorchestra.config import ProjectConfig, WorkerNodeConfig
from localorchestra.provider import (
    AgyGeminiAdapter,
    ClaudeAdapter,
    CodexAdapter,
    OpenCodeAdapter,
)
from localorchestra.runner import DockerRunner, LocalTransport

_REPO_ROOT = Path(__file__).resolve().parent.parent


def test_provider_session_dirs_match_non_root_runner_home() -> None:
    dockerfile = (_REPO_ROOT / "deploy" / "runner" / "Dockerfile").read_text(encoding="utf-8")
    assert "USER runner" in dockerfile
    assert "HOME=/home/runner" in dockerfile

    for adapter in (ClaudeAdapter(), AgyGeminiAdapter(), CodexAdapter(), OpenCodeAdapter()):
        session_dir = adapter.default_container_session_dir
        if session_dir is not None:
            assert session_dir.startswith("/home/runner/"), (
                f"{adapter.default_name} uses {session_dir!r}; expected /home/runner/..."
            )


def test_repo_docs_ci_and_standards_exist() -> None:
    for rel in (
        "AGENTS.md",
        "CLAUDE.md",
        "CODING_STANDARDS.md",
        "GLOSSARY.md",
        "README.md",
        ".github/workflows/ci.yml",
        "deploy/README.md",
    ):
        target = _REPO_ROOT / rel
        assert target.exists(), f"Missing expected repo guardrail/doc: {rel}"
        assert target.read_text(encoding="utf-8").strip(), f"Empty file: {rel}"


def test_docker_runner_push_branch_captures_git_stderr(tmp_path: Path) -> None:
    node = WorkerNodeConfig(
        name="local",
        mirror_base=str(tmp_path / "mirrors"),
        cache_base=str(tmp_path / "caches"),
    )
    runner = DockerRunner(LocalTransport(), node)
    non_repo = tmp_path / "not-a-repo"
    non_repo.mkdir()

    ok = runner.push_branch(str(non_repo), "orch/1-fail")

    assert ok is False
    assert "not a git repository" in runner.last_push_error.lower()
    assert isinstance(ProjectConfig(repo="Gelmi/Demo"), ProjectConfig)
