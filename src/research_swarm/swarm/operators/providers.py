"""Structured-output LLM and external agent providers for swarm operators."""

from __future__ import annotations

import asyncio
import ipaddress
import json
import math
import os
import random
import re
import subprocess
import threading
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlparse

import httpx
from pydantic import BaseModel

from research_swarm.swarm.process import run_async

Generate = Callable[[str, dict[str, Any], int], Awaitable[str]]
ProviderName = Literal[
    "ollama",
    "openai",
    "anthropic",
    "gemini",
    "openrouter",
    "claude-cli",
    "codex-cli",
    "agent",
]
PROVIDER_NAMES: tuple[ProviderName, ...] = (
    "ollama",
    "openai",
    "anthropic",
    "gemini",
    "openrouter",
    "claude-cli",
    "codex-cli",
    "agent",
)
JsonMode = Literal["json_schema", "json_object", "none"]

_FENCE_BLOCK = re.compile(r"```(?:json)?[ \t]*\r?\n(.*?)\r?\n```", re.DOTALL | re.IGNORECASE)
_RETRYABLE_STATUS_CODES = frozenset({429, 500, 502, 503, 504})
_MAX_RETRY_DELAY = 30.0


class ProviderError(RuntimeError):
    """Recoverable error raised when a model or agent provider returns unusable output."""


def _non_negative_int(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        return 0
    return max(0, value)


@dataclass
class UsageTotals:
    """Thread-safe cumulative request and token counters for a proposer provider."""

    requests: int = 0
    input_tokens: int = 0
    output_tokens: int = 0

    def __post_init__(self) -> None:
        self._lock: threading.Lock = threading.Lock()

    def record(self, *, requests: int = 1, input_tokens: int = 0, output_tokens: int = 0) -> None:
        with self._lock:
            self.requests += max(0, int(requests))
            self.input_tokens += max(0, int(input_tokens))
            self.output_tokens += max(0, int(output_tokens))

    def add(self, other: UsageTotals) -> None:
        snap = other.snapshot()
        with self._lock:
            self.requests += snap.requests
            self.input_tokens += snap.input_tokens
            self.output_tokens += snap.output_tokens

    def snapshot(self) -> UsageTotals:
        with self._lock:
            return UsageTotals(
                requests=self.requests,
                input_tokens=self.input_tokens,
                output_tokens=self.output_tokens,
            )

    def to_dict(self) -> dict[str, int]:
        with self._lock:
            return {
                "requests": self.requests,
                "input_tokens": self.input_tokens,
                "output_tokens": self.output_tokens,
            }


class _OllamaResponse(BaseModel):
    response: str
    prompt_eval_count: int | None = None
    eval_count: int | None = None


def _normalize_base_url(url: str) -> str:
    cleaned = url.strip()
    if not cleaned:
        raise ValueError("base_url must be non-empty")
    if "://" not in cleaned:
        cleaned = f"http://{cleaned}"
    return cleaned.rstrip("/")


def _is_loopback(url: str) -> bool:
    parsed = urlparse(url)
    host = parsed.hostname
    if not host:
        return False
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _strip_code_fences(raw: str) -> str:
    text = raw.strip()
    if text.startswith("```") and text.endswith("```"):
        newline = text.find("\n")
        if newline != -1:
            inner = text[newline + 1 : -3].strip()
            if inner:
                return inner
    if text and text[0] not in "{[":
        match = _FENCE_BLOCK.search(text)
        if match is not None:
            return match.group(1).strip()
    return text


def _redact_secret(text: str, secret: str | None) -> str:
    if secret:
        return text.replace(secret, "[REDACTED]")
    return text


def _sanitize_httpx_error(exc: httpx.HTTPError, secret: str | None) -> httpx.HTTPError:
    if secret and secret in str(exc):
        return httpx.RequestError(_redact_secret(str(exc), secret))
    return exc


def _resolve_api_key(api_key: str | None, api_key_env: str, base_url: str) -> str | None:
    candidate = api_key if api_key is not None else os.environ.get(api_key_env)
    if candidate is not None and candidate.strip():
        return candidate.strip()
    if _is_loopback(base_url):
        return None
    raise ValueError(f"API key required: set {api_key_env} or pass api_key")


def _validate_retry_config(max_retries: int, retry_base_delay: float) -> None:
    if isinstance(max_retries, bool) or max_retries < 0:
        raise ValueError("max_retries must be a non-negative integer")
    if (
        isinstance(retry_base_delay, bool)
        or not math.isfinite(retry_base_delay)
        or retry_base_delay < 0
    ):
        raise ValueError("retry_base_delay must be finite and non-negative")


def _parse_retry_after(header: str | None, *, max_delay: float = _MAX_RETRY_DELAY) -> float | None:
    if header is None:
        return None
    cleaned = header.strip()
    if not cleaned:
        return None
    try:
        seconds = float(cleaned)
    except ValueError:
        try:
            retry_dt = parsedate_to_datetime(cleaned)
        except (TypeError, ValueError):
            return None
        delta = retry_dt.timestamp() - time.time()
        return max(0.0, min(max_delay, delta))
    if not math.isfinite(seconds) or seconds < 0:
        return None
    return min(max_delay, seconds)


def _retry_delay(
    attempt: int,
    base_delay: float,
    retry_after: str | None = None,
    *,
    max_delay: float = _MAX_RETRY_DELAY,
) -> float:
    parsed = _parse_retry_after(retry_after, max_delay=max_delay)
    if parsed is not None:
        return parsed
    backoff = min(max_delay, base_delay * (2**attempt))
    if backoff <= 0:
        return 0.0
    jitter = random.uniform(0.0, backoff * 0.25)
    return min(max_delay, backoff + jitter)


async def _post_with_retry(
    client: httpx.AsyncClient,
    url: str,
    *,
    json_body: dict[str, Any],
    headers: dict[str, str] | None = None,
    max_retries: int,
    retry_base_delay: float,
) -> httpx.Response:
    kwargs: dict[str, Any] = {"json": json_body}
    if headers is not None:
        kwargs["headers"] = headers
    for attempt in range(max_retries + 1):
        try:
            response = await client.post(url, **kwargs)
        except httpx.TransportError:
            if attempt >= max_retries:
                raise
            delay = _retry_delay(attempt, retry_base_delay)
            if delay > 0:
                await asyncio.sleep(delay)
            continue

        if response.status_code in _RETRYABLE_STATUS_CODES and attempt < max_retries:
            delay = _retry_delay(
                attempt,
                retry_base_delay,
                response.headers.get("retry-after"),
            )
            if delay > 0:
                await asyncio.sleep(delay)
            continue

        response.raise_for_status()
        return response
    raise AssertionError("unreachable")  # pragma: no cover


class Ollama:
    def __init__(
        self,
        model: str,
        *,
        host: str | None = None,
        port: int = 11434,
        base_url: str | None = None,
        num_predict: int = 4096,
        timeout: float | None = None,
        max_retries: int = 3,
        retry_base_delay: float = 0.5,
    ) -> None:
        if not model or not model.strip():
            raise ValueError("Ollama model must be non-empty")
        if num_predict < 1:
            raise ValueError("num_predict must be positive")
        if timeout is not None and (not math.isfinite(timeout) or timeout <= 0):
            raise ValueError("timeout must be finite and positive")
        _validate_retry_config(max_retries, retry_base_delay)
        self.model = model
        self.num_predict = num_predict
        self.timeout = timeout
        self.max_retries = max_retries
        self.retry_base_delay = retry_base_delay
        if base_url is not None and base_url.strip():
            resolved = _normalize_base_url(base_url)
        elif host is not None and host.strip():
            cleaned_host = host.strip()
            resolved = (
                _normalize_base_url(cleaned_host)
                if "://" in cleaned_host
                else f"http://{cleaned_host}:{port}"
            )
        elif env_host := os.environ.get("OLLAMA_HOST", "").strip():
            resolved = _normalize_base_url(env_host)
        else:
            resolved = f"http://127.0.0.1:{port}"
        self.base_url = resolved
        self.url = resolved if resolved.endswith("/api/generate") else f"{resolved}/api/generate"
        self.usage = UsageTotals()

    def __repr__(self) -> str:
        return f"Ollama(model={self.model!r}, url={self.url!r})"

    async def __call__(self, prompt: str, schema: dict[str, Any], seed: int) -> str:
        async with httpx.AsyncClient(trust_env=False, timeout=self.timeout) as client:
            response = await _post_with_retry(
                client,
                self.url,
                json_body={
                    "model": self.model,
                    "prompt": prompt,
                    "format": schema,
                    "stream": False,
                    "options": {"seed": seed, "num_predict": self.num_predict},
                },
                max_retries=self.max_retries,
                retry_base_delay=self.retry_base_delay,
            )
            parsed = _OllamaResponse.model_validate_json(response.content)
            self.usage.record(
                requests=1,
                input_tokens=_non_negative_int(parsed.prompt_eval_count),
                output_tokens=_non_negative_int(parsed.eval_count),
            )
            return _strip_code_fences(parsed.response)


class OpenAICompatible:
    def __init__(
        self,
        model: str,
        *,
        base_url: str = "https://api.openai.com/v1",
        api_key: str | None = None,
        api_key_env: str = "OPENAI_API_KEY",
        max_tokens: int = 4096,
        temperature: float | None = None,
        json_mode: JsonMode = "json_schema",
        extra_headers: Mapping[str, str] | None = None,
        timeout: float | None = None,
        max_retries: int = 3,
        retry_base_delay: float = 0.5,
    ) -> None:
        if not model or not model.strip():
            raise ValueError("OpenAICompatible model must be non-empty")
        if max_tokens < 1:
            raise ValueError("max_tokens must be positive")
        if json_mode not in ("json_schema", "json_object", "none"):
            raise ValueError(f"Unsupported json_mode: {json_mode!r}")
        if temperature is not None and not math.isfinite(temperature):
            raise ValueError("temperature must be finite")
        if timeout is not None and (not math.isfinite(timeout) or timeout <= 0):
            raise ValueError("timeout must be finite and positive")
        _validate_retry_config(max_retries, retry_base_delay)
        self.model = model
        self.base_url = _normalize_base_url(base_url)
        self.url = f"{self.base_url}/chat/completions"
        self._api_key = api_key
        self.api_key_env = api_key_env
        self.max_tokens = max_tokens
        self.temperature = temperature
        self.json_mode = json_mode
        self.extra_headers = dict(extra_headers) if extra_headers is not None else {}
        self.timeout = timeout
        self.max_retries = max_retries
        self.retry_base_delay = retry_base_delay
        self.usage = UsageTotals()

    def __repr__(self) -> str:
        return (
            f"OpenAICompatible(model={self.model!r}, base_url={self.base_url!r}, "
            f"json_mode={self.json_mode!r})"
        )

    async def __call__(self, prompt: str, schema: dict[str, Any], seed: int) -> str:
        key = _resolve_api_key(self._api_key, self.api_key_env, self.base_url)
        headers: dict[str, str] = {"Content-Type": "application/json", **self.extra_headers}
        if key is not None:
            headers["Authorization"] = f"Bearer {key}"

        body: dict[str, Any] = {
            "model": self.model,
            "max_tokens": self.max_tokens,
            "seed": seed,
        }
        if self.temperature is not None:
            body["temperature"] = self.temperature
        if self.json_mode == "json_schema":
            body["messages"] = [{"role": "user", "content": prompt}]
            body["response_format"] = {
                "type": "json_schema",
                "json_schema": {
                    "name": "proposal",
                    "strict": True,
                    "schema": schema,
                },
            }
        elif self.json_mode == "json_object":
            body["messages"] = [
                {
                    "role": "system",
                    "content": (
                        "Respond with a single JSON object conforming to this JSON Schema:\n"
                        + json.dumps(schema)
                    ),
                },
                {"role": "user", "content": prompt},
            ]
            body["response_format"] = {"type": "json_object"}
        else:
            body["messages"] = [
                {
                    "role": "system",
                    "content": (
                        "Respond ONLY with a valid JSON object matching this JSON Schema:\n"
                        + json.dumps(schema)
                    ),
                },
                {"role": "user", "content": prompt},
            ]

        try:
            async with httpx.AsyncClient(
                trust_env=not _is_loopback(self.base_url), timeout=self.timeout
            ) as client:
                response = await _post_with_retry(
                    client,
                    self.url,
                    json_body=body,
                    headers=headers,
                    max_retries=self.max_retries,
                    retry_base_delay=self.retry_base_delay,
                )
                data = response.json()
        except httpx.HTTPError as exc:
            sanitized = _sanitize_httpx_error(exc, key)
            if sanitized is not exc:
                raise sanitized from None
            raise
        except json.JSONDecodeError as exc:
            raise ProviderError("OpenAI-compatible endpoint returned invalid JSON") from exc

        if not isinstance(data, dict):
            raise ProviderError("OpenAI-compatible response was not a JSON object")
        usage = data.get("usage")
        if isinstance(usage, Mapping):
            self.usage.record(
                requests=1,
                input_tokens=_non_negative_int(usage.get("prompt_tokens")),
                output_tokens=_non_negative_int(usage.get("completion_tokens")),
            )
        else:
            self.usage.record(requests=1)
        choices = data.get("choices")
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
            raise ProviderError("OpenAI-compatible response contained no choices")
        message = choices[0].get("message")
        if not isinstance(message, dict):
            raise ProviderError("OpenAI-compatible response contained no message")
        content = message.get("content")
        if isinstance(content, list):
            text = "".join(
                part["text"]
                for part in content
                if isinstance(part, dict) and isinstance(part.get("text"), str)
            )
        elif isinstance(content, str):
            text = content
        else:
            raise ProviderError("OpenAI-compatible response contained no text content")
        cleaned = _strip_code_fences(text)
        if not cleaned:
            raise ProviderError("OpenAI-compatible response contained empty content")
        return cleaned


class Anthropic:
    def __init__(
        self,
        model: str,
        *,
        api_key: str | None = None,
        api_key_env: str = "ANTHROPIC_API_KEY",
        base_url: str = "https://api.anthropic.com",
        max_tokens: int = 4096,
        timeout: float | None = None,
        max_retries: int = 3,
        retry_base_delay: float = 0.5,
    ) -> None:
        if not model or not model.strip():
            raise ValueError("Anthropic model must be non-empty")
        if max_tokens < 1:
            raise ValueError("max_tokens must be positive")
        if timeout is not None and (not math.isfinite(timeout) or timeout <= 0):
            raise ValueError("timeout must be finite and positive")
        _validate_retry_config(max_retries, retry_base_delay)
        self.model = model
        self._api_key = api_key
        self.api_key_env = api_key_env
        self.base_url = _normalize_base_url(base_url)
        self.url = f"{self.base_url}/v1/messages"
        self.max_tokens = max_tokens
        self.timeout = timeout
        self.max_retries = max_retries
        self.retry_base_delay = retry_base_delay
        self.usage = UsageTotals()

    def __repr__(self) -> str:
        return f"Anthropic(model={self.model!r}, base_url={self.base_url!r})"

    async def __call__(self, prompt: str, schema: dict[str, Any], seed: int) -> str:
        del seed
        key = _resolve_api_key(self._api_key, self.api_key_env, self.base_url)
        headers: dict[str, str] = {
            "anthropic-version": "2023-06-01",
            "content-type": "application/json",
        }
        if key is not None:
            headers["x-api-key"] = key

        body: dict[str, Any] = {
            "model": self.model,
            "max_tokens": self.max_tokens,
            "messages": [{"role": "user", "content": prompt}],
            "tools": [
                {
                    "name": "emit_proposal",
                    "description": "Emit a structured JSON proposal matching the input schema.",
                    "input_schema": schema,
                }
            ],
            "tool_choice": {"type": "tool", "name": "emit_proposal"},
        }

        try:
            async with httpx.AsyncClient(
                trust_env=not _is_loopback(self.base_url), timeout=self.timeout
            ) as client:
                response = await _post_with_retry(
                    client,
                    self.url,
                    json_body=body,
                    headers=headers,
                    max_retries=self.max_retries,
                    retry_base_delay=self.retry_base_delay,
                )
                data = response.json()
        except httpx.HTTPError as exc:
            sanitized = _sanitize_httpx_error(exc, key)
            if sanitized is not exc:
                raise sanitized from None
            raise
        except json.JSONDecodeError as exc:
            raise ProviderError("Anthropic endpoint returned invalid JSON") from exc

        if not isinstance(data, dict) or not isinstance(data.get("content"), list):
            raise ProviderError("Anthropic response did not contain content blocks")
        usage = data.get("usage")
        if isinstance(usage, Mapping):
            self.usage.record(
                requests=1,
                input_tokens=_non_negative_int(usage.get("input_tokens")),
                output_tokens=_non_negative_int(usage.get("output_tokens")),
            )
        else:
            self.usage.record(requests=1)
        for block in data["content"]:
            if (
                isinstance(block, dict)
                and block.get("type") == "tool_use"
                and block.get("name") == "emit_proposal"
                and "input" in block
            ):
                return json.dumps(block["input"])
        raise ProviderError("Anthropic response did not contain an emit_proposal tool_use block")


class SubprocessAgent:
    def __init__(
        self,
        command: Sequence[str],
        *,
        cwd: Path | None = None,
        env: Mapping[str, str] | None = None,
        timeout: float = 300.0,
    ) -> None:
        if not command or any(not part for part in command):
            raise ValueError("SubprocessAgent command must be a non-empty sequence of strings")
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("timeout must be finite and positive")
        self.command = tuple(command)
        self.cwd = cwd
        self.env = dict(env) if env is not None else None
        self.timeout = timeout
        self.usage = UsageTotals()

    def __repr__(self) -> str:
        return f"SubprocessAgent(command={self.command!r}, cwd={self.cwd!r})"

    async def __call__(self, prompt: str, schema: dict[str, Any], seed: int) -> str:
        payload = json.dumps({"prompt": prompt, "schema": schema, "seed": seed}).encode("utf-8")
        merged_env = {**os.environ, **self.env} if self.env is not None else None
        try:
            completed = await run_async(
                self.command,
                timeout=self.timeout,
                input=payload,
                cwd=self.cwd,
                env=merged_env,
            )
        except subprocess.TimeoutExpired as exc:
            raise TimeoutError(f"Agent command timed out after {self.timeout}s") from exc

        if completed.returncode != 0:
            stderr = (completed.stderr or b"").decode("utf-8", errors="replace").strip()[:512]
            detail = f": {stderr}" if stderr else ""
            raise ProviderError(f"Agent command exited with status {completed.returncode}{detail}")

        raw = (completed.stdout or b"").decode("utf-8", errors="replace")
        cleaned = _strip_code_fences(raw)
        try:
            parsed = json.loads(cleaned)
        except json.JSONDecodeError as exc:
            raise ProviderError("Agent command stdout did not contain valid JSON") from exc
        if not isinstance(parsed, dict):
            raise ProviderError("Agent command stdout must be a JSON object")
        usage = parsed.get("usage")
        if isinstance(usage, Mapping):
            in_tokens = usage.get("input_tokens")
            if in_tokens is None:
                in_tokens = usage.get("prompt_tokens")
            out_tokens = usage.get("output_tokens")
            if out_tokens is None:
                out_tokens = usage.get("completion_tokens")
            self.usage.record(
                requests=1,
                input_tokens=_non_negative_int(in_tokens),
                output_tokens=_non_negative_int(out_tokens),
            )
            schema_props = schema.get("properties")
            if not (isinstance(schema_props, Mapping) and "usage" in schema_props):
                parsed = {k: v for k, v in parsed.items() if k != "usage"}
        else:
            self.usage.record(requests=1)
        return json.dumps(parsed)


def _format_cli_prompt(prompt: str, schema: dict[str, Any], seed: int) -> str:
    return (
        f"{prompt}\n\n"
        f"Seed: {seed}\n\n"
        "Respond ONLY with a single valid JSON object conforming to this JSON Schema "
        "(no prose, no markdown fences):\n" + json.dumps(schema, sort_keys=True)
    )


def _extract_usage_counts(usage: Mapping[str, Any]) -> tuple[int, int]:
    in_raw = usage.get("input_tokens")
    if in_raw is None:
        in_raw = usage.get("prompt_tokens")
    input_tokens = (
        _non_negative_int(in_raw)
        + _non_negative_int(usage.get("cache_creation_input_tokens"))
        + _non_negative_int(usage.get("cache_read_input_tokens"))
    )
    out_raw = usage.get("output_tokens")
    if out_raw is None:
        out_raw = usage.get("completion_tokens")
    output_tokens = _non_negative_int(out_raw)
    return input_tokens, output_tokens


def _extract_text_value(value: Any) -> str | None:
    if isinstance(value, str):
        return value if value.strip() else None
    if isinstance(value, list):
        parts = [
            part["text"]
            for part in value
            if isinstance(part, Mapping) and isinstance(part.get("text"), str)
        ]
        joined = "".join(parts)
        return joined if joined.strip() else None
    return None


def _extract_codex_message(event: Mapping[str, Any]) -> str | None:
    item = event.get("item")
    if isinstance(item, Mapping):
        item_type = item.get("type")
        if item_type in ("agent_message", "assistant_message") or (
            item_type == "message" and item.get("role", "assistant") == "assistant"
        ):
            for key in ("text", "content", "message"):
                extracted = _extract_text_value(item.get(key))
                if extracted is not None:
                    return extracted

    event_type = event.get("type")
    if event_type in ("agent_message", "assistant_message", "response.output_text.done", "result"):
        for key in ("text", "message", "result", "content"):
            extracted = _extract_text_value(event.get(key))
            if extracted is not None:
                return extracted
    elif event_type == "message" and event.get("role") == "assistant":
        for key in ("text", "content"):
            extracted = _extract_text_value(event.get(key))
            if extracted is not None:
                return extracted

    msg = event.get("msg")
    if isinstance(msg, Mapping) and msg.get("type") == "agent_message":
        for key in ("message", "text", "content"):
            extracted = _extract_text_value(msg.get(key))
            if extracted is not None:
                return extracted
    return None


def _extract_codex_error(event: Mapping[str, Any]) -> str | None:
    if event.get("type") not in ("error", "turn.failed"):
        return None
    err = event.get("error")
    if isinstance(err, Mapping):
        err_msg = err.get("message")
        if isinstance(err_msg, str) and err_msg.strip():
            return err_msg.strip()
    if isinstance(err, str) and err.strip():
        return err.strip()
    msg = event.get("message")
    if isinstance(msg, str) and msg.strip():
        return msg.strip()
    return "unknown error"


def _parse_codex_events(raw: str) -> list[dict[str, Any]]:
    lines = [line.strip() for line in raw.splitlines() if line.strip()]
    if not lines:
        raise ProviderError("Codex CLI stdout was empty")

    line_events: list[dict[str, Any]] = []
    all_lines_valid = True
    for line in lines:
        try:
            item = json.loads(line)
        except json.JSONDecodeError:
            all_lines_valid = False
            continue
        if isinstance(item, dict):
            line_events.append(item)
        else:
            all_lines_valid = False

    if all_lines_valid and line_events:
        return line_events

    cleaned = _strip_code_fences(raw)
    try:
        single = json.loads(cleaned)
    except json.JSONDecodeError:
        single = None
    if isinstance(single, dict):
        return [single]
    if line_events:
        return line_events
    raise ProviderError("Codex CLI stdout did not contain valid JSON")


class ClaudeCLI:
    """Native provider invoking Claude Code CLI directly via claude -p --output-format json."""

    def __init__(
        self,
        model: str | None = None,
        *,
        binary: str = "claude",
        extra_args: Sequence[str] = (),
        cwd: Path | None = None,
        env: Mapping[str, str] | None = None,
        timeout: float = 300.0,
    ) -> None:
        if not binary or not binary.strip():
            raise ValueError("ClaudeCLI binary must be non-empty")
        if model is not None and not model.strip():
            raise ValueError("ClaudeCLI model must be non-empty when provided")
        if any(not isinstance(arg, str) or not arg for arg in extra_args):
            raise ValueError("extra_args entries must be non-empty strings")
        if isinstance(timeout, bool) or not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("timeout must be finite and positive")
        self.model = model.strip() if model is not None else None
        self.binary = binary.strip()
        self.extra_args = tuple(extra_args)
        self.cwd = cwd
        self.env = dict(env) if env is not None else None
        self.timeout = timeout
        self.usage = UsageTotals()

    def __repr__(self) -> str:
        return f"ClaudeCLI(model={self.model!r}, binary={self.binary!r}, cwd={self.cwd!r})"

    async def __call__(self, prompt: str, schema: dict[str, Any], seed: int) -> str:
        prompt_with_schema = _format_cli_prompt(prompt, schema, seed)
        argv: list[str] = [self.binary, "-p", "--output-format", "json"]
        if self.model is not None:
            argv.extend(["--model", self.model])
        argv.extend(self.extra_args)
        argv.append(prompt_with_schema)
        merged_env = {**os.environ, **self.env} if self.env is not None else None
        try:
            completed = await run_async(
                argv,
                timeout=self.timeout,
                cwd=self.cwd,
                env=merged_env,
            )
        except subprocess.TimeoutExpired as exc:
            raise TimeoutError(f"Claude CLI timed out after {self.timeout}s") from exc
        except OSError as exc:
            raise ProviderError(f"Claude CLI failed to start: {exc}") from exc

        if completed.returncode != 0:
            stderr = (completed.stderr or b"").decode("utf-8", errors="replace").strip()
            if not stderr:
                stderr = (completed.stdout or b"").decode("utf-8", errors="replace").strip()
            detail = f": {stderr[:512]}" if stderr else ""
            raise ProviderError(f"Claude CLI exited with status {completed.returncode}{detail}")

        raw = (completed.stdout or b"").decode("utf-8", errors="replace")
        cleaned = _strip_code_fences(raw)
        try:
            parsed = json.loads(cleaned)
        except json.JSONDecodeError as exc:
            raise ProviderError("Claude CLI stdout did not contain valid JSON") from exc
        if not isinstance(parsed, dict):
            raise ProviderError("Claude CLI stdout must be a JSON object")

        if parsed.get("is_error") is True:
            err_detail = str(parsed.get("result") or parsed.get("error") or "unknown error")[:512]
            raise ProviderError(f"Claude CLI reported an error: {err_detail}")

        usage = parsed.get("usage")
        if isinstance(usage, Mapping):
            in_tokens, out_tokens = _extract_usage_counts(usage)
            self.usage.record(requests=1, input_tokens=in_tokens, output_tokens=out_tokens)
        else:
            self.usage.record(requests=1)

        schema_props = schema.get("properties")
        result_is_schema_field = isinstance(schema_props, Mapping) and "result" in schema_props
        if "result" in parsed and not result_is_schema_field:
            result_val = parsed["result"]
            if isinstance(result_val, Mapping):
                return json.dumps(result_val)
            if isinstance(result_val, str):
                inner = _strip_code_fences(result_val)
                if not inner:
                    raise ProviderError("Claude CLI envelope contained an empty result")
                try:
                    inner_parsed = json.loads(inner)
                except json.JSONDecodeError as exc:
                    raise ProviderError("Claude CLI result did not contain valid JSON") from exc
                if not isinstance(inner_parsed, dict):
                    raise ProviderError("Claude CLI result must be a JSON object")
                return json.dumps(inner_parsed)
            raise ProviderError("Claude CLI envelope contained an unsupported result type")

        if not (isinstance(schema_props, Mapping) and "usage" in schema_props):
            parsed = {k: v for k, v in parsed.items() if k != "usage"}
        return json.dumps(parsed)


class CodexCLI:
    """Native provider invoking OpenAI Codex CLI directly via codex exec --json."""

    def __init__(
        self,
        model: str | None = None,
        *,
        binary: str = "codex",
        extra_args: Sequence[str] = (),
        cwd: Path | None = None,
        env: Mapping[str, str] | None = None,
        timeout: float = 300.0,
    ) -> None:
        if not binary or not binary.strip():
            raise ValueError("CodexCLI binary must be non-empty")
        if model is not None and not model.strip():
            raise ValueError("CodexCLI model must be non-empty when provided")
        if any(not isinstance(arg, str) or not arg for arg in extra_args):
            raise ValueError("extra_args entries must be non-empty strings")
        if isinstance(timeout, bool) or not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("timeout must be finite and positive")
        self.model = model.strip() if model is not None else None
        self.binary = binary.strip()
        self.extra_args = tuple(extra_args)
        self.cwd = cwd
        self.env = dict(env) if env is not None else None
        self.timeout = timeout
        self.usage = UsageTotals()

    def __repr__(self) -> str:
        return f"CodexCLI(model={self.model!r}, binary={self.binary!r}, cwd={self.cwd!r})"

    async def __call__(self, prompt: str, schema: dict[str, Any], seed: int) -> str:
        prompt_with_schema = _format_cli_prompt(prompt, schema, seed)
        argv: list[str] = [self.binary, "exec", "--json"]
        if self.model is not None:
            argv.extend(["-m", self.model])
        argv.extend(self.extra_args)
        argv.append(prompt_with_schema)
        merged_env = {**os.environ, **self.env} if self.env is not None else None
        try:
            completed = await run_async(
                argv,
                timeout=self.timeout,
                cwd=self.cwd,
                env=merged_env,
            )
        except subprocess.TimeoutExpired as exc:
            raise TimeoutError(f"Codex CLI timed out after {self.timeout}s") from exc
        except OSError as exc:
            raise ProviderError(f"Codex CLI failed to start: {exc}") from exc

        if completed.returncode != 0:
            stderr = (completed.stderr or b"").decode("utf-8", errors="replace").strip()
            if not stderr:
                stderr = (completed.stdout or b"").decode("utf-8", errors="replace").strip()
            detail = f": {stderr[:512]}" if stderr else ""
            raise ProviderError(f"Codex CLI exited with status {completed.returncode}{detail}")

        raw = (completed.stdout or b"").decode("utf-8", errors="replace")
        events = _parse_codex_events(raw)

        total_in = 0
        total_out = 0
        last_text: str | None = None
        last_error: str | None = None
        for event in events:
            usage = event.get("usage")
            if isinstance(usage, Mapping):
                in_tok, out_tok = _extract_usage_counts(usage)
                total_in += in_tok
                total_out += out_tok
            msg_text = _extract_codex_message(event)
            if msg_text is not None:
                last_text = msg_text
            err_text = _extract_codex_error(event)
            if err_text is not None:
                last_error = err_text

        if last_text is not None:
            cleaned = _strip_code_fences(last_text)
            if not cleaned:
                raise ProviderError("Codex CLI final message was empty")
            try:
                parsed_msg = json.loads(cleaned)
            except json.JSONDecodeError as exc:
                raise ProviderError("Codex CLI final message did not contain valid JSON") from exc
            if not isinstance(parsed_msg, dict):
                raise ProviderError("Codex CLI final message must be a JSON object")
            self.usage.record(requests=1, input_tokens=total_in, output_tokens=total_out)
            return json.dumps(parsed_msg)

        if last_error is not None:
            raise ProviderError(f"Codex CLI reported an error: {last_error[:512]}")

        if len(events) == 1 and "type" not in events[0]:
            single = events[0]
            self.usage.record(requests=1, input_tokens=total_in, output_tokens=total_out)
            schema_props = schema.get("properties")
            if not (isinstance(schema_props, Mapping) and "usage" in schema_props):
                single = {k: v for k, v in single.items() if k != "usage"}
            return json.dumps(single)

        raise ProviderError("Codex CLI output did not contain an agent message")


def build_provider(
    provider: ProviderName = "ollama",
    *,
    model: str | None = None,
    host: str | None = None,
    port: int = 11434,
    base_url: str | None = None,
    api_key: str | None = None,
    api_key_env: str | None = None,
    max_tokens: int = 4096,
    temperature: float | None = None,
    json_mode: JsonMode = "json_schema",
    extra_headers: Mapping[str, str] | None = None,
    agent_command: Sequence[str] | None = None,
    binary: str | None = None,
    extra_args: Sequence[str] = (),
    cwd: Path | None = None,
    env: Mapping[str, str] | None = None,
    timeout: float | None = None,
    max_retries: int = 3,
    retry_base_delay: float = 0.5,
) -> Generate:
    """Build a structured-output Generate provider from configuration fields."""
    if provider == "ollama":
        if not model:
            raise ValueError("ollama provider requires a model")
        return Ollama(
            model,
            host=host,
            port=port,
            base_url=base_url,
            num_predict=max_tokens,
            timeout=timeout,
            max_retries=max_retries,
            retry_base_delay=retry_base_delay,
        )
    if provider == "openai":
        if not model:
            raise ValueError("openai provider requires a model")
        return OpenAICompatible(
            model,
            base_url=base_url or "https://api.openai.com/v1",
            api_key=api_key,
            api_key_env=api_key_env or "OPENAI_API_KEY",
            max_tokens=max_tokens,
            temperature=temperature,
            json_mode=json_mode,
            extra_headers=extra_headers,
            timeout=timeout,
            max_retries=max_retries,
            retry_base_delay=retry_base_delay,
        )
    if provider == "gemini":
        if not model:
            raise ValueError("gemini provider requires a model")
        return OpenAICompatible(
            model,
            base_url=base_url or "https://generativelanguage.googleapis.com/v1beta/openai",
            api_key=api_key,
            api_key_env=api_key_env or "GEMINI_API_KEY",
            max_tokens=max_tokens,
            temperature=temperature,
            json_mode=json_mode,
            extra_headers=extra_headers,
            timeout=timeout,
            max_retries=max_retries,
            retry_base_delay=retry_base_delay,
        )
    if provider == "openrouter":
        if not model:
            raise ValueError("openrouter provider requires a model")
        return OpenAICompatible(
            model,
            base_url=base_url or "https://openrouter.ai/api/v1",
            api_key=api_key,
            api_key_env=api_key_env or "OPENROUTER_API_KEY",
            max_tokens=max_tokens,
            temperature=temperature,
            json_mode=json_mode,
            extra_headers=extra_headers,
            timeout=timeout,
            max_retries=max_retries,
            retry_base_delay=retry_base_delay,
        )
    if provider == "anthropic":
        if not model:
            raise ValueError("anthropic provider requires a model")
        return Anthropic(
            model,
            api_key=api_key,
            api_key_env=api_key_env or "ANTHROPIC_API_KEY",
            base_url=base_url or "https://api.anthropic.com",
            max_tokens=max_tokens,
            timeout=timeout,
            max_retries=max_retries,
            retry_base_delay=retry_base_delay,
        )
    if provider == "claude-cli":
        return ClaudeCLI(
            model=model,
            binary=binary or "claude",
            extra_args=extra_args,
            cwd=cwd,
            env=env,
            timeout=300.0 if timeout is None else timeout,
        )
    if provider == "codex-cli":
        return CodexCLI(
            model=model,
            binary=binary or "codex",
            extra_args=extra_args,
            cwd=cwd,
            env=env,
            timeout=300.0 if timeout is None else timeout,
        )
    if provider == "agent":
        if not agent_command:
            raise ValueError("agent provider requires agent_command")
        return SubprocessAgent(
            agent_command,
            cwd=cwd,
            env=env,
            timeout=300.0 if timeout is None else timeout,
        )
    raise ValueError(f"Unsupported provider: {provider!r}")
