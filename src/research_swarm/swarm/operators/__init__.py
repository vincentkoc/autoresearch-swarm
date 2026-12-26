"""Composable search operators for the swarm ask/tell protocols."""

from research_swarm.swarm.operators.llm import CodeCrossover, CodeDiff, TextRewrite
from research_swarm.swarm.operators.novelty import NoveltyFilter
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
    ClaudeCLI,
    CodexCLI,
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
    "ClaudeCLI",
    "CodeCrossover",
    "CodexCLI",
    "CodeDiff",
    "Crossover",
    "EnsembleAdd",
    "Generate",
    "NewSeed",
    "NoveltyFilter",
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
