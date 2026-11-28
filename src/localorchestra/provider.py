"""ProviderAdapter interface and implementations for Claude, Agy/Gemini, Codex, and OpenCode."""

from __future__ import annotations

import json
import os
import re
import shlex
from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from localorchestra.config import ProviderConfig, WorkerNodeConfig
from localorchestra.models import SessionMount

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


@dataclass
class ProviderResult:
    """Outcome of a headless Provider CLI invocation."""

    success: bool
    output: str = ""
    error: str = ""
    rate_limited: bool = False
    reset_at: datetime | None = None
    parsed_json: dict | None = None


class ProviderAdapter(ABC):
    """Uniform contract for invoking a Provider headless inside a Runner."""

    def __init__(
        self,
        *,
        name: str | None = None,
        model: str | None = None,
        effort: str | None = None,
        env_vars: list[str] | None = None,
    ) -> None:
        self._custom_name = name
        self._model = model
        self._effort = effort
        self._extra_env_vars = env_vars or []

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

    def resolve_session_mount(
        self,
        provider_config: ProviderConfig,
        node_config: WorkerNodeConfig | None = None,
    ) -> SessionMount | None:
        """Resolve per-Worker-Node or Provider default session-directory mount."""
        node_creds = (
            node_config.provider_credentials.get(self.name) if node_config else None
        )
        session_dir = (node_creds.session_dir if node_creds and node_creds.session_dir else None) or provider_config.session_dir
        if not session_dir:
            return None
        container_dir = (
            (node_creds.container_session_dir if node_creds else None)
            or provider_config.container_session_dir
            or self.default_container_session_dir
        )
        if not container_dir:
            return None
        return SessionMount(
            node_dir=session_dir,
            container_dir=container_dir,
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

    def base_args(self, *, effort_override: str | None = None) -> list[str]:
        return [
            "claude", "--print", "--output-format", "json",
            "--dangerously-skip-permissions", "--max-turns", "50",
        ]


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

    def _format_prompt_arg(self, prompt_path: str) -> str:
        # `agy` expects the prompt bound to `--print=...` so following flags aren't swallowed as prompt text.
        return f'--print="$(cat {shlex.quote(prompt_path)})"'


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


class OpenCodeAdapter(ProviderAdapter):
    """Wraps `opencode` CLI in headless run mode."""

    @property
    def default_name(self) -> str:
        return "opencode"

    @property
    def default_env_vars(self) -> list[str]:
        return ["ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GEMINI_API_KEY"]

    @property
    def default_container_session_dir(self) -> str:
        return "/home/runner/.local/share/opencode"

    def base_args(self, *, effort_override: str | None = None) -> list[str]:
        return ["opencode", "run"]


class FakeProvider(ProviderAdapter):
    """Deterministic Provider for tests at the ProviderAdapter seam."""

    def __init__(
        self,
        provider_name: str = "claude",
        *,
        succeed: bool = True,
        rate_limited: bool = False,
        reset_at: datetime | None = None,
    ) -> None:
        super().__init__(name=provider_name)
        self._succeed = succeed
        self._rate_limited = rate_limited
        self._reset_at = reset_at

    @property
    def default_name(self) -> str:
        return "fake"

    def base_args(self, *, effort_override: str | None = None) -> list[str]:
        return ["fake-agent"]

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
            return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
        except ValueError:
            pass
    rel_match = _REL_RESET_RE.search(text)
    if rel_match and any(rel_match.group(k) for k in ("h", "m", "s")):
        hours = int(rel_match.group("h") or 0)
        minutes = int(rel_match.group("m") or 0)
        seconds = int(rel_match.group("s") or 0)
        return datetime.now(timezone.utc) + timedelta(hours=hours, minutes=minutes, seconds=seconds)
    return None
