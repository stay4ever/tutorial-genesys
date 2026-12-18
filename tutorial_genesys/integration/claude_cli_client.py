"""LLM client with two interchangeable backends.

* ``cli``: the local `claude` CLI (Claude.ai subscription). Unattended runs need
  a long-lived token from `claude setup-token`, passed as CLAUDE_CODE_OAUTH_TOKEN.
* ``api``: the Anthropic SDK, selected when ANTHROPIC_API_KEY is set.

``CLAUDE_BACKEND`` (auto|cli|api) overrides the choice; ``auto`` prefers the API
when a key exists. Errors always carry the real message returned by the backend.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
from dataclasses import dataclass, field

logger = logging.getLogger(__name__)

_AUTH_MARKERS = (
    "authenticate", "oauth", "not logged in", "please run /login", "claude login",
    "invalid api key", "invalid x-api-key", "401", "unauthorized", "expired",
)
_PREFLIGHT_PROMPT = "Reply with the single word: ok"


class ClaudeCLIError(RuntimeError):
    """Raised when the LLM backend is unavailable or returns an error."""


class ClaudeAuthError(ClaudeCLIError):
    """Raised when the backend rejects our credentials (expired login, bad key)."""


def looks_like_auth_error(text: str) -> bool:
    lowered = (text or "").lower()
    return any(marker in lowered for marker in _AUTH_MARKERS)


def _raise_for_failure(detail: str, prefix: str) -> None:
    exc = ClaudeAuthError if looks_like_auth_error(detail) else ClaudeCLIError
    raise exc(f"{prefix}: {detail}")


def _cli_failure_detail(stdout: str, stderr: str) -> str:
    """Prefer the JSON `result` field (the real message) over truncated raw output."""
    try:
        payload = json.loads(stdout)
        if isinstance(payload, dict) and payload.get("result"):
            return str(payload["result"]).strip()
    except (json.JSONDecodeError, TypeError):
        pass
    return (stderr.strip() or stdout.strip() or "no output")[:4000]


@dataclass
class _ContentBlock:
    text: str


@dataclass
class _Message:
    content: list[_ContentBlock] = field(default_factory=list)


class _CLIMessages:
    def __init__(self, binary: str, timeout: int, oauth_token: str = "") -> None:
        self._binary = binary
        self._timeout = timeout
        self._oauth_token = oauth_token

    def _env(self) -> dict[str, str]:
        env = os.environ.copy()
        if self._oauth_token:
            env["CLAUDE_CODE_OAUTH_TOKEN"] = self._oauth_token
        return env

    def create(self, *, model: str, messages: list[dict], max_tokens: int | None = None) -> _Message:
        prompt = "\n\n".join(m["content"] for m in messages if m.get("role") == "user")
        cmd = [self._binary, "-p", prompt, "--output-format", "json", "--model", model]

        try:
            proc = subprocess.run(
                cmd, capture_output=True, text=True, timeout=self._timeout, env=self._env()
            )
        except subprocess.TimeoutExpired as e:
            raise ClaudeCLIError(f"claude CLI timed out after {self._timeout}s") from e

        if proc.returncode != 0:
            _raise_for_failure(
                _cli_failure_detail(proc.stdout, proc.stderr),
                f"claude CLI exited {proc.returncode}",
            )

        try:
            payload = json.loads(proc.stdout)
        except json.JSONDecodeError as e:
            raise ClaudeCLIError(f"claude CLI returned non-JSON output: {proc.stdout[:500]}") from e

        if payload.get("is_error"):
            _raise_for_failure(str(payload.get("result")), "claude CLI reported an error")

        return _Message(content=[_ContentBlock(text=payload.get("result", ""))])


class _APIMessages:
    def __init__(self, api_key: str) -> None:
        try:
            import anthropic
        except ImportError as e:  # pragma: no cover - depends on environment
            raise ClaudeCLIError("ANTHROPIC_API_KEY is set but `anthropic` is not installed") from e
        self._anthropic = anthropic
        self._client = anthropic.Anthropic(api_key=api_key)

    def create(self, *, model: str, messages: list[dict], max_tokens: int | None = None) -> _Message:
        try:
            resp = self._client.messages.create(
                model=model, max_tokens=max_tokens or 16000, messages=messages
            )
        except self._anthropic.AuthenticationError as e:
            raise ClaudeAuthError(f"Anthropic API rejected the key: {e}") from e
        except self._anthropic.APIError as e:
            raise ClaudeCLIError(f"Anthropic API error: {e}") from e
        text = "".join(b.text for b in resp.content if getattr(b, "type", "") == "text")
        return _Message(content=[_ContentBlock(text=text)])


def _setting(name: str) -> str:
    from tutorial_genesys.config.settings import get_settings

    return (getattr(get_settings(), name, "") or os.environ.get(name.upper(), "") or "").strip()


class ClaudeCLIClient:
    """Stand-in for anthropic.Anthropic's `.messages.create()`."""

    def __init__(
        self,
        binary: str = "claude",
        timeout: int = 1800,
        backend: str | None = None,
        api_key: str | None = None,
        oauth_token: str | None = None,
    ) -> None:
        api_key = _setting("anthropic_api_key") if api_key is None else api_key
        oauth_token = _setting("claude_code_oauth_token") if oauth_token is None else oauth_token
        backend = (backend or _setting("claude_backend") or "auto").lower()
        if backend not in {"auto", "cli", "api"}:
            raise ClaudeCLIError(f"CLAUDE_BACKEND must be auto, cli or api (got '{backend}')")

        if backend == "api" or (backend == "auto" and api_key):
            if not api_key:
                raise ClaudeCLIError("CLAUDE_BACKEND=api requires ANTHROPIC_API_KEY")
            self.backend = "api"
            self.messages = _APIMessages(api_key)
            return

        resolved = shutil.which(binary)
        if not resolved:
            raise ClaudeCLIError(
                f"'{binary}' not found on PATH. Install Claude Code and run `claude login`, "
                "or set ANTHROPIC_API_KEY."
            )
        self.backend = "cli"
        self.messages = _CLIMessages(resolved, timeout, oauth_token)

    def preflight(self, model: str) -> None:
        """Make one tiny call so auth problems surface immediately with the real message."""
        logger.info("LLM preflight (%s backend, model %s)", self.backend, model)
        self.messages.create(
            model=model,
            max_tokens=16,
            messages=[{"role": "user", "content": _PREFLIGHT_PROMPT}],
        )
