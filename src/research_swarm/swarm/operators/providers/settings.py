"""Per-model reasoning effort and service priority, validated and mapped per provider.

Each provider supports only the levels its API documents. Validation rejects any
other combination with a clear error instead of silently dropping the setting.
``request_fields`` turns the effective settings into that provider's request
fragment; the provider merges it into each request body.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal

from research_swarm.swarm.operators.providers.base import ProviderName

ReasoningEffort = Literal["none", "minimal", "low", "medium", "high", "xhigh"]
ServicePriority = Literal["default", "flex", "fast", "ultrafast"]
REASONING_EFFORTS: tuple[ReasoningEffort, ...] = (
    "none",
    "minimal",
    "low",
    "medium",
    "high",
    "xhigh",
)
SERVICE_PRIORITIES: tuple[ServicePriority, ...] = ("default", "flex", "fast", "ultrafast")
_LOW_LATENCY_EFFORTS: frozenset[ReasoningEffort] = frozenset({"none", "minimal", "low"})
_ALL_EFFORTS: frozenset[ReasoningEffort] = frozenset(REASONING_EFFORTS)


@dataclass(frozen=True, slots=True)
class _Capability:
    reasoning: frozenset[ReasoningEffort]
    priorities: frozenset[ServicePriority]
    # Lowest effort sent for ``ultrafast`` when no reasoning effort is configured.
    reasoning_floor: ReasoningEffort | None = None


_DEFAULT_ONLY: frozenset[ServicePriority] = frozenset({"default"})
_CAPABILITIES: Mapping[ProviderName, _Capability] = {
    "openai": _Capability(
        reasoning=_ALL_EFFORTS,
        priorities=frozenset({"default", "flex", "fast", "ultrafast"}),
        reasoning_floor="none",
    ),
    "openrouter": _Capability(
        reasoning=_ALL_EFFORTS,
        priorities=frozenset({"default", "fast", "ultrafast"}),
        reasoning_floor="none",
    ),
    "anthropic": _Capability(
        reasoning=frozenset({"low", "medium", "high", "xhigh"}),
        priorities=frozenset({"default", "fast", "ultrafast"}),
        reasoning_floor="low",
    ),
    "gemini": _Capability(
        reasoning=frozenset({"none", "minimal", "low", "medium", "high"}),
        priorities=_DEFAULT_ONLY,
    ),
    "mistral": _Capability(
        reasoning=frozenset({"none", "low", "medium", "high"}),
        priorities=_DEFAULT_ONLY,
    ),
    "deepseek": _Capability(reasoning=_ALL_EFFORTS, priorities=_DEFAULT_ONLY),
    "xai": _Capability(
        reasoning=frozenset({"none", "low", "medium", "high", "xhigh"}),
        priorities=_DEFAULT_ONLY,
    ),
    "ollama": _Capability(
        reasoning=frozenset({"none", "low", "medium", "high"}),
        priorities=_DEFAULT_ONLY,
    ),
    "codex-cli": _Capability(
        reasoning=frozenset({"minimal", "low", "medium", "high", "xhigh"}),
        priorities=frozenset({"default", "flex", "fast", "ultrafast"}),
        reasoning_floor="low",
    ),
    "claude-cli": _Capability(
        reasoning=frozenset({"low", "medium", "high", "xhigh"}),
        priorities=_DEFAULT_ONLY,
    ),
    "agent": _Capability(reasoning=frozenset(), priorities=_DEFAULT_ONLY),
}


@dataclass(frozen=True, slots=True)
class RequestSettings:
    """Effective reasoning effort and service priority sent with each provider request."""

    provider: str = ""
    reasoning: ReasoningEffort | None = None
    priority: ServicePriority = "default"

    @property
    def active(self) -> bool:
        return self.reasoning is not None or self.priority != "default"

    def label_suffix(self) -> str:
        """Return the operator-label suffix, e.g. ``·high·fast``; empty when unset."""
        parts: list[str] = [self.reasoning] if self.reasoning is not None else []
        if self.priority != "default":
            parts.append(self.priority)
        return "".join(f"·{part}" for part in parts)

    def describe(self) -> str:
        parts = []
        if self.reasoning is not None:
            parts.append(f"reasoning={self.reasoning}")
        if self.priority != "default":
            parts.append(f"priority={self.priority}")
        return ", ".join(parts)


def _ordered(values: frozenset[str], order: tuple[str, ...]) -> str:
    return ", ".join(value for value in order if value in values)


def resolve_request_settings(
    provider: ProviderName,
    reasoning: ReasoningEffort | None = None,
    priority: ServicePriority = "default",
) -> RequestSettings:
    """Validate settings for one provider and return the effective request settings.

    ``ultrafast`` is the provider's fastest service tier plus its lowest reasoning
    effort. No supported provider documents a tier faster than its priority tier,
    so an explicit effort above ``low`` with ``ultrafast`` is rejected.
    """
    capability = _CAPABILITIES.get(provider)
    if capability is None:
        raise ValueError(f"Unsupported provider: {provider!r}")
    if reasoning is not None and reasoning not in REASONING_EFFORTS:
        raise ValueError(
            f"Unsupported reasoning effort {reasoning!r}; use one of "
            + ", ".join(REASONING_EFFORTS)
        )
    if priority not in SERVICE_PRIORITIES:
        raise ValueError(
            f"Unsupported priority {priority!r}; use one of " + ", ".join(SERVICE_PRIORITIES)
        )
    if reasoning is not None and reasoning not in capability.reasoning:
        if not capability.reasoning:
            raise ValueError(f"{provider} provider does not support a reasoning setting")
        raise ValueError(
            f"{provider} provider does not support reasoning {reasoning!r}; supported: "
            + _ordered(capability.reasoning, REASONING_EFFORTS)
        )
    if priority not in capability.priorities:
        if capability.priorities == _DEFAULT_ONLY:
            raise ValueError(
                f"{provider} provider does not support priority {priority!r}; "
                "only 'default' is available"
            )
        raise ValueError(
            f"{provider} provider does not support priority {priority!r}; supported: "
            + _ordered(capability.priorities, SERVICE_PRIORITIES)
        )
    if priority == "ultrafast":
        if reasoning is None:
            reasoning = capability.reasoning_floor
        elif reasoning not in _LOW_LATENCY_EFFORTS:
            raise ValueError(
                f"priority 'ultrafast' uses the lowest reasoning effort; reasoning {reasoning!r} "
                "conflicts with it. Use priority 'fast' to keep a higher effort"
            )
    return RequestSettings(provider=provider, reasoning=reasoning, priority=priority)


def request_fields(settings: RequestSettings) -> dict[str, Any]:
    """Return the request-body fragment for effective settings on an HTTP provider."""
    provider = settings.provider
    reasoning = settings.reasoning
    fast = settings.priority in ("fast", "ultrafast")
    fields: dict[str, Any] = {}
    if provider == "openai":
        if reasoning is not None:
            fields["reasoning_effort"] = reasoning
        if fast:
            fields["service_tier"] = "priority"
        elif settings.priority == "flex":
            fields["service_tier"] = "flex"
    elif provider == "openrouter":
        if reasoning is not None:
            fields["reasoning"] = {"effort": reasoning}
        if fast:
            fields["provider"] = {"sort": "throughput"}
    elif provider == "deepseek":
        if reasoning == "none":
            fields["thinking"] = {"type": "disabled"}
        elif reasoning is not None:
            fields["thinking"] = {"type": "enabled"}
            fields["reasoning_effort"] = reasoning
    elif provider in ("gemini", "mistral", "xai"):
        if reasoning is not None:
            fields["reasoning_effort"] = reasoning
    elif provider == "anthropic":
        if reasoning is not None:
            fields["output_config"] = {"effort": reasoning}
        if fast:
            fields["speed"] = "fast"
    elif provider == "ollama" and reasoning is not None:
        fields["think"] = False if reasoning == "none" else reasoning
    return fields


def codex_config_args(settings: RequestSettings) -> tuple[str, ...]:
    """Return Codex CLI ``-c key=value`` overrides for effective settings."""
    args: list[str] = []
    if settings.reasoning is not None:
        args.extend(["-c", f'model_reasoning_effort="{settings.reasoning}"'])
    if settings.priority in ("fast", "ultrafast"):
        args.extend(["-c", 'service_tier="fast"'])
    elif settings.priority == "flex":
        args.extend(["-c", 'service_tier="flex"'])
    return tuple(args)
