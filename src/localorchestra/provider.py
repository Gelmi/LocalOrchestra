"""ProviderAdapter interface and Claude Code implementation."""

from __future__ import annotations

import os
from abc import ABC, abstractmethod
from dataclasses import dataclass


@dataclass
class ProviderResult:
    """Outcome of a headless Provider CLI invocation."""

    success: bool
    output: str = ""
    error: str = ""


class ProviderAdapter(ABC):
    """Uniform contract for invoking a Provider headless inside a Runner."""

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
        """Normalize CLI exit status and output."""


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
            return ProviderResult(success=False, output=stdout, error=stderr or stdout)
        return ProviderResult(success=True, output=stdout)


class FakeProvider(ProviderAdapter):
    """Deterministic Provider for tests at the ProviderAdapter seam."""

    def __init__(self, provider_name: str = "claude", *, succeed: bool = True) -> None:
        self._name = provider_name
        self._succeed = succeed

    @property
    def name(self) -> str:
        return self._name

    def build_container_command(self, prompt_path: str = "/run/prompt.txt") -> list[str]:
        return ["fake-agent", "--prompt-file", prompt_path]

    def build_env(self) -> dict[str, str]:
        return {}

    def parse_result(self, returncode: int, stdout: str, stderr: str) -> ProviderResult:
        if not self._succeed or returncode != 0:
            return ProviderResult(success=False, error=stderr or "agent failed")
        return ProviderResult(success=True, output=stdout)
