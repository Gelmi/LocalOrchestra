"""ProviderAdapter interface and implementations for Claude, Agy/Gemini, Codex, and OpenCode."""

from __future__ import annotations

import json
import os
import re
import shlex
import urllib.error
import urllib.request
import uuid
from abc import ABC, abstractmethod
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

from localorchestra.config import ProviderConfig, WorkerNodeConfig
from localorchestra.models import QuotaBucket, QuotaGroup, QuotaSnapshot, SessionMount

if TYPE_CHECKING:
    from localorchestra.runner import Runner

HttpGetFn = Callable[[str, dict[str, str], int], tuple[int, str]]

_ISO_TS_RE = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})")
_REL_RESET_RE = re.compile(
    r"(?:resets?|retry)\s+in\s+(?:(?P<h>\d+)h)?(?:(?P<m>\d+)m)?(?:(?P<s>\d+)s)?",
    re.IGNORECASE,
)
_RATE_LIMIT_INDICATORS = (
    "rate limit",
    "rate_limit",
    "quota exceeded",
    "too many requests",
    "429",
    "resource_exhausted",
    "usage limit",
)
_FORBIDDEN_ENV_KEYS = frozenset({"GH_TOKEN", "GITHUB_TOKEN"})
_EPOCH_IDLE_CUTOFF = datetime(1970, 1, 2, tzinfo=UTC)
_CLAUDE_USAGE_URL = "https://api.anthropic.com/api/oauth/usage"
_OPENCODE_GO_USAGE_URL = "https://opencode.ai/zen/go/v1/usage"


@dataclass
class ProviderResult:
    """Outcome of a headless Provider CLI invocation."""

    success: bool
    output: str = ""
    error: str = ""
    rate_limited: bool = False
    reset_at: datetime | None = None
    parsed_json: dict | None = None


def _default_http_get(url: str, headers: dict[str, str], timeout: int) -> tuple[int, str]:
    req = urllib.request.Request(url, headers=headers, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8", errors="replace")
            return int(resp.status), body
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace") if exc.fp else ""
        return int(exc.code), body


class ProviderAdapter(ABC):
    """Uniform contract for invoking a Provider headless inside a Runner."""

    def __init__(
        self,
        *,
        name: str | None = None,
        model: str | None = None,
        effort: str | None = None,
        env_vars: list[str] | None = None,
        http_get: HttpGetFn | None = None,
    ) -> None:
        self._custom_name = name
        self._model = model
        self._effort = effort
        self._extra_env_vars = env_vars or []
        self._http_get: HttpGetFn = http_get or _default_http_get

    @property
    @abstractmethod
    def default_name(self) -> str:
        """Default Provider name when not overridden by ProviderConfig.name."""

    @property
    def name(self) -> str:
        """Canonical Provider name matching ProviderConfig.name."""
        return self._custom_name or self.default_name

    @property
    def default_env_vars(self) -> list[str]:
        """Default environment variables forwarded for this Provider."""
        return []

    @property
    def default_container_session_dir(self) -> str | None:
        """Default path inside the container where a session directory snapshot mounts."""
        return None

    @abstractmethod
    def base_args(self, *, effort_override: str | None = None) -> list[str]:
        """Base CLI arguments before optional --model and prompt substitution."""

    def login_args(self) -> list[str]:
        """Hardcoded interactive login command allowlist executed inside a login container (ADR-0005)."""
        return [self.default_name]

    def _format_prompt_arg(self, prompt_path: str) -> str:
        return f'"$(cat {shlex.quote(prompt_path)})"'

    def build_container_command(
        self,
        prompt_path: str = "/run/prompt.txt",
        *,
        model_override: str | None = None,
        effort_override: str | None = None,
    ) -> list[str]:
        """Build the command executed inside the disposable Runner container."""
        args = [*self.base_args(effort_override=effort_override)]
        model = model_override or self._model
        if model:
            args.extend(["--model", model])
        return ["sh", "-lc", f"{shlex.join(args)} {self._format_prompt_arg(prompt_path)}"]

    def build_env(
        self,
        node_config: WorkerNodeConfig | None = None,
    ) -> dict[str, str]:
        """Collect minimal Provider auth env vars for a Worker Node (never GitHub tokens)."""
        node_creds = (
            node_config.provider_credentials.get(self.name) if node_config else None
        )
        env: dict[str, str] = {}
        keys = [*self.default_env_vars, *self._extra_env_vars]
        if node_creds:
            keys.extend(node_creds.env_vars)
        for k in keys:
            if k not in _FORBIDDEN_ENV_KEYS and os.environ.get(k):
                env[k] = os.environ[k]
        if node_creds:
            for k, v in node_creds.env.items():
                if k not in _FORBIDDEN_ENV_KEYS and v:
                    env[k] = v
        return env

    def resolve_auth_mount(
        self,
        provider_config: ProviderConfig,
        node_config: WorkerNodeConfig | None = None,
    ) -> SessionMount | None:
        """Resolve canonical Provider Auth mount (explicit session_dir or Worker Node auth_base default)."""
        node_creds = (
            node_config.provider_credentials.get(self.name) if node_config else None
        )
        container_dir = (
            (node_creds.container_session_dir if node_creds else None)
            or provider_config.container_session_dir
            or self.default_container_session_dir
        )
        if not container_dir:
            return None
        session_dir = (
            (node_creds.session_dir if node_creds and node_creds.session_dir else None)
            or provider_config.session_dir
        )
        if not session_dir and node_config and node_config.auth_base:
            session_dir = f"{node_config.auth_base.rstrip('/')}/{self.name}"
        if not session_dir:
            return None
        return SessionMount(
            node_dir=session_dir,
            container_dir=container_dir,
        )

    def resolve_session_mount(
        self,
        provider_config: ProviderConfig,
        node_config: WorkerNodeConfig | None = None,
        *,
        runner: Runner | None = None,
    ) -> SessionMount | None:
        """Resolve active Provider Auth mount for Run/probe execution.

        Explicit `session_dir` overrides always mount; managed `auth_base/<provider>`
        defaults mount only when Provider Auth is present on the target Worker Node.
        """
        node_creds = (
            node_config.provider_credentials.get(self.name) if node_config else None
        )
        explicit_dir = (
            (node_creds.session_dir if node_creds and node_creds.session_dir else None)
            or provider_config.session_dir
        )
        mount = self.resolve_auth_mount(provider_config, node_config)
        if mount is None:
            return None
        if explicit_dir:
            return mount
        if runner is not None and runner.has_auth_dir(mount.node_dir):
            return mount
        return None

    def probe_quota(
        self,
        provider_config: ProviderConfig,
        node_config: WorkerNodeConfig | None,
        runner: Runner | None,
        *,
        docker_image: str,
        timeout_seconds: int = 30,
    ) -> QuotaSnapshot:
        """Collect a point-in-time Quota Snapshot for this Provider."""
        return QuotaSnapshot(
            provider=self.name,
            fetched_at=datetime.now(UTC),
            unavailable_reason="Quota probing is not supported for this Provider",
        )

    def parse_result(
        self,
        returncode: int,
        stdout: str,
        stderr: str,
        *,
        missing_summary: bool = False,
    ) -> ProviderResult:
        """Normalize CLI exit status, structured JSON output, and rate-limit detection."""
        parsed_json = _try_parse_json(stdout)
        json_error = _extract_json_error(parsed_json) if parsed_json else ""
        combined = "\n".join(part for part in (stderr, json_error, stdout) if part).strip()
        rate_limited = _detect_rate_limit(combined)
        failed = returncode != 0 or bool(json_error) or rate_limited or missing_summary

        if failed:
            return ProviderResult(
                success=False,
                output=stdout,
                error=stderr or json_error or stdout,
                rate_limited=rate_limited,
                reset_at=_parse_reset_at(combined) if rate_limited else None,
                parsed_json=parsed_json,
            )
        return ProviderResult(success=True, output=stdout, parsed_json=parsed_json)


class ClaudeAdapter(ProviderAdapter):
    """Wraps `claude` CLI in headless print mode."""

    @property
    def default_name(self) -> str:
        return "claude"

    @property
    def default_env_vars(self) -> list[str]:
        return ["CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY"]

    @property
    def default_container_session_dir(self) -> str:
        return "/home/runner/.claude"

    def base_args(self, *, effort_override: str | None = None) -> list[str]:
        return [
            "claude", "--print", "--output-format", "json",
            "--dangerously-skip-permissions", "--max-turns", "50",
        ]

    def login_args(self) -> list[str]:
        return ["claude"]

    def probe_quota(
        self,
        provider_config: ProviderConfig,
        node_config: WorkerNodeConfig | None,
        runner: Runner | None,
        *,
        docker_image: str,
        timeout_seconds: int = 30,
    ) -> QuotaSnapshot:
        now = datetime.now(UTC)
        env = self.build_env(node_config)
        session_mount = self.resolve_session_mount(provider_config, node_config, runner=runner)

        token, from_setup_token = _resolve_claude_oauth_token(session_mount, env, runner)
        if not token:
            if env.get("ANTHROPIC_API_KEY"):
                reason = "Pay-as-you-go ANTHROPIC_API_KEY does not expose subscription quota windows"
            else:
                reason = "No Claude OAuth credentials configured (configure session_dir with .credentials.json)"
            return QuotaSnapshot(provider=self.name, fetched_at=now, unavailable_reason=reason)

        headers = {
            "Authorization": f"Bearer {token}",
            "anthropic-beta": "oauth-2025-04-20",
            "User-Agent": "claude-code/localorchestra",
            "Accept": "application/json",
        }
        try:
            status, body = self._http_get(_CLAUDE_USAGE_URL, headers, min(timeout_seconds, 15))
        except Exception as exc:
            return QuotaSnapshot(
                provider=self.name,
                fetched_at=now,
                unavailable_reason=_sanitize_reason(f"Anthropic usage request failed: {exc}", [token]),
            )

        if status == 403:
            reason = (
                "Claude OAuth token lacks user:profile scope (setup-token is not supported for /api/oauth/usage)"
                if from_setup_token
                else "Anthropic usage endpoint rejected credentials (HTTP 403)"
            )
            return QuotaSnapshot(provider=self.name, fetched_at=now, unavailable_reason=reason)
        if status == 429:
            return QuotaSnapshot(
                provider=self.name,
                fetched_at=now,
                unavailable_reason="Anthropic usage API rate-limited (HTTP 429)",
            )
        if status != 200:
            return QuotaSnapshot(
                provider=self.name,
                fetched_at=now,
                unavailable_reason=f"Anthropic usage endpoint returned HTTP {status}",
            )
        return parse_claude_quota_json(self.name, body, now=now)


class AgyGeminiAdapter(ProviderAdapter):
    """Wraps `agy` (Antigravity/Gemini) CLI in headless print mode."""

    @property
    def default_name(self) -> str:
        return "agy-gemini"

    @property
    def default_container_session_dir(self) -> str:
        return "/home/runner/.gemini"

    def base_args(self, *, effort_override: str | None = None) -> list[str]:
        args = ["agy", "--output-format", "json", "--dangerously-skip-permissions"]
        effort = effort_override or self._effort
        if effort:
            args.extend(["--effort", effort])
        return args

    def login_args(self) -> list[str]:
        return ["agy"]

    def _format_prompt_arg(self, prompt_path: str) -> str:
        # `agy` expects the prompt bound to `--print=...` so following flags aren't swallowed as prompt text.
        return f'--print="$(cat {shlex.quote(prompt_path)})"'

    def probe_quota(
        self,
        provider_config: ProviderConfig,
        node_config: WorkerNodeConfig | None,
        runner: Runner | None,
        *,
        docker_image: str,
        timeout_seconds: int = 30,
    ) -> QuotaSnapshot:
        now = datetime.now(UTC)
        if runner is None:
            return QuotaSnapshot(
                provider=self.name,
                fetched_at=now,
                unavailable_reason="No reachable Worker Node available for quota probe",
            )
        session_mount = self.resolve_session_mount(provider_config, node_config, runner=runner)
        probe_res = runner.run_probe(
            probe_id=f"{self.name}-{uuid.uuid4().hex[:8]}",
            cmd=["agy", "--output-format", "json", "--print=/usage"],
            provider_env=self.build_env(node_config),
            docker_image=docker_image,
            timeout_seconds=timeout_seconds,
            session_mount=session_mount,
        )
        if probe_res.returncode != 0:
            reason = _sanitize_reason(
                probe_res.error or probe_res.stderr or f"agy probe exited {probe_res.returncode}"
            )
            return QuotaSnapshot(provider=self.name, fetched_at=now, unavailable_reason=reason)
        return parse_agy_quota_json(self.name, probe_res.stdout, now=now)


class CodexAdapter(ProviderAdapter):
    """Wraps `codex` CLI in headless exec mode."""

    @property
    def default_name(self) -> str:
        return "codex"

    @property
    def default_env_vars(self) -> list[str]:
        return ["OPENAI_API_KEY"]

    @property
    def default_container_session_dir(self) -> str:
        return "/home/runner/.codex"

    def base_args(self, *, effort_override: str | None = None) -> list[str]:
        return ["codex", "exec", "--dangerously-bypass-approvals-and-sandbox"]

    def login_args(self) -> list[str]:
        return ["codex", "login", "--device-auth"]

    def probe_quota(
        self,
        provider_config: ProviderConfig,
        node_config: WorkerNodeConfig | None,
        runner: Runner | None,
        *,
        docker_image: str,
        timeout_seconds: int = 30,
    ) -> QuotaSnapshot:
        now = datetime.now(UTC)
        session_mount = self.resolve_session_mount(provider_config, node_config, runner=runner)
        if session_mount is None:
            return QuotaSnapshot(
                provider=self.name,
                fetched_at=now,
                unavailable_reason="Requires ChatGPT subscription session_dir (~/.codex); unavailable in OPENAI_API_KEY mode",
            )
        if runner is None:
            return QuotaSnapshot(
                provider=self.name,
                fetched_at=now,
                unavailable_reason="No reachable Worker Node available for quota probe",
            )
        rpc_messages = "\n".join(
            [
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "initialize",
                        "params": {"clientInfo": {"name": "localorchestra", "version": "0.1.0"}},
                    }
                ),
                json.dumps({"jsonrpc": "2.0", "method": "initialized", "params": {}}),
                json.dumps({"jsonrpc": "2.0", "id": 2, "method": "account/rateLimits/read", "params": {}}),
            ]
        ) + "\n"
        probe_res = runner.run_probe(
            probe_id=f"{self.name}-{uuid.uuid4().hex[:8]}",
            cmd=["sh", "-lc", "codex app-server < /run/probe_stdin.txt"],
            provider_env=self.build_env(node_config),
            docker_image=docker_image,
            timeout_seconds=timeout_seconds,
            session_mount=session_mount,
            stdin_data=rpc_messages,
        )
        if probe_res.returncode != 0 and not probe_res.stdout.strip():
            reason = _sanitize_reason(
                probe_res.error or probe_res.stderr or f"codex app-server exited {probe_res.returncode}"
            )
            return QuotaSnapshot(provider=self.name, fetched_at=now, unavailable_reason=reason)
        return parse_codex_quota_jsonrpc(self.name, probe_res.stdout, stderr=probe_res.stderr, now=now)


class OpenCodeAdapter(ProviderAdapter):
    """Wraps `opencode` CLI in headless run mode."""

    @property
    def default_name(self) -> str:
        return "opencode"

    @property
    def default_env_vars(self) -> list[str]:
        return ["ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GEMINI_API_KEY", "OPENCODE_API_KEY", "OPENCODE_GO_API_KEY"]

    @property
    def default_container_session_dir(self) -> str:
        return "/home/runner/.local/share/opencode"

    def base_args(self, *, effort_override: str | None = None) -> list[str]:
        return ["opencode", "run"]

    def login_args(self) -> list[str]:
        return ["opencode", "auth", "login"]

    def probe_quota(
        self,
        provider_config: ProviderConfig,
        node_config: WorkerNodeConfig | None,
        runner: Runner | None,
        *,
        docker_image: str,
        timeout_seconds: int = 30,
    ) -> QuotaSnapshot:
        now = datetime.now(UTC)
        env = self.build_env(node_config)
        session_mount = self.resolve_session_mount(provider_config, node_config, runner=runner)
        api_key = _resolve_opencode_go_key(session_mount, env, runner)
        if not api_key:
            return QuotaSnapshot(
                provider=self.name,
                fetched_at=now,
                unavailable_reason="Subscription quota is only available for OpenCode Go; unavailable with BYO API keys",
            )

        headers = {
            "Authorization": f"Bearer {api_key}",
            "Accept": "application/json",
        }
        try:
            status, body = self._http_get(_OPENCODE_GO_USAGE_URL, headers, min(timeout_seconds, 15))
        except Exception as exc:
            return QuotaSnapshot(
                provider=self.name,
                fetched_at=now,
                unavailable_reason=_sanitize_reason(f"OpenCode Go usage request failed: {exc}", [api_key]),
            )

        if status == 429:
            return QuotaSnapshot(
                provider=self.name,
                fetched_at=now,
                unavailable_reason="OpenCode Go usage API rate-limited (HTTP 429)",
            )
        if status in (401, 403):
            return QuotaSnapshot(
                provider=self.name,
                fetched_at=now,
                unavailable_reason=f"OpenCode Go usage endpoint rejected credentials (HTTP {status})",
            )
        if status != 200:
            return QuotaSnapshot(
                provider=self.name,
                fetched_at=now,
                unavailable_reason=f"OpenCode Go usage endpoint returned HTTP {status}",
            )
        return parse_opencode_quota_json(self.name, body, now=now)


class FakeProvider(ProviderAdapter):
    """Deterministic Provider for tests at the ProviderAdapter seam."""

    def __init__(
        self,
        provider_name: str = "claude",
        *,
        succeed: bool = True,
        rate_limited: bool = False,
        reset_at: datetime | None = None,
        quota_snapshot: QuotaSnapshot | None = None,
    ) -> None:
        super().__init__(name=provider_name)
        self._succeed = succeed
        self._rate_limited = rate_limited
        self._reset_at = reset_at
        self.quota_snapshot = quota_snapshot
        self.quota_probe_count = 0

    @property
    def default_name(self) -> str:
        return "fake"

    def base_args(self, *, effort_override: str | None = None) -> list[str]:
        return ["fake-agent"]

    def login_args(self) -> list[str]:
        return ["fake-agent", "login"]

    def build_container_command(
        self,
        prompt_path: str = "/run/prompt.txt",
        *,
        model_override: str | None = None,
        effort_override: str | None = None,
    ) -> list[str]:
        cmd = ["fake-agent", "--prompt-file", prompt_path]
        if model_override:
            cmd.extend(["--model", model_override])
        if effort_override:
            cmd.extend(["--effort", effort_override])
        return cmd

    def probe_quota(
        self,
        provider_config: ProviderConfig,
        node_config: WorkerNodeConfig | None,
        runner: Runner | None,
        *,
        docker_image: str,
        timeout_seconds: int = 30,
    ) -> QuotaSnapshot:
        self.quota_probe_count += 1
        if self.quota_snapshot is not None:
            return self.quota_snapshot.model_copy(
                update={"provider": self.name, "fetched_at": datetime.now(UTC)}
            )
        return super().probe_quota(
            provider_config,
            node_config,
            runner,
            docker_image=docker_image,
            timeout_seconds=timeout_seconds,
        )

    def parse_result(
        self,
        returncode: int,
        stdout: str,
        stderr: str,
        *,
        missing_summary: bool = False,
    ) -> ProviderResult:
        if self._rate_limited:
            return ProviderResult(
                success=False,
                error=stderr or "rate limit",
                rate_limited=True,
                reset_at=self._reset_at,
            )
        res = super().parse_result(
            returncode if self._succeed else (returncode or 1),
            stdout,
            stderr or ("" if self._succeed else "agent failed"),
            missing_summary=missing_summary,
        )
        return res


_ADAPTER_REGISTRY: dict[str, type[ProviderAdapter]] = {
    "claude": ClaudeAdapter,
    "agy-gemini": AgyGeminiAdapter,
    "codex": CodexAdapter,
    "opencode": OpenCodeAdapter,
}


def build_provider_adapters(configs: list[ProviderConfig]) -> dict[str, ProviderAdapter]:
    """Instantiate configured ProviderAdapters keyed by ProviderConfig.name."""
    adapters: dict[str, ProviderAdapter] = {}
    for pc in configs:
        if not pc.enabled:
            continue
        cls = _ADAPTER_REGISTRY.get(pc.name) or _ADAPTER_REGISTRY.get(pc.cli_command)
        if cls:
            adapters[pc.name] = cls(
                name=pc.name,
                model=pc.model,
                effort=pc.effort,
                env_vars=pc.env_vars,
            )
    return adapters


# -- Quota Snapshot parsers & helpers -----------------------------------------


def parse_agy_quota_json(
    provider_name: str,
    stdout: str,
    *,
    now: datetime | None = None,
) -> QuotaSnapshot:
    """Parse `agy --output-format json --print=/usage` output into a QuotaSnapshot."""
    ts = now or datetime.now(UTC)
    payload = _try_parse_json(stdout)
    if payload is None:
        return QuotaSnapshot(
            provider=provider_name,
            fetched_at=ts,
            unavailable_reason="Invalid JSON returned by agy /usage probe",
        )
    if payload.get("status") not in (None, "SUCCESS") or payload.get("is_error") is True:
        err = _extract_json_error(payload) or f"agy /usage status={payload.get('status')}"
        return QuotaSnapshot(
            provider=provider_name,
            fetched_at=ts,
            unavailable_reason=_sanitize_reason(err),
        )

    command = payload.get("command")
    data = command.get("data") if isinstance(command, dict) else None
    raw_groups = data.get("groups") if isinstance(data, dict) else None
    if not isinstance(raw_groups, list) or not raw_groups:
        return QuotaSnapshot(
            provider=provider_name,
            fetched_at=ts,
            unavailable_reason="No quota groups returned by agy /usage",
        )

    groups: list[QuotaGroup] = []
    for raw_group in raw_groups:
        if not isinstance(raw_group, dict):
            continue
        group_name = str(raw_group.get("name") or "Default")
        buckets: list[QuotaBucket] = []
        for idx, raw_bucket in enumerate(raw_group.get("buckets") or []):
            if not isinstance(raw_bucket, dict):
                continue
            raw_frac = raw_bucket.get("remaining_fraction")
            if not isinstance(raw_frac, (int, float)):
                continue
            buckets.append(
                QuotaBucket(
                    id=str(raw_bucket.get("id") or f"{group_name}-{idx}"),
                    name=str(raw_bucket.get("name") or raw_bucket.get("window") or "Quota"),
                    window=str(raw_bucket.get("window") or ""),
                    remaining_fraction=_clamp_fraction(float(raw_frac)),
                    reset_time=_parse_quota_reset(raw_bucket.get("reset_time"), now=ts),
                    description=str(raw_bucket.get("description") or ""),
                )
            )
        if buckets:
            groups.append(QuotaGroup(name=group_name, buckets=buckets))

    if not groups:
        return QuotaSnapshot(
            provider=provider_name,
            fetched_at=ts,
            unavailable_reason="No valid quota buckets returned by agy /usage",
        )
    return QuotaSnapshot(provider=provider_name, fetched_at=ts, groups=groups)


def parse_codex_quota_jsonrpc(
    provider_name: str,
    stdout: str,
    *,
    stderr: str = "",
    now: datetime | None = None,
) -> QuotaSnapshot:
    """Parse `codex app-server` JSON-RPC `account/rateLimits/read` stdout into a QuotaSnapshot."""
    ts = now or datetime.now(UTC)
    result_obj: dict[str, Any] | None = None
    rpc_error: str = ""

    for line in stdout.splitlines():
        text = line.strip()
        if not text.startswith("{"):
            continue
        try:
            msg = json.loads(text)
        except json.JSONDecodeError:
            continue
        if not isinstance(msg, dict):
            continue
        if msg.get("id") == 2:
            if isinstance(msg.get("error"), dict):
                rpc_error = str(msg["error"].get("message") or msg["error"])
            elif isinstance(msg.get("result"), dict):
                result_obj = msg["result"]
                break
        elif isinstance(msg.get("result"), dict) and any(
            k in msg["result"] for k in ("rateLimits", "rate_limits", "rate_limit")
        ):
            result_obj = msg["result"]

    if rpc_error:
        return QuotaSnapshot(
            provider=provider_name,
            fetched_at=ts,
            unavailable_reason=_sanitize_reason(f"Codex rateLimits error: {rpc_error}"),
        )
    if result_obj is None:
        combined = (stderr or stdout).strip()
        if _detect_rate_limit(combined):
            return QuotaSnapshot(
                provider=provider_name,
                fetched_at=ts,
                unavailable_reason="Codex rate-limit probe was rate-limited",
            )
        return QuotaSnapshot(
            provider=provider_name,
            fetched_at=ts,
            unavailable_reason="No account/rateLimits/read response from codex app-server",
        )

    groups: list[QuotaGroup] = []
    rl = (
        result_obj.get("rateLimits")
        or result_obj.get("rate_limits")
        or result_obj.get("rate_limit")
        or result_obj
    )
    if isinstance(rl, dict):
        plan = str(rl.get("planType") or rl.get("plan_type") or result_obj.get("plan_type") or "").strip()
        group_name = f"Codex ({plan})" if plan else "Codex Subscription"
        buckets = _extract_codex_windows(rl, prefix="codex", now=ts)
        if buckets:
            groups.append(QuotaGroup(name=group_name, buckets=buckets))

    extra = (
        result_obj.get("rateLimitsByLimitId")
        or result_obj.get("additionalRateLimits")
        or result_obj.get("additional_rate_limits")
    )
    if isinstance(extra, dict):
        for limit_id, entry in extra.items():
            if isinstance(entry, dict):
                buckets = _extract_codex_windows(entry, prefix=str(limit_id), now=ts)
                if buckets:
                    groups.append(QuotaGroup(name=str(entry.get("limitName") or limit_id), buckets=buckets))
    elif isinstance(extra, list):
        for idx, entry in enumerate(extra):
            if isinstance(entry, dict):
                inner = entry.get("rate_limit") or entry.get("rateLimits") or entry
                if isinstance(inner, dict):
                    label = str(entry.get("limit_name") or entry.get("limitName") or f"Additional {idx + 1}")
                    buckets = _extract_codex_windows(inner, prefix=f"extra-{idx}", now=ts)
                    if buckets:
                        groups.append(QuotaGroup(name=label, buckets=buckets))

    if not groups:
        return QuotaSnapshot(
            provider=provider_name,
            fetched_at=ts,
            unavailable_reason="No rate-limit windows found in Codex response",
        )
    return QuotaSnapshot(provider=provider_name, fetched_at=ts, groups=groups)


def _extract_codex_windows(rl: dict[str, Any], *, prefix: str, now: datetime) -> list[QuotaBucket]:
    buckets: list[QuotaBucket] = []
    pairs = (
        ("primary", rl.get("primary") or rl.get("primary_window")),
        ("secondary", rl.get("secondary") or rl.get("secondary_window")),
    )
    for slot_name, win in pairs:
        if not isinstance(win, dict):
            continue
        used_pct = win.get("usedPercent")
        if used_pct is None:
            used_pct = win.get("used_percent")
        if not isinstance(used_pct, (int, float)):
            continue
        window_mins = win.get("windowDurationMins")
        if window_mins is None and isinstance(win.get("limit_window_seconds"), (int, float)):
            window_mins = int(win["limit_window_seconds"]) // 60
        window_code, display_name = _format_window_minutes(
            int(window_mins) if isinstance(window_mins, (int, float)) else None,
            fallback=slot_name,
        )
        reset_raw = win.get("resetsAt") if "resetsAt" in win else win.get("reset_at")
        reset_dt = _parse_quota_reset(reset_raw, now=now)
        if reset_dt is None and isinstance(win.get("reset_after_seconds"), (int, float)):
            secs = float(win["reset_after_seconds"])
            if secs > 0:
                reset_dt = now + timedelta(seconds=secs)
        buckets.append(
            QuotaBucket(
                id=f"{prefix}-{slot_name}",
                name=display_name,
                window=window_code,
                remaining_fraction=_clamp_fraction(1.0 - float(used_pct) / 100.0),
                reset_time=reset_dt,
            )
        )
    return buckets


def parse_claude_quota_json(
    provider_name: str,
    raw_body: str,
    *,
    now: datetime | None = None,
) -> QuotaSnapshot:
    """Parse Anthropic `/api/oauth/usage` JSON into a normalized `% remaining` QuotaSnapshot."""
    ts = now or datetime.now(UTC)
    payload = _try_parse_json(raw_body)
    if payload is None:
        return QuotaSnapshot(
            provider=provider_name,
            fetched_at=ts,
            unavailable_reason="Invalid JSON returned by Anthropic usage endpoint",
        )

    known_labels = {
        "five_hour": ("5h", "Five Hour Limit"),
        "seven_day": ("weekly", "Weekly Limit"),
        "seven_day_sonnet": ("weekly-sonnet", "Weekly Limit (Sonnet)"),
        "seven_day_opus": ("weekly-opus", "Weekly Limit (Opus)"),
        "seven_day_oauth_apps": ("weekly-oauth", "Weekly Limit (OAuth Apps)"),
    }
    buckets: list[QuotaBucket] = []
    for key, val in payload.items():
        if not isinstance(val, dict):
            continue
        util = val.get("utilization")
        if not isinstance(util, (int, float)):
            continue
        window_code, label = known_labels.get(
            key, (key.replace("_", "-"), key.replace("_", " ").title())
        )
        buckets.append(
            QuotaBucket(
                id=f"claude-{key}",
                name=label,
                window=window_code,
                remaining_fraction=_clamp_fraction(1.0 - float(util) / 100.0),
                reset_time=_parse_quota_reset(val.get("resets_at") or val.get("reset_at"), now=ts),
            )
        )

    if not buckets:
        return QuotaSnapshot(
            provider=provider_name,
            fetched_at=ts,
            unavailable_reason="No quota windows returned by Anthropic usage endpoint",
        )
    return QuotaSnapshot(
        provider=provider_name,
        fetched_at=ts,
        groups=[QuotaGroup(name="Claude Subscription", buckets=buckets)],
    )


def parse_opencode_quota_json(
    provider_name: str,
    raw_body: str,
    *,
    now: datetime | None = None,
) -> QuotaSnapshot:
    """Parse OpenCode Go `/zen/go/v1/usage` JSON into a normalized `% remaining` QuotaSnapshot."""
    ts = now or datetime.now(UTC)
    payload = _try_parse_json(raw_body)
    if payload is None:
        return QuotaSnapshot(
            provider=provider_name,
            fetched_at=ts,
            unavailable_reason="Invalid JSON returned by OpenCode Go usage endpoint",
        )

    buckets: list[QuotaBucket] = []

    def _add_bucket(bucket_id: str, label: str, window: str, item: dict[str, Any]) -> None:
        remaining: float | None = None
        if isinstance(item.get("remaining_fraction"), (int, float)):
            remaining = float(item["remaining_fraction"])
        elif isinstance(item.get("remaining_percent"), (int, float)):
            remaining = float(item["remaining_percent"]) / 100.0
        elif isinstance(item.get("used_percent"), (int, float)):
            remaining = 1.0 - float(item["used_percent"]) / 100.0
        elif isinstance(item.get("utilization"), (int, float)):
            remaining = 1.0 - float(item["utilization"]) / 100.0
        elif isinstance(item.get("used"), (int, float)) and isinstance(item.get("limit"), (int, float)) and item["limit"] > 0:
            remaining = 1.0 - float(item["used"]) / float(item["limit"])
        if remaining is None:
            return
        reset_raw = item.get("reset_time") or item.get("resets_at") or item.get("reset_at")
        buckets.append(
            QuotaBucket(
                id=bucket_id,
                name=label,
                window=window,
                remaining_fraction=_clamp_fraction(remaining),
                reset_time=_parse_quota_reset(reset_raw, now=ts),
            )
        )

    raw_list = payload.get("limits") or payload.get("windows") or payload.get("buckets")
    if isinstance(raw_list, list):
        for idx, item in enumerate(raw_list):
            if isinstance(item, dict):
                w = str(item.get("window") or item.get("id") or f"window-{idx}")
                label = str(item.get("name") or w.replace("_", " ").title())
                _add_bucket(f"opencode-{w}", label, w, item)
    else:
        for key, val in payload.items():
            if isinstance(val, dict):
                label = str(val.get("name") or key.replace("_", " ").title())
                _add_bucket(f"opencode-{key}", label, key, val)

    if not buckets:
        return QuotaSnapshot(
            provider=provider_name,
            fetched_at=ts,
            unavailable_reason="No quota windows returned by OpenCode Go usage endpoint",
        )
    return QuotaSnapshot(
        provider=provider_name,
        fetched_at=ts,
        groups=[QuotaGroup(name="OpenCode Go", buckets=buckets)],
    )


def _read_session_json(
    session_mount: SessionMount | None,
    filename: str,
    runner: Runner | None,
) -> dict[str, Any] | None:
    if session_mount is None:
        return None
    full_path = f"{session_mount.node_dir.rstrip('/')}/{filename}"
    raw: str | None = None
    if runner is not None:
        raw = runner.read_node_file(full_path)
    if raw is None:
        local_path = Path(full_path).expanduser()
        if local_path.is_file():
            try:
                raw = local_path.read_text(encoding="utf-8")
            except OSError:
                return None
    if not raw:
        return None
    return _try_parse_json(raw)


def _resolve_claude_oauth_token(
    session_mount: SessionMount | None,
    env: dict[str, str],
    runner: Runner | None,
) -> tuple[str | None, bool]:
    creds = _read_session_json(session_mount, ".credentials.json", runner)
    if isinstance(creds, dict):
        oauth = creds.get("claudeAiOauth")
        if isinstance(oauth, dict) and isinstance(oauth.get("accessToken"), str) and oauth["accessToken"]:
            return oauth["accessToken"], False
        if isinstance(creds.get("access_token"), str) and creds["access_token"]:
            return creds["access_token"], False
    env_token = env.get("CLAUDE_CODE_OAUTH_TOKEN")
    if env_token:
        return env_token, True
    return None, False


def _resolve_opencode_go_key(
    session_mount: SessionMount | None,
    env: dict[str, str],
    runner: Runner | None,
) -> str | None:
    for env_key in ("OPENCODE_GO_API_KEY", "OPENCODE_API_KEY"):
        if env.get(env_key):
            return env[env_key]
    auth = _read_session_json(session_mount, "auth.json", runner)
    if isinstance(auth, dict):
        for section_key in ("opencode-go", "opencode", "zen"):
            section = auth.get(section_key)
            if isinstance(section, dict):
                for field in ("key", "api_key", "apiKey", "token", "access"):
                    val = section.get(field)
                    if isinstance(val, str) and val:
                        return val
            elif isinstance(section, str) and section:
                return section
    return None


def _clamp_fraction(value: float) -> float:
    return max(0.0, min(1.0, value))


def _parse_quota_reset(raw: Any, *, now: datetime) -> datetime | None:
    if raw is None or raw == "":
        return None
    dt: datetime | None = None
    if isinstance(raw, (int, float)):
        if raw <= 0:
            return None
        try:
            dt = datetime.fromtimestamp(float(raw), tz=UTC)
        except (OSError, OverflowError, ValueError):
            return None
    elif isinstance(raw, str):
        try:
            parsed = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
            dt = parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)
        except ValueError:
            return None
    if dt is None or dt <= _EPOCH_IDLE_CUTOFF:
        return None
    return dt


def _format_window_minutes(minutes: int | None, *, fallback: str) -> tuple[str, str]:
    if minutes is None or minutes <= 0:
        return fallback, f"{fallback.title()} Window"
    if minutes == 300:
        return "5h", "Five Hour Limit"
    if minutes == 10080:
        return "weekly", "Weekly Limit"
    if minutes % 1440 == 0:
        days = minutes // 1440
        return f"{days}d", f"{days}-Day Limit"
    if minutes % 60 == 0:
        hours = minutes // 60
        return f"{hours}h", f"{hours}-Hour Limit"
    return f"{minutes}m", f"{minutes}-Minute Limit"


def _sanitize_reason(text: str, secrets: list[str] | None = None, *, max_len: int = 200) -> str:
    cleaned = " ".join(text.strip().split())
    for secret in secrets or ():
        if secret and len(secret) >= 6:
            cleaned = cleaned.replace(secret, "[redacted]")
    cleaned = re.sub(r"Bearer\s+\S+", "Bearer [redacted]", cleaned, flags=re.IGNORECASE)
    if len(cleaned) > max_len:
        cleaned = cleaned[: max_len - 3] + "..."
    return cleaned or "Quota probe failed"


def _try_parse_json(stdout: str) -> dict | None:
    text = stdout.strip()
    if not text.startswith("{"):
        return None
    try:
        data = json.loads(text)
        return data if isinstance(data, dict) else None
    except json.JSONDecodeError:
        return None


def _extract_json_error(payload: dict) -> str:
    if payload.get("is_error") is True:
        return str(payload.get("result") or payload.get("error") or "provider error")
    if isinstance(payload.get("error"), str):
        return payload["error"]
    return ""


def _detect_rate_limit(text: str) -> bool:
    lower = text.lower()
    return any(ind in lower for ind in _RATE_LIMIT_INDICATORS)


def _parse_reset_at(text: str) -> datetime | None:
    match = _ISO_TS_RE.search(text)
    if match:
        try:
            dt = datetime.fromisoformat(match.group(0).replace("Z", "+00:00"))
            return dt if dt.tzinfo else dt.replace(tzinfo=UTC)
        except ValueError:
            pass
    rel_match = _REL_RESET_RE.search(text)
    if rel_match and any(rel_match.group(k) for k in ("h", "m", "s")):
        hours = int(rel_match.group("h") or 0)
        minutes = int(rel_match.group("m") or 0)
        seconds = int(rel_match.group("s") or 0)
        return datetime.now(UTC) + timedelta(hours=hours, minutes=minutes, seconds=seconds)
    return None
