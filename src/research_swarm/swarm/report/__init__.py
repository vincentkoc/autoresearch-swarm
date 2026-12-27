"""Read a consistent, bounded report from the campaign queue without changing its schema."""

from __future__ import annotations

import json
import math
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from research_swarm.swarm.db import connection, proposer_usage_totals
from research_swarm.swarm.kpis import read_kpis
from research_swarm.swarm.names import candidate_aliases, resolve_candidate_id
from research_swarm.swarm.resources import PRICE_FIELDS

_MAX_DIFF_CHARS = 12000  # Bounded per candidate; at most 50 candidates per capture.


def _iso(seconds: float) -> str:
    return datetime.fromtimestamp(seconds, UTC).isoformat()


def _bounded_text(text: str, max_chars: int) -> str:
    """Bound report text at a word boundary so a cut never lands mid-word."""
    if len(text) <= max_chars:
        return text
    head = text[:max_chars]
    cut = head.rfind(" ")
    return (head[:cut] if cut > max_chars // 2 else head).rstrip() + " …"


def _bounded_str_list(raw: Any, *, max_items: int = 12, max_chars: int = 2000) -> list[str]:
    if not isinstance(raw, list):
        return []
    out: list[str] = []
    for item in raw[:max_items]:
        if isinstance(item, str):
            text = item.strip()
            if text:
                out.append(_bounded_text(text, max_chars))
    return out


def _finite(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def _case_scores(raw: Any, *, max_items: int = 64) -> dict[str, float]:
    """Bounded per-case evaluator scores, in the evaluator's own order."""
    if not isinstance(raw, dict):
        return {}
    cases: dict[str, float] = {}
    for name, score in list(raw.items())[:max_items]:
        number = _finite(score)
        if isinstance(name, str) and name.strip() and number is not None:
            cases[name.strip()[:80]] = number
    return cases


def _median_ms(feedback: dict[str, Any]) -> float | None:
    """Median latency only when the evaluator itself reported one.

    An explicit ``median_ms`` is taken as given. A bare ``elapsed_ms`` counts only
    when the evaluator's own summary names it a median; otherwise it stays an
    ordinary metric and the report does not relabel it.
    """
    explicit = _finite(feedback.get("median_ms"))
    if explicit is not None and explicit >= 0:
        return explicit
    summary = feedback.get("summary")
    elapsed = _finite(feedback.get("elapsed_ms"))
    names_median = isinstance(summary, str) and "median" in summary.lower()
    if elapsed is not None and elapsed >= 0 and names_median:
        return elapsed
    return None


def _extract_brain(db: sqlite3.Connection, campaign: str) -> dict[str, Any]:
    """Read bounded research memory, evolved program history, and search telemetry."""
    try:
        row = db.execute(
            "SELECT id, at, payload FROM swarm_events "
            "WHERE campaign_id=? AND kind='search_checkpoint' AND payload IS NOT NULL "
            "ORDER BY id DESC LIMIT 1",
            (campaign,),
        ).fetchone()
    except sqlite3.OperationalError:
        return {}
    if row is None:
        return {}
    try:
        payload = json.loads(row["payload"])
    except (TypeError, json.JSONDecodeError):
        return {}
    if not isinstance(payload, dict):
        return {}
    brain: dict[str, Any] = {
        "event_sequence": row["id"],
        "recorded_at": _iso(row["at"]) if row["at"] is not None else None,
        "scratchpad_rounds": int(payload.get("scratchpad_rounds") or 0),
        "result_count": int(payload.get("result_count") or 0),
    }
    raw_pad = payload.get("scratchpad")
    if isinstance(raw_pad, dict):
        brain["scratchpad"] = {
            "confirmed_insights": _bounded_str_list(raw_pad.get("confirmed_insights")),
            "working_hypotheses": _bounded_str_list(raw_pad.get("working_hypotheses")),
            "next_directions": _bounded_str_list(raw_pad.get("next_directions")),
            "dead_ends": _bounded_str_list(raw_pad.get("dead_ends")),
            "killed_hypotheses": _bounded_str_list(raw_pad.get("killed_hypotheses")),
            "pivot_directives": _bounded_str_list(raw_pad.get("pivot_directives")),
            "prior_kb_notes": _bounded_str_list(raw_pad.get("prior_kb_notes")),
        }
    raw_prog = payload.get("program")
    if isinstance(raw_prog, dict):
        history_items: list[dict[str, Any]] = []
        for entry in (raw_prog.get("history") or [])[:12]:
            if not isinstance(entry, dict):
                continue
            history_items.append(
                {
                    "version": int(entry.get("version") or 0),
                    "hit_rate": (
                        float(entry["hit_rate"])
                        if isinstance(entry.get("hit_rate"), (int, float))
                        and not isinstance(entry.get("hit_rate"), bool)
                        else None
                    ),
                    "rationale": _bounded_text(str(entry.get("rationale") or ""), 800),
                    "content": str(entry.get("content") or "")[:4000],
                }
            )
        active_ver = raw_prog.get("active_version")
        best_ver = raw_prog.get("best_version")
        brain["program"] = {
            "active_version": (
                int(active_ver.get("version") or 0) if isinstance(active_ver, dict) else None
            ),
            "best_version": (
                int(best_ver.get("version") or 0) if isinstance(best_ver, dict) else None
            ),
            "best_hit_rate": (
                float(raw_prog["best_hit_rate"])
                if isinstance(raw_prog.get("best_hit_rate"), (int, float))
                and not isinstance(raw_prog.get("best_hit_rate"), bool)
                else None
            ),
            "history": history_items,
        }
    raw_adaptive = payload.get("adaptive")
    if isinstance(raw_adaptive, dict):
        brain["adaptive"] = {
            "exploration_rate": (
                float(raw_adaptive["exploration_rate"])
                if isinstance(raw_adaptive.get("exploration_rate"), (int, float))
                else None
            ),
            "stagnation_count": int(raw_adaptive.get("stagnation_count") or 0),
            "velocity": (
                float(raw_adaptive["velocity"])
                if isinstance(raw_adaptive.get("velocity"), (int, float))
                else None
            ),
            "novelty_threshold": (
                float(raw_adaptive["novelty_threshold"])
                if isinstance(raw_adaptive.get("novelty_threshold"), (int, float))
                else None
            ),
        }
    op_hits = payload.get("op_window_hits")
    op_trials = payload.get("op_window_trials")
    if isinstance(op_trials, dict) and op_trials:
        operators = []
        hits_dict = op_hits if isinstance(op_hits, dict) else {}
        for name, total in list(op_trials.items())[:16]:
            if isinstance(total, int) and total > 0:
                hits = int(hits_dict.get(name) or 0)
                operators.append({"name": str(name)[:64], "hits": hits, "trials": total})
        if operators:
            brain["operators"] = operators
    return brain


@contextmanager
def _read(database: Path) -> Iterator[sqlite3.Connection]:
    try:
        with connection(database, read_only=True) as db:
            yield db
    except sqlite3.Error as error:
        raise ValueError(f"Cannot read the campaign database: {error}") from error


def _usage(db: sqlite3.Connection, campaign: str, spec: dict[str, Any]) -> dict[str, Any]:
    usage = db.execute(
        """WITH attempts AS (
               SELECT a.cost, a.reserve, a.observation, a.started_at, a.heartbeat_at,
                      COALESCE(json_extract(a.observation, '$.input_tokens'), 0) AS inputs,
                      COALESCE(json_extract(a.observation, '$.output_tokens'), 0) AS outputs
               FROM swarm_attempts a JOIN swarm_trials t USING(trial_id) WHERE t.campaign_id=?
           )
           SELECT COALESCE(SUM(cost),0),
                  COALESCE(SUM(CASE WHEN observation IS NULL THEN MAX(reserve-cost,0) END),0),
                  COUNT(*), COUNT(observation),
                  MAX((observation IS NOT NULL OR heartbeat_at>started_at)
                      AND (cost=0 OR inputs>0 OR outputs>0)),
                  MAX(inputs>0), MAX(outputs>0)
           FROM attempts""",
        (campaign,),
    ).fetchone()
    prop_reqs, prop_in, prop_out, prop_cost = proposer_usage_totals(db, campaign)
    proposer_usage: dict[str, int | float] = {
        "requests": prop_reqs,
        "input_tokens": prop_in,
        "output_tokens": prop_out,
        "cost": float(prop_cost),
    }
    consumed_components = (
        bool(usage[4]),
        bool(usage[5]) or prop_in > 0,
        bool(usage[6]) or prop_out > 0,
    )
    # A positive standalone charge with no token counters is usable as supplied. For
    # unit-priced receipts, every consumed component needs a rate, including slot time.
    missing = [
        field
        for field, consumed in zip(PRICE_FIELDS, consumed_components, strict=True)
        if consumed
        and (spec.get(field) is None or ("price_schema" not in spec and spec[field] == 0))
    ]
    measured_cost = float(Decimal(str(usage[0])) + prop_cost)
    trial_count = db.execute(
        "SELECT COUNT(*) FROM swarm_trials WHERE campaign_id=?", (campaign,)
    ).fetchone()[0]
    return {
        "measured_cost": measured_cost,
        "total_cost": None if missing else measured_cost,
        "missing_prices": missing,
        "pending_estimate": usage[1],
        "max_cost": spec.get("max_cost"),
        "trials": trial_count,
        "max_trials": spec["max_trials"],
        "attempts": usage[2],
        "finished_attempts": usage[3],
        "max_hours": spec.get("max_hours"),
        "cost_unit": "campaign currency",
        "proposer_usage": proposer_usage,
    }


def _campaign_row(
    db: sqlite3.Connection, campaign: str, *, include_selection: bool = False
) -> sqlite3.Row:
    columns = "spec,selected_trial_id" if include_selection else "spec"
    row: sqlite3.Row | None = db.execute(
        f"SELECT {columns} FROM swarm_campaigns WHERE campaign_id=?", (campaign,)
    ).fetchone()
    if row is None:
        raise ValueError(f"Unknown campaign {campaign}")
    return row


def read_meter(database: Path, campaign: str) -> dict[str, Any]:
    with _read(database) as db:
        return _usage(db, campaign, json.loads(_campaign_row(db, campaign)["spec"]))


def read_candidate_aliases(db: sqlite3.Connection, campaign: str) -> dict[str, str]:
    """Read only IDs for campaign-wide alias collision detection, never recipe payloads."""
    identifiers = [
        str(row[0])
        for row in db.execute(
            "SELECT candidate_id FROM swarm_candidates WHERE campaign_id=?", (campaign,)
        )
    ]
    return candidate_aliases(identifiers)


def capture(database: Path, campaign: str) -> dict[str, Any]:
    with _read(database) as db:
        row = _campaign_row(db, campaign, include_selection=True)
        spec = json.loads(row["spec"])
        aliases = read_candidate_aliases(db, campaign)
        captured_at = datetime.now(UTC)
        objective = {"name": spec["metric"], "unit": "unspecified", "direction": spec["direction"]}
        declared_fidelity = float(spec.get("fidelity", 1.0))
        events = db.execute(
            "SELECT MAX(id), MIN(CASE WHEN kind='created' THEN at END), "
            "COUNT(*) FILTER (WHERE kind='finished') FROM swarm_events WHERE campaign_id=?",
            (campaign,),
        ).fetchone()
        meter = _usage(db, campaign, spec)
        finished = db.execute(
            "SELECT e.id,e.at,t.trial_id,t.candidate_id,t.seed,t.fidelity,"
            "a.attempt_id,a.observation "
            "FROM swarm_events e JOIN swarm_trials t USING(trial_id) "
            "JOIN swarm_attempts a ON a.attempt_id=e.attempt_id "
            "WHERE e.campaign_id=? AND e.kind='finished' ORDER BY e.id DESC LIMIT 50",
            (campaign,),
        ).fetchall()
        selected_rows = db.execute(
            "SELECT e.*,t.candidate_id,t.fidelity FROM swarm_events e "
            "JOIN swarm_trials t USING(trial_id) "
            "WHERE e.campaign_id=? AND e.kind='selected' ORDER BY e.id DESC LIMIT 50",
            (campaign,),
        ).fetchall()
        current_selection = (
            dict(selected_rows[0])
            if selected_rows and selected_rows[0]["trial_id"] == row["selected_trial_id"]
            else None
        )
        kpis = read_kpis(
            db,
            campaign,
            spec,
            meter,
            created_at=events[1],
            captured_at=captured_at.timestamp(),
            current_selection=current_selection,
        )
        candidates = db.execute(
            "SELECT candidate_id, json_extract(payload,'$.parents') AS parents, "
            "json_extract(payload,'$.operator') AS operator, "
            "json_extract(payload,'$.family') AS family, "
            "json_extract(payload,'$.diff') AS diff, "
            "json_extract(payload,'$.params') AS params, "
            "count(*) OVER () AS total FROM swarm_candidates WHERE campaign_id=? "
            "ORDER BY candidate_id=(SELECT candidate_id FROM swarm_trials WHERE trial_id=?) DESC, "
            "rowid DESC LIMIT 50",
            (campaign, row["selected_trial_id"]),
        ).fetchall()
        trials = db.execute(
            "SELECT trial_id AS id,candidate_id,status AS execution_outcome FROM swarm_trials "
            "WHERE campaign_id=? ORDER BY rowid DESC LIMIT 50",
            (campaign,),
        ).fetchall()
        active_trials = db.execute(
            "SELECT COUNT(*) FROM swarm_trials WHERE campaign_id=? "
            "AND status IN ('queued','pending','running','leased')",
            (campaign,),
        ).fetchone()[0]
        attempts = db.execute(
            "SELECT a.attempt_id AS id, a.worker_id, t.trial_id FROM swarm_attempts a "
            "JOIN swarm_trials t USING(trial_id) WHERE t.campaign_id=? "
            "ORDER BY a.rowid DESC LIMIT 50",
            (campaign,),
        ).fetchall()
        brain = _extract_brain(db, campaign)
    fidelities = {item["fidelity"] for item in (*finished, *selected_rows)} or {declared_fidelity}
    # Keep the original campaign selector for its declared fidelity. Other rungs
    # have stable selectors even before the declared fidelity has a receipt.
    campaign_digest = f"campaign:{campaign}"
    cohorts = {
        fidelity: (
            campaign_digest
            if fidelity == declared_fidelity
            else f"fidelity:{fidelity}:{campaign_digest}"
        )
        for fidelity in sorted(fidelities, key=lambda f: (f == declared_fidelity, f), reverse=True)
    }
    history = [
        {
            "trial_id": fields["trial_id"],
            "candidate_id": fields["candidate_id"],
            "candidate_alias": aliases[fields["candidate_id"]],
            "comparison_digest": cohorts[fields["fidelity"]],
            "score": fields.get("score"),
            "replicates": fields.get("replicates"),
            "recorded_at": _iso(fields["at"]),
            "event_sequence": fields["id"],
        }
        for fields in (dict(item) for item in reversed(selected_rows))
    ]
    selection = (
        history[-1] if history and history[-1]["trial_id"] == row["selected_trial_id"] else None
    )
    observations = []
    for attempt in reversed(finished):
        result = json.loads(attempt["observation"])
        raw_metrics = result.get("metrics") or {}
        value = raw_metrics.get(objective["name"])
        obs_data: dict[str, Any] = {
            "trial_id": attempt["trial_id"],
            "candidate_id": attempt["candidate_id"],
            "candidate_alias": aliases[attempt["candidate_id"]],
            "observed_seed": attempt["seed"],
            "fidelity": attempt["fidelity"],
            "status": result["status"],
        }
        feedback = result.get("feedback")
        if isinstance(feedback, dict):
            if isinstance(feedback.get("summary"), str):
                summary = feedback["summary"].strip()
                if summary:
                    obs_data["summary"] = _bounded_text(summary, 320)
            failing = _bounded_str_list(feedback.get("failing_tests"), max_items=8, max_chars=80)
            if failing:
                obs_data["failing_tests"] = failing
            cases = _case_scores(feedback.get("case_scores"))
            if cases:
                obs_data["case_scores"] = cases
            median = _median_ms(feedback)
            if median is not None:
                obs_data["median_ms"] = median
        elapsed = result.get("elapsed_seconds")
        if isinstance(elapsed, (int, float)) and not isinstance(elapsed, bool):
            obs_data["elapsed_seconds"] = float(elapsed)
        if isinstance(raw_metrics, dict):
            numeric_metrics = {
                str(k): float(v)
                for k, v in list(raw_metrics.items())[:12]
                if isinstance(v, (int, float)) and not isinstance(v, bool)
            }
            if numeric_metrics:
                obs_data["metrics"] = numeric_metrics
            pass_rate = _finite(raw_metrics.get("pass_rate"))
            if pass_rate is not None and 0.0 <= pass_rate <= 1.0:
                obs_data["pass_rate"] = pass_rate
        if isinstance(result.get("failure_class"), str) and result["failure_class"]:
            obs_data["failure_class"] = result["failure_class"]
        observations.append(
            {
                "id": attempt["attempt_id"],
                "eligible": result["status"] == "ok" and value is not None,
                "comparison_digest": cohorts[attempt["fidelity"]],
                "primary_metric": {**objective, "value": value} if value is not None else None,
                "commit_event": {"sequence": attempt["id"], "recorded_at": _iso(attempt["at"])},
                "data": obs_data,
            }
        )
    family = []
    for candidate in candidates:
        parents = json.loads(candidate["parents"] or "[]")
        entry: dict[str, Any] = {
            "id": candidate["candidate_id"],
            "candidate_alias": aliases[candidate["candidate_id"]],
            "parent_ids": parents[:64],
            "parent_ids_complete": len(parents) <= 64,
        }
        if isinstance(candidate["operator"], str) and candidate["operator"].strip():
            entry["operator"] = candidate["operator"].strip()[:64]
        if isinstance(candidate["family"], str) and candidate["family"].strip():
            entry["family"] = candidate["family"].strip()[:64]
        if isinstance(candidate["diff"], str) and candidate["diff"].strip():
            diff = candidate["diff"]
            if len(diff) > _MAX_DIFF_CHARS:
                # Clip on a line boundary and say how much is missing; never a silent half line.
                head = diff[:_MAX_DIFF_CHARS]
                cut = head.rfind("\n")
                entry["diff_preview"] = head[:cut] if cut > 0 else head
                entry["diff_omitted_chars"] = len(diff) - len(entry["diff_preview"])
            else:
                entry["diff_preview"] = diff
        if isinstance(candidate["params"], str) and candidate["params"] not in ("", "{}"):
            try:
                parsed_params = json.loads(candidate["params"])
                if isinstance(parsed_params, dict) and parsed_params:
                    entry["params"] = parsed_params
            except json.JSONDecodeError:
                pass
        family.append(entry)
    max_trials = spec.get("max_trials") or 0
    if active_trials > 0:
        campaign_state = "running"
    elif max_trials > 0 and meter["finished_attempts"] >= max_trials:
        campaign_state = "completed"
    elif meter["trials"] > 0:
        campaign_state = "recorded"
    else:
        campaign_state = "idle"
    candidate_count = candidates[0]["total"] if candidates else 0
    return {
        "schema_version": "swarm-campaign-1",
        "campaign_id": campaign,
        "campaign_state": campaign_state,
        "campaign_revision": events[0],
        "evidence_through": events[0],
        "captured_at": captured_at.isoformat(),
        "campaign_created_at": _iso(events[1]) if events[1] is not None else None,
        "comparison_digest": next(iter(cohorts.values())),
        "observed_cohorts": [
            {"comparison_digest": digest, "fidelity": fidelity}
            for fidelity, digest in cohorts.items()
        ],
        "evaluation_count": events[2],
        "evaluation_window": {"complete": len(finished) == events[2]},
        "recent_evaluations": observations,
        "research": {
            "objective": {"primary_metric": objective, "name": objective["name"]},
            "candidates": {
                "items": family,
                "total": candidate_count,
                "complete": len(family) == candidate_count,
            },
            "trials": {
                "items": [
                    {**dict(r), "candidate_alias": aliases[r["candidate_id"]]} for r in trials
                ],
                "total": meter["trials"],
                "complete": len(trials) == meter["trials"],
            },
            "attempts": {
                "items": [dict(r) for r in attempts],
                "total": meter["attempts"],
                "complete": len(attempts) == meter["attempts"],
            },
            **({"brain": brain} if brain else {}),
        },
        "recorded_selection": selection,
        "selection_history": history,
        "meter": meter,
        "proposer_usage": meter["proposer_usage"],
        "kpis": kpis,
    }


def _limit(limit: int) -> int:
    if not 1 <= limit <= 100:
        raise ValueError("Page size must be between 1 and 100")
    return limit


@dataclass(frozen=True)
class CampaignReader:
    database: Path

    def campaigns(self, cursor: str | None = None, limit: int = 100) -> dict[str, Any]:
        with _read(self.database) as db:
            rows = db.execute(
                "SELECT campaign_id, project_id FROM swarm_campaigns WHERE campaign_id > ? "
                "ORDER BY campaign_id LIMIT ?",
                (cursor or "", _limit(limit) + 1),
            ).fetchall()
        page = rows[:limit]
        return {
            "items": [
                {
                    "id": row["campaign_id"],
                    "data": {"name": row["campaign_id"], "project_id": row["project_id"]},
                }
                for row in page
            ],
            "next_cursor": page[-1]["campaign_id"] if len(rows) > limit else None,
        }

    def snapshot(self, campaign_id: str) -> dict[str, Any]:
        return capture(self.database, campaign_id)

    def budget(self, campaign_id: str) -> dict[str, Any]:
        return read_meter(self.database, campaign_id)

    def trials(self, campaign_id: str) -> dict[str, Any]:
        with _read(self.database) as db:
            row = _campaign_row(db, campaign_id)
            spec = json.loads(row["spec"])
            metric = spec["metric"]
            aliases = read_candidate_aliases(db, campaign_id)
            rows = db.execute(
                "SELECT t.trial_id, t.candidate_id, t.seed, t.fidelity, t.status, "
                "t.attempt_count, c.payload, ("
                "SELECT a.observation FROM swarm_attempts a "
                "WHERE a.trial_id = t.trial_id AND a.observation IS NOT NULL "
                "ORDER BY a.number DESC LIMIT 1"
                ") AS observation "
                "FROM swarm_trials t "
                "JOIN swarm_candidates c USING (campaign_id, candidate_id) "
                "WHERE t.campaign_id=? ORDER BY t.rowid",
                (campaign_id,),
            ).fetchall()
        items: list[dict[str, Any]] = []
        for item in rows:
            candidate = json.loads(item["payload"])
            observed_status: str | None = None
            score: float | None = None
            if item["observation"] is not None:
                observation = json.loads(item["observation"])
                observed_status = observation.get("status")
                raw_score = observation.get("metrics", {}).get(metric)
                if isinstance(raw_score, (int, float)) and not isinstance(raw_score, bool):
                    score = float(raw_score)
            items.append(
                {
                    "trial_id": item["trial_id"],
                    "candidate_id": item["candidate_id"],
                    "candidate_alias": aliases[item["candidate_id"]],
                    "candidate": candidate,
                    "seed": item["seed"],
                    "fidelity": item["fidelity"],
                    "status": item["status"],
                    "attempt_count": item["attempt_count"],
                    "observed_status": observed_status,
                    "score": score,
                }
            )
        return {"campaign_id": campaign_id, "trials": items}

    def candidate(self, campaign_id: str, identifier: str) -> dict[str, Any]:
        """Look up an exact ID or human alias without changing the stored recipe."""
        with _read(self.database) as db:
            _campaign_row(db, campaign_id)
            aliases = read_candidate_aliases(db, campaign_id)
            cid = resolve_candidate_id(identifier, aliases)
            row = db.execute(
                "SELECT payload FROM swarm_candidates WHERE campaign_id=? AND candidate_id=?",
                (campaign_id, cid),
            ).fetchone()
            assert row is not None
            return {
                "campaign_id": campaign_id,
                "candidate_id": cid,
                "candidate_alias": aliases[cid],
                "candidate": json.loads(row["payload"]),
            }

    def events(
        self, after: int = 0, limit: int = 100, campaign_id: str | None = None
    ) -> dict[str, Any]:
        if after < 0:
            raise ValueError("Event cursor must be nonnegative")
        with _read(self.database) as db:
            rows = db.execute(
                "SELECT * FROM swarm_events WHERE id > ? AND (? IS NULL OR campaign_id=?) "
                "ORDER BY id LIMIT ?",
                (after, campaign_id, campaign_id, _limit(limit) + 1),
            ).fetchall()
        page = rows[:limit]
        return {
            "items": [dict(row) for row in page],
            "next_cursor": page[-1]["id"] if len(rows) > limit else None,
        }
