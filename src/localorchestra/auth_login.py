"""Interactive Provider Auth login sessions over PTY containers (ADR-0005)."""

from __future__ import annotations

import errno
import fcntl
import logging
import os
import pty
import select
import shlex
import struct
import subprocess
import termios
import threading
import uuid
from abc import ABC, abstractmethod
from collections.abc import Callable
from pathlib import Path
from urllib.parse import urlsplit

from localorchestra.config import OrchestratorConfig, ProviderConfig, WorkerNodeConfig
from localorchestra.models import SessionMount
from localorchestra.provider import ProviderAdapter, build_provider_adapters
from localorchestra.runner import DockerRunner, Runner, _expand_node_path_expr

logger = logging.getLogger(__name__)

_LOGIN_LABEL = "orchestrator-login-provider"
_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})


def validate_loopback_callback_url(raw_url: str) -> str:
    """Validate that an OAuth callback URL targets HTTP loopback only (prevents SSRF)."""
    cleaned = raw_url.strip()
    if not cleaned:
        raise ValueError("Callback URL is required")
    if any(ch in cleaned for ch in ("\r", "\n", "\x00", " ", "\t")):
        raise ValueError("Callback URL contains invalid whitespace or control characters")
    parsed = urlsplit(cleaned)
    if parsed.scheme.lower() != "http":
        raise ValueError("Callback URL must use http:// scheme")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("Callback URL must not include credentials")
    host = (parsed.hostname or "").lower()
    if host not in _LOOPBACK_HOSTS:
        raise ValueError("Callback URL host must be localhost, 127.0.0.1, or [::1]")
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError("Callback URL has an invalid port") from exc
    if port is None or not (1 <= port <= 65535):
        raise ValueError("Callback URL must include an explicit valid port (1-65535)")
    return cleaned


class LoginConflictError(RuntimeError):
    """Raised when an interactive login session is already active for a Provider."""


class LoginNodeUnavailableError(RuntimeError):
    """Raised when no reachable Worker Node with Docker is available for login."""


class InteractiveLoginSession(ABC):
    """Handle to a running interactive Provider Auth login container."""

    provider_name: str
    worker_node: str
    container_name: str
    login_cmd: list[str]
    mount: SessionMount

    @abstractmethod
    def read(self, max_bytes: int = 4096, timeout: float = 0.2) -> bytes | None:
        """Read output bytes; return None on timeout (still alive), b'' on EOF."""

    @abstractmethod
    def write(self, data: bytes) -> None:
        """Send input bytes to the interactive PTY."""

    @abstractmethod
    def resize(self, rows: int, cols: int) -> None:
        """Resize the interactive PTY window."""

    @abstractmethod
    def close(self) -> None:
        """Terminate the session and clean up its ephemeral login container."""

    @abstractmethod
    def is_alive(self) -> bool:
        """Return True while the underlying login process is still running."""


def _build_local_docker_login_cmd(
    *,
    container_name: str,
    provider_name: str,
    expanded_dir: str,
    container_dir: str,
    docker_image: str,
    login_cmd: list[str],
) -> list[str]:
    return [
        "docker", "run", "--rm", "-it",
        "--name", container_name,
        "--label", f"{_LOGIN_LABEL}={provider_name}",
        "-v", f"{expanded_dir}:{container_dir}",
        docker_image,
        *login_cmd,
    ]


def _build_ssh_docker_login_cmd(
    *,
    node: WorkerNodeConfig,
    container_name: str,
    provider_name: str,
    node_dir: str,
    container_dir: str,
    docker_image: str,
    login_cmd: list[str],
) -> list[str]:
    addr = node.address or node.tailscale_address
    assert addr is not None
    dir_expr = _expand_node_path_expr(node_dir)
    docker_shell = (
        f"mkdir -p {dir_expr} && docker run --rm -it"
        f" --name {shlex.quote(container_name)}"
        f" --label {shlex.quote(f'{_LOGIN_LABEL}={provider_name}')}"
        f" -v {dir_expr}:{shlex.quote(container_dir)}"
        f" {shlex.quote(docker_image)}"
        f" {shlex.join(login_cmd)}"
    )
    cmd = [
        "ssh", "-tt",
        "-o", "BatchMode=yes",
        "-o", "ConnectTimeout=5",
        "-p", str(node.ssh_port),
    ]
    if node.ssh_key_path:
        cmd.extend(["-i", str(Path(node.ssh_key_path).expanduser())])
    target = f"{node.ssh_user}@{addr}" if node.ssh_user else addr
    cmd.extend([target, docker_shell])
    return cmd


class PtyLoginSession(InteractiveLoginSession):
    """Real PTY-backed interactive login container running locally or over SSH."""

    def __init__(
        self,
        *,
        provider_name: str,
        node: WorkerNodeConfig,
        runner: Runner,
        container_name: str,
        docker_image: str,
        login_cmd: list[str],
        mount: SessionMount,
    ) -> None:
        self.provider_name = provider_name
        self.worker_node = node.name
        self.container_name = container_name
        self.login_cmd = list(login_cmd)
        self.mount = mount
        self._node = node
        self._runner = runner
        self._closed = False
        self._lock = threading.Lock()

        if node.transport == "local":
            expanded = str(Path(mount.node_dir).expanduser())
            Path(expanded).mkdir(parents=True, exist_ok=True)
            spawn_cmd = _build_local_docker_login_cmd(
                container_name=container_name,
                provider_name=provider_name,
                expanded_dir=expanded,
                container_dir=mount.container_dir,
                docker_image=docker_image,
                login_cmd=login_cmd,
            )
        else:
            spawn_cmd = _build_ssh_docker_login_cmd(
                node=node,
                container_name=container_name,
                provider_name=provider_name,
                node_dir=mount.node_dir,
                container_dir=mount.container_dir,
                docker_image=docker_image,
                login_cmd=login_cmd,
            )

        master_fd, slave_fd = pty.openpty()
        self._master_fd: int | None = master_fd
        try:
            self._proc = subprocess.Popen(
                spawn_cmd,
                stdin=slave_fd,
                stdout=slave_fd,
                stderr=slave_fd,
                close_fds=True,
                start_new_session=True,
            )
        except Exception:
            os.close(master_fd)
            self._master_fd = None
            raise
        finally:
            os.close(slave_fd)

        self.resize(24, 100)

    def read(self, max_bytes: int = 4096, timeout: float = 0.2) -> bytes | None:
        fd = self._master_fd
        if fd is None or self._closed:
            return b""
        try:
            ready, _, _ = select.select([fd], [], [], timeout)
        except (OSError, ValueError):
            return b""
        if not ready:
            if self._proc.poll() is not None:
                return b""
            return None
        try:
            data = os.read(fd, max_bytes)
            return data
        except OSError as exc:
            if exc.errno == errno.EIO:
                return b""
            return b""

    def write(self, data: bytes) -> None:
        fd = self._master_fd
        if fd is None or self._closed or not data:
            return
        try:
            os.write(fd, data)
        except OSError:
            pass

    def resize(self, rows: int, cols: int) -> None:
        fd = self._master_fd
        if fd is None or self._closed:
            return
        r = max(4, min(200, rows))
        c = max(20, min(400, cols))
        try:
            winsize = struct.pack("HHHH", r, c, 0, 0)
            fcntl.ioctl(fd, termios.TIOCSWINSZ, winsize)
        except OSError:
            pass

    def is_alive(self) -> bool:
        return not self._closed and self._proc.poll() is None

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            fd = self._master_fd
            self._master_fd = None

        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass

        if self._proc.poll() is None:
            try:
                self._proc.terminate()
                self._proc.wait(timeout=3)
            except (OSError, subprocess.SubprocessError):
                try:
                    self._proc.kill()
                except OSError:
                    pass

        # Best-effort force remove of the login container on the Worker Node
        try:
            if isinstance(self._runner, DockerRunner):
                self._runner._transport.exec(["docker", "rm", "-f", self.container_name], timeout=10)
        except Exception as exc:
            logger.debug("Cleanup of login container %s ignored error: %s", self.container_name, exc)


SessionFactory = Callable[
    [str, WorkerNodeConfig, Runner, str, str, list[str], SessionMount],
    InteractiveLoginSession,
]


def _default_session_factory(
    provider_name: str,
    node: WorkerNodeConfig,
    runner: Runner,
    container_name: str,
    docker_image: str,
    login_cmd: list[str],
    mount: SessionMount,
) -> InteractiveLoginSession:
    return PtyLoginSession(
        provider_name=provider_name,
        node=node,
        runner=runner,
        container_name=container_name,
        docker_image=docker_image,
        login_cmd=login_cmd,
        mount=mount,
    )


class LoginSessionManager:
    """Enforces single-active-login per Provider and strict hardcoded login commands."""

    def __init__(
        self,
        config: OrchestratorConfig,
        runners: dict[str, Runner],
        *,
        adapters: dict[str, ProviderAdapter] | None = None,
        session_factory: SessionFactory | None = None,
    ) -> None:
        self._config = config
        self._runners = runners
        self._adapters = adapters if adapters is not None else {}
        self._session_factory: SessionFactory = session_factory or _default_session_factory
        self._lock = threading.Lock()
        self._active: dict[str, InteractiveLoginSession] = {}

    def _resolve_provider_and_adapter(
        self, provider_name: str
    ) -> tuple[ProviderConfig, ProviderAdapter]:
        pc = next((p for p in self._config.providers if p.name == provider_name), None)
        if pc is None:
            raise KeyError(f"Unknown Provider: {provider_name}")
        adapter = self._adapters.get(provider_name)
        if adapter is None:
            built = build_provider_adapters([pc.model_copy(update={"enabled": True})])
            adapter = built.get(provider_name)
        if adapter is None:
            raise KeyError(f"No ProviderAdapter available for: {provider_name}")
        return pc, adapter

    def select_login_node(
        self, worker_node_name: str | None = None
    ) -> tuple[WorkerNodeConfig, Runner]:
        """Choose target Worker Node: explicit choice, else reachable local, else highest-priority online."""
        nodes = sorted(self._config.worker_nodes, key=lambda n: n.priority)
        if worker_node_name:
            node = next((n for n in nodes if n.name == worker_node_name), None)
            if node is None:
                raise KeyError(f"Unknown Worker Node: {worker_node_name}")
            runner = self._runners.get(node.name)
            if runner is None:
                raise LoginNodeUnavailableError(f"Worker Node '{node.name}' has no runner")
            tel = runner.get_telemetry()
            if not (tel.reachable and tel.docker_ready):
                raise LoginNodeUnavailableError(f"Worker Node '{node.name}' is offline or Docker is not ready")
            return node, runner

        # Prefer reachable local node first, then highest-priority reachable node
        ordered = sorted(nodes, key=lambda n: (0 if n.transport == "local" else 1, n.priority))
        for node in ordered:
            runner = self._runners.get(node.name)
            if runner is None:
                continue
            tel = runner.get_telemetry()
            if tel.reachable and tel.docker_ready:
                return node, runner
        raise LoginNodeUnavailableError("No reachable Worker Node with Docker is available")

    def start_session(
        self,
        provider_name: str,
        *,
        worker_node_name: str | None = None,
    ) -> InteractiveLoginSession:
        """Start an isolated interactive login container for one Provider (max 1 active per Provider)."""
        pc, adapter = self._resolve_provider_and_adapter(provider_name)
        node, runner = self.select_login_node(worker_node_name)
        mount = adapter.resolve_auth_mount(pc, node)
        if mount is None:
            raise ValueError(f"Provider '{provider_name}' does not support Provider Auth directory mounting")

        login_cmd = list(adapter.login_args())
        container_name = f"orch-login-{provider_name}-{uuid.uuid4().hex[:8]}"

        with self._lock:
            existing = self._active.get(provider_name)
            if existing is not None and existing.is_alive():
                raise LoginConflictError(f"Interactive login is already active for Provider '{provider_name}'")
            session = self._session_factory(
                provider_name,
                node,
                runner,
                container_name,
                self._config.universal_docker_image,
                login_cmd,
                mount,
            )
            self._active[provider_name] = session
            return session

    def get_active_session(self, provider_name: str) -> InteractiveLoginSession | None:
        with self._lock:
            sess = self._active.get(provider_name)
            if sess is not None and not sess.is_alive():
                self._active.pop(provider_name, None)
                return None
            return sess

    def close_session(self, provider_name: str, session: InteractiveLoginSession | None = None) -> None:
        with self._lock:
            current = self._active.get(provider_name)
            if session is None or current is session:
                removed = self._active.pop(provider_name, None)
            else:
                removed = session
        if removed is not None:
            removed.close()

    def forward_callback(self, provider_name: str, callback_url: str) -> tuple[int, str]:
        """Validate a loopback OAuth callback URL and forward it into the active login container."""
        safe_url = validate_loopback_callback_url(callback_url)
        session = self.get_active_session(provider_name)
        if session is None:
            raise LookupError(f"No active login session for Provider '{provider_name}'")
        runner = self._runners.get(session.worker_node)
        if runner is None:
            raise LoginNodeUnavailableError(f"Worker Node '{session.worker_node}' runner unavailable")
        return runner.forward_container_loopback_http(session.container_name, safe_url)

    def close_all(self) -> None:
        with self._lock:
            sessions = list(self._active.values())
            self._active.clear()
        for sess in sessions:
            sess.close()
