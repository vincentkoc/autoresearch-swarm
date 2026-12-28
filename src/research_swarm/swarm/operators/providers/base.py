"""Shared types, usage accounting, URL/redaction utilities, and HTTP retry helpers."""

from __future__ import annotations

import asyncio
import ipaddress
import json
import math
import os
import random
import re
import threading
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from typing import Any, Literal
from urllib.parse import urlparse

import httpx

Generate = Callable[[str, dict[str, Any], int], Awaitable[str]]
ProviderName = Literal[
    "ollama",
    "openai",
    "anthropic",
    "gemini",
    "openrouter",
    "mistral",
    "deepseek",
    "xai",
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
    "mistral",
    "deepseek",
    "xai",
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
    """Thread-safe cumulative request and token counters for a proposer provider.

    When a model has its own token prices (for example a priority service tier),
    ``set_prices`` makes ``record`` also accumulate ``cost`` and the tokens it
    priced, so campaign-wide rates apply only to the remaining tokens.
    """

    requests: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    priced_input_tokens: int = 0
    priced_output_tokens: int = 0
    cost: float = 0.0

    def __post_init__(self) -> None:
        self._lock: threading.Lock = threading.Lock()
        self._prices: tuple[float, float] | None = None

    def set_prices(self, input_per_million: float | None, output_per_million: float | None) -> None:
        """Price this provider's tokens at its own per-million rates (unset means 0)."""
        rates = (input_per_million or 0.0, output_per_million or 0.0)
        if any(not math.isfinite(rate) or rate < 0 for rate in rates):
            raise ValueError("model token prices must be finite and nonnegative")
        with self._lock:
            self._prices = rates

    @property
    def priced(self) -> bool:
        with self._lock:
            return self._prices is not None and any(rate > 0 for rate in self._prices)

    def record(self, *, requests: int = 1, input_tokens: int = 0, output_tokens: int = 0) -> None:
        in_tok = max(0, int(input_tokens))
        out_tok = max(0, int(output_tokens))
        with self._lock:
            self.requests += max(0, int(requests))
            self.input_tokens += in_tok
            self.output_tokens += out_tok
            if self._prices is not None:
                input_rate, output_rate = self._prices
                self.priced_input_tokens += in_tok
                self.priced_output_tokens += out_tok
                self.cost += (input_rate * in_tok + output_rate * out_tok) / 1_000_000

    def add(self, other: UsageTotals) -> None:
        snap = other.snapshot()
        with self._lock:
            self.requests += snap.requests
            self.input_tokens += snap.input_tokens
            self.output_tokens += snap.output_tokens
            self.priced_input_tokens += snap.priced_input_tokens
            self.priced_output_tokens += snap.priced_output_tokens
            self.cost += snap.cost

    def snapshot(self) -> UsageTotals:
        with self._lock:
            return UsageTotals(
                requests=self.requests,
                input_tokens=self.input_tokens,
                output_tokens=self.output_tokens,
                priced_input_tokens=self.priced_input_tokens,
                priced_output_tokens=self.priced_output_tokens,
                cost=self.cost,
            )

    def to_dict(self) -> dict[str, int | float]:
        """Return counters; model-priced fields appear only after priced usage."""
        with self._lock:
            data: dict[str, int | float] = {
                "requests": self.requests,
                "input_tokens": self.input_tokens,
                "output_tokens": self.output_tokens,
            }
            if self.priced_input_tokens or self.priced_output_tokens or self.cost:
                data["priced_input_tokens"] = self.priced_input_tokens
                data["priced_output_tokens"] = self.priced_output_tokens
                data["cost"] = self.cost
            return data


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


def _extract_json_object(
    raw: str,
    *,
    invalid_json_error: str,
    non_object_error: str,
    empty_error: str | None = None,
) -> dict[str, Any]:
    cleaned = _strip_code_fences(raw)
    if empty_error is not None and not cleaned:
        raise ProviderError(empty_error)
    try:
        parsed = json.loads(cleaned)
    except json.JSONDecodeError as exc:
        raise ProviderError(invalid_json_error) from exc
    if not isinstance(parsed, dict):
        raise ProviderError(non_object_error)
    return parsed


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


def _validate_timeout(timeout: float | None, *, allow_none: bool = True) -> None:
    if timeout is None:
        if not allow_none:
            raise ValueError("timeout must be finite and positive")
        return
    if isinstance(timeout, bool) or not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("timeout must be finite and positive")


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
