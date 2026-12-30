"""Transactional SQLite queue for swarm campaigns. Each operation owns its connection."""

from __future__ import annotations

import hashlib
import json
import math
import sqlite3
import time
from collections import OrderedDict
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import asdict, replace
from decimal import Decimal
from pathlib import Path
from threading import RLock
from typing import Any, Literal
from uuid import uuid4

from pydantic import TypeAdapter

from research_swarm.swarm.db import QUEUE_SCHEMA as _SCHEMA  # noqa: F401
from research_swarm.swarm.db import LegacyDatabaseError as LegacyDatabaseError
from research_swarm.swarm.db import (
    connection,
    proposer_usage_totals,
    read_proposer_models,
    read_proposer_usage,
)
from research_swarm.swarm.events import event_payloads, search_checkpoint
from research_swarm.swarm.interfaces import Attempt, CampaignSpec, Candidate, Result, Trial
from research_swarm.swarm.panels import Calibration, Decision
from research_swarm.swarm.remote_proposals import is_proposal_ticket
from research_swarm.swarm.resources import PRICE_FIELDS
from research_swarm.swarm.spec import search_work
from research_swarm.swarm.store_backend import HeartbeatUpdate, StoreOptions

_TRIAL = """SELECT t.*, c.payload FROM swarm_trials t JOIN swarm_candidates c
            USING (campaign_id, candidate_id)"""
_ATTEMPT = """SELECT t.*, c.payload, a.* FROM swarm_attempts a JOIN swarm_trials t
              USING (trial_id) JOIN swarm_candidates c USING (campaign_id, candidate_id)"""


def _json(value: object) -> str:
    return json.dumps(value, sort_keys=True, allow_nan=False, separators=(",", ":"))


def _cost(value: float) -> float:
    if isinstance(value, bool) or not math.isfinite(value) or value < 0:
        raise ValueError("Cost must be finite and non-negative")
    return float(value)


def _nonnegative_int(value: int, name: str) -> int:
    if type(value) is not int or value < 0:
        raise ValueError(f"{name} must be a non-negative integer")
    return value


def _spent_cost_decimal(db: sqlite3.Connection, campaign_id: str) -> Decimal:
    charges = db.execute(
        "SELECT CASE WHEN observation IS NULL THEN max(reserve,cost) ELSE cost END "
        "FROM swarm_attempts JOIN swarm_trials USING(trial_id) WHERE campaign_id=?",
        (campaign_id,),
    )
    spent = sum((Decimal(str(row[0])) for row in charges), Decimal(0))
    _, _, _, proposer_cost = proposer_usage_totals(db, campaign_id)
    return spent + proposer_cost


def _trial(row: sqlite3.Row) -> Trial:
    data = json.loads(row["payload"])
    data["parents"] = tuple(data["parents"])
    return Trial(
        trial_id=row["trial_id"],
        campaign_id=row["campaign_id"],
        candidate=Candidate(**data),
        seed=row["seed"],
        fidelity=row["fidelity"],
    )


def _attempt(row: sqlite3.Row) -> Attempt:
    return Attempt(
        attempt_id=row["attempt_id"],
        trial=_trial(row),
        worker_id=row["worker_id"],
        number=row["number"],
        started_at=row["started_at"],
    )


def _event(
    db: sqlite3.Connection,
    campaign_id: str,
    kind: str,
    trial_id: str | None = None,
    attempt_id: str | None = None,
    *,
    score: float | None = None,
    replicates: int | None = None,
) -> None:
    db.execute(
        "INSERT INTO swarm_events(campaign_id, kind, at, trial_id, attempt_id, score, replicates) "
        "VALUES(?, ?, ?, ?, ?, ?, ?)",
        (campaign_id, kind, time.time(), trial_id, attempt_id, score, replicates),
    )


def _spec(db: sqlite3.Connection, campaign_id: str) -> dict[str, Any]:
    row = db.execute(
        "SELECT spec FROM swarm_campaigns WHERE campaign_id=?", (campaign_id,)
    ).fetchone()
    if row is None:
        raise ValueError(f"Unknown campaign {campaign_id}")
    spec: dict[str, Any] = json.loads(row["spec"])
    return spec


def _deadline(db: sqlite3.Connection, campaign_id: str, max_hours: float | None) -> float | None:
    if max_hours is None:
        return None
    created_at = db.execute(
        "SELECT at FROM swarm_events WHERE campaign_id=? AND kind='created' ORDER BY id LIMIT 1",
        (campaign_id,),
    ).fetchone()[0]
    return float(created_at) + max_hours * 3600


class SearchWorkLimit(ValueError):
    """The proposed trial costs more than the remaining campaign search work."""


class SQLiteStore:
    """Campaign-local queues with atomic claim, cost reservation and attempt completion."""

    def __init__(self, path: Path, *, options: StoreOptions | None = None) -> None:
        self.path = path
        self.options = options if options is not None else StoreOptions()
        self._heartbeat_lock = RLock()
        self._heartbeat_interval = self.options.heartbeat_min_interval_seconds
        self._heartbeat_progress: OrderedDict[str, str] = OrderedDict()
        with connection(path, schema="queue", options=self.options):
            pass

    def set_heartbeat_interval(self, seconds: float) -> None:
        """Cap debouncing at the shortest worker renewal interval using this store.

        A worker calls this before claiming; zero disables debounce for unknown
        lease durations. This is an optional capability, not a worker port change.
        """
        if isinstance(seconds, bool) or not math.isfinite(seconds) or seconds < 0:
            raise ValueError("Heartbeat interval must be finite and non-negative")
        with self._heartbeat_lock:
            self._heartbeat_interval = min(self._heartbeat_interval, seconds)

    def register_project(self, project_id: str, snapshot: dict[str, Any]) -> None:
        with connection(self.path, options=self.options, write=True) as db:
            db.execute(
                "INSERT INTO swarm_projects(project_id,snapshot) VALUES(?,?) "
                "ON CONFLICT(project_id) DO UPDATE SET snapshot=excluded.snapshot",
                (project_id, _json(snapshot)),
            )

    def create_campaign(self, spec: CampaignSpec, *, allow_budget_extension: bool = False) -> None:
        self.register_panel_campaign(spec, None, allow_budget_extension=allow_budget_extension)

    def register_panel_campaign(
        self, spec: CampaignSpec, policy: object | None, *, allow_budget_extension: bool = False
    ) -> str | None:
        if spec.max_hours is not None and (
            isinstance(spec.max_hours, bool)
            or not math.isfinite(spec.max_hours)
            or spec.max_hours < 0
        ):
            raise ValueError("max_hours must be finite and non-negative")
        requested = asdict(spec)
        encoded = _json({**requested, "price_schema": 1})
        for key in PRICE_FIELDS:
            rate = requested[key]
            if rate is not None and rate < 0:
                raise ValueError(f"{key} must be non-negative")
        if spec.max_trials is not None and (
            type(spec.max_trials) is not int or spec.max_trials < 1
        ):
            raise ValueError("max_trials must be a positive integer or null")
        if min(spec.max_workers, spec.max_attempts) < 1:
            raise ValueError("Trial, worker and attempt limits must be positive")
        if spec.max_cost is not None:
            _cost(spec.max_cost)
        with connection(self.path, options=self.options, write=True) as db:
            db.execute(
                "INSERT OR IGNORE INTO swarm_projects(project_id) VALUES(?)", (spec.project_id,)
            )
            insert = db.execute(
                "INSERT INTO swarm_campaigns(campaign_id,project_id,spec) "
                "VALUES(?,?,?) ON CONFLICT(campaign_id) DO NOTHING",
                (spec.campaign_id, spec.project_id, encoded),
            )
            if insert.rowcount:
                db.execute(
                    "INSERT INTO swarm_events(campaign_id,kind,at,proposed_count,accepted_count) "
                    "VALUES(?, 'created', ?, 0, 0)",
                    (spec.campaign_id, time.time()),
                )
            else:
                saved = self._saved_spec(db, spec.campaign_id)
                legacy_prices = not saved.pop("price_schema", None)
                for key in PRICE_FIELDS:
                    stored_rate, resumed_rate = saved.get(key), requested[key]
                    if legacy_prices:
                        # Older queues persisted an omitted rate as zero.
                        stored_rate = 0 if stored_rate is None else stored_rate
                        resumed_rate = 0 if resumed_rate is None else resumed_rate
                    if (
                        type(stored_rate) in (int, float)
                        and type(resumed_rate) in (int, float)
                        and stored_rate == resumed_rate
                    ):
                        # Compare the rest of the spec using the original JSON spelling.
                        requested[key] = saved.get(key)
                original = asdict(CampaignSpec(**saved))
                if allow_budget_extension:
                    for key in ("max_trials", "max_hours"):
                        old, new = original[key], requested[key]
                        if new is not None and (old is None or new < old):
                            raise ValueError(f"Cannot decrease {key} when extending a campaign")
                        original[key] = new
                if _json(original) != _json(requested):
                    raise ValueError(f"Campaign {spec.campaign_id} already has a different spec")
                if allow_budget_extension:
                    self._extend_budget(db, spec)
            if policy is None:
                return None
            stored_spec, expected, selected = db.execute(
                "SELECT spec, panel_binding, selected_trial_id FROM swarm_campaigns "
                "WHERE campaign_id=?",
                (spec.campaign_id,),
            ).fetchone()
            bind = getattr(policy, "bind_campaign", None)
            if bind is None:
                if expected is not None:
                    raise ValueError("Campaign requires its original panel study")
                return None
            prior: Literal["new", "started", "selected"] = "new"
            if selected is not None:
                prior = "selected"
            elif (
                expected is None
                and not insert.rowcount
                and db.execute(
                    "SELECT 1 FROM swarm_trials WHERE campaign_id=? LIMIT 1", (spec.campaign_id,)
                ).fetchone()
            ):
                prior = "started"
            # A bound panel study must keep the original digest, including legacy
            # JSON formatting. Never allow an extension to rebind the study.
            first_extension = db.execute(
                "SELECT json_extract(payload,'$.bound_spec_digest') FROM swarm_events "
                "WHERE campaign_id=? AND kind='budget_extended' "
                "AND json_extract(payload,'$.bound_spec_digest') IS NOT NULL ORDER BY id LIMIT 1",
                (spec.campaign_id,),
            ).fetchone()
            digest = (
                first_extension[0]
                if first_extension
                else hashlib.sha256(stored_spec.encode()).hexdigest()
            )
            identity = bind(spec.campaign_id, digest, expected, prior)
            if not isinstance(identity, str) or not identity or expected not in (None, identity):
                raise ValueError("Campaign panel study identity changed")
            if expected is None:
                db.execute(
                    "UPDATE swarm_campaigns SET panel_binding=? WHERE campaign_id=?",
                    (identity, spec.campaign_id),
                )
            return identity

    @staticmethod
    def _extend_budget(db: sqlite3.Connection, spec: CampaignSpec) -> None:
        # Change only the two limits; preserve legacy fields, prices and creation time.
        raw, binding = db.execute(
            "SELECT spec, panel_binding FROM swarm_campaigns WHERE campaign_id=?",
            (spec.campaign_id,),
        ).fetchone()
        stored = json.loads(raw)
        after = {"max_trials": spec.max_trials, "max_hours": spec.max_hours}
        if all(stored.get(key) == value for key, value in after.items()):
            return
        event: dict[str, Any] = {
            "before": {key: stored.get(key) for key in after},
            "after": after,
        }
        if binding is not None:
            event["bound_spec_digest"] = hashlib.sha256(raw.encode()).hexdigest()
        db.execute(
            "UPDATE swarm_campaigns SET spec=? WHERE campaign_id=?",
            (_json({**stored, **after}), spec.campaign_id),
        )
        db.execute(
            "INSERT INTO swarm_events(campaign_id,kind,at,payload) VALUES(?,'budget_extended',?,?)",
            (spec.campaign_id, time.time(), _json(event)),
        )

    def record_panel_outcome(
        self, campaign_id: str, binding: str, outcome: object, *, comparison: str | None = None
    ) -> None:
        """Attribute a policy result to the campaign that used it, including cache hits."""
        evidence: dict[str, Any] = {"binding": binding}
        if comparison is None:
            kind = "panel_calibration"
            evidence.update(key="calibration", slope=None, seed_noise=None)
            if isinstance(outcome, Calibration):
                evidence.update(slope=outcome.slope, seed_noise=outcome.seed_noise)
        else:
            kind = "panel_decision"
            evidence.update(key=hashlib.sha256(comparison.encode()).hexdigest(), reason="unknown")
            if isinstance(outcome, Decision):
                evidence.update(
                    reason=outcome.reason,
                    promoted=outcome.promoted,
                    confirmation_gain=outcome.confirmation_gain,
                )
        self._record_panel_evidence(campaign_id, binding, kind, evidence)

    def has_panel_checkpoint(self, campaign_id: str, key: str) -> bool:
        with connection(self.path, options=self.options) as db:
            return (
                db.execute(
                    "SELECT 1 FROM swarm_events WHERE campaign_id=? AND kind='panel_checkpoint' "
                    "AND panel_evidence IS NOT NULL AND json_extract(panel_evidence,'$.key')=?",
                    (campaign_id, key),
                ).fetchone()
                is not None
            )

    def record_panel_checkpoint(self, campaign_id: str, binding: str, key: str) -> None:
        """Record the exact prefix and incumbent processed before a clean return."""
        self._record_panel_evidence(
            campaign_id, binding, "panel_checkpoint", {"binding": binding, "key": key}
        )

    def _record_panel_evidence(
        self, campaign_id: str, binding: str, kind: str, evidence: dict[str, Any]
    ) -> None:
        with connection(self.path, options=self.options, write=True) as db:
            db.execute(
                "INSERT INTO swarm_events(campaign_id,kind,at,panel_evidence) "
                "SELECT campaign_id,?,?,? FROM swarm_campaigns "
                "WHERE campaign_id=? AND panel_binding=? "
                "ON CONFLICT DO NOTHING",
                (kind, time.time(), _json(evidence), campaign_id, binding),
            )

    @staticmethod
    def _saved_spec(db: sqlite3.Connection, campaign_id: str) -> dict[str, Any]:
        saved = _spec(db, campaign_id)
        if "evaluation_mode" not in saved:
            # Earlier queues recorded the policy and panel names instead of the mode.
            panels = ("panel_policy", "search_panel", "selection_panel", "confirmation_panel")
            saved["evaluation_mode"] = (
                "calibrated" if any(saved.get(p) for p in panels) else "smoke"
            )
        return saved

    def campaign_spec(self, campaign_id: str) -> CampaignSpec:
        with connection(self.path, options=self.options) as db:
            saved = self._saved_spec(db, campaign_id)
            saved.pop("price_schema", None)
        return TypeAdapter(CampaignSpec).validate_json(_json(saved), strict=True)

    def attempt_owner(self, attempt_id: str) -> tuple[str, str] | None:
        """Return the (campaign_id, worker_id) that claimed this attempt."""
        with connection(self.path, options=self.options) as db:
            row = db.execute(
                "SELECT t.campaign_id, a.worker_id "
                "FROM swarm_attempts a JOIN swarm_trials t USING (trial_id) "
                "WHERE a.attempt_id=?",
                (attempt_id,),
            ).fetchone()
        if row is None:
            return None
        return str(row["campaign_id"]), str(row["worker_id"])

    @contextmanager
    def worker_attempt(
        self, campaign_id: str, worker_id: str, attempt_id: str, *, write: bool = False
    ) -> Iterator[tuple[Attempt, Result | None] | None]:
        """Return the current claim or terminal result, fenced against reassignment."""
        with connection(self.path, options=self.options, write=write) as db:
            row = db.execute(
                _ATTEMPT + " WHERE t.campaign_id=? AND a.worker_id=? AND a.attempt_id=? "
                "AND a.number=t.attempt_count",
                (campaign_id, worker_id, attempt_id),
            ).fetchone()
            if row is None:
                yield None
                return
            attempt = _attempt(row)
            result = None
            if row["observation"] is not None:
                data = json.loads(row["observation"])
                data["logs"] = tuple(data["logs"])
                result = Result(attempt=attempt, **data)
            yield attempt, result

    def deadline(self, campaign_id: str) -> float | None:
        with connection(self.path, options=self.options) as db:
            return _deadline(db, campaign_id, _spec(db, campaign_id).get("max_hours"))

    def search_checkpoint(self, campaign_id: str) -> dict[str, Any] | None:
        with connection(self.path, options=self.options) as db:
            return search_checkpoint(db, campaign_id)

    def record_search_checkpoint(self, campaign_id: str, state: dict[str, Any]) -> None:
        """Save an exact result-prefix checkpoint, avoiding unchanged duplicate events."""
        payload = _json(state)
        with connection(self.path, options=self.options, write=True) as db:
            _spec(db, campaign_id)
            previous = search_checkpoint(db, campaign_id)
            if previous is not None and _json(previous) == payload:
                return
            db.execute(
                "INSERT INTO swarm_events(campaign_id,kind,at,payload) "
                "VALUES(?, 'search_checkpoint', ?, ?)",
                (campaign_id, time.time(), payload),
            )

    def record_verifier_rejection(
        self, campaign_id: str, stage: str, evidence: dict[str, Any]
    ) -> None:
        if stage not in {"static", "audit"}:
            raise ValueError("Unknown verifier rejection stage")
        with connection(self.path, options=self.options, write=True) as db:
            _spec(db, campaign_id)
            db.execute(
                "INSERT INTO swarm_events(campaign_id,kind,at,payload) VALUES(?,?,?,?)",
                (campaign_id, f"verifier_{stage}_rejected", time.time(), _json(evidence)),
            )

    def audit_rejections(self, campaign_id: str) -> list[dict[str, Any]]:
        with connection(self.path, options=self.options) as db:
            return event_payloads(db, campaign_id, "verifier_audit_rejected")

    def record_proposer_usage(
        self,
        campaign_id: str,
        *,
        requests: int,
        input_tokens: int,
        output_tokens: int,
        cost: float = 0.0,
        models: dict[str, dict[str, Any]] | None = None,
    ) -> None:
        """Persist one incremental LLM proposer usage record for a campaign."""
        req = _nonnegative_int(requests, "requests")
        in_tok = _nonnegative_int(input_tokens, "input_tokens")
        out_tok = _nonnegative_int(output_tokens, "output_tokens")
        charge = _cost(cost)
        with connection(self.path, options=self.options, write=True) as db:
            _spec(db, campaign_id)
            if not (req or in_tok or out_tok or charge):
                return
            record: dict[str, Any] = {
                "requests": req,
                "input_tokens": in_tok,
                "output_tokens": out_tok,
                "cost": charge,
            }
            if models:
                normalized: dict[str, dict[str, Any]] = {}
                for label, item in models.items():
                    m_req = _nonnegative_int(int(item.get("requests", 0)), "model.requests")
                    m_in = _nonnegative_int(int(item.get("input_tokens", 0)), "model.input_tokens")
                    m_out = _nonnegative_int(
                        int(item.get("output_tokens", 0)), "model.output_tokens"
                    )
                    if not (m_req or m_in or m_out):
                        continue
                    normalized[str(label)] = {
                        "provider": item.get("provider"),
                        "model": item.get("model"),
                        "reasoning": item.get("reasoning"),
                        "priority": item.get("priority", "default"),
                        "requests": m_req,
                        "input_tokens": m_in,
                        "output_tokens": m_out,
                    }
                if normalized:
                    record["models"] = normalized
            payload = _json(record)
            db.execute(
                "INSERT INTO swarm_events(campaign_id,kind,at,proposer_usage) "
                "VALUES(?, 'proposer_usage', ?, ?)",
                (campaign_id, time.time(), payload),
            )

    def proposer_usage(self, campaign_id: str) -> dict[str, int | float]:
        """Return cumulative persisted LLM proposer usage and cost for a campaign."""
        with connection(self.path, options=self.options) as db:
            return read_proposer_usage(db, campaign_id)

    def proposer_models(self, campaign_id: str) -> dict[str, dict[str, Any]]:
        """Return cumulative persisted per-model LLM proposer usage for a campaign."""
        with connection(self.path, options=self.options) as db:
            return read_proposer_models(db, campaign_id)

    def spent_cost(self, campaign_id: str) -> float:
        """Return cumulative attempt charges (including active reserves) plus proposer cost."""
        with connection(self.path, options=self.options) as db:
            return float(_spent_cost_decimal(db, campaign_id))

    @staticmethod
    def _submit(db: sqlite3.Connection, trial: Trial) -> bool:
        # Seed and fidelity hints belong to the trial, not the candidate's identity.
        candidate = replace(trial.candidate, seed=None, fidelity=None)
        encoded = _json(asdict(candidate))
        if not math.isfinite(trial.fidelity) or trial.fidelity <= 0:
            raise ValueError("Fidelity must be positive and finite")
        existing = db.execute(_TRIAL + " WHERE trial_id=?", (trial.trial_id,)).fetchone()
        if existing is not None:
            if _trial(existing) != replace(trial, candidate=candidate):
                raise ValueError(f"Conflicting trial {trial.trial_id}")
            return False
        spec = _spec(db, trial.campaign_id)
        if spec["max_trials"] is not None:
            count = db.execute(
                "SELECT count(*) FROM swarm_trials WHERE campaign_id=?", (trial.campaign_id,)
            ).fetchone()[0]
            if count >= spec["max_trials"]:
                raise ValueError("Trial budget exhausted")
        full_work = spec.get("full_fidelity_work")
        if full_work is not None:
            rungs = db.execute(
                "SELECT fidelity, count(*) FROM swarm_trials WHERE campaign_id=? GROUP BY fidelity",
                (trial.campaign_id,),
            )
            admitted = sum(search_work(fidelity, full_work) * n for fidelity, n in rungs)
            if admitted + search_work(trial.fidelity, full_work) > spec["max_search_work"]:
                raise SearchWorkLimit("Trial exceeds remaining search-work budget")
        key = (trial.campaign_id, candidate.candidate_id)
        db.execute("INSERT OR IGNORE INTO swarm_candidates VALUES(?,?,?)", (*key, encoded))
        saved = db.execute(
            "SELECT payload FROM swarm_candidates WHERE campaign_id=? AND candidate_id=?", key
        ).fetchone()[0]
        if saved != encoded:
            raise ValueError(f"Conflicting candidate {candidate.candidate_id}")
        db.execute(
            "INSERT INTO swarm_trials(trial_id,campaign_id,candidate_id,seed,fidelity) "
            "VALUES(?,?,?,?,?)",
            (trial.trial_id, *key, trial.seed, trial.fidelity),
        )
        _event(db, trial.campaign_id, "submitted", trial.trial_id)
        return True

    def submit(self, trial: Trial) -> bool:
        with connection(self.path, options=self.options, write=True) as db:
            return self._submit(db, trial)

    def submit_proposals(
        self,
        campaign: str,
        proposed: int,
        trials: Iterable[Trial],
        *,
        timed_out: bool,
    ) -> list[tuple[str, bool]]:
        """Commit one returned batch and its admissions together, including a valid prefix."""
        if proposed < 0 or (timed_out and proposed):
            raise ValueError("Invalid returned candidate count for this ask")
        processed: list[tuple[str, bool]] = []
        error: Exception | None = None
        with connection(self.path, options=self.options, write=True) as db:
            db.execute("SAVEPOINT candidate")
            try:
                for trial in trials:
                    if trial.campaign_id != campaign:
                        raise ValueError("Proposal belongs to a different campaign")
                    try:
                        accepted = self._submit(db, trial)
                    except SearchWorkLimit:
                        continue
                    processed.append((trial.trial_id, accepted))
                    db.execute("RELEASE candidate")
                    db.execute("SAVEPOINT candidate")
            except (TypeError, ValueError, OverflowError, sqlite3.IntegrityError) as exc:
                db.execute("ROLLBACK TO candidate")
                error = exc
            db.execute("RELEASE candidate")
            if len(processed) > proposed:
                raise ValueError("Admissions exceeded the returned batch size")
            db.execute(
                "INSERT INTO swarm_events(campaign_id,kind,at,proposed_count,accepted_count) "
                "VALUES(?,?,?,?,?)",
                (
                    campaign,
                    "proposal_timeout" if timed_out else "proposal_batch",
                    time.time(),
                    proposed,
                    sum(accepted for _, accepted in processed),
                ),
            )
        if error is not None:
            raise error
        return processed

    def claim(
        self,
        campaign_id: str,
        worker_id: str,
        *,
        reserve_cost: float | Callable[[Trial], float] = 0.0,
    ) -> Attempt | None:
        with connection(self.path, options=self.options, write=True) as db:
            spec = _spec(db, campaign_id)
            deadline = _deadline(db, campaign_id, spec.get("max_hours"))
            if deadline is not None and time.time() >= deadline:
                return None
            active = db.execute(
                "SELECT count(*) FROM swarm_trials WHERE campaign_id=? AND status='running'",
                (campaign_id,),
            ).fetchone()[0]
            if active >= spec["max_workers"]:
                return None
            remaining = None
            if spec["max_cost"] is not None:
                spent = _spent_cost_decimal(db, campaign_id)
                remaining = Decimal(str(spec["max_cost"])) - spent
            for row in db.execute(
                _TRIAL + " WHERE t.campaign_id=? AND status='queued' ORDER BY t.rowid",
                (campaign_id,),
            ):
                trial = _trial(row)
                reserve = _cost(reserve_cost(trial) if callable(reserve_cost) else reserve_cost)
                if remaining is None or Decimal(str(reserve)) <= remaining:
                    break
            else:
                return None
            now = time.time()
            if deadline is not None and now >= deadline:
                return None
            number = db.execute(
                "UPDATE swarm_trials SET status='running', "
                "attempt_count=attempt_count+1 WHERE trial_id=? AND status='queued' "
                "RETURNING attempt_count",
                (trial.trial_id,),
            ).fetchone()[0]
            attempt = Attempt(
                attempt_id=uuid4().hex,
                trial=trial,
                worker_id=worker_id,
                number=number,
                started_at=now,
            )
            db.execute(
                "INSERT INTO swarm_attempts(attempt_id,trial_id,number,worker_id,started_at,"
                "heartbeat_at,reserve) VALUES(?,?,?,?,?,?,?)",
                (attempt.attempt_id, trial.trial_id, number, worker_id, now, now, reserve),
            )
            _event(db, campaign_id, "claimed", trial.trial_id, attempt.attempt_id)
            return attempt

    def heartbeat(
        self,
        attempt_id: str,
        *,
        cost: float = 0.0,
        progress: str | None = None,
        force: bool = False,
    ) -> bool:
        return self.batch_heartbeat([HeartbeatUpdate(attempt_id, cost, progress, force)])[
            attempt_id
        ]

    def batch_heartbeat(self, updates: Iterable[HeartbeatUpdate]) -> dict[str, bool]:
        """Refresh a pool in one transaction; skip only verified live, unchanged rows.

        Repeated IDs are rejected before any writes. Progress is a local debounce
        hint, not durable telemetry; persist workload progress in result feedback.
        """
        pending = list(updates)
        if len({update.attempt_id for update in pending}) != len(pending):
            raise ValueError("Batch heartbeats require distinct attempt IDs")
        for update in pending:
            _cost(update.cost)
            if update.progress is not None and not isinstance(update.progress, str):
                raise ValueError("Heartbeat progress must be a string or None")
        if not pending:
            return {}
        accepted: dict[str, bool] = {}
        due: list[HeartbeatUpdate] = []
        with self._heartbeat_lock:
            if self.options.batched_heartbeats and self._heartbeat_interval > 0:
                with connection(self.path, options=self.options) as db:
                    now = time.time()
                    for update in pending:
                        row = db.execute(
                            "SELECT heartbeat_at,started_at,cost,observation FROM swarm_attempts "
                            "WHERE attempt_id=?",
                            (update.attempt_id,),
                        ).fetchone()
                        if row is None or row["observation"] is not None:
                            accepted[update.attempt_id] = False
                            self._heartbeat_progress.pop(update.attempt_id, None)
                        elif (
                            not update.force
                            and row["heartbeat_at"] > row["started_at"]
                            and 0 <= now - row["heartbeat_at"] < self._heartbeat_interval
                            and update.cost <= row["cost"]
                            and update.progress == self._heartbeat_progress.get(update.attempt_id)
                        ):
                            accepted[update.attempt_id] = True
                        else:
                            due.append(update)
            else:
                due = pending
            if due:
                with connection(self.path, options=self.options, write=True) as db:
                    now = time.time()
                    for update in due:
                        updated = db.execute(
                            "UPDATE swarm_attempts SET heartbeat_at=?,cost=max(cost,?) "
                            "WHERE attempt_id=? AND observation IS NULL",
                            (now, update.cost, update.attempt_id),
                        )
                        accepted[update.attempt_id] = bool(updated.rowcount)
                # Publish debounce hints only after a successful commit. Eviction
                # merely forces an extra write; it can never acknowledge stale work.
                for update in due:
                    self._heartbeat_progress.pop(update.attempt_id, None)
                    if accepted[update.attempt_id] and update.progress is not None:
                        self._heartbeat_progress[update.attempt_id] = update.progress
                while len(self._heartbeat_progress) > 1024:
                    self._heartbeat_progress.popitem(last=False)
        return accepted

    def workload_started(self, attempt_id: str) -> None:
        """Timestamp the first acknowledged subprocess launch for a live claim."""
        with connection(self.path, options=self.options, write=True) as db:
            db.execute(
                "INSERT INTO swarm_events(campaign_id,kind,at,trial_id,attempt_id) "
                "SELECT t.campaign_id,'workload_started',?,t.trial_id,a.attempt_id "
                "FROM swarm_attempts a JOIN swarm_trials t USING(trial_id) "
                "WHERE a.attempt_id=? AND a.observation IS NULL "
                "ON CONFLICT(attempt_id) WHERE kind='workload_started' DO NOTHING",
                (time.time(), attempt_id),
            )

    def _finish(
        self, db: sqlite3.Connection, row: sqlite3.Row, result: Result, max_attempts: int
    ) -> None:
        observation = asdict(result)
        del observation["attempt"]
        observation["cost"] = max(_cost(result.cost), row["cost"])
        db.execute(
            "UPDATE swarm_attempts SET observation=?,cost=? WHERE attempt_id=?",
            (_json(observation), observation["cost"], row["attempt_id"]),
        )
        status = result.status
        retry = status != "ok" and row["number"] < max_attempts
        db.execute(
            "UPDATE swarm_trials SET status=? WHERE trial_id=?",
            ("queued" if retry else status, row["trial_id"]),
        )
        _event(db, row["campaign_id"], "finished", row["trial_id"], row["attempt_id"])

    def report(self, result: Result) -> bool:
        with connection(self.path, options=self.options, write=True) as db:
            row = db.execute(
                _ATTEMPT + " WHERE a.attempt_id=? AND a.observation IS NULL",
                (result.attempt.attempt_id,),
            ).fetchone()
            if row is None:
                return False
            if result.status not in ("ok", "failed", "lost") or _attempt(row) != result.attempt:
                raise ValueError("Observation does not match the claimed attempt")
            spec = _spec(db, row["campaign_id"])
            self._finish(db, row, result, spec["max_attempts"])
            return True

    def report_remote(
        self,
        result: Result,
        *,
        candidate: Candidate | None = None,
        proposer_usage: tuple[int, int, int, float] | None = None,
    ) -> Result | None:
        """Finish the current attempt once, with its proposal and proposer usage.

        A supplied candidate replaces the claimed trial's proposal ticket under the
        same candidate ID. The replacement, the usage record and the observation
        commit together, so an expired or replayed attempt cannot change either.
        Returns the stored result, or None when the attempt is no longer open.
        """
        with connection(self.path, options=self.options, write=True) as db:
            query = (
                _ATTEMPT + " WHERE a.attempt_id=? AND a.observation IS NULL "
                "AND a.number=t.attempt_count"
            )
            row = db.execute(query, (result.attempt.attempt_id,)).fetchone()
            if row is None:
                return None
            if result.status not in ("ok", "failed", "lost") or _attempt(row) != result.attempt:
                raise ValueError("Observation does not match the claimed attempt")
            campaign_id = row["campaign_id"]
            if candidate is not None:
                ticket = _trial(row).candidate
                if not is_proposal_ticket(ticket) or candidate.candidate_id != ticket.candidate_id:
                    raise ValueError("The claimed trial holds no open proposal for this candidate")
                materialized = replace(candidate, seed=None, fidelity=None)
                db.execute(
                    "UPDATE swarm_candidates SET payload=? WHERE campaign_id=? AND candidate_id=?",
                    (_json(asdict(materialized)), campaign_id, ticket.candidate_id),
                )
                row = db.execute(query, (result.attempt.attempt_id,)).fetchone()
                result = replace(result, attempt=_attempt(row))
            if proposer_usage is not None:
                requests, input_tokens, output_tokens, charge = proposer_usage
                usage = {
                    "requests": _nonnegative_int(requests, "requests"),
                    "input_tokens": _nonnegative_int(input_tokens, "input_tokens"),
                    "output_tokens": _nonnegative_int(output_tokens, "output_tokens"),
                    "cost": _cost(charge),
                }
                if any(usage.values()):
                    db.execute(
                        "INSERT INTO swarm_events(campaign_id,kind,at,proposer_usage) "
                        "VALUES(?, 'proposer_usage', ?, ?)",
                        (campaign_id, time.time(), _json(usage)),
                    )
            self._finish(db, row, result, _spec(db, campaign_id)["max_attempts"])
            return result

    def candidates(self, campaign_id: str, candidate_ids: Iterable[str]) -> dict[str, Candidate]:
        """Read stored candidates by ID; unknown IDs are omitted."""
        found: dict[str, Candidate] = {}
        with connection(self.path, options=self.options) as db:
            for candidate_id in dict.fromkeys(candidate_ids):
                row = db.execute(
                    "SELECT payload FROM swarm_candidates WHERE campaign_id=? AND candidate_id=?",
                    (campaign_id, candidate_id),
                ).fetchone()
                if row is not None:
                    data = json.loads(row["payload"])
                    data["parents"] = tuple(data["parents"])
                    found[candidate_id] = Candidate(**data)
        return found

    def requeue_expired(self, campaign_id: str, before: float) -> int:
        with connection(self.path, options=self.options, write=True) as db:
            spec = _spec(db, campaign_id)
            rows = db.execute(
                _ATTEMPT + " WHERE t.campaign_id=? AND a.observation IS NULL "
                "AND a.heartbeat_at < ? ORDER BY a.rowid",
                (campaign_id, before),
            ).fetchall()
            for row in rows:
                result = Result(
                    attempt=_attempt(row),
                    status="lost",
                    error="Heartbeat expired",
                    failure_class="heartbeat_expired",
                )
                self._finish(db, row, result, spec["max_attempts"])
            return len(rows)

    def trial_fidelities(self, campaign_id: str) -> dict[str, float]:
        """Read the admitted IDs and fidelities from one queue snapshot."""
        with connection(self.path, options=self.options) as db:
            return dict(
                db.execute(
                    "SELECT trial_id, fidelity FROM swarm_trials WHERE campaign_id=?",
                    (campaign_id,),
                )
            )

    def trials(self, campaign_id: str) -> list[Trial]:
        with connection(self.path, options=self.options) as db:
            return [
                _trial(row)
                for row in db.execute(
                    _TRIAL + " WHERE t.campaign_id=? ORDER BY t.rowid", (campaign_id,)
                )
            ]

    def results(self, campaign_id: str, *, after: int = 0) -> list[Result]:
        with connection(self.path, options=self.options) as db:
            results = []
            for row in db.execute(
                _ATTEMPT + " JOIN swarm_events e ON e.attempt_id=a.attempt_id "
                "WHERE e.campaign_id=? AND e.kind='finished' "
                "ORDER BY e.id LIMIT -1 OFFSET ?",
                (campaign_id, after),
            ):
                data = json.loads(row["observation"])
                data["logs"] = tuple(data["logs"])
                results.append(Result(attempt=_attempt(row), **data))
            return results

    def queue_depth(self, campaign_id: str) -> tuple[int, int]:
        """Return queued and running trial counts from the same snapshot."""
        with connection(self.path, options=self.options) as db:
            row = db.execute(
                "SELECT count(*) FILTER (WHERE status='queued'), "
                "count(*) FILTER (WHERE status='running') "
                "FROM swarm_trials WHERE campaign_id=?",
                (campaign_id,),
            ).fetchone()
            return int(row[0]), int(row[1])

    def outstanding(self, campaign_id: str) -> int:
        return sum(self.queue_depth(campaign_id))

    def exhausted_after(self, campaign_id: str) -> int | None:
        with connection(self.path, options=self.options) as db:
            row = db.execute(
                "SELECT exhausted_after FROM swarm_campaigns WHERE campaign_id=?", (campaign_id,)
            ).fetchone()
        return row[0] if row is not None else None

    def mark_exhausted(self, campaign_id: str, observations: int) -> None:
        with connection(self.path, options=self.options, write=True) as db:
            db.execute(
                "UPDATE swarm_campaigns SET exhausted_after=? WHERE campaign_id=? "
                "AND (exhausted_after IS NULL OR exhausted_after < ?)",
                (observations, campaign_id, observations),
            )

    def incumbent(self, campaign_id: str) -> tuple[str, float | None, int] | None:
        with connection(self.path, options=self.options) as db:
            row = db.execute(
                "SELECT selected_trial_id,ranking FROM swarm_campaigns WHERE campaign_id=?",
                (campaign_id,),
            ).fetchone()
            if row is None:
                raise ValueError(f"Unknown campaign {campaign_id}")
            if row[0] is None:
                return None
            score, replicates = json.loads(row[1]) if row[1] else (None, 1)
            return row[0], score, replicates

    def select(
        self, campaign_id: str, trial_id: str, *, score: float | None = None, replicates: int = 1
    ) -> None:
        if replicates < 1:
            raise ValueError("A ranking requires at least one replicate")
        ranking = _json([score, replicates])
        with connection(self.path, options=self.options, write=True) as db:
            if not db.execute(
                "SELECT 1 FROM swarm_trials WHERE campaign_id=? AND trial_id=? AND status='ok'",
                (campaign_id, trial_id),
            ).fetchone():
                raise ValueError("Selection requires a successful trial from this campaign")
            changed = db.execute(
                "UPDATE swarm_campaigns SET selected_trial_id=?,ranking=? WHERE campaign_id=? "
                "AND (selected_trial_id IS NOT ? OR ranking IS NOT ?)",
                (trial_id, ranking, campaign_id, trial_id, ranking),
            )
            if changed.rowcount:
                _event(db, campaign_id, "selected", trial_id, score=score, replicates=replicates)
