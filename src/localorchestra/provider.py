"""ProviderAdapter interface and Claude Code implementation.

A ProviderAdapter wraps a single AI CLI, translating Task prompts,
timeouts, output parsing, and rate-limit detection into a uniform contract.
"""

from __future__ import annotations

import os
from abc import ABC, abstractmethod
from dataclasses import dataclass


@dataclass
class ProviderResult:
    """Outcome of a headless agent CLI invocation."""

    success: bool
    output: str = ""
    error: str = ""
    rate_limited: bool = False


class ProviderAdapter(ABC):
    """Uniform contract for invoking an AI coding agent headless."""

    @property
    @abstractmethod
    def name(self) -> str:
        """Canonical Provider name matching ProviderConfig.name."""

    @abstractmethod
    def build_container_command(self, prompt_path: str = "/run/prompt.txt") -> list[str]:
        """Build the command executed inside the disposable Runner container."""

    @abstractmethod
    def build_env(self) -> dict[str, str]:
        """Collect minimal Provider auth env vars (never GitHub credentials)."""

    @abstractmethod
    def parse_result(self, returncode: int, stdout: str, stderr: str) -> ProviderResult:
        """Normalize CLI exit status, output, and rate-limit detection."""


class ClaudeAdapter(ProviderAdapter):
    """Wraps `claude` CLI in headless print mode."""

    @property
    def name(self) -> str:
        return "claude"

    def build_container_command(self, prompt_path: str = "/run/prompt.txt") -> list[str]:
        return [
            "sh",
            "-lc",
            f'claude --print --output-format json --dangerously-skip-permissions --max-turns 50 "$(cat {prompt_path})"',
        ]

    def build_env(self) -> dict[str, str]:
        token = os.environ.get("CLAUDE_CODE_OAUTH_TOKEN", "")
        return {"CLAUDE_CODE_OAUTH_TOKEN": token} if token else {}

    def parse_result(self, returncode: int, stdout: str, stderr: str) -> ProviderResult:
        if returncode != 0:
            combined = f"{stderr}\n{stdout}"
            return ProviderResult(
                success=False,
                output=stdout,
                error=stderr or stdout,
                rate_limited=_detect_rate_limit(combined),
            )
        return ProviderResult(success=True, output=stdout)


# ---------------------------------------------------------------------------
# Fake for tests
# ---------------------------------------------------------------------------


class FakeProvider(ProviderAdapter):
    """Deterministic provider for tests at the ProviderAdapter seam."""

    def __init__(
        self,
        provider_name: str = "claude",
        *,
        succeed: bool = True,
        rate_limited: bool = False,
    ) -> None:
        self._name = provider_name
        self._succeed = succeed
        self._rate_limited = rate_limited

    @property
    def name(self) -> str:
        return self._name

    def build_container_command(self, prompt_path: str = "/run/prompt.txt") -> list[str]:
        return ["fake-agent", "--prompt-file", prompt_path]

    def build_env(self) -> dict[str, str]:
        return {}

    def parse_result(self, returncode: int, stdout: str, stderr: str) -> ProviderResult:
        if self._rate_limited:
            return ProviderResult(success=False, error="rate limit", rate_limited=True)
        if not self._succeed or returncode != 0:
            return ProviderResult(success=False, error=stderr or "agent failed")
        return ProviderResult(success=True, output=stdout)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _detect_rate_limit(text: str) -> bool:
    """Check if CLI output indicates a rate limit or quota error."""
    indicators = [
        "rate limit",
        "rate_limit",
        "quota exceeded",
        "too many requests",
        "429",
        "resource_exhausted",
    ]
    lower = text.lower()
    return any(ind in lower for ind in indicators)
