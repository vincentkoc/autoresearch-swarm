"""Factories for the swarm run command's proposer and selection_policy hooks."""

from __future__ import annotations

import random
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from research_swarm.swarm.interfaces import CampaignSpec, Operator
from research_swarm.swarm.operators import (
    CodeCrossover,
    CodeDiff,
    Crossover,
    EnsembleAdd,
    NewSeed,
    OptunaSampler,
    ParamMutation,
    Range,
    TextRewrite,
    build_provider,
)
from research_swarm.swarm.operators.bandit import DEFAULT_EXPLORATION
from research_swarm.swarm.operators.choices import ChoiceRewrite
from research_swarm.swarm.operators.factorial import FiniteMutation
from research_swarm.swarm.operators.params import Scalar
from research_swarm.swarm.operators.portfolio import ReplicatedSelection, SearchPortfolio
from research_swarm.swarm.operators.providers import JsonMode, ProviderName

OperatorName = Literal[
    "param-mutate",
    "finite-factorial",
    "param-random-mutate",
    "optuna",
    "crossover",
    "ensemble-add",
    "new-seed",
    "llm-text-rewrite",
    "llm-code-diff",
    "llm-code-crossover",
    "llm-choice-rewrite",
]


def _default_operators() -> list[OperatorName]:
    return ["param-mutate", "crossover"]


class SearchOptions(BaseModel):
    model_config = ConfigDict(extra="forbid")
    space: dict[str, Range | list[Scalar]] = Field(default_factory=dict)
    operators: list[OperatorName] = Field(default_factory=_default_operators)
    fidelities: list[float] | None = None
    reduction: int = Field(default=3, ge=2)
    family_cap: int = Field(default=2, ge=1)
    family_trial_limit: int | None = Field(default=None, ge=1)
    exploration: float = Field(default=DEFAULT_EXPLORATION, ge=0)
    min_replicates: int = Field(default=2, ge=2)
    seed_std: float = Field(default=0.0, ge=0)
    threshold: float = Field(default=1.96, ge=0)
    replicate: bool = True
    provider: ProviderName = "ollama"
    model: str | None = None
    host: str | None = None
    port: int = Field(default=11434, gt=0, le=65535)
    base_url: str | None = None
    api_key_env: str | None = None
    max_tokens: int = Field(default=4096, ge=1)
    json_mode: JsonMode = "json_schema"
    max_retries: int = Field(default=3, ge=0)
    retry_base_delay: float = Field(default=0.5, ge=0.0, allow_inf_nan=False)
    agent_command: list[str] | None = None
    binary: str | None = None
    extra_args: list[str] = Field(default_factory=list)
    objective: str = ""
    path: str | None = None
    paths: list[str] | None = None
    repo_dir: str | None = None
    source: str | None = None
    revision: str | None = None

    @model_validator(mode="after")
    def _infer_default_operators(self) -> SearchOptions:
        if "operators" in self.model_fields_set:
            return self
        if self.path or self.paths:
            self.operators = ["llm-code-diff", "llm-code-crossover"]
            return self
        has_llm_config = (
            "provider" in self.model_fields_set
            or self.model is not None
            or self.agent_command is not None
        )
        if has_llm_config and self.objective:
            is_string_only_space = bool(self.space) and all(
                isinstance(domain, list)
                and bool(domain)
                and all(isinstance(v, str) for v in domain)
                for domain in self.space.values()
            )
            self.operators = ["llm-choice-rewrite" if is_string_only_space else "llm-text-rewrite"]
            return self
        return self

    def selection(self, spec: CampaignSpec) -> ReplicatedSelection:
        return ReplicatedSelection(
            spec,
            min_replicates=self.min_replicates,
            seed_std=self.seed_std,
            threshold=self.threshold,
        )

    def build(self, spec: CampaignSpec) -> SearchPortfolio:
        rng = random.Random(spec.seed)
        finite: dict[str, tuple[str, ...]] = {}
        for key, domain in self.space.items():
            if isinstance(domain, list) and all(isinstance(value, str) for value in domain):
                finite[key] = tuple(str(value) for value in domain)
        operators: dict[str, Operator] = {}
        for name in self.operators:
            if name == "param-mutate":
                # Preserve FiniteMutation for string-only categorical spaces used by
                # existing benchmark suites; choose "finite-factorial" or
                # "param-random-mutate" to select an implementation explicitly.
                operators[name] = (
                    FiniteMutation(spec, finite)
                    if finite and finite.keys() == self.space.keys()
                    else ParamMutation(self.space, rng)
                )
            elif name == "finite-factorial":
                if not finite or finite.keys() != self.space.keys():
                    raise ValueError("finite-factorial requires string-valued domains")
                operators[name] = FiniteMutation(spec, finite, name=name)
            elif name == "param-random-mutate":
                operators[name] = ParamMutation(self.space, rng, name=name)
            elif name == "optuna":
                operators[name] = OptunaSampler(self.space)
            elif name == "crossover":
                operators[name] = Crossover(rng)
            elif name == "ensemble-add":
                operators[name] = EnsembleAdd()
            elif name == "new-seed":
                operators[name] = NewSeed(rng)
            else:
                if not self.objective:
                    raise ValueError("model operators need an objective")
                if self.provider == "agent":
                    if not self.agent_command:
                        raise ValueError("agent provider requires agent_command")
                elif self.provider not in ("claude-cli", "codex-cli") and not self.model:
                    raise ValueError("model operators need a model and objective")
                task_path = (
                    Path(self.repo_dir) if self.repo_dir is not None else Path(spec.task_dir)
                )
                agent_cwd = task_path if task_path.is_dir() else None
                llm = build_provider(
                    self.provider,
                    model=self.model,
                    host=self.host,
                    port=self.port,
                    base_url=self.base_url,
                    api_key_env=self.api_key_env,
                    max_tokens=self.max_tokens,
                    json_mode=self.json_mode,
                    agent_command=self.agent_command,
                    binary=self.binary,
                    extra_args=self.extra_args,
                    cwd=agent_cwd,
                    max_retries=self.max_retries,
                    retry_base_delay=self.retry_base_delay,
                )
                if name in ("llm-code-diff", "llm-code-crossover"):
                    code_op_cls: type[CodeDiff] = (
                        CodeCrossover if name == "llm-code-crossover" else CodeDiff
                    )
                    label = "code-crossover" if name == "llm-code-crossover" else "code-diff"
                    if self.source is not None:
                        if not self.path or self.paths is not None:
                            raise ValueError(f"{label} with inline source requires path only")
                        operators[name] = code_op_cls(
                            llm,
                            self.objective,
                            path=self.path,
                            source=self.source,
                            revision=self.revision,
                        )
                    else:
                        if not self.path and not self.paths:
                            raise ValueError(f"{label} requires path or paths")
                        operators[name] = code_op_cls(
                            llm,
                            self.objective,
                            path=self.path,
                            paths=self.paths,
                            repo_dir=task_path,
                            revision=self.revision,
                        )
                elif name == "llm-choice-rewrite":
                    if not finite or finite.keys() != self.space.keys():
                        raise ValueError("choice rewrite requires string-valued domains")
                    operators[name] = ChoiceRewrite(llm, self.objective, finite)
                else:
                    operators[name] = TextRewrite(llm, self.objective)
        return SearchPortfolio(
            spec,
            operators,
            fidelities=self.fidelities,
            reduction=self.reduction,
            exploration=self.exploration,
            family_cap=self.family_cap,
            family_trial_limit=self.family_trial_limit,
            selection=self.selection(spec) if self.replicate else None,
        )


def _options(spec: CampaignSpec) -> SearchOptions:
    raw_opt_search = spec.options.get("search")
    if raw_opt_search is not None and not isinstance(raw_opt_search, dict):
        raise ValueError("options.search must be a mapping")
    options = {**spec.search, **(raw_opt_search or {})}
    options.setdefault("space", spec.search_space)
    options.setdefault("min_replicates", max(2, spec.min_replicates))
    return SearchOptions.model_validate(options)


def from_spec(spec: CampaignSpec) -> SearchPortfolio:
    return _options(spec).build(spec)


def selection_from_spec(spec: CampaignSpec) -> ReplicatedSelection:
    return _options(spec).selection(spec)
