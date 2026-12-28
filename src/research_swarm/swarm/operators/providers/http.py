"""HTTP LLM providers: Ollama, OpenAI-compatible APIs, and Anthropic."""

from __future__ import annotations

import json
import math
import os
from collections.abc import Mapping
from dataclasses import replace
from typing import Any

import httpx
from pydantic import BaseModel

from research_swarm.swarm.operators.providers.base import (
    JsonMode,
    ProviderError,
    UsageTotals,
    _is_loopback,
    _non_negative_int,
    _normalize_base_url,
    _post_with_retry,
    _redact_secret,
    _resolve_api_key,
    _sanitize_httpx_error,
    _strip_code_fences,
    _validate_retry_config,
    _validate_timeout,
)
from research_swarm.swarm.operators.providers.settings import RequestSettings, request_fields


class _OllamaResponse(BaseModel):
    response: str
    prompt_eval_count: int | None = None
    eval_count: int | None = None


_JSON_SCHEMA_UNSUPPORTED_MARKERS: tuple[str, ...] = (
    "response_format",
    "json_schema",
    "structured_output",
    "structured output",
)


def _error_detail_lower(exc: httpx.HTTPStatusError) -> str | None:
    if exc.response.status_code not in (400, 422):
        return None
    try:
        return exc.response.text.lower()
    except Exception:
        return None


def _is_json_schema_unsupported(exc: httpx.HTTPStatusError) -> bool:
    detail = _error_detail_lower(exc)
    return detail is not None and any(
        marker in detail for marker in _JSON_SCHEMA_UNSUPPORTED_MARKERS
    )


def _is_max_tokens_unsupported(exc: httpx.HTTPStatusError) -> bool:
    detail = _error_detail_lower(exc)
    return detail is not None and "max_tokens" in detail and "max_completion_tokens" in detail


def _is_seed_unsupported(exc: httpx.HTTPStatusError, seed_param: str) -> bool:
    detail = _error_detail_lower(exc)
    return (
        detail is not None
        and seed_param in detail
        and (
            "extra inputs" in detail
            or "unsupported" in detail
            or "unknown" in detail
            or "not permitted" in detail
        )
    )


_SETTINGS_REJECTION_STATUS_CODES = frozenset({400, 403, 404, 422})
# Words a provider uses when it refuses an effort or tier: OpenAI reasoning_effort and
# service_tier, OpenRouter reasoning.effort, Anthropic effort and speed, Ollama think.
_REASONING_TERMS = ("reasoning", "effort", "think")
_PRIORITY_TERMS = ("tier", "priority", "speed")


def _settings_rejection(
    exc: httpx.HTTPStatusError,
    *,
    label: str,
    model: str,
    settings: RequestSettings,
    secret: str | None,
) -> ProviderError | None:
    """Report a client error that names the request's reasoning or priority as a proposer error.

    Other client errors keep their original HTTP error, even on requests carrying settings.
    """
    status = exc.response.status_code
    if not settings.active or status not in _SETTINGS_REJECTION_STATUS_CODES:
        return None
    try:
        detail = exc.response.text.strip()
    except Exception:
        detail = ""
    lowered = detail.lower()
    blamed = replace(
        settings,
        reasoning=(
            settings.reasoning if any(term in lowered for term in _REASONING_TERMS) else None
        ),
        priority=(
            settings.priority if any(term in lowered for term in _PRIORITY_TERMS) else "default"
        ),
    )
    if not blamed.active:
        return None
    detail = _redact_secret(detail, secret)[:512]
    return ProviderError(
        f"{label} rejected model {model!r} with {blamed.describe()} (HTTP {status}): {detail}"
    )


def _resolve_ollama_base_url(base_url: str | None, host: str | None, port: int) -> str:
    if base_url is not None and base_url.strip():
        return _normalize_base_url(base_url)
    if host is not None and host.strip():
        cleaned_host = host.strip()
        return (
            _normalize_base_url(cleaned_host)
            if "://" in cleaned_host
            else f"http://{cleaned_host}:{port}"
        )
    if env_host := os.environ.get("OLLAMA_HOST", "").strip():
        return _normalize_base_url(env_host)
    return f"http://127.0.0.1:{port}"


async def _post_json_endpoint(
    *,
    url: str,
    base_url: str,
    body: dict[str, Any],
    headers: dict[str, str],
    secret: str | None,
    timeout: float | None,
    max_retries: int,
    retry_base_delay: float,
    endpoint_label: str,
) -> Any:
    try:
        async with httpx.AsyncClient(
            trust_env=not _is_loopback(base_url), timeout=timeout
        ) as client:
            response = await _post_with_retry(
                client,
                url,
                json_body=body,
                headers=headers,
                max_retries=max_retries,
                retry_base_delay=retry_base_delay,
            )
            return response.json()
    except httpx.HTTPError as exc:
        sanitized = _sanitize_httpx_error(exc, secret)
        if sanitized is not exc:
            raise sanitized from None
        raise
    except json.JSONDecodeError as exc:
        raise ProviderError(f"{endpoint_label} endpoint returned invalid JSON") from exc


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
        settings: RequestSettings | None = None,
    ) -> None:
        if not model or not model.strip():
            raise ValueError("Ollama model must be non-empty")
        if num_predict < 1:
            raise ValueError("num_predict must be positive")
        _validate_timeout(timeout)
        _validate_retry_config(max_retries, retry_base_delay)
        self.model = model
        self.num_predict = num_predict
        self.timeout = timeout
        self.max_retries = max_retries
        self.retry_base_delay = retry_base_delay
        resolved = _resolve_ollama_base_url(base_url, host, port)
        self.base_url = resolved
        self.url = resolved if resolved.endswith("/api/generate") else f"{resolved}/api/generate"
        self.settings = settings if settings is not None else RequestSettings(provider="ollama")
        self.usage = UsageTotals()

    def __repr__(self) -> str:
        return f"Ollama(model={self.model!r}, url={self.url!r})"

    async def __call__(self, prompt: str, schema: dict[str, Any], seed: int) -> str:
        body: dict[str, Any] = {
            "model": self.model,
            "prompt": prompt,
            "format": schema,
            "stream": False,
            "options": {"seed": seed, "num_predict": self.num_predict},
            **request_fields(self.settings),
        }
        async with httpx.AsyncClient(trust_env=False, timeout=self.timeout) as client:
            try:
                response = await _post_with_retry(
                    client,
                    self.url,
                    json_body=body,
                    max_retries=self.max_retries,
                    retry_base_delay=self.retry_base_delay,
                )
            except httpx.HTTPStatusError as exc:
                rejection = _settings_rejection(
                    exc, label="Ollama", model=self.model, settings=self.settings, secret=None
                )
                if rejection is not None:
                    raise rejection from exc
                raise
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
        seed_param: str | None = "seed",
        max_tokens_param: str = "max_tokens",
        extra_headers: Mapping[str, str] | None = None,
        timeout: float | None = None,
        max_retries: int = 3,
        retry_base_delay: float = 0.5,
        settings: RequestSettings | None = None,
    ) -> None:
        if not model or not model.strip():
            raise ValueError("OpenAICompatible model must be non-empty")
        if max_tokens < 1:
            raise ValueError("max_tokens must be positive")
        if json_mode not in ("json_schema", "json_object", "none"):
            raise ValueError(f"Unsupported json_mode: {json_mode!r}")
        if temperature is not None and not math.isfinite(temperature):
            raise ValueError("temperature must be finite")
        _validate_timeout(timeout)
        _validate_retry_config(max_retries, retry_base_delay)
        self.model = model
        self.base_url = _normalize_base_url(base_url)
        self.url = f"{self.base_url}/chat/completions"
        self._api_key = api_key
        self.api_key_env = api_key_env
        self.max_tokens = max_tokens
        self.temperature = temperature
        self.json_mode = json_mode
        self.seed_param = seed_param
        self.max_tokens_param = max_tokens_param
        self.extra_headers = dict(extra_headers) if extra_headers is not None else {}
        self.timeout = timeout
        self.max_retries = max_retries
        self.retry_base_delay = retry_base_delay
        self.settings = settings if settings is not None else RequestSettings(provider="openai")
        self.usage = UsageTotals()

    def __repr__(self) -> str:
        return (
            f"OpenAICompatible(model={self.model!r}, base_url={self.base_url!r}, "
            f"json_mode={self.json_mode!r})"
        )

    def _build_headers(self, key: str | None) -> dict[str, str]:
        headers: dict[str, str] = {"Content-Type": "application/json", **self.extra_headers}
        if key is not None:
            headers["Authorization"] = f"Bearer {key}"
        return headers

    def _build_body(
        self,
        prompt: str,
        schema: dict[str, Any],
        seed: int,
        *,
        json_mode: JsonMode | None = None,
    ) -> dict[str, Any]:
        mode = self.json_mode if json_mode is None else json_mode
        body: dict[str, Any] = {
            "model": self.model,
            self.max_tokens_param: self.max_tokens,
        }
        if self.seed_param is not None:
            body[self.seed_param] = seed
        if self.temperature is not None:
            body["temperature"] = self.temperature
        body.update(request_fields(self.settings))
        if mode == "json_schema":
            body["messages"] = [{"role": "user", "content": prompt}]
            body["response_format"] = {
                "type": "json_schema",
                "json_schema": {
                    "name": "proposal",
                    "strict": True,
                    "schema": schema,
                },
            }
            return body

        if mode == "json_object":
            instruction = (
                "Respond with a single JSON object conforming to this JSON Schema:\n"
                + json.dumps(schema)
            )
            body["response_format"] = {"type": "json_object"}
        else:
            instruction = (
                "Respond ONLY with a valid JSON object matching this JSON Schema:\n"
                + json.dumps(schema)
            )
        body["messages"] = [
            {"role": "system", "content": instruction},
            {"role": "user", "content": prompt},
        ]
        return body

    def _extract_content(self, data: Any) -> str:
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

    async def __call__(self, prompt: str, schema: dict[str, Any], seed: int) -> str:
        key = _resolve_api_key(self._api_key, self.api_key_env, self.base_url)
        headers = self._build_headers(key)
        for _ in range(4):
            mode = self.json_mode
            try:
                data = await _post_json_endpoint(
                    url=self.url,
                    base_url=self.base_url,
                    body=self._build_body(prompt, schema, seed, json_mode=mode),
                    headers=headers,
                    secret=key,
                    timeout=self.timeout,
                    max_retries=self.max_retries,
                    retry_base_delay=self.retry_base_delay,
                    endpoint_label="OpenAI-compatible",
                )
                return self._extract_content(data)
            except httpx.HTTPStatusError as exc:
                if self.max_tokens_param == "max_tokens" and _is_max_tokens_unsupported(exc):
                    self.max_tokens_param = "max_completion_tokens"
                    continue
                if self.seed_param is not None and _is_seed_unsupported(exc, self.seed_param):
                    self.seed_param = None
                    continue
                if mode == "json_schema" and _is_json_schema_unsupported(exc):
                    self.json_mode = "json_object"
                    continue
                rejection = _settings_rejection(
                    exc,
                    label="OpenAI-compatible provider",
                    model=self.model,
                    settings=self.settings,
                    secret=key,
                )
                if rejection is not None:
                    raise rejection from None
                raise
        raise ProviderError("OpenAI-compatible compatibility fallback exhausted")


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
        settings: RequestSettings | None = None,
    ) -> None:
        if not model or not model.strip():
            raise ValueError("Anthropic model must be non-empty")
        if max_tokens < 1:
            raise ValueError("max_tokens must be positive")
        _validate_timeout(timeout)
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
        self.settings = settings if settings is not None else RequestSettings(provider="anthropic")
        self.usage = UsageTotals()

    def __repr__(self) -> str:
        return f"Anthropic(model={self.model!r}, base_url={self.base_url!r})"

    def _build_body(self, prompt: str, schema: dict[str, Any]) -> dict[str, Any]:
        return {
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
            **request_fields(self.settings),
        }

    def _extract_tool_input(self, data: Any) -> str:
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

    async def __call__(self, prompt: str, schema: dict[str, Any], seed: int) -> str:
        del seed
        key = _resolve_api_key(self._api_key, self.api_key_env, self.base_url)
        headers: dict[str, str] = {
            "anthropic-version": "2023-06-01",
            "content-type": "application/json",
        }
        if key is not None:
            headers["x-api-key"] = key
        try:
            data = await _post_json_endpoint(
                url=self.url,
                base_url=self.base_url,
                body=self._build_body(prompt, schema),
                headers=headers,
                secret=key,
                timeout=self.timeout,
                max_retries=self.max_retries,
                retry_base_delay=self.retry_base_delay,
                endpoint_label="Anthropic",
            )
        except httpx.HTTPStatusError as exc:
            rejection = _settings_rejection(
                exc, label="Anthropic", model=self.model, settings=self.settings, secret=key
            )
            if rejection is not None:
                raise rejection from None
            raise
        return self._extract_tool_input(data)
