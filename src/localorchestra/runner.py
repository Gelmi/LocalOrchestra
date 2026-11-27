"""Transport and Runner: how the Orchestrator dispatches work to Worker Nodes.

Transport is the boundary between the Orchestrator and the Worker Node.
Runner manages the disposable container lifecycle on the Worker Node.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path

from localorchestra.config import ProjectConfig, WorkerNodeConfig

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Transport interface
# ---------------------------------------------------------------------------


@dataclass
class NodeTelemetry:
    """Live health snapshot from a Worker Node."""

    reachable: bool = True
    free_ram_mb: int = 0
    load_avg_1m: float = 0.0
    active_containers: int = 0


class Transport(ABC):
    """Execute commands and manage files on a Worker Node."""

    @abstractmethod
    def exec(
        self, cmd: list[str], *, cwd: str | None = None, timeout: int = 60
    ) -> subprocess.CompletedProcess[str]:
        """Run a command on the Worker Node and return the result."""

    @abstractmethod
    def write_file(self, remote_path: str, content: str) -> None:
        """Write a text file onto the Worker Node."""

    @abstractmethod
    def get_telemetry(self) -> NodeTelemetry:
        """Probe live health of the Worker Node."""

    @abstractmethod
    def copy_from(self, remote_path: str, local_path: str) -> None:
        """Copy a file from the Worker Node to the Hub."""


class LocalTransport(Transport):
    """Execute directly on the Hub machine."""

    def exec(
        self, cmd: list[str], *, cwd: str | None = None, timeout: int = 60
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=timeout)

    def write_file(self, remote_path: str, content: str) -> None:
        path = Path(remote_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")

    def get_telemetry(self) -> NodeTelemetry:
        try:
            free_mb = 0
            with open("/proc/meminfo", encoding="utf-8") as f:
                for line in f:
                    if line.startswith("MemAvailable:"):
                        free_mb = int(line.split()[1]) // 1024
                        break
            load_1m = os.getloadavg()[0]
            return NodeTelemetry(reachable=True, free_ram_mb=free_mb, load_avg_1m=load_1m)
        except Exception:
            return NodeTelemetry(reachable=True)

    def copy_from(self, remote_path: str, local_path: str) -> None:
        shutil.copy2(remote_path, local_path)


# ---------------------------------------------------------------------------
# Runner: manages the ephemeral container lifecycle
# ---------------------------------------------------------------------------


@dataclass
class RunnerResult:
    """Outcome of a Runner execution."""

    success: bool
    branch: str = ""
    commit_sha: str = ""
    summary: dict | None = None
    error: str = ""
    container_id: str = ""
    workdir: str = ""
    repo_dir: str = ""
    stdout: str = ""
    stderr: str = ""
    returncode: int = 0


class Runner(ABC):
    """Manages disposable Runner containers on a Worker Node."""

    @abstractmethod
    def prepare_mirror(self, project: ProjectConfig) -> str:
        """Ensure the local bare Git mirror is up to date. Return the mirror path."""

    @abstractmethod
    def create_run_clone(self, project: ProjectConfig, run_id: str, branch_name: str) -> tuple[str, str]:
        """Create an isolated `git clone --local` for a Run. Returns (workdir, repo_dir)."""

    @abstractmethod
    def execute(
        self,
        *,
        run_id: str,
        project: ProjectConfig,
        branch_name: str,
        prompt: str,
        provider_cmd: list[str],
        provider_env: dict[str, str],
        docker_image: str,
        timeout_seconds: int,
    ) -> RunnerResult:
        """Execute a Run inside a fresh container and return the result."""

    @abstractmethod
    def push_branch(self, repo_dir: str, branch_name: str) -> bool:
        """Push the Run branch from outside the container (ADR-0004)."""

    @abstractmethod
    def cleanup_workdir(self, workdir: str) -> None:
        """Remove the temporary Run directory."""

    @abstractmethod
    def cleanup_container(self, container_id: str) -> None:
        """Remove a container by ID."""


class DockerRunner(Runner):
    """Manages ephemeral Docker containers for Runs on a Worker Node."""

    def __init__(self, transport: Transport, node_config: WorkerNodeConfig) -> None:
        self._transport = transport
        self._node = node_config

    def prepare_mirror(self, project: ProjectConfig) -> str:
        mirror_path = f"{self._node.mirror_base}/{project.repo}.git"
        clone_source = project.clone_url or f"https://github.com/{project.repo}.git"

        check = self._transport.exec(["test", "-d", mirror_path])
        if check.returncode != 0:
            parent = str(Path(mirror_path).parent)
            self._transport.exec(["mkdir", "-p", parent])
            res = self._transport.exec(
                ["git", "clone", "--bare", clone_source, mirror_path],
                timeout=120,
            )
            if res.returncode != 0:
                raise RuntimeError(f"git clone --bare failed: {res.stderr}")
        else:
            res = self._transport.exec(
                ["git", "-C", mirror_path, "fetch", "--all", "--prune"],
                timeout=60,
            )
            if res.returncode != 0:
                raise RuntimeError(f"git fetch mirror failed: {res.stderr}")

        return mirror_path

    def create_run_clone(
        self, project: ProjectConfig, run_id: str, branch_name: str
    ) -> tuple[str, str]:
        mirror_path = self.prepare_mirror(project)
        workdir_res = self._transport.exec(["mktemp", "-d", "-t", f"orch-{run_id[:8]}-XXXX"])
        if workdir_res.returncode != 0:
            raise RuntimeError(f"Failed to create temp dir: {workdir_res.stderr}")
        workdir = workdir_res.stdout.strip()
        repo_dir = f"{workdir}/repo"

        clone_res = self._transport.exec(
            ["git", "clone", "--local", mirror_path, repo_dir],
            timeout=60,
        )
        if clone_res.returncode != 0:
            raise RuntimeError(f"git clone --local failed: {clone_res.stderr}")

        # Point origin back to upstream URL so push outside container targets the remote, not the mirror
        clone_source = project.clone_url or f"https://github.com/{project.repo}.git"
        self._transport.exec(["git", "-C", repo_dir, "remote", "set-url", "origin", clone_source])

        checkout_res = self._transport.exec(["git", "-C", repo_dir, "checkout", "-b", branch_name])
        if checkout_res.returncode != 0:
            raise RuntimeError(f"git checkout -b failed: {checkout_res.stderr}")

        return workdir, repo_dir

    def execute(
        self,
        *,
        run_id: str,
        project: ProjectConfig,
        branch_name: str,
        prompt: str,
        provider_cmd: list[str],
        provider_env: dict[str, str],
        docker_image: str,
        timeout_seconds: int,
    ) -> RunnerResult:
        try:
            workdir, repo_dir = self.create_run_clone(project, run_id, branch_name)
        except Exception as e:
            return RunnerResult(success=False, error=str(e))

        prompt_file = f"{workdir}/prompt.txt"
        summary_file = f"{workdir}/summary.json"
        self._transport.write_file(prompt_file, prompt)
        self._transport.write_file(summary_file, "")

        # ADR-0004: Strip any GitHub tokens from container environment
        safe_env = {
            k: v
            for k, v in provider_env.items()
            if k not in ("GH_TOKEN", "GITHUB_TOKEN")
        }
        env_file = f"{workdir}/provider.env"
        env_lines = "\n".join(f"{k}={v}" for k, v in safe_env.items())
        self._transport.write_file(env_file, env_lines + ("\n" if env_lines else ""))

        volume_flags: list[str] = [
            "-v", f"{repo_dir}:/workspace",
            "-v", f"{prompt_file}:/run/prompt.txt:ro",
            "-v", f"{summary_file}:/run/summary.json",
        ]
        for host_path, container_path in (project.cache_volumes or {}).items():
            abs_host = f"{self._node.cache_base}/{host_path}"
            self._transport.exec(["mkdir", "-p", abs_host])
            volume_flags.extend(["-v", f"{abs_host}:{container_path}"])

        docker_cmd = [
            "docker", "run", "--rm",
            "--label", f"orchestrator-run-id={run_id}",
            "--workdir", "/workspace",
            "--env-file", env_file,
            *volume_flags,
            docker_image,
            *provider_cmd,
        ]

        logger.info("Runner: starting container for run %s", run_id)
        try:
            run_result = self._transport.exec(docker_cmd, timeout=timeout_seconds)
        except subprocess.TimeoutExpired:
            return RunnerResult(
                success=False,
                error=f"Runner timed out after {timeout_seconds}s",
                workdir=workdir,
                repo_dir=repo_dir,
                returncode=-1,
            )

        if run_result.returncode != 0:
            return RunnerResult(
                success=False,
                error=f"Container exited {run_result.returncode}: {run_result.stderr[:500]}",
                workdir=workdir,
                repo_dir=repo_dir,
                stdout=run_result.stdout,
                stderr=run_result.stderr,
                returncode=run_result.returncode,
            )

        cat_result = self._transport.exec(["cat", summary_file])
        summary = None
        if cat_result.returncode == 0 and cat_result.stdout.strip():
            try:
                summary = json.loads(cat_result.stdout)
            except json.JSONDecodeError:
                summary = None

        branch_res = self._transport.exec(["git", "-C", repo_dir, "rev-parse", "--abbrev-ref", "HEAD"])
        sha_res = self._transport.exec(["git", "-C", repo_dir, "rev-parse", "HEAD"])

        return RunnerResult(
            success=True,
            branch=branch_res.stdout.strip() if branch_res.returncode == 0 else branch_name,
            commit_sha=sha_res.stdout.strip() if sha_res.returncode == 0 else "",
            summary=summary,
            workdir=workdir,
            repo_dir=repo_dir,
            stdout=run_result.stdout,
            stderr=run_result.stderr,
            returncode=0,
        )

    def push_branch(self, repo_dir: str, branch_name: str) -> bool:
        if not repo_dir:
            return False
        res = self._transport.exec(
            ["git", "-C", repo_dir, "push", "-u", "origin", branch_name],
            timeout=120,
        )
        if res.returncode != 0:
            logger.error("git push failed: %s", res.stderr)
            return False
        return True

    def cleanup_workdir(self, workdir: str) -> None:
        if workdir:
            self._transport.exec(["rm", "-rf", workdir], timeout=30)

    def cleanup_container(self, container_id: str) -> None:
        self._transport.exec(["docker", "rm", "-f", container_id], timeout=10)


# ---------------------------------------------------------------------------
# Fake for tests
# ---------------------------------------------------------------------------


class FakeTransport(Transport):
    """Deterministic transport for tests at the Transport seam."""

    def __init__(
        self,
        *,
        reachable: bool = True,
        free_ram_mb: int = 8000,
        container_summary: dict | None = None,
    ) -> None:
        self._reachable = reachable
        self._free_ram_mb = free_ram_mb
        self._container_summary = container_summary
        self.commands: list[list[str]] = []
        self.written_files: dict[str, str] = {}

    def exec(
        self, cmd: list[str], *, cwd: str | None = None, timeout: int = 60
    ) -> subprocess.CompletedProcess[str]:
        self.commands.append(cmd)
        if cmd[0] == "mktemp":
            return subprocess.CompletedProcess(cmd, 0, stdout="/tmp/fake-run\n", stderr="")
        if cmd[0] == "docker" and self._container_summary is not None:
            self.written_files["/tmp/fake-run/summary.json"] = json.dumps(self._container_summary)
        if cmd[:2] == ["cat", "/tmp/fake-run/summary.json"]:
            summary = self.written_files.get("/tmp/fake-run/summary.json", "")
            return subprocess.CompletedProcess(cmd, 0, stdout=summary, stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout="HEAD\n", stderr="")

    def write_file(self, remote_path: str, content: str) -> None:
        self.written_files[remote_path] = content

    def get_telemetry(self) -> NodeTelemetry:
        return NodeTelemetry(
            reachable=self._reachable,
            free_ram_mb=self._free_ram_mb,
            load_avg_1m=0.5,
        )

    def copy_from(self, remote_path: str, local_path: str) -> None:
        pass


class FakeRunner(Runner):
    """Deterministic runner for tests at the Runner seam."""

    def __init__(self, *, succeed: bool = True, push_succeed: bool = True) -> None:
        self._succeed = succeed
        self._push_succeed = push_succeed
        self.executions: list[dict] = []
        self.pushed_branches: list[tuple[str, str]] = []
        self.cleaned_workdirs: list[str] = []

    def prepare_mirror(self, project: ProjectConfig) -> str:
        return f"/tmp/mirror/{project.repo}.git"

    def create_run_clone(
        self, project: ProjectConfig, run_id: str, branch_name: str
    ) -> tuple[str, str]:
        return f"/tmp/work/{run_id}", f"/tmp/work/{run_id}/repo"

    def execute(
        self,
        *,
        run_id: str,
        project: ProjectConfig,
        branch_name: str,
        prompt: str,
        provider_cmd: list[str],
        provider_env: dict[str, str],
        docker_image: str,
        timeout_seconds: int,
    ) -> RunnerResult:
        self.executions.append(
            {
                "run_id": run_id,
                "branch": branch_name,
                "project": project.repo,
                "prompt": prompt,
                "provider_cmd": provider_cmd,
                "provider_env": provider_env,
                "docker_image": docker_image,
                "timeout_seconds": timeout_seconds,
            }
        )
        if not self._succeed:
            return RunnerResult(
                success=False,
                error="runner failed",
                workdir=f"/tmp/work/{run_id}",
                repo_dir=f"/tmp/work/{run_id}/repo",
                returncode=1,
            )
        return RunnerResult(
            success=True,
            branch=branch_name,
            commit_sha="abc123",
            workdir=f"/tmp/work/{run_id}",
            repo_dir=f"/tmp/work/{run_id}/repo",
            summary={
                "branch": branch_name,
                "commit_sha": "abc123",
                "title": f"Implement #{run_id[:8]}",
                "body": "## Summary\n\nDone.\n\n## Evidence\n\n- **Before:** failing\n  **After:** passing\n\n## Merge Danger\n\n**Door:** two-way\n\n**Blast Radius:** minimal",
                "tests_passed": True,
                "typecheck_passed": True,
            },
        )

    def push_branch(self, repo_dir: str, branch_name: str) -> bool:
        self.pushed_branches.append((repo_dir, branch_name))
        return self._push_succeed

    def cleanup_workdir(self, workdir: str) -> None:
        self.cleaned_workdirs.append(workdir)

    def cleanup_container(self, container_id: str) -> None:
        pass
