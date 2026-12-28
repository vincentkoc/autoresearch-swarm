"""Campaign-scoped search policy implementing the swarm proposer contract."""

from __future__ import annotations

import asyncio
import json
import math
import random
from collections import Counter, defaultdict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from functools import partial
from statistics import fmean
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from research_swarm.swarm.archive import (
    ArchiveRecord,
    MapElitesGrid,
    clade_metaproductivity,
    complementary_pair,
    pareto_parents,
    records_from_results,
)
from research_swarm.swarm.interfaces import CampaignSpec, Candidate, Operator, Result, Trial
from research_swarm.swarm.loop import candidate_key
from research_swarm.swarm.operators.adaptive import (
    AdaptiveExplorationState,
    AdaptiveExplorer,
    build_contrastive_pairs,
    build_lineage_trajectories,
)
from research_swarm.swarm.operators.bandit import (
    DEFAULT_EXPLORATION,
    OperatorBandit,
    ProposalJob,
    proposal_result,
    start_proposal,
)
from research_swarm.swarm.operators.coordination import ContextPolicy, ReservationBook, retrieve
from research_swarm.swarm.operators.llm import (
    CodeCrossover,
    CodeDiff,
    TextRewrite,
    _compact_feedback,
)
from research_swarm.swarm.operators.novelty import NoveltyFilter
from research_swarm.swarm.operators.params import child
from research_swarm.swarm.operators.providers import ProviderError, UsageTotals
from research_swarm.swarm.population import Ranked
from research_swarm.swarm.resources import price_rates
from research_swarm.swarm.schedule import ASHA
from research_swarm.swarm.scratchpad import (
    ProgramEvolver,
    ProgramState,
    Scratchpad,
    distill_scratchpad,
)
from research_swarm.swarm.selection import (
    ConstraintEvaluation,
    FalsificationRecord,
    Parent,
    ReplicatedEvaluation,
    compare_seeds,
    evaluate_constraints,
    evaluate_replicated,
    island_parents,
    merge_constraint_evaluations,
)

ParentSelectionMode = Literal["island", "cmp", "pareto", "map_elites"]


class SearchMemory(BaseModel):
    """Meta-learning state for an exact prefix of accepted attempt results."""

    model_config = ConfigDict(extra="forbid", strict=True)
    format: Literal[1] = 1
    result_count: int = Field(ge=0)
    scratchpad: Scratchpad | None
    program: ProgramState | None
    observations_since_scratchpad: int = Field(ge=0)
    scratchpad_rounds: int = Field(ge=0)
    window_trials: int = Field(ge=0)
    window_hits: int = Field(ge=0)
    op_window_trials: dict[str, int]
    op_window_hits: dict[str, int]
    adaptive: AdaptiveExplorationState | None = None


def _is_finite_number(value: Any) -> bool:
    return type(value) in (int, float) and math.isfinite(value)


def _diff_lines_descriptor(candidate: Candidate) -> float:
    if candidate.diff:
        count = 0
        for line in candidate.diff.splitlines():
            if line.startswith(("+++", "---", "@@", "diff --git ")):
                continue
            if line.startswith(("+", "-")):
                count += 1
        return float(count)
    if candidate.text:
        return float(len(candidate.text.splitlines()))
    return 0.0


def _extract_descriptors(result: Result, axes: Sequence[str]) -> dict[str, float] | None:
    desc: dict[str, float] = {}
    for axis in axes:
        metric_val = result.metrics.get(axis)
        if _is_finite_number(metric_val):
            desc[axis] = float(metric_val)  # type: ignore[arg-type]
            continue
        fb_val = result.feedback.get(axis)
        if _is_finite_number(fb_val):
            desc[axis] = float(fb_val)  # type: ignore[arg-type]
            continue
        if axis == "diff_lines":
            desc[axis] = _diff_lines_descriptor(result.attempt.trial.candidate)
            continue
        if axis == "cost":
            desc[axis] = float(result.cost)
            continue
        return None
    return desc


def _aggregate_archive_record(
    candidate: Candidate, score: float, results: Sequence[Result]
) -> ArchiveRecord:
    metric_lists: dict[str, list[float]] = defaultdict(list)
    case_lists: dict[str, list[float]] = defaultdict(list)
    feedback: dict[str, Any] = {}
    for res in results:
        for key, val in res.metrics.items():
            if _is_finite_number(val):
                metric_lists[key].append(float(val))
        if res.feedback:
            for key, val in res.feedback.items():
                if key != "case_scores":
                    feedback[key] = val
            raw_cases = res.feedback.get("case_scores")
            if isinstance(raw_cases, Mapping):
                for case_name, case_val in raw_cases.items():
                    if isinstance(case_name, str) and _is_finite_number(case_val):
                        case_lists[case_name].append(float(case_val))
    if case_lists:
        feedback["case_scores"] = {k: fmean(v) for k, v in case_lists.items()}
    return ArchiveRecord(
        candidate_id=candidate.candidate_id,
        score=score,
        parents=candidate.parents,
        metrics={k: fmean(v) for k, v in metric_lists.items()},
        feedback=feedback,
    )


def _has_pareto_objectives(records: Sequence[ArchiveRecord], pareto_metrics: Sequence[str]) -> bool:
    for rec in records:
        raw_cases = rec.feedback.get("case_scores")
        if isinstance(raw_cases, Mapping) and any(
            isinstance(k, str) and _is_finite_number(v) for k, v in raw_cases.items()
        ):
            return True
        if pareto_metrics and any(
            m in rec.metrics and _is_finite_number(rec.metrics[m]) for m in pareto_metrics
        ):
            return True
    return False


class ReplicatedSelection:
    """Select a representative full-fidelity result only after comparing seed means."""

    def __init__(
        self,
        spec: CampaignSpec,
        *,
        min_replicates: int = 2,
        seed_std: float = 0.0,
        threshold: float = 1.96,
        min_improvement_margin: float | None = None,
    ) -> None:
        self.spec = spec
        self.min_replicates = min_replicates
        self.seed_std = seed_std
        self.threshold = threshold
        self.min_improvement_margin = (
            spec.min_improvement_margin
            if min_improvement_margin is None
            else float(min_improvement_margin)
        )
        self.last_evaluation: ReplicatedEvaluation | None = None
        compare_seeds(
            {},
            {},
            min_replicates=min_replicates,
            seed_std=seed_std,
            threshold=threshold,
            min_improvement_margin=self.min_improvement_margin,
        )

    def evaluate(self, archive: Sequence[Result]) -> ReplicatedEvaluation:
        evaluation = evaluate_replicated(
            self.spec,
            archive,
            key_fn=candidate_key,
            min_replicates=self.min_replicates,
            seed_std=self.seed_std,
            threshold=self.threshold,
            min_improvement_margin=self.min_improvement_margin,
        )
        self.last_evaluation = evaluation
        return evaluation

    def groups(self, archive: Sequence[Result]) -> dict[str, dict[int, Result]]:
        return self.evaluate(archive).groups

    def falsified(self, archive: Sequence[Result]) -> dict[str, FalsificationRecord]:
        return self.evaluate(archive).falsified

    def __call__(self, archive: Sequence[Result]) -> Ranked | None:
        evaluation = self.evaluate(archive)
        if evaluation.selected is None:
            return None
        result, mean, replicates = evaluation.selected
        return Ranked(result, mean, replicates)


class SearchPortfolio:
    """Inject into SwarmLoop as its proposer. One instance belongs to one campaign."""

    def __init__(
        self,
        spec: CampaignSpec,
        operators: Mapping[str, Operator],
        *,
        context_policy: ContextPolicy | None = None,
        operator_policies: Mapping[str, ContextPolicy] | None = None,
        fidelities: Sequence[float] | None = None,
        reduction: int = 3,
        exploration: float = DEFAULT_EXPLORATION,
        family_cap: int = 2,
        family_trial_limit: int | None = None,
        selection: ReplicatedSelection | None = None,
        cost: Callable[[Result], float] | None = None,
        parent_selection: ParentSelectionMode = "cmp",
        cmp_weight: float = 0.25,
        pareto_metrics: Sequence[str] = (),
        descriptors: Sequence[str] = (),
        islands: int = 1,
        migration_interval: int = 10,
        novelty_threshold: float | None = None,
        novelty_inverted_index: bool = True,
        scratchpad_interval: int | None = None,
        program_file: str | None = None,
        program: str | None = None,
        evolve_program: bool = False,
        require_confirmation_for_parents: bool | None = None,
        min_improvement_margin: float | None = None,
        adaptive_explorer: AdaptiveExplorer | None = None,
        contrastive_pairs_k: int = 3,
        lineage_trajectories_k: int = 3,
    ) -> None:
        self.spec = spec
        self.operators = dict(operators)
        self.context_policy = context_policy or ContextPolicy()
        self._context_policies = {
            name: self.context_policy.overlay((operator_policies or {}).get(name))
            for name in self.operators
        }
        if set(operator_policies or {}) - self.operators.keys():
            raise ValueError("context policy names must identify configured operators")
        context_instances: set[int] = set()
        for name, op in self.operators.items():
            if isinstance(op, TextRewrite):
                if id(op) in context_instances:
                    raise ValueError("each LLM arm needs its own operator instance")
                context_instances.add(id(op))
                op.configure_context(self._context_policies[name])
        self._reservations = ReservationBook()
        self._context_excluded: set[str] = set()
        self._context_exclusions_ready = not bool(spec.verify)
        self.minimize = spec.direction == "minimize"
        self.scheduler = ASHA(
            fidelities if fidelities is not None else [spec.fidelity],
            reduction=reduction,
            minimize=self.minimize,
        )
        if self.scheduler.fidelities[-1] != spec.fidelity or family_cap < 1:
            raise ValueError("highest rung must be spec.fidelity and family_cap must be positive")
        self._base_bandit_exploration = float(exploration)
        self.bandit = OperatorBandit(operators, exploration)
        self.family_cap = family_cap
        if family_trial_limit is not None and family_trial_limit < 1:
            raise ValueError("family_trial_limit must be positive")
        if parent_selection not in ("island", "cmp", "pareto", "map_elites"):
            raise ValueError(f"unsupported parent_selection mode: {parent_selection!r}")
        if not math.isfinite(cmp_weight) or not 0.0 <= cmp_weight <= 1.0:
            raise ValueError("cmp_weight must be finite and between 0 and 1")
        if islands < 1:
            raise ValueError("islands must be at least 1")
        if migration_interval < 1:
            raise ValueError("migration_interval must be at least 1")
        descriptor_axes = tuple(descriptors)
        if len(descriptor_axes) > 2:
            raise ValueError("descriptors supports at most 2 behavioral axes")
        if novelty_threshold is not None and (
            not math.isfinite(novelty_threshold) or not 0.0 <= novelty_threshold <= 1.0
        ):
            raise ValueError("novelty_threshold must be finite and between 0 and 1")
        if scratchpad_interval is not None and scratchpad_interval < 1:
            raise ValueError("scratchpad_interval must be positive")
        if contrastive_pairs_k < 0:
            raise ValueError("contrastive_pairs_k must be nonnegative")
        if lineage_trajectories_k < 0:
            raise ValueError("lineage_trajectories_k must be nonnegative")
        if adaptive_explorer is not None and adaptive_explorer.islands != islands:
            raise ValueError("adaptive_explorer.islands must match portfolio islands")
        self.family_trial_limit = family_trial_limit
        self.contrastive_pairs_k = contrastive_pairs_k
        self.lineage_trajectories_k = lineage_trajectories_k
        self.novelty_threshold = float(novelty_threshold) if novelty_threshold is not None else None
        self.novelty_inverted_index = bool(novelty_inverted_index)
        self.scratchpad_interval = scratchpad_interval
        self.scratchpad: Scratchpad | None = None
        self.program_evolver: ProgramEvolver | None = (
            ProgramEvolver(
                program_file=program_file,
                program=program,
                evolve=evolve_program,
                base_dir=spec.task_dir,
            )
            if (program_file is not None or program is not None or evolve_program)
            else None
        )
        self._observations_since_scratchpad = 0
        self._scratchpad_rounds = 0
        self._window_trials = 0
        self._window_hits = 0
        self._op_window_trials: Counter[str] = Counter()
        self._op_window_hits: Counter[str] = Counter()
        self.parent_selection: ParentSelectionMode = parent_selection
        self.cmp_weight = float(cmp_weight)
        self.pareto_metrics: tuple[str, ...] = tuple(pareto_metrics)
        self.descriptors: tuple[str, ...] = descriptor_axes
        self.islands = islands
        self.migration_interval = migration_interval
        self.map_elites: MapElitesGrid | None = (
            MapElitesGrid(
                descriptor_axes if descriptor_axes else ("diff_lines",),
                minimize=self.minimize,
                num_islands=islands,
            )
            if parent_selection == "map_elites"
            else None
        )
        self._island_rng = random.Random(spec.seed)
        self._candidate_island: dict[str, int] = {}
        self._next_island = 0
        self._map_elites_observations = 0
        self._island_turn = 0
        self.migrations = 0
        self._candidates_by_id: dict[str, Candidate] = {}
        self._family_trials: Counter[str] = Counter()
        self._origin: dict[str, str] = {}
        self.require_confirmation_for_parents = (
            spec.require_confirmation_for_parents
            if require_confirmation_for_parents is None
            else bool(require_confirmation_for_parents)
        )
        self.min_improvement_margin = (
            spec.min_improvement_margin
            if min_improvement_margin is None
            else float(min_improvement_margin)
        )
        if (
            isinstance(self.min_improvement_margin, bool)
            or not math.isfinite(self.min_improvement_margin)
            or self.min_improvement_margin < 0
        ):
            raise ValueError("min_improvement_margin must be finite and nonnegative")
        if selection is None and spec.confirmation_replicates > 1:
            selection = ReplicatedSelection(
                spec,
                min_replicates=max(spec.min_replicates, spec.confirmation_replicates),
                min_improvement_margin=self.min_improvement_margin,
            )
        self.selection = selection
        self._confirmation_replicates = (
            selection.min_replicates if selection is not None else spec.confirmation_replicates
        )
        self._guard_parents = (
            self.require_confirmation_for_parents and self._confirmation_replicates > 1
        )
        self._constraint_evals: dict[str, list[ConstraintEvaluation]] = defaultdict(list)
        self._constraint_disqualified: dict[str, ConstraintEvaluation] = {}
        self._falsified: dict[str, FalsificationRecord] = {}
        self._confirmed_keys: set[str] = set()
        self._map_elites_admitted: set[str] = set()
        self._failed_replicates: Counter[str] = Counter()
        self._priced = any(price_rates(spec))
        self._cost = cost
        self._seen: set[str] = set()
        self._archive: list[Result] = []
        self._at_rung: dict[tuple[str, float], float] = {}
        self._by_recipe: dict[tuple[str, float], dict[int, Result]] = defaultdict(dict)
        self._at_seed: dict[str, Candidate] = {}
        self._issued: set[tuple[str, int, float]] = set()
        self._pending_context: set[tuple[str, int, float]] = set()
        self._chosen: set[str] = set()
        self._arm_jobs: dict[ProposalJob, str] = {}
        self._failed: set[tuple[str, int, float]] = set()
        self._handled_failures: set[str] = set()
        self._managed_novelty_filters: list[NoveltyFilter] = []
        if self.novelty_threshold is not None:
            shared_text_filter = NoveltyFilter(
                self.novelty_threshold, inverted_index=self.novelty_inverted_index
            )
            shared_used = False
            code_filters: dict[tuple[tuple[str, str], ...], NoveltyFilter] = {}
            for op in self.operators.values():
                if not isinstance(op, TextRewrite) or op.novelty_filter is not None:
                    continue
                if isinstance(op, CodeDiff):
                    key = tuple(sorted(op.base_files.items()))
                    flt = code_filters.get(key)
                    if flt is None:
                        flt = NoveltyFilter(
                            self.novelty_threshold,
                            base_files=op.base_files,
                            inverted_index=self.novelty_inverted_index,
                        )
                        code_filters[key] = flt
                        self._managed_novelty_filters.append(flt)
                    op.novelty_filter = flt
                else:
                    op.novelty_filter = shared_text_filter
                    shared_used = True
            if shared_used:
                self._managed_novelty_filters.append(shared_text_filter)
        self.adaptive_explorer: AdaptiveExplorer = (
            adaptive_explorer
            if adaptive_explorer is not None
            else AdaptiveExplorer(
                islands=islands,
                base_novelty_threshold=self.novelty_threshold,
                minimize=self.minimize,
            )
        )
        self._sync_adaptive_controls()
        if self.program_evolver is not None:
            self._broadcast_research_program(self.program_evolver.prompt_text())

    def set_context_exclusions(self, recipe_keys: Sequence[str]) -> None:
        """Loop hook: supply verifier-rejected recipe keys before ask/replay."""
        self._context_excluded = set(recipe_keys)
        self._context_exclusions_ready = True

    def discard(self, candidate: Candidate) -> None:
        """Release transient admission after cancellation or static rejection."""
        seed = self.spec.seed if candidate.seed is None else candidate.seed
        fidelity = (
            self.scheduler.fidelities[0] if candidate.fidelity is None else candidate.fidelity
        )
        identity = (candidate_key(candidate), seed, fidelity)
        self._reservations.release(candidate, owner=identity)
        self._pending_context.discard(identity)

    def _arm_context(self, name: str, parents: list[Candidate]) -> list[Candidate]:
        policy = self._context_policies[name]
        op = self.operators[name]
        if not policy.blind or not isinstance(op, TextRewrite):
            return parents
        excluded = (
            set(self._constraint_disqualified) | set(self._falsified) | self._context_excluded
        )
        history = retrieve(
            self.spec,
            self._archive if self._context_exclusions_ready else [],
            arm=name,
            owners=self._origin,
            policy=policy,
            excluded=excluded | {key for key, _, _ in self._pending_context},
        )
        ids = {row["source_candidate_id"] for row in history}
        selected = [
            self._candidates_by_id[cid]
            for cid in sorted(ids)
            if cid in self._candidates_by_id
            and self._is_parent_eligible(
                candidate_key(self._candidates_by_id[cid]), self._candidates_by_id[cid].fidelity
            )
        ]
        selected.extend(c for c in self.spec.candidates if candidate_key(c) not in excluded)
        selected = [c for c in selected if self._family_room(c.family)]
        if isinstance(op, TextRewrite):
            op.set_context_history(history, selected)
        return selected

    @property
    def falsified(self) -> dict[str, FalsificationRecord]:
        return dict(self._falsified)

    @property
    def disqualified(self) -> dict[str, ConstraintEvaluation]:
        return dict(self._constraint_disqualified)

    def _sync_confirmation(self) -> ReplicatedEvaluation | None:
        if self.selection is None:
            return None
        evaluation = self.selection.evaluate(self._archive)
        self._confirmed_keys = set(evaluation.confirmed)
        self._falsified = dict(evaluation.falsified)
        for key, ce in evaluation.disqualified.items():
            self._constraint_disqualified[key] = ce
        if self.map_elites is not None and self._guard_parents:
            for key in sorted(self._confirmed_keys):
                if key in self._map_elites_admitted or key in self._constraint_disqualified:
                    continue
                seeds = evaluation.groups.get(key)
                if not seeds:
                    continue
                seed_results = list(seeds.values())
                mean_score = fmean(r.metrics[self.spec.metric] for r in seed_results)
                rep = seed_results[0]
                desc = _extract_descriptors(rep, self.map_elites.axes)
                if desc is None:
                    continue
                cand = rep.attempt.trial.candidate
                island = self._assign_island(cand)
                self.map_elites.add(cand.candidate_id, float(mean_score), desc, island=island)
                self._map_elites_admitted.add(key)
                self._map_elites_observations += 1
                if (
                    self.islands > 1
                    and self._map_elites_observations % self.migration_interval == 0
                ):
                    self.migrations += self.map_elites.migrate()
        return evaluation

    def _is_parent_eligible(self, key: str, level: float | None = None) -> bool:
        if key in self._constraint_disqualified:
            return False
        if self._guard_parents:
            if level is not None and level != self.spec.fidelity:
                return False
            return key in self._confirmed_keys and key not in self._falsified
        return True

    def _sync_adaptive_controls(self) -> None:
        self.bandit.exploration = (
            self._base_bandit_exploration * self.adaptive_explorer.exploration_multiplier
        )
        if self.novelty_threshold is not None and self._managed_novelty_filters:
            adjusted = self.adaptive_explorer.novelty_threshold(self.novelty_threshold)
            for flt in self._managed_novelty_filters:
                flt.threshold = adjusted

    def checkpoint_state(self) -> dict[str, Any]:
        """Checkpoint memory only; archives/bandits are rebuilt by ordered result replay."""
        return {
            "format": 1,
            "result_count": len(self._archive),
            "scratchpad": self.scratchpad.model_dump() if self.scratchpad else None,
            "program": (self.program_evolver.checkpoint_state() if self.program_evolver else None),
            "observations_since_scratchpad": self._observations_since_scratchpad,
            "scratchpad_rounds": self._scratchpad_rounds,
            "window_trials": self._window_trials,
            "window_hits": self._window_hits,
            "op_window_trials": dict(self._op_window_trials),
            "op_window_hits": dict(self._op_window_hits),
            "adaptive": self.adaptive_explorer.checkpoint_state(),
        }

    def restore_state(self, state: dict[str, Any]) -> None:
        """Apply after replaying exactly the checkpoint prefix, before any newer results."""
        saved = SearchMemory.model_validate_json(json.dumps(state, allow_nan=False))
        if saved.result_count != len(self._archive):
            raise ValueError("Search checkpoint does not match replayed result prefix")
        self.scratchpad = saved.scratchpad
        if saved.program is not None:
            if self.program_evolver is None:
                raise ValueError("Search checkpoint requires a configured program evolver")
            self.program_evolver.restore_state(saved.program.model_dump(mode="json"))
        self._observations_since_scratchpad = saved.observations_since_scratchpad
        self._scratchpad_rounds = saved.scratchpad_rounds
        self._window_trials = saved.window_trials
        self._window_hits = saved.window_hits
        self._op_window_trials = Counter(saved.op_window_trials)
        self._op_window_hits = Counter(saved.op_window_hits)
        if saved.adaptive is not None:
            self.adaptive_explorer.restore_state(saved.adaptive)
            self._sync_adaptive_controls()
        self._broadcast_scratchpad(self.scratchpad)
        if self.program_evolver is not None:
            self._broadcast_research_program(self.program_evolver.prompt_text())

    def _model_providers(self) -> dict[str, Any]:
        """Map each ``op@label`` model label to its shared provider, in arm order."""
        providers: dict[str, Any] = {}
        for name, op in self.operators.items():
            _, has_label, label = name.partition("@")
            generate = getattr(op, "generate", None)
            if has_label and isinstance(getattr(generate, "usage", None), UsageTotals):
                providers.setdefault(label, generate)
        return providers

    def proposer_priced(self) -> bool:
        """Whether any model arm prices its own tokens."""
        return any(provider.usage.priced for provider in self._model_providers().values())

    def proposer_usage_by_model(self) -> dict[str, dict[str, Any]]:
        """Return this process's usage per model label with its effective settings."""
        breakdown: dict[str, dict[str, Any]] = {}
        seen: set[int] = set()
        for label, provider in self._model_providers().items():
            usage: UsageTotals = provider.usage
            if id(usage) in seen:
                continue
            seen.add(id(usage))
            settings = getattr(provider, "settings", None)
            entry: dict[str, Any] = {
                "provider": getattr(settings, "provider", "") or None,
                "model": getattr(provider, "model", None),
                "reasoning": getattr(settings, "reasoning", None),
                "priority": getattr(settings, "priority", "default"),
            }
            entry.update(usage.to_dict())
            breakdown[label] = entry
        return breakdown

    def proposer_usage(self) -> dict[str, int | float]:
        totals = UsageTotals()
        seen_providers: set[int] = set()
        for op in self.operators.values():
            provider_usage = getattr(getattr(op, "generate", None), "usage", None)
            if isinstance(provider_usage, UsageTotals):
                provider_id = id(provider_usage)
                if provider_id in seen_providers:
                    continue
                seen_providers.add(provider_id)
                totals.add(provider_usage)
                continue
            read_usage = getattr(op, "usage", None)
            if callable(read_usage):
                op_usage = read_usage()
                if isinstance(op_usage, UsageTotals):
                    totals.add(op_usage)
        return totals.to_dict()

    def _family_room(self, family: str) -> bool:
        return (
            self.family_trial_limit is None or self._family_trials[family] < self.family_trial_limit
        )

    def _remember(self, candidate: Candidate, seed: int, fidelity: float) -> None:
        identity = (candidate_key(candidate), seed, fidelity)
        if identity not in self._issued:
            self._issued.add(identity)
            self._pending_context.add(identity)
            self._family_trials[candidate.family] += 1
        if candidate.operator in self.operators:
            self._origin[candidate.candidate_id] = candidate.operator
        elif candidate.operator in {"asha", "replicate"} and candidate.parents:
            origin = self._origin.get(candidate.parents[0])
            if origin is not None:
                self._origin[candidate.candidate_id] = origin

    def restore_trials(self, trials: Sequence[Trial]) -> None:
        """After result replay, reserve durable work that still lacks an outcome."""
        for trial in trials:
            candidate = trial.candidate
            self._remember(candidate, trial.seed, trial.fidelity)
            policy = self._context_policies.get(candidate.operator, self.context_policy)
            identity = (candidate_key(candidate), trial.seed, trial.fidelity)
            if policy.coordination and identity in self._pending_context:
                self._reservations.reserve(candidate, policy, owner=identity)
            if candidate.operator == "asha":
                trajectory = json.dumps([candidate_key(candidate), trial.seed])
                self.scheduler.restore(trajectory, trial.fidelity, None)

    def _charge(self, result: Result, gain: float) -> None:
        candidate = result.attempt.trial.candidate
        # Custom meters may report currency even when no static price is set.
        if self._cost is None and not self._priced and result.cost > 0:
            self._priced = True
            for arm in self.bandit.arms.values():
                arm.cost = 0.0  # all preceding currency charges were zero
        origin = self._origin.get(candidate.candidate_id)
        if origin is None:
            return
        if candidate.operator == origin and candidate.candidate_id not in self._chosen:
            self.bandit.arms[origin].pulls += 1
            self._chosen.add(candidate.candidate_id)
        cost = (
            self._cost(result)
            if self._cost
            else (result.cost if self._priced else result.attempt.trial.fidelity)
        )
        self.bandit.observe(origin, 0.0 if candidate.operator == "replicate" else gain, cost)

    def tell(self, result: Result) -> None:
        trial = result.attempt.trial
        if trial.campaign_id != self.spec.campaign_id:
            raise ValueError("result belongs to another campaign")
        if result.attempt.attempt_id in self._seen:
            return
        self._seen.add(result.attempt.attempt_id)
        self._archive.append(result)
        candidate = trial.candidate
        key = candidate_key(candidate)
        self._remember(candidate, trial.seed, trial.fidelity)
        if result.status == "ok" or result.attempt.number >= self.spec.max_attempts:
            identity = (key, trial.seed, trial.fidelity)
            self._reservations.release(candidate, owner=identity)
            self._pending_context.discard(identity)
        self._candidates_by_id[candidate.candidate_id] = replace(
            candidate, seed=trial.seed, fidelity=trial.fidelity
        )
        if result.status == "ok" and self.spec.constraints:
            constraint_eval = evaluate_constraints(result.metrics, self.spec.constraints)
            if constraint_eval.violations:
                self._constraint_evals[key].append(constraint_eval)
            if not constraint_eval.satisfied:
                self._constraint_disqualified[key] = merge_constraint_evaluations(
                    self._constraint_evals[key]
                )
        constraint_ok = key not in self._constraint_disqualified
        value = result.metrics.get(self.spec.metric)
        ok = result.status == "ok" and value is not None and math.isfinite(value) and constraint_ok
        if not ok and (
            not constraint_ok
            or result.status == "ok"
            or result.attempt.number >= self.spec.max_attempts
        ):
            self._failed.add((key, trial.seed, trial.fidelity))
            if trial.fidelity == self.spec.fidelity and candidate.operator == "replicate":
                self._failed_replicates[key] += 1
        gain = 0.0
        had_prior_at_rung = any(f == trial.fidelity for _, f in self._at_rung)
        island = self._assign_island(candidate) if self.islands > 1 else 0
        if value is not None and ok:
            parent_values = [
                self._at_rung[p, trial.fidelity]
                for p in candidate.parents
                if (p, trial.fidelity) in self._at_rung
            ]
            if not parent_values:
                parent_values = [v for (_, f), v in self._at_rung.items() if f == trial.fidelity]
            if parent_values:
                gain = min(parent_values) - value if self.minimize else value - max(parent_values)
            self._at_rung[candidate.candidate_id, trial.fidelity] = value
            self._by_recipe[key, trial.fidelity].setdefault(trial.seed, result)
            trajectory = json.dumps([key, trial.seed])
            self._at_seed[trajectory] = replace(candidate, seed=trial.seed, fidelity=trial.fidelity)
            if trial.fidelity == self.scheduler.fidelities[0] or candidate.operator == "asha":
                self.scheduler.restore(trajectory, trial.fidelity, value)
            if self.map_elites is not None and not self._guard_parents:
                desc = _extract_descriptors(result, self.map_elites.axes)
                if desc is not None:
                    self.map_elites.add(candidate.candidate_id, float(value), desc, island=island)
                    self._map_elites_observations += 1
                    if (
                        self.islands > 1
                        and self._map_elites_observations % self.migration_interval == 0
                    ):
                        self.migrations += self.map_elites.migrate()
        elif candidate.operator == "asha":
            self.scheduler.restore(json.dumps([key, trial.seed]), trial.fidelity, None)
        if self.selection is not None:
            self._sync_confirmation()
        self._observations_since_scratchpad += 1
        self._window_trials += 1
        improved = ok and gain > 0.0
        if improved:
            self._window_hits += 1
        origin = self._origin.get(candidate.candidate_id)
        if origin is not None:
            self._op_window_trials[origin] += 1
            if improved:
                self._op_window_hits[origin] += 1
        self.adaptive_explorer.observe(
            improved=improved,
            gain=gain,
            score=float(value) if (value is not None and ok) else None,
            island=island,
            is_baseline=ok and not had_prior_at_rung,
        )
        self._sync_adaptive_controls()
        self._charge(result, gain)
        for name, op in self.operators.items():
            if self._context_policies[name].blind and isinstance(op, TextRewrite):
                op._register_novelty(candidate)  # coordinator-only; no prompt history
                continue
            observe = getattr(op, "tell", None)
            if observe is not None:
                observe(result)

    def _assign_island(self, candidate: Candidate) -> int:
        existing = self._candidate_island.get(candidate.candidate_id)
        if existing is not None:
            return existing
        for parent_id in candidate.parents:
            parent_island = self._candidate_island.get(parent_id)
            if parent_island is not None:
                self._candidate_island[candidate.candidate_id] = parent_island
                return parent_island
        island = self._next_island % self.islands
        self._next_island += 1
        self._candidate_island[candidate.candidate_id] = island
        return island

    def _parents(self) -> list[Candidate]:
        if self.selection is not None:
            self._sync_confirmation()
        pool: list[Parent] = []
        candidates: dict[str, Candidate] = {}
        represented_records: list[ArchiveRecord] = []
        # Use the highest observed fidelity of each recipe. Rank within each
        # fidelity before combining the pools so metrics from different rungs
        # never enter a numerical comparison.
        represented: set[str] = set()
        for fidelity in reversed(self.scheduler.fidelities):
            rung = []
            for (key, level), seeds in self._by_recipe.items():
                if level != fidelity or key in represented:
                    continue
                if not self._is_parent_eligible(key, level):
                    continue
                seed_results = list(seeds.values())
                result = seed_results[0]
                trial = result.attempt.trial
                candidate = replace(trial.candidate, seed=trial.seed, fidelity=trial.fidelity)
                features = frozenset(
                    f"{k}={json.dumps(v, sort_keys=True)}" for k, v in candidate.params.items()
                )
                if candidate.text or candidate.diff:
                    features |= frozenset((candidate.text or candidate.diff or "").split())
                score = fmean(r.metrics[self.spec.metric] for r in seed_results)
                rung.append(
                    (score, key, Parent(candidate.candidate_id, candidate.family, score, features))
                )
                candidates[candidate.candidate_id] = candidate
                represented_records.append(
                    _aggregate_archive_record(candidate, score, seed_results)
                )
                represented.add(key)
            rung.sort(key=lambda row: (row[0] if self.minimize else -row[0], row[1]))
            offset = len(pool)
            pool.extend(replace(row[2], score=float(i)) for i, row in enumerate(rung, offset))

        count = max(2, self.spec.top_k)
        parents: list[Candidate] = []
        if self.parent_selection == "cmp":
            valid_archive = [
                r
                for r in self._archive
                if candidate_key(r.attempt.trial.candidate) not in self._constraint_disqualified
            ]
            archive_records = records_from_results(
                valid_archive, self.spec.metric, minimize=self.minimize
            )
            clade_scores = (
                clade_metaproductivity(archive_records, minimize=self.minimize)
                if archive_records
                else None
            )
            max_novelty = max(0.0, 1.0 - self.cmp_weight)
            novelty_weight = self.adaptive_explorer.parent_novelty_weight(
                min(0.25, max_novelty),
                max_weight=max_novelty,
            )
            selected = island_parents(
                pool,
                count,
                per_family=self.family_cap,
                novelty_weight=novelty_weight,
                clade_scores=clade_scores,
                cmp_weight=self.cmp_weight,
            )
            parents = [candidates[p.candidate_id] for p in selected]
        elif self.parent_selection == "pareto":
            if _has_pareto_objectives(represented_records, self.pareto_metrics):
                pareto_ids = pareto_parents(
                    represented_records,
                    count,
                    minimize=self.minimize,
                    metrics=self.pareto_metrics,
                )
                parents = [candidates[cid] for cid in pareto_ids if cid in candidates]
            if not parents:
                selected = island_parents(
                    pool,
                    count,
                    per_family=self.family_cap,
                    novelty_weight=self.adaptive_explorer.parent_novelty_weight(
                        0.25, max_weight=0.75
                    ),
                )
                parents = [candidates[p.candidate_id] for p in selected]
        elif self.parent_selection == "map_elites":
            if self.map_elites is not None and self.map_elites.elites():
                island_idx: int | None = None
                if self.islands > 1:
                    populated = [
                        idx for idx in range(self.islands) if self.map_elites.elites(island=idx)
                    ]
                    if populated:
                        island_idx = self.adaptive_explorer.select_island(
                            self._island_rng, eligible=populated
                        )
                    else:
                        island_idx = self._island_turn % self.islands
                        self._island_turn += 1
                elite_ids = self.map_elites.sample_parents(
                    count, rng=self._island_rng, island=island_idx
                )
                if island_idx is not None and len(elite_ids) < count:
                    extra_ids = self.map_elites.sample_parents(
                        count, rng=self._island_rng, island=None
                    )
                    for cid in extra_ids:
                        if cid not in elite_ids:
                            elite_ids.append(cid)
                        if len(elite_ids) >= count:
                            break
                parents = [
                    candidates.get(cid) or self._candidates_by_id[cid]
                    for cid in elite_ids
                    if cid in candidates or cid in self._candidates_by_id
                ]
                parents = [
                    p for p in parents if self._is_parent_eligible(candidate_key(p), p.fidelity)
                ]
            if not parents:
                selected = island_parents(
                    pool,
                    count,
                    per_family=self.family_cap,
                    novelty_weight=self.adaptive_explorer.parent_novelty_weight(
                        0.25, max_weight=0.75
                    ),
                )
                parents = [candidates[p.candidate_id] for p in selected]
        else:
            selected = island_parents(
                pool,
                count,
                per_family=self.family_cap,
                novelty_weight=self.adaptive_explorer.parent_novelty_weight(0.25, max_weight=0.75),
            )
            parents = [candidates[p.candidate_id] for p in selected]

        if not parents and not self._guard_parents:
            parents = [
                c
                for c in self.spec.candidates
                if candidate_key(c) not in self._constraint_disqualified
            ]
        return sorted(
            (p for p in parents if self._family_room(p.family)),
            key=lambda p: self._family_trials[p.family],
        )

    def _crossover_parents(self, parents: list[Candidate]) -> list[Candidate]:
        records = records_from_results(self._archive, self.spec.metric, minimize=self.minimize)
        eligible_records = [
            rec
            for rec in records
            if rec.candidate_id in self._candidates_by_id
            and self._family_room(self._candidates_by_id[rec.candidate_id].family)
            and self._is_parent_eligible(
                candidate_key(self._candidates_by_id[rec.candidate_id]),
                self._candidates_by_id[rec.candidate_id].fidelity,
            )
        ]
        pair = complementary_pair(eligible_records)
        if pair is None:
            return parents
        cand_a = self._candidates_by_id[pair[0]]
        cand_b = self._candidates_by_id[pair[1]]
        prioritized = [cand_a, cand_b]
        seen = {cand_a.candidate_id, cand_b.candidate_id}
        prioritized.extend(p for p in parents if p.candidate_id not in seen)
        return prioritized

    def _reserve(self, candidate: Candidate) -> Candidate | None:
        seed = self.spec.seed if candidate.seed is None else candidate.seed
        fidelity = (
            self.scheduler.fidelities[0] if candidate.fidelity is None else candidate.fidelity
        )
        identity = (candidate_key(candidate), seed, fidelity)
        if identity in self._issued or not self._family_room(candidate.family):
            return None
        policy = self._context_policies.get(candidate.operator, self.context_policy)
        if (
            candidate.operator in self.operators
            and policy.coordination
            and not self._reservations.reserve(candidate, policy, owner=identity)
        ):
            return None
        self._remember(candidate, seed, fidelity)
        self._chosen.add(candidate.candidate_id)
        return replace(candidate, seed=seed, fidelity=fidelity)

    def _followups(self, k: int) -> list[Candidate]:
        batch: list[Candidate] = []
        if self.selection is not None:
            evaluation = self._sync_confirmation()
            assert evaluation is not None
            groups = evaluation.groups
            incumbent = evaluation.selected
            incumbent_score: float | None = incumbent[1] if incumbent is not None else None
            if incumbent_score is None and evaluation.confirmed:
                confirmed_means = [
                    fmean(r.metrics[self.spec.metric] for r in groups[c_key].values())
                    for c_key in evaluation.confirmed
                    if c_key in groups
                ]
                if confirmed_means:
                    incumbent_score = (
                        min(confirmed_means) if self.minimize else max(confirmed_means)
                    )
            gate_promising_only = self.spec.confirmation_replicates > 1
            ranked = sorted(
                groups.items(),
                key=lambda item: fmean(r.metrics[self.spec.metric] for r in item[1].values()),
                reverse=not self.minimize,
            )
            for key, seeds in ranked:
                if len(batch) == k:
                    return batch
                if key in evaluation.falsified or key in evaluation.disqualified:
                    continue
                if len(seeds) >= self.selection.min_replicates:
                    continue
                if self._failed_replicates[key] >= self.selection.min_replicates:
                    continue
                issued = {
                    s for key_, s, f in self._issued if key_ == key and f == self.spec.fidelity
                }
                viable = sum((key, seed, self.spec.fidelity) not in self._failed for seed in issued)
                if viable >= self.selection.min_replicates:
                    continue
                if gate_promising_only and incumbent_score is not None:
                    cand_mean = fmean(r.metrics[self.spec.metric] for r in seeds.values())
                    beats_incumbent = (
                        cand_mean < incumbent_score
                        if self.minimize
                        else cand_mean > incumbent_score
                    )
                    already_confirming = len(seeds) > 1 or len(issued) > 1
                    needs_more_elites = len(evaluation.confirmed) < self.spec.top_k
                    if not (beats_incumbent or already_confirming or needs_more_elites):
                        continue
                parent = next(iter(seeds.values())).attempt.trial.candidate
                seed = self.spec.seed
                while len(batch) < k and viable < self.selection.min_replicates:
                    while seed in issued:
                        seed += 1
                    replicate = self._reserve(
                        child(parent, "replicate", seed=seed, fidelity=self.spec.fidelity)
                    )
                    if replicate is None:
                        break
                    issued.add(seed)
                    viable += 1
                    batch.append(replicate)

        def eligible(trajectory: str) -> bool:
            cand = self._at_seed[trajectory]
            return candidate_key(cand) not in self._constraint_disqualified and self._family_room(
                cand.family
            )

        while len(batch) < k and (promotion := self.scheduler.promote(eligible)) is not None:
            trajectory, fidelity = promotion
            parent = self._at_seed[trajectory]
            proposal = self._reserve(child(parent, "asha", seed=parent.seed, fidelity=fidelity))
            if proposal is not None:
                batch.append(proposal)
        return batch

    def _broadcast_scratchpad(self, scratchpad: Scratchpad | None) -> None:
        for op in self.operators.values():
            if isinstance(op, TextRewrite) and not op.context_policy.blind:
                op.set_scratchpad(scratchpad)

    def _broadcast_research_program(self, program: str | None) -> None:
        for op in self.operators.values():
            if isinstance(op, TextRewrite) and not op.context_policy.blind:
                op.set_research_program(program)

    def _broadcast_contrastive_context(self) -> None:
        targets = [
            op
            for op in self.operators.values()
            if callable(getattr(op, "set_contrastive_context", None))
            and not (isinstance(op, TextRewrite) and op.context_policy.blind)
        ]
        if not targets:
            return
        rationales: dict[str, str] = {}
        for op in targets:
            snap = getattr(op, "rationales_snapshot", None)
            if callable(snap):
                rationales.update(snap())
        pairs = (
            build_contrastive_pairs(
                self._archive,
                self._candidates_by_id,
                metric=self.spec.metric,
                direction=self.spec.direction,
                max_pairs=self.contrastive_pairs_k,
                disqualified_keys=self._constraint_disqualified,
                rationales=rationales,
            )
            if self.contrastive_pairs_k > 0
            else []
        )
        trajectories = (
            build_lineage_trajectories(
                self._archive,
                self._candidates_by_id,
                metric=self.spec.metric,
                direction=self.spec.direction,
                max_trajectories=self.lineage_trajectories_k,
                disqualified_keys=self._constraint_disqualified,
                rationales=rationales,
            )
            if self.lineage_trajectories_k > 0
            else []
        )
        guidance = (
            self.adaptive_explorer.summary()
            if self.adaptive_explorer.total_observations > 0
            else None
        )
        for op in targets:
            setter = getattr(op, "set_contrastive_context", None)
            if callable(setter):
                setter(pairs, trajectories, adaptive_guidance=guidance)

    def _meta_result_summary(self, result: Result) -> dict[str, Any]:
        candidate = result.attempt.trial.candidate
        val = result.metrics.get(self.spec.metric)
        entry: dict[str, Any] = {
            "candidate_id": candidate.candidate_id,
            "operator": candidate.operator,
            "status": result.status,
            "metrics": {self.spec.metric: val} if _is_finite_number(val) else {},
        }
        if result.error:
            entry["error"] = result.error[:256]
        fb = _compact_feedback(result.feedback)
        if fb is not None:
            entry["feedback"] = fb
        return entry

    async def _refresh_meta(self, spec: CampaignSpec) -> None:
        # A cancelled provider call must not consume an unevaluated hit-rate window.
        # Provider usage remains separately accounted, even if memory rolls back.
        previous = self.checkpoint_state()
        try:
            await self._refresh_meta_window(spec)
        except BaseException:
            self.restore_state(previous)
            raise

    async def _refresh_meta_window(self, spec: CampaignSpec) -> None:
        llm_op = next(
            (
                op
                for op in self.operators.values()
                if isinstance(op, TextRewrite) and not op.context_policy.blind
            ),
            None,
        )
        self._observations_since_scratchpad = 0
        window_trials = self._window_trials
        window_hits = self._window_hits
        op_trials = dict(self._op_window_trials)
        op_hits = dict(self._op_window_hits)
        self._window_trials = 0
        self._window_hits = 0
        self._op_window_trials.clear()
        self._op_window_hits.clear()

        if llm_op is None:
            return

        self._scratchpad_rounds += 1
        meta_seed = spec.seed + 1000 * self._scratchpad_rounds
        scored_ok = [
            res
            for res in self._archive
            if res.status == "ok"
            and _is_finite_number(res.metrics.get(self.spec.metric))
            and candidate_key(res.attempt.trial.candidate) not in self._constraint_disqualified
        ]
        scored_ok.sort(
            key=lambda res: (
                res.metrics[self.spec.metric] if self.minimize else -res.metrics[self.spec.metric],
                res.attempt.trial.candidate.candidate_id,
            )
        )
        top_rows = [self._meta_result_summary(res) for res in scored_ok[:6]]
        recent_rows = [self._meta_result_summary(res) for res in self._archive[-10:]]
        failure_rows = [
            self._meta_result_summary(res) for res in self._archive if res.status == "failed"
        ][-6:]

        meta_timeout = max(1.0, spec.proposal_timeout_seconds * 0.4)
        try:
            async with asyncio.timeout(meta_timeout):
                distilled = await distill_scratchpad(
                    llm_op.generate,
                    objective=llm_op.objective,
                    metric=spec.metric,
                    direction=spec.direction,
                    top_results=top_rows,
                    recent_results=recent_rows,
                    recent_failures=failure_rows,
                    previous=self.scratchpad,
                    seed=meta_seed,
                )
        except (TimeoutError, ProviderError, ValidationError, ValueError, OSError):
            distilled = None
        if distilled is not None:
            self.scratchpad = distilled
            self._broadcast_scratchpad(distilled)

        if self.program_evolver is not None and self.program_evolver.evolve:
            window_hit_rate = window_hits / window_trials if window_trials > 0 else 0.0
            operator_hit_rates = {
                name: op_hits.get(name, 0) / count for name, count in op_trials.items() if count > 0
            }
            try:
                async with asyncio.timeout(meta_timeout):
                    await self.program_evolver.step(
                        llm_op.generate,
                        objective=llm_op.objective,
                        metric=spec.metric,
                        direction=spec.direction,
                        scratchpad=self.scratchpad,
                        operator_hit_rates=operator_hit_rates,
                        window_hit_rate=window_hit_rate,
                        seed=meta_seed + 1,
                    )
            except (TimeoutError, ProviderError, ValidationError, ValueError, OSError):
                pass
            self._broadcast_research_program(self.program_evolver.prompt_text())

    def _finished(self, task: ProposalJob) -> None:
        self._arm_jobs.pop(task, None)
        if not task.cancelled():
            task.exception()

    async def ask(
        self, spec: CampaignSpec, archive: Sequence[Result], k: int
    ) -> Sequence[Candidate]:
        if spec.campaign_id != self.spec.campaign_id:
            raise ValueError("proposer belongs to another campaign")
        if k <= 0:
            return []
        for result in archive:
            self.tell(result)
        if (
            self.scratchpad_interval is not None
            and self._observations_since_scratchpad >= self.scratchpad_interval
        ):
            await self._refresh_meta(spec)
        batch = self._followups(k)
        for initial in spec.candidates:
            if len(batch) == k:
                return batch
            if (candidate := self._reserve(initial)) is not None:
                batch.append(candidate)
        self._broadcast_contrastive_context()
        parents = self._parents()
        eligible = [name for name in self.operators if name not in self._arm_jobs.values()]
        arm_parents = {name: self._arm_context(name, parents) for name in eligible}
        eligible = [
            name
            for name in eligible
            if len(arm_parents[name]) >= 2
            or (
                name not in {"crossover", "ensemble-add", "llm-code-crossover"}
                and not isinstance(self.operators[name], CodeCrossover)
            )
        ]
        failure = None
        if any(
            isinstance(self.operators[name], TextRewrite)
            and not isinstance(self.operators[name], CodeCrossover)
            for name in eligible
        ):
            failure = next(
                (
                    result
                    for result in reversed(self._archive)
                    if result.status == "failed"
                    and result.attempt.number >= spec.max_attempts
                    and result.attempt.attempt_id not in self._handled_failures
                    and self._family_room(result.attempt.trial.candidate.family)
                ),
                None,
            )
        if not parents and not any(arm_parents.values()):
            eligible = [
                name
                for name in eligible
                if name != "new-seed"
                and (
                    not isinstance(self.operators[name], TextRewrite)
                    or (failure is not None and not isinstance(self.operators[name], CodeCrossover))
                )
            ]

        # Keep some of the loop's outer deadline for returning fast siblings.
        timeout = spec.proposal_timeout_seconds * 0.85
        inner = replace(spec, proposal_timeout_seconds=timeout * 0.85)
        loop = asyncio.get_running_loop()
        end = loop.time() + timeout
        while eligible and len(batch) < k and loop.time() < end:
            counts = Counter(self.bandit.choose(eligible) for _ in range(k - len(batch)))
            jobs: dict[ProposalJob, str] = {}
            failure_jobs: dict[ProposalJob, str] = {}
            failure_assigned = False
            for name, count in counts.items():
                operator = self.operators[name]
                selected_parents = arm_parents[name]
                if (
                    failure is not None
                    and not self._context_policies[name].blind
                    and not failure_assigned
                    and isinstance(operator, TextRewrite)
                    and not isinstance(operator, CodeCrossover)
                ):
                    job = start_proposal(
                        partial(operator.propose, inner, selected_parents, count, failure=failure)
                    )
                    jobs[job] = name
                    failure_jobs[job] = failure.attempt.attempt_id
                    failure_assigned = True
                elif isinstance(operator, CodeCrossover):
                    crossover_parents = (
                        selected_parents
                        if self._context_policies[name].blind
                        else self._crossover_parents(parents)
                    )
                    jobs[
                        start_proposal(partial(operator.propose, inner, crossover_parents, count))
                    ] = name
                else:
                    jobs[
                        start_proposal(partial(operator.propose, inner, selected_parents, count))
                    ] = name
            self._arm_jobs.update(jobs)
            for job in jobs:
                job.add_done_callback(self._finished)
            accepted_by_name: Counter[str] = Counter()
            try:
                done, _ = await asyncio.wait(jobs, timeout=max(0, end - loop.time()))
                for job, name in jobs.items():
                    if job in done:
                        proposals = proposal_result(job)[: counts[name]]
                        if job in failure_jobs:
                            self._handled_failures.add(failure_jobs[job])
                            failure = None
                        for candidate in proposals:
                            attributed = (
                                candidate
                                if candidate.operator == name
                                else replace(candidate, operator=name)
                            )
                            if (proposal := self._reserve(attributed)) is not None:
                                batch.append(proposal)
                                accepted_by_name[name] += 1
                            else:
                                discard = getattr(self.operators[name], "discard", None)
                                if discard is not None:
                                    discard(candidate)
                    eligible.remove(name)
            finally:
                for name, count in counts.items():
                    if accepted_by_name[name] < count:
                        self.bandit.cancel_pull(name, count - accepted_by_name[name])
                for job in jobs:
                    if not job.done():
                        job.cancel()
        return batch
