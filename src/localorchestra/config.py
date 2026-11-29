"""Configuration schema loaded from YAML or JSON files."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field, model_validator

from localorchestra.models import NodeTelemetry, ProjectRecord, ProviderOverride, TaskType


class ProjectConfig(BaseModel):
    """One repository registered with the Orchestrator."""

    repo: str
    enabled: bool = True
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
    transport: Literal["local", "ssh"] = "local"
    address: str | None = None  # LAN IP/DNS (or Tailscale address) for SSH
    tailscale_address: str | None = None  # optional fallback Tailscale address
    ssh_user: str | None = None
    ssh_port: int = 22
    ssh_key_path: str | None = None
    priority: int = 100  # lower value = preferred
    max_concurrent: int = 1
    min_free_ram_mb: int = 0
    max_load_avg: float | None = None
    mirror_base: str = "/var/cache/orchestrator/repos"
    cache_base: str = "/var/cache/orchestrator/caches"
    auth_base: str = "~/.localorchestra/auth"
    provider_credentials: dict[str, ProviderCredentialsConfig] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _validate_ssh_address(self) -> WorkerNodeConfig:
        if self.transport == "ssh" and not (self.address or self.tailscale_address):
            raise ValueError(
                f"WorkerNodeConfig '{self.name}' with transport='ssh' requires 'address' or 'tailscale_address'"
            )
        return self

    def can_accept(self, telemetry: NodeTelemetry) -> bool:
        """Return True if live telemetry satisfies this Worker Node's capacity gates."""
        if not telemetry.reachable or not telemetry.docker_ready:
            return False
        if telemetry.free_ram_mb < self.min_free_ram_mb:
            return False
        if self.max_load_avg is not None and telemetry.load_avg_1m > self.max_load_avg:
            return False
        if telemetry.active_containers >= self.max_concurrent:
            return False
        return True


class OrchestratorConfig(BaseModel):
    """Top-level configuration."""

    poll_interval_seconds: int = 60
    quota_poll_interval_seconds: int = 300
    quota_probe_timeout_seconds: int = 30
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
    log_dir: str = "logs/runs"
    dashboard_enabled: bool = True
    dashboard_bind: str = "0.0.0.0"
    dashboard_port: int = 8420


def apply_provider_override(
    base: ProviderConfig, override: ProviderOverride | None
) -> ProviderConfig:
    """Return effective ProviderConfig with SQLite operational override applied."""
    if override is None:
        return base
    return base.model_copy(
        update={
            "enabled": override.enabled,
            "model": override.model,
            "effort": override.effort,
            "max_concurrent": override.max_concurrent,
        }
    )


def resolve_effective_projects(
    yaml_projects: list[ProjectConfig],
    db_records: dict[str, ProjectRecord],
) -> list[ProjectConfig]:
    """Merge read-only YAML-seeded Projects with SQLite overrides and tombstones (ADR-0006)."""
    effective: list[ProjectConfig] = []
    seen_yaml: set[str] = set()
    for base in yaml_projects:
        seen_yaml.add(base.repo)
        rec = db_records.get(base.repo)
        if rec is None:
            effective.append(base)
        elif not rec.deleted:
            effective.append(_project_config_from_record(rec))

    for repo, rec in db_records.items():
        if repo not in seen_yaml and not rec.deleted:
            effective.append(_project_config_from_record(rec))

    return effective


def _project_config_from_record(rec: ProjectRecord) -> ProjectConfig:
    return ProjectConfig(
        repo=rec.repo,
        enabled=rec.enabled,
        clone_url=rec.clone_url,
        docker_image=rec.docker_image,
        check_commands=list(rec.check_commands),
        cache_volumes=dict(rec.cache_volumes),
    )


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
        assert isinstance(reg_data, dict)
        extra = [ProjectConfig.model_validate(item) for item in reg_data.get("projects", [])]
        existing = {p.repo for p in config.projects}
        config.projects.extend(p for p in extra if p.repo not in existing)
    return config
