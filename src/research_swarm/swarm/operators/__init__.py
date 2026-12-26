"""Composable search operators for the swarm ask/tell protocols."""

from research_swarm.swarm.operators.llm import CodeDiff, TextRewrite
from research_swarm.swarm.operators.optuna import OptunaSampler
from research_swarm.swarm.operators.params import (
    Crossover,
    EnsembleAdd,
    NewSeed,
    ParamMutation,
    Range,
)
from research_swarm.swarm.operators.providers import (
    Anthropic,
    Generate,
    Ollama,
    OpenAICompatible,
    ProviderError,
    ProviderName,
    SubprocessAgent,
    build_provider,
)

__all__ = [
    "Anthropic",
    "CodeDiff",
    "Crossover",
    "EnsembleAdd",
    "Generate",
    "NewSeed",
    "Ollama",
    "OpenAICompatible",
    "OptunaSampler",
    "ParamMutation",
    "ProviderError",
    "ProviderName",
    "Range",
    "SubprocessAgent",
    "TextRewrite",
    "build_provider",
]
