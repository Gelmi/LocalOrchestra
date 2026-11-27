"""Configuration schema loaded from projects.yaml and provider/node configs."""

from __future__ import annotations

from pathlib import Path

from pydantic import BaseModel, Field


class ProjectConfig(BaseModel):
    """One entry in the multi-repo registry."""

    repo: str  # owner/repo
    clone_url: str | None = None  # defaults to https://github.com/{repo}.git
    docker_image: str | None = None  # falls back to universal image
    check_commands: list[str] = Field(default_factory=list)  # e.g. ["pnpm test", "pnpm typecheck"]
    cache_volumes: dict[str, str] = Field(default_factory=dict)  # host_path -> container_path


class ProviderConfig(BaseModel):
    """An AI subscription in the pool."""

    name: str  # e.g. "claude", "agy-gemini", "codex", "opencode"
    cli_command: str  # e.g. "claude", "agy"
    max_concurrent: int = 1
    cooldown_seconds: int = 1800  # 30 min default
    enabled: bool = True


class WorkerNodeConfig(BaseModel):
    """A machine that hosts Runners."""

    name: str
    transport: str = "local"  # "local" or "ssh"
    host: str | None = None  # SSH hostname/IP; None for local
    user: str | None = None  # SSH user
    priority: int = 100  # lower = preferred
    max_concurrent: int = 2
    docker_socket: str = "unix:///var/run/docker.sock"
    mirror_base: str = "/var/cache/orchestrator/repos"
    cache_base: str = "/var/cache/orchestrator/caches"


class OrchestratorConfig(BaseModel):
    """Top-level configuration."""

    poll_interval_seconds: int = 60
    implement_timeout_seconds: int = 1800  # 30 min
    review_timeout_seconds: int = 600  # 10 min
    max_rework_cycles: int = 3
    universal_docker_image: str = "localorchestra-runner:latest"

    projects: list[ProjectConfig] = Field(default_factory=list)
    providers: list[ProviderConfig] = Field(default_factory=list)
    worker_nodes: list[WorkerNodeConfig] = Field(default_factory=list)

    db_path: str = "orchestrator.db"
    log_dir: str = "logs/runs"


def load_config(path: Path) -> OrchestratorConfig:
    """Load configuration from a YAML file."""
    import json

    text = path.read_text()
    # Support both YAML (if pyyaml available) and JSON
    if path.suffix in (".yaml", ".yml"):
        try:
            import yaml

            data = yaml.safe_load(text)
        except ImportError:
            raise RuntimeError(
                "PyYAML is required to load .yaml config files. "
                "Install it with: uv add pyyaml"
            )
    else:
        data = json.loads(text)
    return OrchestratorConfig.model_validate(data)
