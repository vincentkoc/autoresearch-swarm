"""Composable search operators for the swarm ask/tell protocols."""

from research_swarm.swarm.operators.llm import CodeCrossover, CodeDiff, TextRewrite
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
    UsageTotals,
    build_provider,
)

__all__ = [
    "Anthropic",
    "CodeCrossover",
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
    "UsageTotals",
    "build_provider",
]
