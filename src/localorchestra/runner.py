"""Transport and Runner: how the Orchestrator dispatches Runs to Worker Nodes."""

from __future__ import annotations

import base64
import io
import json
import logging
import os
import shlex
import subprocess
import tarfile
import threading
from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path

from pydantic import ValidationError

from localorchestra.config import ProjectConfig, WorkerNodeConfig
from localorchestra.models import NodeTelemetry, ReviewVerdict, RunSummary, SessionMount

logger = logging.getLogger(__name__)

_RUN_ID_LABEL = "orchestrator-run-id"

_TELEMETRY_SHELL = (
    "if ! docker info >/dev/null 2>&1; then exit 2; fi; "
    "ram=$(awk '/MemAvailable:/ {printf \"%d\", $2/1024}' /proc/meminfo); "
    "load=$(cut -d' ' -f1 /proc/loadavg); "
    f"cnt=$(docker ps -q --filter label={_RUN_ID_LABEL} | wc -l); "
    "printf 'ORCH_TEL:%s|%s|%s\\n' \"$ram\" \"$load\" \"$cnt\""
)


class Transport(ABC):
    """Execute commands, write files, and probe telemetry on a Worker Node."""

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


class LocalTransport(Transport):
    """Execute directly on the local Orchestrator environment."""

    def exec(
        self, cmd: list[str], *, cwd: str | None = None, timeout: int = 60
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=timeout)

    def write_file(self, remote_path: str, content: str) -> None:
        path = Path(remote_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")

    def get_telemetry(self) -> NodeTelemetry:
        free_mb = 0
        try:
            with open("/proc/meminfo", encoding="utf-8") as f:
                for line in f:
                    if line.startswith("MemAvailable:"):
                        free_mb = int(line.split()[1]) // 1024
                        break
        except OSError:
            pass

        load_1m = os.getloadavg()[0] if hasattr(os, "getloadavg") else 0.0
        active = 0
        docker_ready = False
        try:
            res = subprocess.run(
                ["docker", "ps", "-q", "--filter", "label=orchestrator-run-id"],
                capture_output=True,
                text=True,
                timeout=5,
            )
            if res.returncode == 0:
                docker_ready = True
                active = len([ln for ln in res.stdout.splitlines() if ln.strip()])
        except (OSError, subprocess.SubprocessError):
            pass

        return NodeTelemetry(
            reachable=True,
            docker_ready=docker_ready,
            free_ram_mb=free_mb,
            load_avg_1m=load_1m,
            active_containers=active,
        )


class SshTransport(Transport):
    """Execute commands on a remote Worker Node over generic SSH (LAN or Tailscale)."""

    def __init__(
        self,
        address: str,
        *,
        fallback_address: str | None = None,
        user: str | None = None,
        port: int = 22,
        key_path: str | None = None,
        connect_timeout: int = 5,
    ) -> None:
        self._addresses = [a for a in (address, fallback_address) if a]
        self._active_address = self._addresses[0]
        self._user = user
        self._port = port
        self._key_path = key_path
        self._connect_timeout = connect_timeout

    def _base_ssh_cmd(self, address: str | None = None) -> list[str]:
        addr = address or self._active_address
        cmd = [
            "ssh",
            "-o", "BatchMode=yes",
            "-o", f"ConnectTimeout={self._connect_timeout}",
            "-p", str(self._port),
        ]
        if self._key_path:
            cmd.extend(["-i", str(Path(self._key_path).expanduser())])
        target = f"{self._user}@{addr}" if self._user else addr
        cmd.append(target)
        return cmd

    def exec(
        self, cmd: list[str], *, cwd: str | None = None, timeout: int = 60
    ) -> subprocess.CompletedProcess[str]:
        remote_cmd = shlex.join(cmd)
        if cwd:
            remote_cmd = f"cd {shlex.quote(cwd)} && {remote_cmd}"
        ssh_cmd = [*self._base_ssh_cmd(), remote_cmd]
        return subprocess.run(ssh_cmd, capture_output=True, text=True, timeout=timeout)

    def write_file(self, remote_path: str, content: str) -> None:
        parent = shlex.quote(str(Path(remote_path).parent))
        target = shlex.quote(remote_path)
        ssh_cmd = [*self._base_ssh_cmd(), f"mkdir -p {parent} && cat > {target}"]
        subprocess.run(ssh_cmd, input=content, capture_output=True, text=True, check=True, timeout=30)

    def get_telemetry(self) -> NodeTelemetry:
        for addr in self._addresses:
            self._active_address = addr
            try:
                res = self.exec(["sh", "-c", _TELEMETRY_SHELL], timeout=self._connect_timeout + 5)
            except (OSError, subprocess.SubprocessError):
                continue
            if res.returncode == 2:
                return NodeTelemetry(reachable=True, docker_ready=False)
            if res.returncode == 0:
                return _parse_telemetry_line(res.stdout)
        return NodeTelemetry(reachable=False, docker_ready=False)


def _parse_telemetry_line(raw: str) -> NodeTelemetry:
    for line in raw.splitlines():
        if line.startswith("ORCH_TEL:"):
            parts = line[len("ORCH_TEL:") :].strip().split("|")
            if len(parts) == 3:
                try:
                    return NodeTelemetry(
                        reachable=True,
                        docker_ready=True,
                        free_ram_mb=int(parts[0].strip()),
                        load_avg_1m=float(parts[1].strip()),
                        active_containers=int(parts[2].strip()),
                    )
                except ValueError:
                    break
    return NodeTelemetry(reachable=False, docker_ready=False)


@dataclass
class RunnerResult:
    """Outcome of a Runner execution."""

    success: bool
    branch: str = ""
    commit_sha: str = ""
    summary: RunSummary | ReviewVerdict | None = None
    error: str = ""
    workdir: str = ""
    repo_dir: str = ""
    stdout: str = ""
    stderr: str = ""
    returncode: int = 0


@dataclass
class ProbeResult:
    """Outcome of a lightweight ephemeral Provider probe execution."""

    returncode: int
    stdout: str = ""
    stderr: str = ""
    error: str = ""


class Runner(ABC):
    """Manages disposable Runner containers on a Worker Node."""

    _push_err_local: threading.local

    @property
    def last_push_error(self) -> str:
        """Return stderr from the most recent failed `push_branch` on this thread."""
        local = getattr(self, "_push_err_local", None)
        return str(getattr(local, "error", "")) if local is not None else ""

    def _set_push_error(self, message: str) -> None:
        if not hasattr(self, "_push_err_local"):
            self._push_err_local = threading.local()
        self._push_err_local.error = message

    @abstractmethod
    def get_telemetry(self) -> NodeTelemetry:
        """Probe live health of the underlying Worker Node."""

    @abstractmethod
    def prepare_mirror(self, project: ProjectConfig) -> str:
        """Ensure the local Git mirror is up to date. Return the mirror path."""

    @abstractmethod
    def create_run_clone(
        self,
        project: ProjectConfig,
        run_id: str,
        branch_name: str,
        *,
        checkout_existing: bool = False,
    ) -> tuple[str, str]:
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
        session_mount: SessionMount | None = None,
        checkout_existing: bool = False,
        summary_model: type[RunSummary] | type[ReviewVerdict] = RunSummary,
    ) -> RunnerResult:
        """Execute a Run inside a fresh container and return the result."""

    @abstractmethod
    def push_branch(self, repo_dir: str, branch_name: str) -> bool:
        """Push the Run branch from outside the container (ADR-0004)."""

    @abstractmethod
    def cleanup_workdir(self, workdir: str) -> None:
        """Remove the temporary Run directory."""

    @abstractmethod
    def cleanup_orphaned_containers(self, stale_run_ids: set[str] | None = None) -> list[str]:
        """Remove orphaned containers tagged with `orchestrator-run-id`. Returns removed IDs."""

    def run_probe(
        self,
        *,
        probe_id: str,
        cmd: list[str],
        provider_env: dict[str, str],
        docker_image: str,
        timeout_seconds: int = 30,
        session_mount: SessionMount | None = None,
        stdin_data: str | None = None,
    ) -> ProbeResult:
        """Run a short-lived ephemeral probe container on the Worker Node."""
        return ProbeResult(returncode=1, error="Probe execution not supported by this Runner")

    def read_node_file(self, path: str) -> str | None:
        """Read a small text file from the Worker Node (expanding leading ~/)."""
        return None

    def has_auth_dir(self, path: str) -> bool:
        """Return True if a non-empty Provider Auth directory exists on this Worker Node."""
        return False

    def forward_container_loopback_http(
        self, container_name: str, url: str, *, timeout: int = 15
    ) -> tuple[int, str]:
        """Deliver a validated loopback HTTP request inside an active login container."""
        return 501, "Callback forwarding not supported by this Runner"

    def export_auth_archive(self, path: str) -> bytes | None:
        """Package a Worker Node's Provider Auth directory as gzipped tar bytes."""
        return None

    def import_auth_archive(self, path: str, archive_bytes: bytes) -> bool:
        """Replace a Worker Node's Provider Auth directory from gzipped tar bytes."""
        return False

    def remove_auth_dir(self, path: str) -> bool:
        """Remove a Worker Node's Provider Auth directory cleanly."""
        return False


def _expand_node_path_expr(path: str) -> str:
    """Return a shell-safe expression expanding leading ~/ on the target Worker Node."""
    if path == "~":
        return '"$HOME"'
    if path.startswith("~/"):
        return '"$HOME"/' + shlex.quote(path[2:])
    return shlex.quote(path)


class DockerRunner(Runner):
    """Manages ephemeral Docker containers for Runs on a Worker Node."""

    def __init__(self, transport: Transport, node_config: WorkerNodeConfig) -> None:
        self._transport = transport
        self._node = node_config
        self._locks_guard = threading.Lock()
        self._mirror_locks: dict[str, threading.Lock] = {}

    def get_telemetry(self) -> NodeTelemetry:
        return self._transport.get_telemetry()

    def _get_mirror_lock(self, mirror_path: str) -> threading.Lock:
        with self._locks_guard:
            lock = self._mirror_locks.get(mirror_path)
            if lock is None:
                lock = threading.Lock()
                self._mirror_locks[mirror_path] = lock
            return lock

    @staticmethod
    def _clone_source(project: ProjectConfig) -> str:
        return project.clone_url or f"https://github.com/{project.repo}.git"

    def prepare_mirror(self, project: ProjectConfig) -> str:
        mirror_path = f"{self._node.mirror_base}/{project.repo}.git"
        clone_source = self._clone_source(project)

        with self._get_mirror_lock(mirror_path):
            check = self._transport.exec(["test", "-d", mirror_path])
            if check.returncode != 0:
                parent = str(Path(mirror_path).parent)
                mkdir_res = self._transport.exec(["mkdir", "-p", parent])
                if mkdir_res.returncode != 0:
                    raise RuntimeError(
                        f"Failed to create mirror directory {parent}: {mkdir_res.stderr}"
                    )
                res = self._transport.exec(
                    ["git", "clone", "--mirror", clone_source, mirror_path],
                    timeout=120,
                )
                if res.returncode != 0:
                    raise RuntimeError(f"git clone --mirror failed: {res.stderr}")
            else:
                res = self._transport.exec(
                    ["git", "-C", mirror_path, "remote", "update", "--prune"],
                    timeout=60,
                )
                if res.returncode != 0:
                    raise RuntimeError(f"git remote update failed: {res.stderr}")

        return mirror_path

    def create_run_clone(
        self,
        project: ProjectConfig,
        run_id: str,
        branch_name: str,
        *,
        checkout_existing: bool = False,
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

        self._transport.exec(
            ["git", "-C", repo_dir, "remote", "set-url", "origin", self._clone_source(project)]
        )

        if checkout_existing:
            checkout_res = self._transport.exec(
                ["git", "-C", repo_dir, "checkout", "-B", branch_name, f"origin/{branch_name}"]
            )
            if checkout_res.returncode != 0:
                fetch_res = self._transport.exec(
                    ["git", "-C", repo_dir, "fetch", "origin", branch_name],
                    timeout=60,
                )
                if fetch_res.returncode != 0:
                    raise RuntimeError(f"git fetch {branch_name} failed: {fetch_res.stderr}")
                checkout_res = self._transport.exec(
                    ["git", "-C", repo_dir, "checkout", "-B", branch_name, "FETCH_HEAD"]
                )
        else:
            checkout_res = self._transport.exec(["git", "-C", repo_dir, "checkout", "-b", branch_name])

        if checkout_res.returncode != 0:
            raise RuntimeError(f"git checkout failed: {checkout_res.stderr}")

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
        session_mount: SessionMount | None = None,
        checkout_existing: bool = False,
        summary_model: type[RunSummary] | type[ReviewVerdict] = RunSummary,
    ) -> RunnerResult:
        try:
            workdir, repo_dir = self.create_run_clone(
                project, run_id, branch_name, checkout_existing=checkout_existing
            )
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
        if session_mount:
            snapshot_dir = f"{workdir}/session"
            # Expand leading ~/ on the target Worker Node so remote usernames work accurately
            node_dir_expr = (
                '"$HOME"/' + shlex.quote(session_mount.node_dir[2:])
                if session_mount.node_dir.startswith("~/")
                else shlex.quote(session_mount.node_dir)
            )
            cp_res = self._transport.exec(
                ["sh", "-lc", f"cp -a {node_dir_expr} {shlex.quote(snapshot_dir)}"],
                timeout=30,
            )
            if cp_res.returncode != 0:
                return RunnerResult(
                    success=False,
                    error=f"Failed to snapshot session dir: {cp_res.stderr}",
                    workdir=workdir,
                    repo_dir=repo_dir,
                )
            volume_flags.extend(["-v", f"{snapshot_dir}:{session_mount.container_dir}"])

        for cache_name, container_path in project.cache_volumes.items():
            node_cache_dir = f"{self._node.cache_base}/{cache_name}"
            mkdir_res = self._transport.exec(["mkdir", "-p", node_cache_dir])
            if mkdir_res.returncode != 0:
                return RunnerResult(
                    success=False,
                    error=f"Failed to create cache directory {node_cache_dir}: {mkdir_res.stderr}",
                    workdir=workdir,
                    repo_dir=repo_dir,
                )
            volume_flags.extend(["-v", f"{node_cache_dir}:{container_path}"])

        container_name = f"orch-{run_id}"
        docker_cmd = [
            "docker", "run", "--rm",
            "--name", container_name,
            "--label", f"{_RUN_ID_LABEL}={run_id}",
            "--workdir", "/workspace",
            "--env-file", env_file,
            *volume_flags,
            docker_image,
            *provider_cmd,
        ]

        logger.info("Runner: starting container %s", container_name)
        try:
            run_result = self._transport.exec(docker_cmd, timeout=timeout_seconds)
        except subprocess.TimeoutExpired:
            stdout, stderr = "", ""
            try:
                logs_result = self._transport.exec(["docker", "logs", container_name], timeout=10)
                if logs_result.returncode == 0:
                    stdout, stderr = logs_result.stdout, logs_result.stderr
            except (OSError, subprocess.SubprocessError) as log_exc:
                logger.warning("Failed to capture logs for timed-out %s: %s", container_name, log_exc)
            finally:
                try:
                    self._transport.exec(["docker", "rm", "-f", container_name], timeout=15)
                except (OSError, subprocess.SubprocessError) as rm_exc:
                    logger.warning("Failed to terminate container %s: %s", container_name, rm_exc)
            return RunnerResult(
                success=False,
                error=f"Runner timed out after {timeout_seconds}s",
                workdir=workdir,
                repo_dir=repo_dir,
                stdout=stdout,
                stderr=stderr,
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
        try:
            summary = summary_model.model_validate_json(cat_result.stdout)
        except (ValidationError, ValueError) as e:
            return RunnerResult(
                success=False,
                error=f"Invalid or missing /run/summary.json: {e}",
                workdir=workdir,
                repo_dir=repo_dir,
                stdout=run_result.stdout,
                stderr=run_result.stderr,
                returncode=0,
            )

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
            self._set_push_error("missing repository directory")
            return False
        res = self._transport.exec(
            ["git", "-C", repo_dir, "push", "-u", "origin", branch_name],
            timeout=120,
        )
        if res.returncode != 0:
            err = res.stderr.strip() or res.stdout.strip() or f"exit code {res.returncode}"
            self._set_push_error(err)
            logger.error("git push failed: %s", err)
            return False
        self._set_push_error("")
        return True

    def cleanup_workdir(self, workdir: str) -> None:
        if workdir:
            self._transport.exec(["rm", "-rf", workdir], timeout=30)

    def read_node_file(self, path: str) -> str | None:
        if not path:
            return None
        path_expr = _expand_node_path_expr(path)
        try:
            res = self._transport.exec(["sh", "-lc", f"cat {path_expr}"], timeout=10)
        except (OSError, subprocess.SubprocessError):
            return None
        return res.stdout if res.returncode == 0 else None

    def has_auth_dir(self, path: str) -> bool:
        if not path:
            return False
        path_expr = _expand_node_path_expr(path)
        try:
            res = self._transport.exec(
                ["sh", "-lc", f'test -d {path_expr} && [ -n "$(ls -A {path_expr} 2>/dev/null)" ]'],
                timeout=10,
            )
        except (OSError, subprocess.SubprocessError):
            return False
        return res.returncode == 0

    def forward_container_loopback_http(
        self, container_name: str, url: str, *, timeout: int = 15
    ) -> tuple[int, str]:
        cmd = [
            "docker", "exec", container_name,
            "curl", "-sS", "-o", "-", "-w", "\n%{http_code}",
            "--max-time", str(max(1, timeout - 2)),
            url,
        ]
        try:
            res = self._transport.exec(cmd, timeout=timeout)
        except (OSError, subprocess.SubprocessError) as exc:
            return 502, f"Failed to reach login container: {exc}"
        if res.returncode != 0:
            err = (res.stderr or res.stdout or f"curl exited {res.returncode}").strip()
            return 502, err[:300]
        lines = res.stdout.splitlines()
        if lines and lines[-1].strip().isdigit():
            code = int(lines[-1].strip())
            body = "\n".join(lines[:-1]).strip()
            return code, body[:300]
        return 200, res.stdout.strip()[:300]

    def export_auth_archive(self, path: str) -> bytes | None:
        if not path:
            return None
        path_expr = _expand_node_path_expr(path)
        cmd = [
            "sh",
            "-lc",
            f'test -d {path_expr} && [ -n "$(ls -A {path_expr} 2>/dev/null)" ] '
            f"&& tar -czf - -C {path_expr} . | base64 | tr -d '\\n'",
        ]
        try:
            res = self._transport.exec(cmd, timeout=30)
        except (OSError, subprocess.SubprocessError):
            return None
        if res.returncode != 0 or not res.stdout.strip():
            return None
        try:
            return base64.b64decode(res.stdout.strip())
        except ValueError:
            return None

    def import_auth_archive(self, path: str, archive_bytes: bytes) -> bool:
        if not path or not archive_bytes:
            return False
        path_expr = _expand_node_path_expr(path)
        tmp_res = self._transport.exec(["mktemp", "-t", "orch-auth-XXXXXX.b64"], timeout=10)
        if tmp_res.returncode != 0 or not tmp_res.stdout.strip():
            return False
        tmp_path = tmp_res.stdout.strip()
        try:
            b64_payload = base64.b64encode(archive_bytes).decode("ascii")
            self._transport.write_file(tmp_path, b64_payload)
            q_tmp = shlex.quote(tmp_path)
            extract_cmd = (
                f"rm -rf {path_expr} && mkdir -p {path_expr} && chmod 700 {path_expr} "
                f"&& base64 -d {q_tmp} | tar -xzf - -C {path_expr}; "
                f"rc=$?; rm -f {q_tmp}; exit $rc"
            )
            res = self._transport.exec(["sh", "-lc", extract_cmd], timeout=30)
            return res.returncode == 0
        except (OSError, subprocess.SubprocessError):
            try:
                self._transport.exec(["rm", "-f", tmp_path], timeout=10)
            except (OSError, subprocess.SubprocessError):
                pass
            return False

    def remove_auth_dir(self, path: str) -> bool:
        if not path:
            return False
        path_expr = _expand_node_path_expr(path)
        try:
            res = self._transport.exec(["sh", "-lc", f"rm -rf {path_expr}"], timeout=15)
        except (OSError, subprocess.SubprocessError):
            return False
        return res.returncode == 0

    def run_probe(
        self,
        *,
        probe_id: str,
        cmd: list[str],
        provider_env: dict[str, str],
        docker_image: str,
        timeout_seconds: int = 30,
        session_mount: SessionMount | None = None,
        stdin_data: str | None = None,
    ) -> ProbeResult:
        workdir_res = self._transport.exec(["mktemp", "-d", "-t", f"orch-probe-{probe_id[:8]}-XXXX"])
        if workdir_res.returncode != 0:
            return ProbeResult(returncode=1, error=f"Failed to create probe temp dir: {workdir_res.stderr}")
        workdir = workdir_res.stdout.strip()
        container_name = f"orch-probe-{probe_id}"
        try:
            # ADR-0004: Strip any GitHub tokens from container environment
            safe_env = {
                k: v
                for k, v in provider_env.items()
                if k not in ("GH_TOKEN", "GITHUB_TOKEN")
            }
            env_file = f"{workdir}/provider.env"
            env_lines = "\n".join(f"{k}={v}" for k, v in safe_env.items())
            self._transport.write_file(env_file, env_lines + ("\n" if env_lines else ""))

            volume_flags: list[str] = []
            if session_mount:
                snapshot_dir = f"{workdir}/session"
                node_dir_expr = (
                    '"$HOME"/' + shlex.quote(session_mount.node_dir[2:])
                    if session_mount.node_dir.startswith("~/")
                    else shlex.quote(session_mount.node_dir)
                )
                cp_res = self._transport.exec(
                    ["sh", "-lc", f"cp -a {node_dir_expr} {shlex.quote(snapshot_dir)}"],
                    timeout=20,
                )
                if cp_res.returncode != 0:
                    return ProbeResult(
                        returncode=1,
                        error=f"Failed to snapshot session dir: {cp_res.stderr.strip() or 'copy failed'}",
                    )
                volume_flags.extend(["-v", f"{snapshot_dir}:{session_mount.container_dir}"])

            if stdin_data is not None:
                stdin_file = f"{workdir}/probe_stdin.txt"
                self._transport.write_file(stdin_file, stdin_data)
                volume_flags.extend(["-v", f"{stdin_file}:/run/probe_stdin.txt:ro"])

            docker_cmd = [
                "docker", "run", "--rm",
                "--name", container_name,
                "--env-file", env_file,
                *volume_flags,
                docker_image,
                *cmd,
            ]
            try:
                res = self._transport.exec(docker_cmd, timeout=timeout_seconds)
            except subprocess.TimeoutExpired:
                try:
                    self._transport.exec(["docker", "rm", "-f", container_name], timeout=10)
                except (OSError, subprocess.SubprocessError):
                    pass
                return ProbeResult(returncode=-1, error=f"Probe timed out after {timeout_seconds}s")
            except (OSError, subprocess.SubprocessError) as exc:
                return ProbeResult(returncode=1, error=str(exc))

            return ProbeResult(
                returncode=res.returncode,
                stdout=res.stdout,
                stderr=res.stderr,
                error="" if res.returncode == 0 else (res.stderr.strip() or f"exit code {res.returncode}"),
            )
        finally:
            self.cleanup_workdir(workdir)

    def cleanup_orphaned_containers(self, stale_run_ids: set[str] | None = None) -> list[str]:
        if stale_run_ids is not None and not stale_run_ids:
            return []
        telemetry = self.get_telemetry()
        if not telemetry.reachable or not telemetry.docker_ready:
            return []
        list_result = self._transport.exec(
            [
                "docker", "ps", "-a",
                "--filter", f"label={_RUN_ID_LABEL}",
                "--format", f'{{{{.ID}}}}|{{{{.Label "{_RUN_ID_LABEL}"}}}}',
            ],
            timeout=15,
        )
        if list_result.returncode != 0 or not list_result.stdout.strip():
            return []

        removed: list[str] = []
        for line in list_result.stdout.splitlines():
            if "|" not in line:
                continue
            container_id, run_id = (part.strip() for part in line.split("|", 1))
            if not container_id:
                continue
            if stale_run_ids is None or run_id in stale_run_ids:
                remove_result = self._transport.exec(["docker", "rm", "-f", container_id], timeout=15)
                if remove_result.returncode == 0:
                    removed.append(run_id or container_id)
        return removed


def build_runners(configs: list[WorkerNodeConfig]) -> dict[str, Runner]:
    """Instantiate Runners for configured local and SSH Worker Nodes."""
    runners: dict[str, Runner] = {}
    for nc in configs:
        if nc.transport == "local":
            runners[nc.name] = DockerRunner(LocalTransport(), nc)
        elif nc.transport == "ssh":
            primary = nc.address or nc.tailscale_address
            assert primary is not None
            fallback = nc.tailscale_address if nc.address else None
            transport = SshTransport(
                primary,
                fallback_address=fallback,
                user=nc.ssh_user,
                port=nc.ssh_port,
                key_path=nc.ssh_key_path,
            )
            runners[nc.name] = DockerRunner(transport, nc)
    return runners


class FakeTransport(Transport):
    """Deterministic transport for tests at the Transport seam."""

    def __init__(
        self,
        *,
        container_summary: dict | None = None,
        timeout_on_docker: bool = False,
        telemetry: NodeTelemetry | None = None,
    ) -> None:
        self._container_summary = container_summary
        self._timeout_on_docker = timeout_on_docker
        self._telemetry = telemetry or NodeTelemetry(
            reachable=True, free_ram_mb=8192, load_avg_1m=0.4, active_containers=0
        )
        self.commands: list[list[str]] = []
        self.written_files: dict[str, str] = {}

    def exec(
        self, cmd: list[str], *, cwd: str | None = None, timeout: int = 60
    ) -> subprocess.CompletedProcess[str]:
        self.commands.append(cmd)
        if cmd[0] == "mktemp":
            return subprocess.CompletedProcess(cmd, 0, stdout="/tmp/fake-run\n", stderr="")
        if cmd[0] == "docker" and cmd[1] == "run":
            if self._timeout_on_docker:
                raise subprocess.TimeoutExpired(cmd, timeout)
            if self._container_summary is not None:
                self.written_files["/tmp/fake-run/summary.json"] = json.dumps(self._container_summary)
        if cmd[:2] == ["cat", "/tmp/fake-run/summary.json"]:
            summary = self.written_files.get("/tmp/fake-run/summary.json", "")
            return subprocess.CompletedProcess(cmd, 0, stdout=summary, stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout="HEAD\n", stderr="")

    def write_file(self, remote_path: str, content: str) -> None:
        self.written_files[remote_path] = content

    def get_telemetry(self) -> NodeTelemetry:
        return self._telemetry


class FakeRunner(Runner):
    """Deterministic runner for tests at the Runner seam."""

    def __init__(
        self,
        *,
        succeed: bool = True,
        push_succeed: bool = True,
        missing_summary: bool = False,
        review_verdict: ReviewVerdict | None = None,
        telemetry: NodeTelemetry | None = None,
    ) -> None:
        self._succeed = succeed
        self._push_succeed = push_succeed
        self._missing_summary = missing_summary
        self._review_verdict = review_verdict
        self.telemetry = telemetry or NodeTelemetry(
            reachable=True, free_ram_mb=8192, load_avg_1m=0.5, active_containers=0
        )
        self.executions: list[dict] = []
        self.probes: list[dict] = []
        self.probe_results: dict[str, ProbeResult] = {}
        self.default_probe_result: ProbeResult = ProbeResult(returncode=0, stdout="", stderr="")
        self.node_files: dict[str, str] = {}
        self.auth_dirs: dict[str, dict[str, str]] = {}
        self.forwarded_callbacks: list[tuple[str, str]] = []
        self.callback_forward_result: tuple[int, str] = (200, "OK")
        self.pushed_branches: list[tuple[str, str]] = []
        self.cleaned_workdirs: list[str] = []
        self.orphaned_containers: set[str] = set()
        self.cleaned_orphans: list[str] = []

    def get_telemetry(self) -> NodeTelemetry:
        return self.telemetry

    def prepare_mirror(self, project: ProjectConfig) -> str:
        return f"/tmp/mirror/{project.repo}.git"

    def create_run_clone(
        self,
        project: ProjectConfig,
        run_id: str,
        branch_name: str,
        *,
        checkout_existing: bool = False,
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
        session_mount: SessionMount | None = None,
        checkout_existing: bool = False,
        summary_model: type[RunSummary] | type[ReviewVerdict] = RunSummary,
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
                "session_mount": session_mount,
                "checkout_existing": checkout_existing,
                "summary_model": summary_model,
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
        if self._missing_summary:
            return RunnerResult(
                success=False,
                error="Invalid or missing /run/summary.json",
                workdir=f"/tmp/work/{run_id}",
                repo_dir=f"/tmp/work/{run_id}/repo",
                returncode=0,
            )
        summary: RunSummary | ReviewVerdict
        if summary_model is ReviewVerdict:
            summary = self._review_verdict or ReviewVerdict(
                passed=True,
                standards="No hard standard violations.",
                spec="All acceptance criteria satisfied.",
                summary="PASS",
            )
        else:
            summary = RunSummary(
                branch=branch_name,
                commit_sha="abc123",
                title=f"Implement #{run_id[:8]}",
                body="## Summary\n\nDone.\n\n## Evidence\n\n- **Before:** failing\n  **After:** passing\n\n## Merge Danger\n\n**Door:** two-way\n\n**Blast Radius:** minimal",
                tests_passed=True,
                typecheck_passed=True,
            )
        return RunnerResult(
            success=True,
            branch=branch_name,
            commit_sha="abc123",
            workdir=f"/tmp/work/{run_id}",
            repo_dir=f"/tmp/work/{run_id}/repo",
            summary=summary,
        )

    def push_branch(self, repo_dir: str, branch_name: str) -> bool:
        self.pushed_branches.append((repo_dir, branch_name))
        if not self._push_succeed:
            self._set_push_error("fake push failure")
            return False
        self._set_push_error("")
        return True

    def cleanup_workdir(self, workdir: str) -> None:
        self.cleaned_workdirs.append(workdir)

    def cleanup_orphaned_containers(self, stale_run_ids: set[str] | None = None) -> list[str]:
        if stale_run_ids is not None and not stale_run_ids:
            return []
        if not self.telemetry.reachable or not self.telemetry.docker_ready:
            return []
        targets = (
            set(self.orphaned_containers)
            if stale_run_ids is None
            else (self.orphaned_containers & stale_run_ids)
        )
        removed = sorted(targets)
        for run_id in removed:
            self.orphaned_containers.discard(run_id)
            self.cleaned_orphans.append(run_id)
        return removed

    def run_probe(
        self,
        *,
        probe_id: str,
        cmd: list[str],
        provider_env: dict[str, str],
        docker_image: str,
        timeout_seconds: int = 30,
        session_mount: SessionMount | None = None,
        stdin_data: str | None = None,
    ) -> ProbeResult:
        safe_env = {k: v for k, v in provider_env.items() if k not in ("GH_TOKEN", "GITHUB_TOKEN")}
        self.probes.append(
            {
                "probe_id": probe_id,
                "cmd": cmd,
                "provider_env": safe_env,
                "docker_image": docker_image,
                "timeout_seconds": timeout_seconds,
                "session_mount": session_mount,
                "stdin_data": stdin_data,
            }
        )
        cmd_str = " ".join(cmd)
        for key, res in self.probe_results.items():
            if key in cmd_str:
                return res
        return self.default_probe_result

    def read_node_file(self, path: str) -> str | None:
        if path in self.node_files:
            return self.node_files[path]
        for auth_dir, files in self.auth_dirs.items():
            prefix = auth_dir.rstrip("/") + "/"
            if path.startswith(prefix):
                rel = path[len(prefix) :]
                if rel in files:
                    return files[rel]
        return None

    def has_auth_dir(self, path: str) -> bool:
        if not path:
            return False
        if bool(self.auth_dirs.get(path)):
            return True
        prefix = path.rstrip("/") + "/"
        return any(k.startswith(prefix) for k in self.node_files)

    def forward_container_loopback_http(
        self, container_name: str, url: str, *, timeout: int = 15
    ) -> tuple[int, str]:
        self.forwarded_callbacks.append((container_name, url))
        return self.callback_forward_result

    def export_auth_archive(self, path: str) -> bytes | None:
        files = dict(self.auth_dirs.get(path) or {})
        prefix = path.rstrip("/") + "/"
        for k, v in self.node_files.items():
            if k.startswith(prefix):
                files.setdefault(k[len(prefix) :], v)
        if not files:
            return None
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as tf:
            for rel in sorted(files):
                data = files[rel].encode("utf-8")
                info = tarfile.TarInfo(name=rel)
                info.size = len(data)
                info.mtime = 0
                tf.addfile(info, io.BytesIO(data))
        return buf.getvalue()

    def import_auth_archive(self, path: str, archive_bytes: bytes) -> bool:
        if not self.telemetry.reachable or not archive_bytes:
            return False
        extracted: dict[str, str] = {}
        try:
            with tarfile.open(fileobj=io.BytesIO(archive_bytes), mode="r:gz") as tf:
                for member in tf.getmembers():
                    if member.isfile():
                        f = tf.extractfile(member)
                        if f is not None:
                            extracted[member.name.removeprefix("./")] = f.read().decode("utf-8", errors="replace")
        except (tarfile.TarError, OSError):
            return False
        self.auth_dirs[path] = extracted
        return True

    def remove_auth_dir(self, path: str) -> bool:
        if not self.telemetry.reachable:
            return False
        self.auth_dirs.pop(path, None)
        prefix = path.rstrip("/") + "/"
        for k in [k for k in self.node_files if k.startswith(prefix)]:
            self.node_files.pop(k, None)
        return True
