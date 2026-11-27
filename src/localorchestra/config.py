"""Configuration schema loaded from YAML or JSON files."""

from __future__ import annotations

import json
from pathlib import Path

import yaml
from pydantic import BaseModel, Field


from localorchestra.models import TaskType


class ProjectConfig(BaseModel):
    """One repository registered with the Orchestrator."""

    repo: str
    clone_url: str | None = None
    docker_image: str | None = None
    check_commands: list[str] = Field(default_factory=list)
    cache_volumes: dict[str, str] = Field(default_factory=dict)  # cache_name -> container_path


class ProviderConfig(BaseModel):
    """An AI subscription in the pool."""

    name: str
    cli_command: str
    model: str | None = None
    effort: str | None = None
    rework_model: str | None = None
    rework_effort: str | None = None
    max_concurrent: int = 1
    cooldown_seconds: int = 1800
    session_dir: str | None = None
    container_session_dir: str | None = None
    env_vars: list[str] = Field(default_factory=list)
    enabled: bool = True


class ProviderCredentialsConfig(BaseModel):
    """Per-Worker-Node credentials override for a Provider."""

    env: dict[str, str] = Field(default_factory=dict)
    env_vars: list[str] = Field(default_factory=list)
    session_dir: str | None = None
    container_session_dir: str | None = None


class WorkerNodeConfig(BaseModel):
    """A physical or virtual environment (such as the Proxmox LXC) that hosts Runners."""

    name: str
    transport: str = "local"
    max_concurrent: int = 1
    mirror_base: str = "/var/cache/orchestrator/repos"
    cache_base: str = "/var/cache/orchestrator/caches"
    provider_credentials: dict[str, ProviderCredentialsConfig] = Field(default_factory=dict)


class OrchestratorConfig(BaseModel):
    """Top-level configuration."""

    poll_interval_seconds: int = 60
    max_concurrent_runs: int = 4
    implement_timeout_seconds: int = 1800
    review_timeout_seconds: int = 600
    max_rework_cycles: int = 3
    universal_docker_image: str = "localorchestra-runner:latest"
    task_preferences: dict[TaskType, list[str]] = Field(default_factory=dict)

    projects_file: str | None = None
    projects: list[ProjectConfig] = Field(default_factory=list)
    providers: list[ProviderConfig] = Field(default_factory=list)
    worker_nodes: list[WorkerNodeConfig] = Field(default_factory=list)

    db_path: str = "orchestrator.db"


def _parse_structured_file(path: Path) -> dict | list:
    text = path.read_text(encoding="utf-8")
    if path.suffix in (".yaml", ".yml"):
        return yaml.safe_load(text) or {}
    return json.loads(text)


def load_config(path: Path) -> OrchestratorConfig:
    """Load configuration from a YAML or JSON file, including optional projects_file."""
    data = _parse_structured_file(path)
    assert isinstance(data, dict)
    config = OrchestratorConfig.model_validate(data)
    if config.projects_file:
        reg_path = Path(config.projects_file)
        if not reg_path.is_absolute():
            reg_path = path.parent / reg_path
        reg_data = _parse_structured_file(reg_path)
        raw_projects = reg_data.get("projects", []) if isinstance(reg_data, dict) else reg_data
        extra = [ProjectConfig.model_validate(item) for item in raw_projects]
        existing = {p.repo for p in config.projects}
        config.projects.extend(p for p in extra if p.repo not in existing)
    return config
