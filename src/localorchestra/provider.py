"""ProviderAdapter interface and implementations for Claude, Agy/Gemini, Codex, and OpenCode."""

from __future__ import annotations

import os
import re
import shlex
from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import datetime, timezone

from localorchestra.config import ProviderConfig

_ISO_TS_RE = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})")
_RATE_LIMIT_INDICATORS = (
    "rate limit",
    "rate_limit",
    "quota exceeded",
    "too many requests",
    "429",
    "resource_exhausted",
    "usage limit",
)


@dataclass
class ProviderResult:
    """Outcome of a headless Provider CLI invocation."""

    success: bool
    output: str = ""
    error: str = ""
    rate_limited: bool = False
    reset_at: datetime | None = None


class ProviderAdapter(ABC):
    """Uniform contract for invoking a Provider headless inside a Runner."""

    def __init__(
        self,
        *,
        model: str | None = None,
        effort: str | None = None,
        env_vars: list[str] | None = None,
    ) -> None:
        self._model = model
        self._effort = effort
        self._extra_env_vars = env_vars or []

    @property
    @abstractmethod
    def name(self) -> str:
        """Canonical Provider name matching ProviderConfig.name."""

    @property
    def default_env_vars(self) -> list[str]:
        """Default environment variables forwarded for this Provider."""
        return []

    @property
    def default_container_session_dir(self) -> str | None:
        """Default path inside the container where a session directory snapshot mounts."""
        return None

    @abstractmethod
    def build_container_command(self, prompt_path: str = "/run/prompt.txt") -> list[str]:
        """Build the command executed inside the disposable Runner container."""

    def build_env(self) -> dict[str, str]:
        """Collect minimal Provider auth env vars (never GitHub credentials)."""
        keys = [*self.default_env_vars, *self._extra_env_vars]
        return {k: os.environ[k] for k in keys if os.environ.get(k)}

    def parse_result(self, returncode: int, stdout: str, stderr: str) -> ProviderResult:
        """Normalize CLI exit status, output, and rate-limit detection."""
        if returncode != 0:
            combined = f"{stderr}\n{stdout}".strip()
            rate_limited = _detect_rate_limit(combined)
            return ProviderResult(
                success=False,
                output=stdout,
                error=stderr or stdout,
                rate_limited=rate_limited,
                reset_at=_parse_reset_at(combined) if rate_limited else None,
            )
        return ProviderResult(success=True, output=stdout)


class ClaudeAdapter(ProviderAdapter):
    """Wraps `claude` CLI in headless print mode."""

    @property
    def name(self) -> str:
        return "claude"

    @property
    def default_env_vars(self) -> list[str]:
        return ["CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY"]

    def build_container_command(self, prompt_path: str = "/run/prompt.txt") -> list[str]:
        args = ["claude", "--print", "--output-format", "json", "--dangerously-skip-permissions", "--max-turns", "50"]
        if self._model:
            args.extend(["--model", self._model])
        return ["sh", "-lc", f"{shlex.join(args)} \"$(cat {shlex.quote(prompt_path)})\""]


class AgyGeminiAdapter(ProviderAdapter):
    """Wraps `agy` (Antigravity/Gemini) CLI in headless print mode."""

    @property
    def name(self) -> str:
        return "agy-gemini"

    @property
    def default_container_session_dir(self) -> str:
        return "/root/.gemini"

    def build_container_command(self, prompt_path: str = "/run/prompt.txt") -> list[str]:
        args = ["agy", "--print", "--output-format", "json", "--dangerously-skip-permissions"]
        if self._model:
            args.extend(["--model", self._model])
        if self._effort:
            args.extend(["--effort", self._effort])
        return ["sh", "-lc", f"{shlex.join(args)} \"$(cat {shlex.quote(prompt_path)})\""]


class CodexAdapter(ProviderAdapter):
    """Wraps `codex` CLI in headless exec mode."""

    @property
    def name(self) -> str:
        return "codex"

    @property
    def default_env_vars(self) -> list[str]:
        return ["OPENAI_API_KEY"]

    @property
    def default_container_session_dir(self) -> str:
        return "/root/.codex"

    def build_container_command(self, prompt_path: str = "/run/prompt.txt") -> list[str]:
        args = ["codex", "exec", "--dangerously-bypass-approvals-and-sandbox"]
        if self._model:
            args.extend(["--model", self._model])
        return ["sh", "-lc", f"{shlex.join(args)} \"$(cat {shlex.quote(prompt_path)})\""]


class OpenCodeAdapter(ProviderAdapter):
    """Wraps `opencode` CLI in headless run mode."""

    @property
    def name(self) -> str:
        return "opencode"

    @property
    def default_env_vars(self) -> list[str]:
        return ["ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GEMINI_API_KEY"]

    @property
    def default_container_session_dir(self) -> str:
        return "/root/.local/share/opencode"

    def build_container_command(self, prompt_path: str = "/run/prompt.txt") -> list[str]:
        args = ["opencode", "run"]
        if self._model:
            args.extend(["--model", self._model])
        return ["sh", "-lc", f"{shlex.join(args)} \"$(cat {shlex.quote(prompt_path)})\""]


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
        super().__init__()
        self._name = provider_name
        self._succeed = succeed
        self._rate_limited = rate_limited
        self._reset_at = reset_at

    @property
    def name(self) -> str:
        return self._name

    def build_container_command(self, prompt_path: str = "/run/prompt.txt") -> list[str]:
        return ["fake-agent", "--prompt-file", prompt_path]

    def parse_result(self, returncode: int, stdout: str, stderr: str) -> ProviderResult:
        if self._rate_limited:
            return ProviderResult(
                success=False,
                error=stderr or "rate limit",
                rate_limited=True,
                reset_at=self._reset_at,
            )
        if not self._succeed or returncode != 0:
            combined = f"{stderr}\n{stdout}".strip()
            limited = _detect_rate_limit(combined)
            return ProviderResult(
                success=False,
                error=stderr or "agent failed",
                rate_limited=limited,
                reset_at=_parse_reset_at(combined) if limited else None,
            )
        return ProviderResult(success=True, output=stdout)


_ADAPTER_REGISTRY: dict[str, type[ProviderAdapter]] = {
    "claude": ClaudeAdapter,
    "agy-gemini": AgyGeminiAdapter,
    "codex": CodexAdapter,
    "opencode": OpenCodeAdapter,
}


def build_provider_adapters(configs: list[ProviderConfig]) -> dict[str, ProviderAdapter]:
    """Instantiate configured ProviderAdapters by name/cli_command."""
    adapters: dict[str, ProviderAdapter] = {}
    for pc in configs:
        if not pc.enabled:
            continue
        cls = _ADAPTER_REGISTRY.get(pc.name) or _ADAPTER_REGISTRY.get(pc.cli_command)
        if cls:
            adapters[pc.name] = cls(model=pc.model, effort=pc.effort, env_vars=pc.env_vars)
    return adapters


def _detect_rate_limit(text: str) -> bool:
    lower = text.lower()
    return any(ind in lower for ind in _RATE_LIMIT_INDICATORS)


def _parse_reset_at(text: str) -> datetime | None:
    match = _ISO_TS_RE.search(text)
    if not match:
        return None
    try:
        dt = datetime.fromisoformat(match.group(0).replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None
