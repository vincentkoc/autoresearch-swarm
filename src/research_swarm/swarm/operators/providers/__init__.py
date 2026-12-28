"""Structured-output LLM and external agent providers for swarm operators."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from research_swarm.swarm.operators.providers.base import _FENCE_BLOCK as _FENCE_BLOCK
from research_swarm.swarm.operators.providers.base import _MAX_RETRY_DELAY as _MAX_RETRY_DELAY
from research_swarm.swarm.operators.providers.base import (
    _RETRYABLE_STATUS_CODES as _RETRYABLE_STATUS_CODES,
)
from research_swarm.swarm.operators.providers.base import PROVIDER_NAMES as PROVIDER_NAMES
from research_swarm.swarm.operators.providers.base import Generate as Generate
from research_swarm.swarm.operators.providers.base import JsonMode as JsonMode
from research_swarm.swarm.operators.providers.base import ProviderError as ProviderError
from research_swarm.swarm.operators.providers.base import ProviderName as ProviderName
from research_swarm.swarm.operators.providers.base import UsageTotals as UsageTotals
from research_swarm.swarm.operators.providers.base import (
    _extract_json_object as _extract_json_object,
)
from research_swarm.swarm.operators.providers.base import _is_loopback as _is_loopback
from research_swarm.swarm.operators.providers.base import _non_negative_int as _non_negative_int
from research_swarm.swarm.operators.providers.base import _normalize_base_url as _normalize_base_url
from research_swarm.swarm.operators.providers.base import _parse_retry_after as _parse_retry_after
from research_swarm.swarm.operators.providers.base import _post_with_retry as _post_with_retry
from research_swarm.swarm.operators.providers.base import _redact_secret as _redact_secret
from research_swarm.swarm.operators.providers.base import _resolve_api_key as _resolve_api_key
from research_swarm.swarm.operators.providers.base import _retry_delay as _retry_delay
from research_swarm.swarm.operators.providers.base import (
    _sanitize_httpx_error as _sanitize_httpx_error,
)
from research_swarm.swarm.operators.providers.base import _strip_code_fences as _strip_code_fences
from research_swarm.swarm.operators.providers.base import (
    _validate_retry_config as _validate_retry_config,
)
from research_swarm.swarm.operators.providers.cli import ClaudeCLI as ClaudeCLI
from research_swarm.swarm.operators.providers.cli import CodexCLI as CodexCLI
from research_swarm.swarm.operators.providers.cli import SubprocessAgent as SubprocessAgent
from research_swarm.swarm.operators.providers.cli import (
    _extract_codex_error as _extract_codex_error,
)
from research_swarm.swarm.operators.providers.cli import (
    _extract_codex_message as _extract_codex_message,
)
from research_swarm.swarm.operators.providers.cli import _extract_text_value as _extract_text_value
from research_swarm.swarm.operators.providers.cli import (
    _extract_usage_counts as _extract_usage_counts,
)
from research_swarm.swarm.operators.providers.cli import _format_cli_prompt as _format_cli_prompt
from research_swarm.swarm.operators.providers.cli import _parse_codex_events as _parse_codex_events
from research_swarm.swarm.operators.providers.http import Anthropic as Anthropic
from research_swarm.swarm.operators.providers.http import Ollama as Ollama
from research_swarm.swarm.operators.providers.http import OpenAICompatible as OpenAICompatible
from research_swarm.swarm.operators.providers.http import _OllamaResponse as _OllamaResponse
from research_swarm.swarm.operators.providers.settings import (
    REASONING_EFFORTS as REASONING_EFFORTS,
)
from research_swarm.swarm.operators.providers.settings import (
    SERVICE_PRIORITIES as SERVICE_PRIORITIES,
)
from research_swarm.swarm.operators.providers.settings import ReasoningEffort as ReasoningEffort
from research_swarm.swarm.operators.providers.settings import RequestSettings as RequestSettings
from research_swarm.swarm.operators.providers.settings import ServicePriority as ServicePriority
from research_swarm.swarm.operators.providers.settings import (
    resolve_request_settings as resolve_request_settings,
)

__all__ = [
    "Anthropic",
    "ClaudeCLI",
    "CodexCLI",
    "Generate",
    "JsonMode",
    "Ollama",
    "OpenAICompatible",
    "PROVIDER_NAMES",
    "ProviderError",
    "ProviderName",
    "REASONING_EFFORTS",
    "ReasoningEffort",
    "RequestSettings",
    "SERVICE_PRIORITIES",
    "ServicePriority",
    "SubprocessAgent",
    "UsageTotals",
    "build_provider",
    "resolve_request_settings",
]


@dataclass(frozen=True, slots=True)
class _OpenAIPreset:
    base_url: str
    api_key_env: str
    seed_param: str | None = "seed"


_OPENAI_PRESETS: Mapping[str, _OpenAIPreset] = {
    "openai": _OpenAIPreset(
        base_url="https://api.openai.com/v1",
        api_key_env="OPENAI_API_KEY",
    ),
    "gemini": _OpenAIPreset(
        base_url="https://generativelanguage.googleapis.com/v1beta/openai",
        api_key_env="GEMINI_API_KEY",
    ),
    "openrouter": _OpenAIPreset(
        base_url="https://openrouter.ai/api/v1",
        api_key_env="OPENROUTER_API_KEY",
    ),
    "mistral": _OpenAIPreset(
        base_url="https://api.mistral.ai/v1",
        api_key_env="MISTRAL_API_KEY",
        seed_param="random_seed",
    ),
    "deepseek": _OpenAIPreset(
        base_url="https://api.deepseek.com/v1",
        api_key_env="DEEPSEEK_API_KEY",
    ),
    "xai": _OpenAIPreset(
        base_url="https://api.x.ai/v1",
        api_key_env="XAI_API_KEY",
    ),
}

_CLI_PROVIDERS: Mapping[str, tuple[type[ClaudeCLI] | type[CodexCLI], str]] = {
    "claude-cli": (ClaudeCLI, "claude"),
    "codex-cli": (CodexCLI, "codex"),
}


def _require_model(provider: str, model: str | None) -> str:
    if not model:
        raise ValueError(f"{provider} provider requires a model")
    return model


def _build_cli_or_agent(
    provider: str,
    *,
    model: str | None,
    agent_command: Sequence[str] | None,
    binary: str | None,
    extra_args: Sequence[str],
    cwd: Path | None,
    env: Mapping[str, str] | None,
    timeout: float | None,
    settings: RequestSettings,
) -> Generate | None:
    resolved_timeout = 300.0 if timeout is None else timeout
    if (cli_spec := _CLI_PROVIDERS.get(provider)) is not None:
        cli_cls, default_binary = cli_spec
        return cli_cls(
            model=model,
            binary=binary or default_binary,
            extra_args=extra_args,
            cwd=cwd,
            env=env,
            timeout=resolved_timeout,
            settings=settings,
        )
    if provider == "agent":
        if not agent_command:
            raise ValueError("agent provider requires agent_command")
        return SubprocessAgent(agent_command, cwd=cwd, env=env, timeout=resolved_timeout)
    return None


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
    reasoning: ReasoningEffort | None = None,
    priority: ServicePriority = "default",
) -> Generate:
    """Build a structured-output Generate provider from configuration fields.

    ``reasoning`` and ``priority`` are validated for ``provider``; an unsupported
    combination raises ``ValueError`` instead of being dropped.
    """
    settings = resolve_request_settings(provider, reasoning, priority)
    if provider == "ollama":
        return Ollama(
            _require_model(provider, model),
            host=host,
            port=port,
            base_url=base_url,
            num_predict=max_tokens,
            timeout=timeout,
            max_retries=max_retries,
            retry_base_delay=retry_base_delay,
            settings=settings,
        )
    if (preset := _OPENAI_PRESETS.get(provider)) is not None:
        return OpenAICompatible(
            _require_model(provider, model),
            base_url=base_url or preset.base_url,
            api_key=api_key,
            api_key_env=api_key_env or preset.api_key_env,
            max_tokens=max_tokens,
            temperature=temperature,
            json_mode=json_mode,
            seed_param=preset.seed_param,
            extra_headers=extra_headers,
            timeout=timeout,
            max_retries=max_retries,
            retry_base_delay=retry_base_delay,
            settings=settings,
        )
    if provider == "anthropic":
        return Anthropic(
            _require_model(provider, model),
            api_key=api_key,
            api_key_env=api_key_env or "ANTHROPIC_API_KEY",
            base_url=base_url or "https://api.anthropic.com",
            max_tokens=max_tokens,
            timeout=timeout,
            max_retries=max_retries,
            retry_base_delay=retry_base_delay,
            settings=settings,
        )
    if (
        cli_provider := _build_cli_or_agent(
            provider,
            model=model,
            agent_command=agent_command,
            binary=binary,
            extra_args=extra_args,
            cwd=cwd,
            env=env,
            timeout=timeout,
            settings=settings,
        )
    ) is not None:
        return cli_provider
    raise ValueError(f"Unsupported provider: {provider!r}")
