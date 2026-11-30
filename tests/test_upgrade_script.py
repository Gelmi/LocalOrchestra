"""Tests for the Proxmox LXC upgrade script deploy/lxc/upgrade.sh (#41)."""

from __future__ import annotations

import os
import stat
import subprocess
from dataclasses import dataclass
from pathlib import Path

UPGRADE_SCRIPT = Path(__file__).resolve().parent.parent / "deploy" / "lxc" / "upgrade.sh"


@dataclass
class _Harness:
    origin_dir: Path
    work_dir: Path
    app_dir: Path
    bin_dir: Path
    trace_file: Path
    unit_dst: Path
    env_file: Path

    def git(self, cwd: Path, *args: str) -> str:
        proc = subprocess.run(
            ["git", *args],
            cwd=cwd,
            check=True,
            capture_output=True,
            text=True,
        )
        return proc.stdout.strip()

    def commit_and_push(self, files: dict[str, str], message: str) -> str:
        for rel, content in files.items():
            target = self.work_dir / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
        self.git(self.work_dir, "add", ".")
        self.git(self.work_dir, "commit", "-m", message)
        self.git(self.work_dir, "push", "origin", "main")
        return self.git(self.work_dir, "rev-parse", "HEAD")

    def run_upgrade(self, extra_env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
        env = os.environ.copy()
        env.update(
            {
                "PATH": f"{self.bin_dir}:{env.get('PATH', '')}",
                "APP_DIR": str(self.app_dir),
                "SYSTEMD_UNIT_DST": str(self.unit_dst),
                "ENV_FILE": str(self.env_file),
                "HEALTH_TIMEOUT_SECONDS": "1",
                "HEALTH_POLL_INTERVAL": "0",
                "SUDO_CMD": "",
                "TRACE_FILE": str(self.trace_file),
            }
        )
        if extra_env:
            env.update(extra_env)
        return subprocess.run(
            ["bash", str(UPGRADE_SCRIPT)],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )

    def trace_lines(self) -> list[str]:
        if not self.trace_file.exists():
            return []
        return self.trace_file.read_text(encoding="utf-8").splitlines()


def _write_shim(bin_dir: Path, name: str, body: str) -> None:
    path = bin_dir / name
    path.write_text(f"#!/usr/bin/env bash\nset -euo pipefail\n{body}\n", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def _create_harness(tmp_path: Path) -> _Harness:
    origin_dir = tmp_path / "origin.git"
    work_dir = tmp_path / "work"
    app_dir = tmp_path / "app"
    bin_dir = tmp_path / "bin"
    trace_file = tmp_path / "trace.log"
    unit_dst = tmp_path / "etc-systemd" / "localorchestra.service"
    env_file = tmp_path / "etc-localorchestra" / "env"

    origin_dir.mkdir()
    bin_dir.mkdir()
    unit_dst.parent.mkdir(parents=True)
    env_file.parent.mkdir(parents=True)

    subprocess.run(["git", "init", "--bare", "-b", "main"], cwd=origin_dir, check=True, capture_output=True)
    subprocess.run(["git", "clone", str(origin_dir), str(work_dir)], check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@localorchestra.dev"], cwd=work_dir, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=work_dir, check=True)

    harness = _Harness(
        origin_dir=origin_dir,
        work_dir=work_dir,
        app_dir=app_dir,
        bin_dir=bin_dir,
        trace_file=trace_file,
        unit_dst=unit_dst,
        env_file=env_file,
    )
    harness.commit_and_push(
        {
            "README.md": "v1\n",
            "pyproject.toml": 'name = "localorchestra"\nversion = "0.1.0"\n',
            "deploy/lxc/localorchestra.service": "[Service]\nExecStart=v1\n",
            "deploy/runner/Dockerfile": "FROM python:3.12-slim\n",
        },
        "initial commit",
    )
    subprocess.run(["git", "clone", str(origin_dir), str(app_dir)], check=True, capture_output=True)

    # Install mock shims for external commands
    _write_shim(
        bin_dir,
        "systemctl",
        'printf "systemctl %s\\n" "$*" >> "$TRACE_FILE"\n'
        'if [ "${1:-}" = "is-active" ] && [ "${FAIL_IS_ACTIVE:-0}" = "1" ]; then exit 3; fi\n',
    )
    _write_shim(
        bin_dir,
        "uv",
        'printf "uv %s\\n" "$*" >> "$TRACE_FILE"\n',
    )
    _write_shim(
        bin_dir,
        "docker",
        'printf "docker %s\\n" "$*" >> "$TRACE_FILE"\n'
        'if [ "${1:-}" = "build" ] && [ "${FAIL_DOCKER_BUILD:-0}" = "1" ]; then exit 1; fi\n',
    )
    _write_shim(
        bin_dir,
        "curl",
        'printf "curl %s\\n" "$*" >> "$TRACE_FILE"\n'
        'if [ "${FAIL_HEALTH:-0}" = "1" ]; then exit 22; fi\n',
    )
    _write_shim(
        bin_dir,
        "install",
        'printf "install %s\\n" "$*" >> "$TRACE_FILE"\n'
        'cp "$3" "$4"\n',
    )
    return harness


def test_upgrade_noop_when_already_up_to_date(tmp_path: Path) -> None:
    """When HEAD already matches origin/main, upgrade exits 0 without touching services."""
    h = _create_harness(tmp_path)
    result = h.run_upgrade()

    assert result.returncode == 0, result.stderr
    assert "Already up to date" in result.stdout
    assert h.trace_lines() == []


def test_upgrade_updates_code_deps_unit_and_passes_health_check(tmp_path: Path) -> None:
    """Normal upgrade stops service, updates code/deps/unit, starts service, and checks health."""
    h = _create_harness(tmp_path)
    target_sha = h.commit_and_push(
        {
            "pyproject.toml": 'name = "localorchestra"\nversion = "0.2.0"\n',
            "deploy/lxc/localorchestra.service": "[Service]\nExecStart=v2\nTimeoutStopSec=2100\n",
        },
        "bump deps and systemd unit",
    )

    result = h.run_upgrade()

    assert result.returncode == 0, result.stdout + result.stderr
    assert h.git(h.app_dir, "rev-parse", "HEAD") == target_sha
    assert "ExecStart=v2" in h.unit_dst.read_text(encoding="utf-8")

    trace = h.trace_lines()
    assert trace[0] == "systemctl stop localorchestra"
    assert "uv sync --frozen --no-dev" in trace
    assert "systemctl daemon-reload" in trace
    assert "systemctl start localorchestra" in trace
    assert any(line.startswith("curl ") for line in trace)
    assert not any(line.startswith("docker ") for line in trace)


def test_upgrade_rebuilds_runner_before_stop_and_forwards_agy_url(tmp_path: Path) -> None:
    """Runner image changes build under a temp tag before systemctl stop and forward AGY_INSTALL_URL."""
    h = _create_harness(tmp_path)
    h.env_file.write_text('AGY_INSTALL_URL="https://example.invalid/agy-linux"\n', encoding="utf-8")
    target_sha = h.commit_and_push(
        {"deploy/runner/Dockerfile": "FROM python:3.12-slim\nRUN echo updated\n"},
        "update runner Dockerfile",
    )

    result = h.run_upgrade()

    assert result.returncode == 0, result.stdout + result.stderr
    assert h.git(h.app_dir, "rev-parse", "HEAD") == target_sha

    trace = h.trace_lines()
    build_idx = next(i for i, line in enumerate(trace) if line.startswith("docker build "))
    tag_idx = next(i for i, line in enumerate(trace) if line.startswith("docker tag "))
    stop_idx = trace.index("systemctl stop localorchestra")

    assert build_idx < tag_idx < stop_idx
    assert "--build-arg AGY_INSTALL_URL=https://example.invalid/agy-linux" in trace[build_idx]
    assert f"localorchestra-runner:upgrade-{target_sha[:12]}" in trace[build_idx]
    assert "localorchestra-runner:latest" in trace[tag_idx]


def test_upgrade_aborts_before_stop_when_runner_build_fails(tmp_path: Path) -> None:
    """If pre-stop Runner image build fails, upgrade aborts without stopping the Orchestrator."""
    h = _create_harness(tmp_path)
    prev_sha = h.git(h.app_dir, "rev-parse", "HEAD")
    h.commit_and_push(
        {"deploy/runner/Dockerfile": "FROM broken\n"},
        "broken runner Dockerfile",
    )

    result = h.run_upgrade(extra_env={"FAIL_DOCKER_BUILD": "1"})

    assert result.returncode != 0
    assert h.git(h.app_dir, "rev-parse", "HEAD") == prev_sha
    trace = h.trace_lines()
    assert any(line.startswith("docker build ") for line in trace)
    assert not any(line.startswith("systemctl ") for line in trace)


def test_upgrade_rolls_back_on_health_check_failure(tmp_path: Path) -> None:
    """When post-start /health check fails, upgrade rolls back code, deps, unit, and restarts."""
    h = _create_harness(tmp_path)
    prev_sha = h.git(h.app_dir, "rev-parse", "HEAD")
    h.commit_and_push(
        {
            "pyproject.toml": 'name = "localorchestra"\nversion = "0.3.0-broken"\n',
            "deploy/lxc/localorchestra.service": "[Service]\nExecStart=broken\n",
        },
        "broken release",
    )

    result = h.run_upgrade(extra_env={"FAIL_HEALTH": "1"})

    assert result.returncode != 0
    assert "Rolling back" in result.stdout
    assert h.git(h.app_dir, "rev-parse", "HEAD") == prev_sha
    assert "ExecStart=v1" in h.unit_dst.read_text(encoding="utf-8")

    trace = h.trace_lines()
    assert trace.count("uv sync --frozen --no-dev") == 2
    assert trace.count("systemctl daemon-reload") == 2
    assert trace[-1] == "systemctl restart localorchestra"
