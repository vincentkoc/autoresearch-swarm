"""Factories for the swarm run command's proposer and selection_policy hooks."""

from __future__ import annotations

import random
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from research_swarm.swarm.interfaces import CampaignSpec, Operator
from research_swarm.swarm.operators import (
    CodeCrossover,
    CodeDiff,
    Crossover,
    EnsembleAdd,
    Generate,
    NewSeed,
    OptunaSampler,
    ParamMutation,
    Range,
    TextRewrite,
    build_provider,
)
from research_swarm.swarm.operators.bandit import DEFAULT_EXPLORATION
from research_swarm.swarm.operators.choices import ChoiceRewrite
from research_swarm.swarm.operators.coordination import ContextPolicy
from research_swarm.swarm.operators.factorial import FiniteMutation
from research_swarm.swarm.operators.params import Scalar
from research_swarm.swarm.operators.portfolio import (
    ParentSelectionMode,
    ReplicatedSelection,
    SearchPortfolio,
)
from research_swarm.swarm.operators.providers import (
    PROVIDER_NAMES,
    JsonMode,
    ProviderName,
    ReasoningEffort,
    RequestSettings,
    ServicePriority,
    UsageTotals,
    resolve_request_settings,
)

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


_LLM_OPERATORS: frozenset[OperatorName] = frozenset(
    {
        "llm-text-rewrite",
        "llm-code-diff",
        "llm-code-crossover",
        "llm-choice-rewrite",
    }
)
_OPTIONAL_MODEL_PROVIDERS: frozenset[ProviderName] = frozenset({"claude-cli", "codex-cli"})
_PROVIDER_LOOKUP: dict[str, ProviderName] = {name: name for name in PROVIDER_NAMES}


@dataclass(frozen=True)
class LlmArm:
    """One LLM operator bound to one model entry; index -1 means the default provider."""

    name: str
    operator: OperatorName
    index: int
    entry: ModelConfig | None
    policy: ContextPolicy | None


def _default_operators() -> list[OperatorName]:
    return ["param-mutate", "crossover"]


class ModelConfig(BaseModel):
    """Configuration for one model/provider arm inside a heterogeneous search ensemble.

    ``reasoning`` and ``priority`` are validated against the provider's documented
    capabilities. Optional per-model token prices replace the campaign-wide rates
    for this model's tokens, for example when a priority tier costs more.
    """

    model_config = ConfigDict(extra="forbid")
    context: ContextPolicy | None = None
    operator_context: dict[OperatorName, ContextPolicy] = Field(default_factory=dict)
    name: str | None = None
    provider: ProviderName
    model: str | None = None
    host: str | None = None
    port: int | None = Field(default=None, gt=0, le=65535)
    base_url: str | None = None
    api_key_env: str | None = None
    max_tokens: int | None = Field(default=None, ge=1)
    temperature: float | None = Field(default=None, allow_inf_nan=False)
    json_mode: JsonMode | None = None
    max_retries: int | None = Field(default=None, ge=0)
    retry_base_delay: float | None = Field(default=None, ge=0.0, allow_inf_nan=False)
    agent_command: list[str] | None = None
    binary: str | None = None
    extra_args: list[str] | None = None
    operators: list[OperatorName] | None = None
    reasoning: ReasoningEffort | None = None
    priority: ServicePriority = "default"
    price_per_million_input_tokens: float | None = Field(default=None, ge=0.0, allow_inf_nan=False)
    price_per_million_output_tokens: float | None = Field(default=None, ge=0.0, allow_inf_nan=False)

    def request_settings(self) -> RequestSettings:
        """Return the effective reasoning effort and service priority for this entry."""
        return resolve_request_settings(self.provider, self.reasoning, self.priority)

    @property
    def priced(self) -> bool:
        return (
            self.price_per_million_input_tokens is not None
            or self.price_per_million_output_tokens is not None
        )

    def token_prices(self) -> tuple[float, float] | None:
        """Per-million input and output rates replacing the campaign's, when set."""
        if not self.priced:
            return None
        return (
            self.price_per_million_input_tokens or 0.0,
            self.price_per_million_output_tokens or 0.0,
        )

    @model_validator(mode="after")
    def _validate_entry(self) -> ModelConfig:
        if self.name is not None and not self.name.strip():
            raise ValueError("model entry name must be non-empty")
        if self.model is not None and not self.model.strip():
            raise ValueError("model entry model must be non-empty")
        if self.provider == "agent":
            if self.agent_command is not None and (
                not self.agent_command or any(not part for part in self.agent_command)
            ):
                raise ValueError("agent_command must be a non-empty list of strings")
        elif self.provider not in _OPTIONAL_MODEL_PROVIDERS and not self.model:
            raise ValueError(f"{self.provider} provider requires a model")
        if self.operators is not None:
            if not self.operators:
                raise ValueError("model entry operators must be non-empty")
            invalid = [op for op in self.operators if op not in _LLM_OPERATORS]
            if invalid:
                raise ValueError(f"model entry operators must be LLM operators, got {invalid[0]!r}")
        self.request_settings()
        return self


def model_entry_labels(entries: Sequence[ModelConfig | str | Mapping[str, Any]]) -> list[str]:
    """Validate ``search.models`` entries and return their operator labels.

    Entries are plain ``provider:model`` strings or structured mappings; labels
    carry the effective reasoning and priority, e.g. ``openai:gpt-5.5·high·fast``.
    """
    parsed = [
        _parse_model_entry(
            entry if isinstance(entry, (ModelConfig, str)) else ModelConfig.model_validate(entry)
        )
        for entry in entries
    ]
    return _model_entry_labels(parsed)


def _parse_model_entry(entry: ModelConfig | str) -> ModelConfig:
    if isinstance(entry, ModelConfig):
        return entry
    raw = entry.strip()
    if not raw:
        raise ValueError("model spec string must be non-empty")
    provider_part, sep, model_part = raw.partition(":")
    provider_name = _PROVIDER_LOOKUP.get(provider_part.strip())
    if provider_name is None:
        raise ValueError(f"Unsupported provider in model spec {entry!r}: {provider_part.strip()!r}")
    if provider_name == "agent":
        raise ValueError("agent provider requires a structured ModelConfig with agent_command")
    if sep:
        model_name = model_part.strip()
        if not model_name:
            raise ValueError(f"Missing model name after ':' in model spec {entry!r}")
        return ModelConfig(provider=provider_name, model=model_name)
    if provider_name in _OPTIONAL_MODEL_PROVIDERS:
        return ModelConfig(provider=provider_name, model=None)
    raise ValueError(f"Model spec {entry!r} must use 'provider:model' format for {provider_name!r}")


def _model_entry_labels(entries: list[ModelConfig]) -> list[str]:
    explicit_names: set[str] = set()
    used_labels: set[str] = set()
    labels: list[str] = []
    for entry in entries:
        if entry.name is not None:
            cleaned = entry.name.strip()
            if cleaned in explicit_names:
                raise ValueError(f"Duplicate model entry name: {cleaned!r}")
            explicit_names.add(cleaned)
            base = cleaned
        elif entry.model is not None:
            base = f"{entry.provider}:{entry.model.strip()}"
        else:
            base = entry.provider
        base += entry.request_settings().label_suffix()
        label = base
        suffix = 2
        while label in used_labels:
            label = f"{base}#{suffix}"
            suffix += 1
        used_labels.add(label)
        labels.append(label)
    return labels


class SearchOptions(BaseModel):
    model_config = ConfigDict(extra="forbid")
    context: ContextPolicy = Field(default_factory=ContextPolicy)
    operator_context: dict[OperatorName, ContextPolicy] = Field(default_factory=dict)
    space: dict[str, Range | list[Scalar]] = Field(default_factory=dict)
    operators: list[OperatorName] = Field(default_factory=_default_operators)
    fidelities: list[float] | None = None
    reduction: int = Field(default=3, ge=2)
    family_cap: int = Field(default=2, ge=1)
    family_trial_limit: int | None = Field(default=None, ge=1)
    exploration: float = Field(default=DEFAULT_EXPLORATION, ge=0)
    parent_selection: ParentSelectionMode = "cmp"
    cmp_weight: float = Field(default=0.25, ge=0.0, le=1.0, allow_inf_nan=False)
    pareto_metrics: list[str] = Field(default_factory=list)
    descriptors: list[str] = Field(default_factory=list)
    islands: int = Field(default=1, ge=1)
    migration_interval: int = Field(default=10, ge=1)
    novelty_threshold: float | None = Field(default=None, ge=0.0, le=1.0, allow_inf_nan=False)
    novelty_inverted_index: bool = True
    incremental_archive_index: bool = True
    scratchpad_interval: int | None = Field(default=None, ge=1)
    program_file: str | None = None
    evolve_program: bool = False
    min_replicates: int = Field(default=2, ge=2)
    seed_std: float = Field(default=0.0, ge=0)
    threshold: float = Field(default=1.96, ge=0)
    min_improvement_margin: float | None = Field(default=None, ge=0.0, allow_inf_nan=False)
    require_confirmation_for_parents: bool | None = None
    replicate: bool = True
    provider: ProviderName = "ollama"
    model: str | None = None
    models: list[ModelConfig | str] | None = None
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
        if self.models is not None:
            if not self.models:
                raise ValueError("models must contain at least one entry")
            parsed_models = [_parse_model_entry(entry) for entry in self.models]
            _model_entry_labels(parsed_models)
        if "operators" in self.model_fields_set:
            return self
        if self.path or self.paths:
            self.operators = ["llm-code-diff", "llm-code-crossover"]
            return self
        has_llm_config = (
            "provider" in self.model_fields_set
            or self.model is not None
            or self.agent_command is not None
            or bool(self.models)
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
        margin = (
            self.min_improvement_margin
            if self.min_improvement_margin is not None
            else spec.min_improvement_margin
        )
        return ReplicatedSelection(
            spec,
            min_replicates=max(self.min_replicates, spec.confirmation_replicates),
            seed_std=self.seed_std,
            threshold=self.threshold,
            min_improvement_margin=margin,
        )

    def _build_llm_operator(
        self,
        name: OperatorName,
        llm: Generate,
        task_path: Path,
        finite: dict[str, tuple[str, ...]],
    ) -> Operator:
        if name in ("llm-code-diff", "llm-code-crossover"):
            code_op_cls: type[CodeDiff] = (
                CodeCrossover if name == "llm-code-crossover" else CodeDiff
            )
            label = "code-crossover" if name == "llm-code-crossover" else "code-diff"
            if self.source is not None:
                if not self.path or self.paths is not None:
                    raise ValueError(f"{label} with inline source requires path only")
                return code_op_cls(
                    llm,
                    self.objective,
                    path=self.path,
                    source=self.source,
                    revision=self.revision,
                )
            if not self.path and not self.paths:
                raise ValueError(f"{label} requires path or paths")
            return code_op_cls(
                llm,
                self.objective,
                path=self.path,
                paths=self.paths,
                repo_dir=task_path,
                revision=self.revision,
            )
        if name == "llm-choice-rewrite":
            if not finite or finite.keys() != self.space.keys():
                raise ValueError("choice rewrite requires string-valued domains")
            return ChoiceRewrite(llm, self.objective, finite)
        return TextRewrite(llm, self.objective)

    def llm_arms(self) -> list[LlmArm]:
        """Resolve the configured LLM operators into named portfolio arms."""
        llm_ops = [name for name in self.operators if name in _LLM_OPERATORS]
        arms: list[LlmArm] = []
        if self.models is not None:
            if not self.objective:
                raise ValueError("model operators need an objective")
            entries = [_parse_model_entry(entry) for entry in self.models]
            labels = _model_entry_labels(entries)
            for index, (cfg, label) in enumerate(zip(entries, labels, strict=True)):
                entry_ops = cfg.operators if cfg.operators is not None else llm_ops
                if set(cfg.operator_context) - set(entry_ops):
                    raise ValueError("model context override names an inactive operator")
                if not entry_ops:
                    raise ValueError("models configuration requires at least one LLM operator")
                agent_cmd = (
                    cfg.agent_command if cfg.agent_command is not None else self.agent_command
                )
                if cfg.provider == "agent" and not agent_cmd:
                    raise ValueError("agent provider requires agent_command")
                for op_name in entry_ops:
                    policy = (
                        self.context.overlay(self.operator_context.get(op_name))
                        .overlay(cfg.context)
                        .overlay(cfg.operator_context.get(op_name))
                    )
                    arms.append(LlmArm(f"{op_name}@{label}", op_name, index, cfg, policy))
        elif llm_ops:
            if not self.objective:
                raise ValueError("model operators need an objective")
            if self.provider == "agent":
                if not self.agent_command:
                    raise ValueError("agent provider requires agent_command")
            elif self.provider not in _OPTIONAL_MODEL_PROVIDERS and not self.model:
                raise ValueError("model operators need a model and objective")
            arms.extend(LlmArm(name, name, -1, None, None) for name in llm_ops)
        return arms

    def provider_settings(self, arm: LlmArm, cwd: Path | None) -> dict[str, Any]:
        """Keyword arguments for build_provider, merging a model entry over the defaults."""
        cfg = arm.entry
        if cfg is None:
            return {
                "provider": self.provider,
                "model": self.model,
                "host": self.host,
                "port": self.port,
                "base_url": self.base_url,
                "api_key_env": self.api_key_env,
                "max_tokens": self.max_tokens,
                "json_mode": self.json_mode,
                "agent_command": self.agent_command,
                "binary": self.binary,
                "extra_args": self.extra_args,
                "cwd": cwd,
                "max_retries": self.max_retries,
                "retry_base_delay": self.retry_base_delay,
            }
        return {
            "provider": cfg.provider,
            "model": cfg.model,
            "host": cfg.host if cfg.host is not None else self.host,
            "port": cfg.port if cfg.port is not None else self.port,
            "base_url": cfg.base_url,
            "api_key_env": cfg.api_key_env,
            "max_tokens": cfg.max_tokens if cfg.max_tokens is not None else self.max_tokens,
            "temperature": cfg.temperature,
            "json_mode": cfg.json_mode if cfg.json_mode is not None else self.json_mode,
            "agent_command": (
                cfg.agent_command if cfg.agent_command is not None else self.agent_command
            ),
            "binary": cfg.binary,
            "extra_args": cfg.extra_args if cfg.extra_args is not None else (),
            "cwd": cwd,
            "max_retries": cfg.max_retries if cfg.max_retries is not None else self.max_retries,
            "retry_base_delay": (
                cfg.retry_base_delay if cfg.retry_base_delay is not None else self.retry_base_delay
            ),
            "reasoning": cfg.reasoning,
            "priority": cfg.priority,
        }

    @staticmethod
    def price_provider(arm: LlmArm, generate: Generate) -> None:
        """Price this provider's tokens at the arm's model rates when its entry sets any."""
        prices = arm.entry.token_prices() if arm.entry is not None else None
        if prices is None:
            return
        usage = getattr(generate, "usage", None)
        if not isinstance(usage, UsageTotals):
            raise ValueError(f"{arm.name} does not report token usage for pricing")
        usage.set_prices(*prices)

    def arm_policy(self, arm: LlmArm) -> ContextPolicy:
        return arm.policy or self.context.overlay(self.operator_context.get(arm.operator))

    def build_llm_arm(self, arm: LlmArm, generate: Generate, task_path: Path) -> TextRewrite:
        """Build one arm's operator around a caller-supplied provider."""
        finite = {
            key: tuple(str(value) for value in domain)
            for key, domain in self.space.items()
            if isinstance(domain, list) and all(isinstance(value, str) for value in domain)
        }
        operator = self._build_llm_operator(arm.operator, generate, task_path, finite)
        assert isinstance(operator, TextRewrite)
        operator.configure_context(self.arm_policy(arm))
        return operator

    def build(
        self,
        spec: CampaignSpec,
        *,
        deferred_llm: Callable[[str, OperatorName], Operator] | None = None,
    ) -> SearchPortfolio:
        """Build the portfolio. deferred_llm replaces every LLM arm without a provider."""
        rng = random.Random(spec.seed)
        finite: dict[str, tuple[str, ...]] = {}
        for key, domain in self.space.items():
            if isinstance(domain, list) and all(isinstance(value, str) for value in domain):
                finite[key] = tuple(str(value) for value in domain)
        operators: dict[str, Operator] = {}
        policies: dict[str, ContextPolicy] = {}
        base_policies: dict[str, ContextPolicy] = {k: v for k, v in self.operator_context.items()}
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

        task_path = Path(self.repo_dir) if self.repo_dir is not None else Path(spec.task_dir)
        agent_cwd = task_path if task_path.is_dir() else None
        providers: dict[int, Generate] = {}
        for arm in self.llm_arms():
            if deferred_llm is not None:
                operators[arm.name] = deferred_llm(arm.name, arm.operator)
                # A ticket stands in for a recipe the worker has not produced yet.
                policies[arm.name] = (
                    arm.policy or self.context.overlay(base_policies.get(arm.name))
                ).model_copy(update={"coordination": False})
                continue
            llm = providers.get(arm.index)
            if llm is None:
                settings = self.provider_settings(arm, agent_cwd)
                llm = providers[arm.index] = build_provider(**settings)
                self.price_provider(arm, llm)
            operators[arm.name] = self._build_llm_operator(arm.operator, llm, task_path, finite)
            if arm.policy is not None:
                policies[arm.name] = arm.policy
        active_names = {name.split("@", 1)[0] for name in operators}
        if set(self.operator_context) - active_names:
            raise ValueError("context override names an inactive operator")
        resolved_program_file: str | None = None
        if self.program_file is not None:
            prog_path = Path(self.program_file)
            resolved_program_file = str(
                prog_path if prog_path.is_absolute() else (task_path / prog_path)
            )
        return SearchPortfolio(
            spec,
            operators,
            context_policy=self.context,
            operator_policies={
                name: policies.get(name, self.context.overlay(base_policies.get(name)))
                for name in operators
            },
            fidelities=self.fidelities,
            reduction=self.reduction,
            exploration=self.exploration,
            family_cap=self.family_cap,
            family_trial_limit=self.family_trial_limit,
            selection=(
                self.selection(spec)
                if (self.replicate or spec.confirmation_replicates > 1)
                else None
            ),
            parent_selection=self.parent_selection,
            cmp_weight=self.cmp_weight,
            pareto_metrics=self.pareto_metrics,
            descriptors=self.descriptors,
            islands=self.islands,
            migration_interval=self.migration_interval,
            novelty_threshold=self.novelty_threshold,
            novelty_inverted_index=self.novelty_inverted_index,
            scratchpad_interval=self.scratchpad_interval,
            program_file=resolved_program_file,
            evolve_program=self.evolve_program,
            require_confirmation_for_parents=self.require_confirmation_for_parents,
            min_improvement_margin=self.min_improvement_margin,
        )


def _options(spec: CampaignSpec) -> SearchOptions:
    raw_opt_search = spec.options.get("search")
    if raw_opt_search is not None and not isinstance(raw_opt_search, dict):
        raise ValueError("options.search must be a mapping")
    options = {**spec.search, **(raw_opt_search or {})}
    options.setdefault("space", spec.search_space)
    options.setdefault("min_replicates", max(2, spec.min_replicates, spec.confirmation_replicates))
    return SearchOptions.model_validate(options)


def search_options(spec: CampaignSpec) -> SearchOptions:
    """Validated search settings of a campaign, merged from search and options.search."""
    return _options(spec)


def arm_token_prices(spec: CampaignSpec, arm_name: str) -> tuple[float, float] | None:
    """The model-entry token rates for one portfolio arm; None means campaign rates."""
    for arm in search_options(spec).llm_arms():
        if arm.name == arm_name:
            return arm.entry.token_prices() if arm.entry is not None else None
    return None


def from_spec(spec: CampaignSpec) -> SearchPortfolio:
    return _options(spec).build(spec)


def selection_from_spec(spec: CampaignSpec) -> ReplicatedSelection:
    return _options(spec).selection(spec)
