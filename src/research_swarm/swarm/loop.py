"""Fill available worker slots, consume observations as they arrive and select in code."""

from __future__ import annotations

import asyncio
import json
import logging
import math
import time
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, replace
from decimal import Decimal
from itertools import chain, islice, product
from time import monotonic
from typing import Any, Protocol, runtime_checkable
from uuid import NAMESPACE_URL, uuid5

from research_swarm.swarm.interfaces import (
    Attempt,
    Backend,
    CampaignSpec,
    Candidate,
    Proposer,
    Result,
    Store,
    Trial,
    Worker,
)
from research_swarm.swarm.panels import PanelStudy
from research_swarm.swarm.population import Population, Ranked
from research_swarm.swarm.resources import _price
from research_swarm.swarm.selection import (
    ConstraintEvaluation,
    FalsificationRecord,
    ReplicatedEvaluation,
    evaluate_constraints,
    evaluate_replicated,
)
from research_swarm.swarm.spec import search_work, validate_seed
from research_swarm.swarm.store_backend import StoreOptions
from research_swarm.swarm.verifier import (
    CandidateVerifier,
    PromotionAuditor,
    StaticCandidateVerifier,
    VerificationResult,
)

_LOGGER = logging.getLogger(__name__)


class PanelDecision(Protocol):
    @property
    def promoted(self) -> bool: ...


class PanelPolicy(Protocol):
    def calibrate(self) -> object: ...
    def record_search(self, candidate_key: str, seed: int) -> object: ...
    def consider(self, challenger_key: str, incumbent_key: str | None) -> PanelDecision: ...


@runtime_checkable
class _ExhaustionStore(Protocol):
    def exhausted_after(self, campaign_id: str) -> int | None: ...
    def mark_exhausted(self, campaign_id: str, observations: int) -> None: ...


@runtime_checkable
class _PanelCheckpointStore(Protocol):
    def has_panel_checkpoint(self, campaign_id: str, key: str) -> bool: ...
    def record_panel_checkpoint(self, campaign_id: str, binding: str, key: str) -> None: ...


def candidate_key(candidate: Candidate) -> str:
    """Held-out evaluators can reconstruct the recipe independently of its trial or lineage."""
    return json.dumps(
        {
            "params": candidate.params,
            "text": candidate.text,
            "diff": candidate.diff,
            "source_revision": candidate.source_revision,
        },
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )


def _trial(spec: CampaignSpec, candidate: Candidate) -> Trial:
    seed = spec.seed if candidate.seed is None else candidate.seed
    fidelity = spec.fidelity if candidate.fidelity is None else candidate.fidelity
    identity = json.dumps([spec.campaign_id, candidate.candidate_id, seed, float(fidelity)])
    return Trial(
        trial_id=uuid5(NAMESPACE_URL, identity).hex,
        campaign_id=spec.campaign_id,
        candidate=replace(candidate, seed=None, fidelity=None),
        seed=seed,
        fidelity=fidelity,
    )


def _returned_trials(
    spec: CampaignSpec, batch: Sequence[Candidate], room: int, remaining: Callable[[], float]
) -> Iterator[Trial]:
    if len(batch) > room:
        raise ValueError("Proposer exceeded requested capacity")
    for candidate in batch:
        if remaining() <= 0:
            break
        if (
            not isinstance(candidate, Candidate)
            or not isinstance(candidate.candidate_id, str)
            or not candidate.candidate_id
        ):
            raise ValueError("A proposal must be a candidate with a nonempty ID")
        yield _trial(spec, candidate)


def _affordable_trials(
    trials: Iterator[Trial], seen: set[str], full_work: int, work_left: int
) -> Iterator[Trial]:
    batch_ids: set[str] = set()
    for trial in trials:
        if trial.trial_id not in seen and trial.trial_id not in batch_ids:
            charge = search_work(trial.fidelity, full_work)
            if charge > work_left:
                continue
            work_left -= charge
            batch_ids.add(trial.trial_id)
        yield trial


class SeedProposer:
    """Consume a finite YAML candidate list, skipping trials restored from SQLite."""

    def __init__(self, spec: CampaignSpec, previous: Sequence[Trial]) -> None:
        submitted = {t.trial_id for t in previous}
        grid = (
            Candidate(
                candidate_id=f"grid-{i}",
                params=dict(zip(spec.search_space, values, strict=True)),
                operator="grid",
            )
            for i, values in enumerate(product(*spec.search_space.values()))
            if spec.search_space
        )
        self.remaining = (
            c for c in chain(spec.candidates, grid) if _trial(spec, c).trial_id not in submitted
        )

    async def ask(
        self, spec: CampaignSpec, archive: Sequence[Result], k: int
    ) -> Sequence[Candidate]:
        return list(islice(self.remaining, k))

    def tell(self, result: Result) -> None:
        pass


class QueueProposer:
    """No-op proposer for external-agent queue mode; trials arrive via SQLite."""

    async def ask(
        self, spec: CampaignSpec, archive: Sequence[Result], k: int
    ) -> Sequence[Candidate]:
        return ()

    def tell(self, result: Result) -> None:
        pass


@dataclass(frozen=True)
class RunSummary:
    campaign_id: str
    evaluation_mode: str
    reason: str
    trials: int
    attempts: int
    failed: int
    lost: int
    selected: Ranked | None
    top: tuple[Ranked, ...]
    proposer_usage: dict[str, int] | None = None
    # Cumulative usage and effective reasoning/priority per model label.
    proposer_models: dict[str, dict[str, Any]] | None = None


class SwarmLoop:
    def __init__(
        self,
        spec: CampaignSpec,
        store: Store,
        backend: Backend,
        worker: Worker,
        *,
        proposer: Proposer | None = None,
        selection: Callable[[Sequence[Result]], Ranked | Result | None] | None = None,
        panels: PanelPolicy | None = None,
        verifier: CandidateVerifier | None = None,
        on_result: Callable[[Result, Ranked | None, int, int | None], None] | None = None,
        options: StoreOptions | None = None,
        incremental_index: bool = True,
    ) -> None:
        self.spec = spec
        self.store = store
        self.backend = backend
        self.worker = worker
        self.proposer = proposer
        self.selection = selection
        self.panels = panels
        self.verifier = verifier
        self.on_result = on_result
        stored_options = getattr(store, "options", None)
        self.options = (
            options
            if options is not None
            else (stored_options if isinstance(stored_options, StoreOptions) else StoreOptions())
        )
        self._checkpoint_results = 0
        self._checkpoint_at = monotonic()
        self._checkpoint_proposer: Proposer | None = None
        self._panel_binding: str | None = None
        effective_replicates = max(spec.min_replicates, spec.confirmation_replicates)
        self.population = Population(
            spec, min_replicates=effective_replicates, incremental_index=incremental_index
        )
        self.incumbent: Ranked | None = None
        self._rejected: set[str] = set()
        self._audit_rejected: set[str] = set()
        self._audit_approved: set[str] = set()
        self.verification_rejections: list[tuple[str, VerificationResult]] = []
        self.falsified: dict[str, FalsificationRecord] = {}
        self.constraint_disqualified: dict[str, ConstraintEvaluation] = {}
        self._use_multiseed_gate = selection is None and spec.confirmation_replicates > 1
        self._observed_trials: set[str] = set()
        self._needs_confirm: bool = False

    def _checkpoint_search(
        self, proposer: Proposer, *, results: int = 0, force: bool = False
    ) -> None:
        self._checkpoint_results += results
        now = monotonic()
        if (
            self.options.cadenced_checkpoints
            and not force
            and self._checkpoint_results < self.options.checkpoint_every_n_results
            and now - self._checkpoint_at < self.options.checkpoint_min_interval_seconds
        ):
            return
        snapshot = getattr(proposer, "checkpoint_state", None)
        record = getattr(self.store, "record_search_checkpoint", None)
        if callable(snapshot) and callable(record):
            record(self.spec.campaign_id, snapshot())
            self._checkpoint_results = 0
            self._checkpoint_at = now

    def flush_search_checkpoint(self) -> None:
        """Synchronously persist the current, fully restored proposer state."""
        if self._checkpoint_proposer is not None:
            self._checkpoint_search(self._checkpoint_proposer, force=True)

    def _record_rejection(
        self, candidate: Candidate, rejection: VerificationResult, *, stage: str
    ) -> None:
        record = getattr(self.store, "record_verifier_rejection", None)
        if callable(record):
            record(
                self.spec.campaign_id,
                stage,
                {
                    "candidate_id": candidate.candidate_id,
                    "candidate_key": candidate_key(candidate),
                    "reason": rejection.reason,
                    "flags": list(rejection.flags),
                },
            )

    async def _observe(self, proposer: Proposer, offset: int, *, confirm: bool = True) -> int:
        observations = self.store.results(self.spec.campaign_id, after=offset)
        for result in observations:
            self.population.add(result)
            self._observed_trials.add(result.attempt.trial.trial_id)
            # A failing plugin may leave partial state. Keep the last durable
            # checkpoint replayable rather than flushing a half-applied tell.
            self._checkpoint_proposer = None
            proposer.tell(result)
            self._checkpoint_proposer = proposer
            self._checkpoint_search(proposer, results=1)
            if result.status == "ok":
                if confirm or self.panels is None:
                    await self._select(confirm=True)
                else:
                    self._needs_confirm = True
            if self.on_result is not None:
                self.on_result(
                    result,
                    self.incumbent,
                    len(self._observed_trials),
                    self.spec.max_trials,
                )
        return offset + len(observations)

    def _sync_context_exclusions(self, proposer: Proposer) -> None:
        hook = getattr(proposer, "set_context_exclusions", None)
        if callable(hook):
            hook(tuple(sorted(self._audit_rejected)))

    def _discard_unsubmitted(
        self,
        proposer: Proposer,
        batch: Sequence[Candidate],
        submitted_trial_ids: set[str],
        seen: set[str],
    ) -> None:
        discard = getattr(proposer, "discard", None)
        if not callable(discard):
            return
        for candidate in batch:
            if not isinstance(candidate, Candidate):
                continue
            trial_id = _trial(self.spec, candidate).trial_id
            if trial_id not in submitted_trial_ids and trial_id not in seen:
                discard(candidate)

    def _eligible(self, result: Result) -> bool:
        return (
            not self._rejected
            or candidate_key(result.attempt.trial.candidate) not in self._rejected
        )

    def _nominate(self) -> Ranked | None:
        if self._use_multiseed_gate:
            archive = tuple(r for r in self.population.archive if self._eligible(r))
            if not archive:
                return None
            evaluation = evaluate_replicated(
                self.spec,
                archive,
                key_fn=candidate_key,
                min_replicates=max(self.spec.min_replicates, self.spec.confirmation_replicates),
                min_improvement_margin=max(self.spec.min_delta, self.spec.min_improvement_margin),
            )
            self.falsified.update(evaluation.falsified)
            self.constraint_disqualified.update(evaluation.disqualified)
            if evaluation.selected is None:
                return None
            result, score, replicates = evaluation.selected
            return Ranked(result, score, replicates)
        if self.selection is None:
            return next(
                (
                    r
                    for r in self.population.iter_ranked(
                        require_baseline_floor=self.spec.baseline_floor is not None
                    )
                    if self._eligible(r.result)
                ),
                None,
            )
        archive = tuple(r for r in self.population.archive if self._eligible(r))
        if not archive:
            return None
        if self.spec.constraints and not hasattr(self.selection, "evaluate"):
            bad_keys: set[str] = set()
            for r in archive:
                if r.status == "ok":
                    ce = evaluate_constraints(r.metrics, self.spec.constraints)
                    if not ce.satisfied:
                        bad_keys.add(candidate_key(r.attempt.trial.candidate))
            if bad_keys:
                archive = tuple(
                    r for r in archive if candidate_key(r.attempt.trial.candidate) not in bad_keys
                )
                if not archive:
                    return None
        chosen = self.selection(archive)
        last_eval = getattr(self.selection, "last_evaluation", None)
        if isinstance(last_eval, ReplicatedEvaluation):
            self.falsified.update(last_eval.falsified)
            self.constraint_disqualified.update(last_eval.disqualified)
        if chosen is None:
            return None
        result = chosen.result if isinstance(chosen, Ranked) else chosen
        if result.status != "ok" or result not in archive:
            raise ValueError("Selection policy must select an eligible successful observation")
        best = (
            chosen
            if isinstance(chosen, Ranked)
            else Ranked(result, result.metrics[self.spec.metric], 1)
        )
        if not math.isfinite(best.score) or best.replicates < 1:
            raise ValueError("Selection requires a finite score and positive replicate count")
        return best

    async def _select(self, *, confirm: bool = True) -> None:
        if self.panels is not None and not confirm:
            return
        previous = self.incumbent
        if previous and self.selection is None and not self._use_multiseed_gate:
            prior = previous.result.attempt.trial
            if not self.population.disqualified(prior.fidelity, prior.candidate.candidate_id):
                previous = self.population.measure(prior.fidelity, prior.candidate.candidate_id)
                if previous != self.incumbent and self.population.meets_baseline_floor(
                    previous.score
                ):
                    self._save(previous)
            else:
                previous = None
        old_key = candidate_key(previous.result.attempt.trial.candidate) if previous else None
        while (best := self._nominate()) is not None:
            trial = best.result.attempt.trial
            key = candidate_key(trial.candidate)
            if self.spec.baseline_floor is not None and not self.population.meets_baseline_floor(
                best.score
            ):
                return
            margin = max(self.spec.min_delta, self.spec.min_improvement_margin)
            if (
                previous
                and key != old_key
                and self.selection is None
                and not self._use_multiseed_gate
                and margin > 0
            ):
                gain = best.score - previous.score
                if self.spec.direction == "minimize":
                    gain = -gain
                if previous.result.attempt.trial.fidelity == trial.fidelity and gain < margin:
                    return
            if (
                isinstance(self.verifier, PromotionAuditor)
                and getattr(self.verifier, "audit_enabled", True)
                and key != old_key
                and key not in self._audit_approved
            ):
                audit = await self.verifier.audit_promotion(self.spec, trial.candidate, best.score)
                if not audit.approved:
                    self._record_rejection(trial.candidate, audit, stage="audit")
                    self.verification_rejections.append((trial.candidate.candidate_id, audit))
                    _LOGGER.warning(
                        "Audit verifier rejected promotion of %s (%s): %s",
                        trial.candidate.candidate_id,
                        ",".join(audit.flags) or audit.stage,
                        audit.reason,
                    )
                    self._rejected.add(key)
                    self._audit_rejected.add(key)
                    continue
                self._audit_approved.add(key)
            if self.panels is not None and key != old_key:
                decision = await asyncio.to_thread(self.panels.consider, key, old_key)
                record = getattr(self.store, "record_panel_outcome", None)
                if self._panel_binding and record is not None:
                    decision_key = getattr(self.panels, "decision_key", PanelStudy.decision_key)
                    record(
                        self.spec.campaign_id,
                        self._panel_binding,
                        decision,
                        comparison=decision_key(key, old_key),
                    )
                if not decision.promoted:
                    self._rejected.add(key)
                    continue
            self._save(best)
            if key != old_key:
                self._rejected.clear()
                self._rejected.update(self._audit_rejected)
            return

    def _save(self, best: Ranked) -> None:
        if best != self.incumbent:
            self.flush_search_checkpoint()
        self.store.select(
            self.spec.campaign_id,
            best.result.attempt.trial.trial_id,
            score=best.score,
            replicates=best.replicates,
        )
        self.incumbent = best

    def _meets_target(self, score: float) -> bool:
        assert self.spec.target is not None
        if self.spec.direction == "minimize":
            return score <= self.spec.target
        return score >= self.spec.target

    def _at_target(self) -> bool:
        if self.spec.target is None:
            return False
        if self.incumbent is not None and self._meets_target(self.incumbent.score):
            return True
        if self.panels is not None and self.spec.confirm_policy == "end":
            nominee = self._nominate()
            return nominee is not None and self._meets_target(nominee.score)
        return False

    async def _run_worker(self) -> bool:
        panels = self.panels
        if panels is None:
            return await self.worker.run_once(self.spec)

        async def record_search(attempt: Attempt) -> None:
            trial = attempt.trial
            await asyncio.to_thread(
                panels.record_search, candidate_key(trial.candidate), trial.seed
            )

        return await self.worker.run_once(self.spec, before_execute=record_search)

    def _resolve_evaluation_mode(self) -> str:
        s = self.spec
        has_declared_panels = any(
            (s.panel_policy, s.search_panel, s.selection_panel, s.confirmation_panel)
        )
        effective_mode = (
            ("calibrated" if (self.panels is not None or has_declared_panels) else "direct")
            if s.evaluation_mode == "auto"
            else s.evaluation_mode
        )
        if effective_mode == "calibrated" and self.panels is None:
            raise ValueError("Configure a panel_policy or use evaluation_mode: direct/smoke")
        if effective_mode in {"direct", "smoke"} and (
            self.panels is not None or has_declared_panels
        ):
            raise ValueError(
                "Direct/smoke campaigns use direct metrics and cannot declare evaluation panels"
            )
        return effective_mode

    async def _restore_campaign_history(
        self,
        proposer: Proposer,
        recorded: Sequence[Result],
        cursor: int,
        defer_confirm: bool,
        checkpoints: _PanelCheckpointStore | None,
        binding: str | None,
    ) -> int:
        s = self.spec
        incumbent = self.store.incumbent(s.campaign_id)
        read_memory = getattr(self.store, "search_checkpoint", None)
        restore_memory = getattr(proposer, "restore_state", None)
        memory = read_memory(s.campaign_id) if callable(read_memory) else None
        boundary = memory["result_count"] if memory is not None else None
        if memory is not None and callable(restore_memory):
            if type(boundary) is not int or not 0 <= boundary <= cursor + len(recorded):
                raise ValueError("Search checkpoint exceeds durable result history")
            if boundary == cursor:
                restore_memory(memory)
        for index, result in enumerate(recorded, start=cursor + 1):
            self.population.add(result)
            self._observed_trials.add(result.attempt.trial.trial_id)
            proposer.tell(result)
            if memory is not None and callable(restore_memory) and index == boundary:
                restore_memory(memory)
            if (
                incumbent
                and result.status == "ok"
                and result.attempt.trial.trial_id == incumbent[0]
            ):
                score = result.metrics[s.metric] if incumbent[1] is None else incumbent[1]
                self.incumbent = Ranked(result, score, incumbent[2])
        checkpoint_matched = bool(
            checkpoints
            and binding
            and checkpoints.has_panel_checkpoint(
                s.campaign_id, json.dumps([binding, cursor + len(recorded), incumbent])
            )
        )
        # All memory restoration and result replay succeeded. A selection made
        # while resuming must have the same durable boundary as a new selection.
        self._checkpoint_proposer = proposer
        if recorded and not checkpoint_matched:
            if defer_confirm:
                if any(result.status == "ok" for result in recorded):
                    self._needs_confirm = True
            else:
                await self._select(confirm=True)
        return cursor + len(recorded)

    def _search_work_left(self, seen: set[str], read_fidelities: Any) -> int | None:
        s = self.spec
        if s.max_search_work is None or s.full_fidelity_work is None:
            return None
        fidelities: dict[str, float] = (
            read_fidelities(s.campaign_id)
            if read_fidelities is not None
            else {t.trial_id: t.fidelity for t in self.store.trials(s.campaign_id)}
        )
        seen.update(fidelities)
        return s.max_search_work - sum(
            search_work(f, s.full_fidelity_work) for f in fidelities.values()
        )

    def _filter_static_candidates(
        self, batch: Sequence[Candidate], room: int
    ) -> tuple[Sequence[Candidate], list[tuple[Candidate, VerificationResult]]]:
        proposed = len(batch)
        if not (
            proposed and proposed <= room and isinstance(self.verifier, StaticCandidateVerifier)
        ):
            return batch, []
        approved: list[Candidate] = []
        rejected: list[tuple[Candidate, VerificationResult]] = []
        for candidate in batch:
            if not isinstance(candidate, Candidate):
                approved.append(candidate)
                continue
            check = self.verifier.verify_candidate(candidate)
            if check.approved:
                approved.append(candidate)
            else:
                rejected.append((candidate, check))
                self._audit_rejected.add(candidate_key(candidate))
                self._record_rejection(candidate, check, stage="static")
                self.verification_rejections.append((candidate.candidate_id, check))
                _LOGGER.warning(
                    "Static verifier rejected candidate %s (%s): %s",
                    candidate.candidate_id,
                    ",".join(check.flags) or check.stage,
                    check.reason,
                )
        return approved, rejected

    def _collect_proposer_usage(
        self, read_usage: Any, read_store_usage: Any
    ) -> dict[str, int] | None:
        if callable(read_store_usage):
            persisted = read_store_usage(self.spec.campaign_id)
            if callable(read_usage) or any(
                int(persisted[key]) > 0 for key in ("requests", "input_tokens", "output_tokens")
            ):
                return {
                    "requests": int(persisted["requests"]),
                    "input_tokens": int(persisted["input_tokens"]),
                    "output_tokens": int(persisted["output_tokens"]),
                }
            return None
        return dict(read_usage()) if callable(read_usage) else None

    async def run(
        self, *, retry_exhausted: bool = False, allow_budget_extension: bool = False
    ) -> RunSummary:
        self._checkpoint_proposer = None
        try:
            return await self._run(
                retry_exhausted=retry_exhausted, allow_budget_extension=allow_budget_extension
            )
        finally:
            # Includes cancellation, callback/selection failures and clean pauses.
            # A failed restore must not replace a previously valid checkpoint.
            self.flush_search_checkpoint()

    async def _run(
        self, *, retry_exhausted: bool = False, allow_budget_extension: bool = False
    ) -> RunSummary:
        s = self.spec
        effective_mode = self._resolve_evaluation_mode()
        defer_confirm = self.panels is not None and s.confirm_policy == "end"
        self._needs_confirm = False
        register_panels = getattr(self.store, "register_panel_campaign", None)
        # Leave the ordinary resume call compatible with existing store plugins.
        extension = {"allow_budget_extension": True} if allow_budget_extension else {}
        if self.panels is not None and register_panels is not None:
            self._panel_binding = register_panels(s, self.panels, **extension)
        else:
            self.store.create_campaign(s, **extension)
        exhaustion = self.store if isinstance(self.store, _ExhaustionStore) else None
        exhausted_after = (
            exhaustion.exhausted_after(s.campaign_id)
            if exhaustion and not retry_exhausted
            else None
        )
        deadline = self.store.deadline(s.campaign_id) if s.max_hours is not None else None

        def remaining_seconds() -> float:
            return math.inf if deadline is None else deadline - time.time()

        read_fidelities = getattr(self.store, "trial_fidelities", None)
        previous = self.store.trials(s.campaign_id)
        seen = {trial.trial_id for trial in previous}
        proposer = self.proposer or (
            QueueProposer() if s.proposer == "queue" else SeedProposer(s, previous)
        )
        cursor = len(self.population.archive)
        recorded = self.store.results(s.campaign_id, after=cursor)
        if self.panels is not None and (
            remaining_seconds() > 0
            or any(result.status == "ok" for result in recorded)
            or self.store.queue_depth(s.campaign_id)[1] > 0
        ):
            calibration = await asyncio.to_thread(self.panels.calibrate)
            record = getattr(self.store, "record_panel_outcome", None)
            if self._panel_binding and record is not None:
                record(s.campaign_id, self._panel_binding, calibration)
        checkpoints = self.store if isinstance(self.store, _PanelCheckpointStore) else None
        binding = self._panel_binding
        read_rejections = getattr(self.store, "audit_rejections", None)
        if callable(read_rejections):
            self._audit_rejected.update(
                entry["candidate_key"] for entry in read_rejections(s.campaign_id)
            )
            self._rejected.update(self._audit_rejected)
        self._sync_context_exclusions(proposer)
        cursor = await self._restore_campaign_history(
            proposer, recorded, cursor, defer_confirm, checkpoints, binding
        )
        self._sync_context_exclusions(proposer)
        self._checkpoint_proposer = None
        restore = getattr(proposer, "restore_trials", None)
        if restore is not None:
            restore(previous)
        self._checkpoint_proposer = proposer

        read_usage = getattr(proposer, "proposer_usage", None)
        record_proposer_usage = getattr(self.store, "record_proposer_usage", None)
        read_store_usage = getattr(self.store, "proposer_usage", None)
        read_store_models = getattr(self.store, "proposer_models", None)
        read_spent_cost = getattr(self.store, "spent_cost", None)
        read_model_priced = getattr(proposer, "proposer_priced", None)
        read_model_usage = getattr(proposer, "proposer_usage_by_model", None)
        proposer_priced = callable(read_usage) and (
            (s.price_per_million_input_tokens or 0.0) > 0.0
            or (s.price_per_million_output_tokens or 0.0) > 0.0
            or (callable(read_model_priced) and bool(read_model_priced()))
        )

        def _read_proposer_counts() -> tuple[int, int, int, int, int, float] | None:
            if not callable(read_usage):
                return None
            raw = read_usage()
            return (
                int(raw.get("requests", 0)),
                int(raw.get("input_tokens", 0)),
                int(raw.get("output_tokens", 0)),
                int(raw.get("priced_input_tokens", 0)),
                int(raw.get("priced_output_tokens", 0)),
                float(raw.get("cost", 0.0)),
            )

        def _read_model_map() -> dict[str, dict[str, Any]]:
            if not callable(read_model_usage):
                return {}
            raw = read_model_usage()
            return raw if isinstance(raw, dict) else {}

        prev_counts = _read_proposer_counts() or (0, 0, 0, 0, 0, 0.0)
        prev_models: dict[str, tuple[int, int, int]] = {
            str(label): (
                int(item.get("requests", 0)),
                int(item.get("input_tokens", 0)),
                int(item.get("output_tokens", 0)),
            )
            for label, item in _read_model_map().items()
            if isinstance(item, dict)
        }

        def _flush_proposer_usage() -> None:
            nonlocal prev_counts
            current = _read_proposer_counts()
            if current is None:
                return
            d_req, d_in, d_out, d_priced_in, d_priced_out = (
                max(0, cur - prev) for cur, prev in zip(current[:5], prev_counts[:5], strict=True)
            )
            d_model_cost = max(0.0, current[5] - prev_counts[5])
            prev_counts = current
            if not (d_req or d_in or d_out) or not callable(record_proposer_usage):
                return
            # Model-priced tokens carry their own cost; campaign rates price the rest.
            campaign_cost = _price(s, 0.0, max(0, d_in - d_priced_in), max(0, d_out - d_priced_out))
            current_models = _read_model_map()
            model_deltas: dict[str, dict[str, Any]] = {}
            for label, item in current_models.items():
                if not isinstance(item, dict):
                    continue
                cur_m = (
                    int(item.get("requests", 0)),
                    int(item.get("input_tokens", 0)),
                    int(item.get("output_tokens", 0)),
                )
                old_m = prev_models.get(str(label), (0, 0, 0))
                dm_req, dm_in, dm_out = (max(0, c - p) for c, p in zip(cur_m, old_m, strict=True))
                prev_models[str(label)] = cur_m
                if dm_req or dm_in or dm_out:
                    model_deltas[str(label)] = {
                        "provider": item.get("provider"),
                        "model": item.get("model"),
                        "reasoning": item.get("reasoning"),
                        "priority": item.get("priority", "default"),
                        "requests": dm_req,
                        "input_tokens": dm_in,
                        "output_tokens": dm_out,
                    }
            if model_deltas:
                record_proposer_usage(
                    s.campaign_id,
                    requests=d_req,
                    input_tokens=d_in,
                    output_tokens=d_out,
                    cost=campaign_cost + d_model_cost,
                    models=model_deltas,
                )
            else:
                record_proposer_usage(
                    s.campaign_id,
                    requests=d_req,
                    input_tokens=d_in,
                    output_tokens=d_out,
                    cost=campaign_cost + d_model_cost,
                )

        def _cost_exhausted() -> bool:
            if s.max_cost is None or not callable(read_spent_cost):
                return False
            spent = Decimal(str(read_spent_cost(s.campaign_id)))
            limit = Decimal(str(s.max_cost))
            return spent > limit or (spent >= limit and (limit > 0 or proposer_priced))

        pending: set[asyncio.Task[bool]] = set()
        no_claim = False
        declined_offers: set[str] = set()
        static_rejected_seen: set[tuple[str, str]] = set()
        static_reject_streak = 0
        # An uncapped adaptive proposer can keep inventing new but inadmissible
        # trials. Stop after a bounded run of offers without dispatchable work.
        rejection_limit = s.max_trials if s.max_trials is not None else s.max_workers
        try:
            while True:
                cursor = await self._observe(proposer, cursor, confirm=not defer_confirm)
                if s.wait_for_candidates:
                    seen.update(trial.trial_id for trial in self.store.trials(s.campaign_id))
                queued, running = self.store.queue_depth(s.campaign_id)
                slots = min(s.max_workers - len(pending), self.backend.free_slots(s))
                work_left = self._search_work_left(seen, read_fidelities)
                room = min(s.max_workers - queued - running, slots - queued)
                if s.max_trials is not None:
                    room = min(room, s.max_trials - len(seen))
                trial_limit = s.max_trials is not None and len(seen) >= s.max_trials
                reason = "trial_limit" if trial_limit else "exhausted"
                if self._at_target():
                    reason = "target"
                elif work_left == 0:
                    reason = "search_work_limit"
                elif _cost_exhausted():
                    reason = "cost_limit"
                elif room > 0 and remaining_seconds() > 0 and cursor != exhausted_after:
                    self._sync_context_exclusions(proposer)
                    try:
                        async with asyncio.timeout(
                            min(s.proposal_timeout_seconds, remaining_seconds())
                        ):
                            batch = await proposer.ask(s, self.population.archive, room)
                    except TimeoutError:
                        batch = ()
                        reason = "proposal_timeout"
                    finally:
                        _flush_proposer_usage()
                        # ask() may distill non-replayable memory even with no
                        # new results. Persist it on success, timeout or interruption.
                        self._checkpoint_search(proposer, force=True)
                    if not isinstance(batch, Sequence) or isinstance(
                        batch, (str, bytes, bytearray)
                    ):
                        raise ValueError("Proposer must return a sequence of candidate entries")
                    proposed = len(batch)
                    if proposed <= room:
                        for candidate in batch:
                            if isinstance(candidate, Candidate):
                                validate_seed(candidate.seed)
                    if proposed or reason == "proposal_timeout":
                        filtered_batch, static_rejected_in_batch = self._filter_static_candidates(
                            batch, room
                        )
                        trials = _returned_trials(s, filtered_batch, room, remaining_seconds)
                        if work_left is not None and s.full_fidelity_work is not None:
                            trials = _affordable_trials(
                                trials, seen, s.full_fidelity_work, work_left
                            )
                        submit_batch = getattr(self.store, "submit_proposals", None)
                        processed = (
                            submit_batch(
                                s.campaign_id,
                                proposed,
                                trials,
                                timed_out=reason == "proposal_timeout",
                            )
                            if submit_batch is not None
                            else [(trial.trial_id, self.store.submit(trial)) for trial in trials]
                        )
                        self._discard_unsubmitted(
                            proposer, batch, {trial_id for trial_id, _ in processed}, seen
                        )
                        for trial_id, accepted in processed:
                            queued += int(accepted)
                            seen.add(trial_id)
                        if (
                            static_rejected_in_batch
                            and not processed
                            and not queued
                            and remaining_seconds() > 0
                        ):
                            rejected_keys = {
                                (cand.candidate_id, candidate_key(cand))
                                for cand, _ in static_rejected_in_batch
                            }
                            new_rejected = rejected_keys - static_rejected_seen
                            static_rejected_seen.update(new_rejected)
                            static_reject_streak += 1
                            if not (pending or running) and (
                                isinstance(proposer, SeedProposer)
                                or (new_rejected and static_reject_streak <= rejection_limit)
                            ):
                                continue
                        elif processed:
                            static_reject_streak = 0
                        if (
                            work_left is not None
                            and len(processed) < len(filtered_batch)
                            and not queued
                            and remaining_seconds() > 0
                        ):
                            offered = {
                                _trial(s, candidate).trial_id for candidate in filtered_batch
                            }
                            new_offers = offered - seen - declined_offers
                            if not (pending or running) and (
                                isinstance(proposer, SeedProposer)
                                or (new_offers and len(declined_offers) < rejection_limit)
                            ):
                                declined_offers.update(new_offers)
                                continue
                        else:
                            declined_offers.clear()

                if not (queued or running or pending) and (
                    reason in {"target", "trial_limit", "search_work_limit", "cost_limit"}
                    or cursor == exhausted_after
                ):
                    break
                if remaining_seconds() <= 0:
                    reason = "time_limit"
                    slots = 0
                elif no_claim and queued and not pending and not running:
                    if _cost_exhausted():
                        reason = "cost_limit"
                        break
                    retry_after = getattr(self.worker, "retry_after", None)
                    delay = retry_after(s) if retry_after is not None else None
                    if delay is None:
                        reason = "dispatch_unavailable"
                        break
                    if not math.isfinite(delay) or delay < 0:
                        raise ValueError(
                            "Worker retry_after must return finite non-negative seconds"
                        )
                    await asyncio.sleep(min(delay, remaining_seconds()))
                    no_claim = False
                    continue
                for _ in range(min(slots, queued)):
                    pending.add(asyncio.create_task(self._run_worker()))
                if pending:
                    done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
                    no_claim = not any(await asyncio.gather(*done))
                    continue
                if running:
                    await asyncio.sleep(0.25)
                    await self._run_worker()
                    continue
                if (
                    s.wait_for_candidates
                    and reason == "exhausted"
                    and not trial_limit
                    and remaining_seconds() > 0
                    and not self._at_target()
                    and slots > 0
                ):
                    await asyncio.sleep(min(s.poll_interval_seconds, remaining_seconds()))
                    continue
                if reason != "time_limit" and slots <= 0 and (queued or not trial_limit):
                    reason = "dispatch_unavailable"
                if reason == "exhausted" and exhaustion and cursor != exhausted_after:
                    exhaustion.mark_exhausted(s.campaign_id, cursor)
                break
        finally:
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
            _flush_proposer_usage()

        cursor = await self._observe(proposer, cursor, confirm=not defer_confirm)
        if s.wait_for_candidates:
            seen.update(trial.trial_id for trial in self.store.trials(s.campaign_id))
        if defer_confirm and self._needs_confirm:
            await self._select(confirm=True)
        if checkpoints and binding:
            best = self.incumbent
            ranking = (
                (best.result.attempt.trial.trial_id, best.score, best.replicates) if best else None
            )
            checkpoints.record_panel_checkpoint(
                s.campaign_id, binding, json.dumps([binding, cursor, ranking])
            )
        _flush_proposer_usage()
        archive = self.population.archive
        return RunSummary(
            s.campaign_id,
            effective_mode,
            reason,
            len(seen),
            len(archive),
            sum(r.status == "failed" for r in archive),
            sum(r.status == "lost" for r in archive),
            self.incumbent,
            tuple(self.population.top()),
            self._collect_proposer_usage(read_usage, read_store_usage),
            (read_store_models(self.spec.campaign_id) or None)
            if callable(read_store_models)
            else ((read_model_usage() or None) if callable(read_model_usage) else None),
        )
