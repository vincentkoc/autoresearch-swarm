"""Progress formatting, campaign status inspection, and live terminal watching."""

from __future__ import annotations

import json
import math
import sqlite3
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any, TextIO

from pydantic import TypeAdapter

from research_swarm.swarm.db import read_proposer_usage
from research_swarm.swarm.events import rejection_counts, search_checkpoint
from research_swarm.swarm.interfaces import Attempt, CampaignSpec, Candidate, Result, Trial
from research_swarm.swarm.population import Population, Ranked
from research_swarm.swarm.report import _read, read_candidate_aliases
from research_swarm.swarm.scratchpad import Scratchpad

if TYPE_CHECKING:
    from research_swarm.client import ResearchClient

_MAX_ERROR_CHARS = 120
_LEADERBOARD_LIMIT = 5


def _format_score(score: float) -> str:
    if score == 0.0 or abs(score) >= 1e-4:
        return f"{score:.4f}"
    return f"{score:.4e}"


def _format_cost(cost: float) -> str:
    if 0.0 < cost < 1e-4:
        return f"${cost:.6f}"
    return f"${cost:.4f}"


def _clean_error(error: str | None) -> str | None:
    if not error:
        return None
    compact = " ".join(error.split())
    if len(compact) <= _MAX_ERROR_CHARS:
        return compact
    return compact[: _MAX_ERROR_CHARS - 3] + "..."


def _result_score(
    result: Result,
    incumbent: Ranked | None,
    *,
    metric: str | None = None,
) -> float | None:
    if metric is not None and metric in result.metrics:
        return result.metrics[metric]
    if not result.metrics:
        return None
    if len(result.metrics) == 1:
        return next(iter(result.metrics.values()))
    if incumbent is not None:
        for key, value in incumbent.result.metrics.items():
            if value == incumbent.score and key in result.metrics:
                return result.metrics[key]
    return next(iter(result.metrics.values()))


def format_trial_progress(
    result: Result,
    incumbent: Ranked | None,
    completed: int,
    max_trials: int | None,
    *,
    metric: str | None = None,
) -> str:
    """Format one crisp stderr progress line for a completed attempt."""
    candidate = result.attempt.trial.candidate
    status_label = "fail" if result.status == "failed" else result.status
    parts: list[str] = [f"[{completed}/{max_trials or 'uncapped'}] {status_label:<4}"]

    if result.status == "ok":
        score = _result_score(result, incumbent, metric=metric)
        is_best = (
            incumbent is not None
            and incumbent.result.attempt.trial.candidate.candidate_id == candidate.candidate_id
        )
        if score is not None:
            score_text = f"score={_format_score(score)}"
            if is_best:
                score_text += " ★ BEST"
            parts.append(score_text)
        elif is_best:
            parts.append("★ BEST")

    if result.elapsed_seconds is not None:
        parts.append(f"elapsed={result.elapsed_seconds:.1f}s")
    parts.append(f"op={candidate.operator}")
    parts.append(f"id={candidate.candidate_id}")

    if result.status != "ok":
        error_text = _clean_error(result.error)
        if error_text:
            parts.append(f"error={error_text}")

    return "  ".join(parts)


def make_progress_printer(
    *,
    quiet: bool = False,
    metric: str | None = None,
    stream: TextIO | None = None,
) -> Callable[[Result, Ranked | None, int, int | None], None] | None:
    """Return a stderr progress callback, or None when quiet mode is enabled."""
    if quiet:
        return None
    target = stream if stream is not None else sys.stderr

    def _emit(
        result: Result, incumbent: Ranked | None, completed: int, max_trials: int | None
    ) -> None:
        line = (
            format_trial_progress(
                result,
                incumbent,
                completed,
                max_trials,
                metric=metric,
            )
            + "\n"
        )
        buffer = getattr(target, "buffer", None)
        if buffer is None:
            target.write(line)
        else:
            target.flush()
            buffer.write(line.encode("utf-8"))
            buffer.flush()
        target.flush()

    return _emit


def _ensure_database_exists(database: Path) -> None:
    if not database.is_file():
        raise ValueError(f"Campaign database not found: {database}")


def _resolve_campaign_id(db: sqlite3.Connection, campaign_id: str | None) -> str:
    rows = db.execute("SELECT campaign_id FROM swarm_campaigns ORDER BY rowid").fetchall()
    campaigns = [str(row["campaign_id"]) for row in rows]
    if campaign_id is not None:
        if campaign_id not in campaigns:
            if campaigns:
                available = ", ".join(campaigns)
                raise ValueError(
                    f"Unknown campaign {campaign_id!r}; available campaigns: {available}"
                )
            raise ValueError(f"Unknown campaign {campaign_id!r}")
        return campaign_id
    if not campaigns:
        raise ValueError("No campaigns found in database")
    if len(campaigns) == 1:
        return campaigns[0]
    available = ", ".join(campaigns)
    raise ValueError(f"Multiple campaigns found in database; specify one of: {available}")


def _load_saved_spec(raw_spec: str) -> CampaignSpec:
    saved: dict[str, Any] = json.loads(raw_spec)
    saved.pop("price_schema", None)
    if "evaluation_mode" not in saved:
        panels = ("panel_policy", "search_panel", "selection_panel", "confirmation_panel")
        saved["evaluation_mode"] = "calibrated" if any(saved.get(p) for p in panels) else "smoke"
    return TypeAdapter(CampaignSpec).validate_json(json.dumps(saved, allow_nan=False), strict=True)


def _decode_candidate(payload: str) -> Candidate:
    data: dict[str, Any] = json.loads(payload)
    data["parents"] = tuple(data.get("parents", ()))
    return Candidate(**data)


def _load_results(db: sqlite3.Connection, campaign_id: str) -> list[Result]:
    rows = db.execute(
        """
        SELECT t.trial_id, t.campaign_id, t.seed, t.fidelity, c.payload,
               a.attempt_id, a.number, a.worker_id, a.started_at, a.observation
        FROM swarm_attempts a
        JOIN swarm_trials t USING (trial_id)
        JOIN swarm_candidates c USING (campaign_id, candidate_id)
        JOIN swarm_events e ON e.attempt_id = a.attempt_id AND e.kind = 'finished'
        WHERE e.campaign_id = ?
        ORDER BY e.id
        """,
        (campaign_id,),
    ).fetchall()
    results: list[Result] = []
    for row in rows:
        if row["observation"] is None:
            continue
        candidate = _decode_candidate(row["payload"])
        trial = Trial(
            trial_id=row["trial_id"],
            campaign_id=row["campaign_id"],
            candidate=candidate,
            seed=row["seed"],
            fidelity=row["fidelity"],
        )
        attempt = Attempt(
            attempt_id=row["attempt_id"],
            trial=trial,
            worker_id=row["worker_id"],
            number=row["number"],
            started_at=row["started_at"],
        )
        observation: dict[str, Any] = json.loads(row["observation"])
        observation["logs"] = tuple(observation.get("logs", ()))
        results.append(Result(attempt=attempt, **observation))
    return results


def _ranked_population(spec: CampaignSpec, results: list[Result]) -> list[Ranked]:
    population = Population(spec, min_replicates=spec.min_replicates)
    for result in results:
        population.add(result)
    ranked = population.ranked()
    if ranked or spec.min_replicates <= 1:
        return ranked
    fallback = Population(spec, min_replicates=1)
    for result in results:
        fallback.add(result)
    return fallback.ranked()


def _memory_summary(checkpoint: dict[str, Any] | None) -> dict[str, Any] | None:
    if checkpoint is None:
        return None
    raw_pad = checkpoint.get("scratchpad")
    scratchpad = (
        Scratchpad.model_validate(raw_pad).as_prompt_dict(max_items=2, max_item_chars=120)
        if raw_pad is not None
        else None
    )
    program = checkpoint.get("program")
    active = program.get("active_version") if program else None
    return {
        "result_count": checkpoint["result_count"],
        "rounds": checkpoint["scratchpad_rounds"],
        "observations_since_refresh": checkpoint["observations_since_scratchpad"],
        "scratchpad": scratchpad,
        "program": {
            "version": active["version"] if active else None,
            "versions": len(program["history"]),
            "rollbacks": program["rollbacks"],
            "pending_evaluation": program["pending_evaluation"],
        }
        if program
        else None,
    }


def campaign_status(database: Path, campaign_id: str | None = None) -> dict[str, Any]:
    """Read campaign progress, counts, operator breakdown and top-5 leaderboard."""
    _ensure_database_exists(database)
    with _read(database) as db:
        resolved_id = _resolve_campaign_id(db, campaign_id)
        row = db.execute(
            "SELECT spec, selected_trial_id, ranking FROM swarm_campaigns WHERE campaign_id=?",
            (resolved_id,),
        ).fetchone()
        assert row is not None
        spec = _load_saved_spec(row["spec"])
        aliases = read_candidate_aliases(db, resolved_id)
        selected_trial_id: str | None = row["selected_trial_id"]
        ranking_raw: str | None = row["ranking"]

        status_counts: dict[str, int] = {
            "ok": 0,
            "failed": 0,
            "lost": 0,
            "queued": 0,
            "running": 0,
        }
        total_trials = 0
        for count_row in db.execute(
            "SELECT status, COUNT(*) AS n FROM swarm_trials WHERE campaign_id=? GROUP BY status",
            (resolved_id,),
        ):
            status_name = str(count_row["status"])
            count = int(count_row["n"])
            total_trials += count
            if status_name in status_counts:
                status_counts[status_name] = count

        attempt_count = int(
            db.execute(
                """
                SELECT COUNT(*) FROM swarm_attempts a
                JOIN swarm_trials t USING (trial_id)
                WHERE t.campaign_id = ?
                """,
                (resolved_id,),
            ).fetchone()[0]
        )

        proposer_usage = read_proposer_usage(db, resolved_id)
        memory = _memory_summary(search_checkpoint(db, resolved_id))
        rejections = rejection_counts(db, resolved_id)
        results = _load_results(db, resolved_id)
        ranked = _ranked_population(spec, results)

        selected_entry: dict[str, Any] | None = None
        if selected_trial_id is not None:
            sel_row = db.execute(
                """
                SELECT t.trial_id, t.candidate_id, t.fidelity, c.payload
                FROM swarm_trials t
                JOIN swarm_candidates c USING (campaign_id, candidate_id)
                WHERE t.campaign_id = ? AND t.trial_id = ?
                """,
                (resolved_id, selected_trial_id),
            ).fetchone()
            if sel_row is not None:
                sel_candidate = _decode_candidate(sel_row["payload"])
                score: float | None = None
                replicates = 1
                if ranking_raw:
                    parsed_ranking = json.loads(ranking_raw)
                    score = parsed_ranking[0]
                    replicates = int(parsed_ranking[1])
                if score is None:
                    for item in ranked:
                        if (
                            item.result.attempt.trial.candidate.candidate_id
                            == sel_candidate.candidate_id
                        ):
                            score = item.score
                            replicates = item.replicates
                            break
                selected_entry = {
                    "candidate_id": sel_candidate.candidate_id,
                    "candidate_alias": aliases[sel_candidate.candidate_id],
                    "trial_id": str(sel_row["trial_id"]),
                    "score": score,
                    "replicates": replicates,
                    "operator": sel_candidate.operator,
                    "fidelity": float(sel_row["fidelity"]),
                    "has_diff": bool(sel_candidate.diff and sel_candidate.diff.strip()),
                }

    op_counts: dict[str, dict[str, int]] = {}
    for result in results:
        op_name = result.attempt.trial.candidate.operator
        bucket = op_counts.setdefault(op_name, {"ok": 0, "failed": 0, "lost": 0, "total": 0})
        if result.status in ("ok", "failed", "lost"):
            bucket[result.status] += 1
        bucket["total"] += 1

    ordered_operators = dict(
        sorted(op_counts.items(), key=lambda item: (-item[1]["ok"], -item[1]["total"], item[0]))
    )

    selected_candidate_id = selected_entry["candidate_id"] if selected_entry is not None else None
    leaderboard: list[dict[str, Any]] = []
    for index, item in enumerate(ranked[:_LEADERBOARD_LIMIT], start=1):
        trial = item.result.attempt.trial
        candidate = trial.candidate
        leaderboard.append(
            {
                "rank": index,
                "candidate_id": candidate.candidate_id,
                "candidate_alias": aliases[candidate.candidate_id],
                "trial_id": trial.trial_id,
                "score": item.score,
                "replicates": item.replicates,
                "operator": candidate.operator,
                "fidelity": trial.fidelity,
                "has_diff": bool(candidate.diff and candidate.diff.strip()),
                "selected": candidate.candidate_id == selected_candidate_id,
            }
        )

    best_entry = selected_entry
    if best_entry is None and leaderboard:
        top = leaderboard[0]
        best_entry = {
            "candidate_id": top["candidate_id"],
            "trial_id": top["trial_id"],
            "score": top["score"],
            "replicates": top["replicates"],
            "operator": top["operator"],
            "fidelity": top["fidelity"],
            "has_diff": top["has_diff"],
            "candidate_alias": top["candidate_alias"],
        }

    return {
        "campaign_id": resolved_id,
        "metric": spec.metric,
        "direction": spec.direction,
        "max_trials": spec.max_trials,
        "counts": {
            "trials": total_trials,
            "ok": status_counts["ok"],
            "failed": status_counts["failed"],
            "lost": status_counts["lost"],
            "queued": status_counts["queued"],
            "running": status_counts["running"],
            "attempts": attempt_count,
        },
        "selected": selected_entry,
        "best": best_entry,
        "operators": ordered_operators,
        "leaderboard": leaderboard,
        "proposer_usage": proposer_usage,
        "search_memory": memory,
        "verifier_rejections": rejections,
    }


def render_status(data: dict[str, Any]) -> str:
    """Render a campaign status dictionary into a readable terminal summary."""
    counts = data["counts"]
    lines = [
        f"Campaign: {data['campaign_id']}",
        f"Metric:   {data['metric']} ({data['direction']})",
        (
            f"Progress: {counts['trials']}/{data['max_trials'] or 'uncapped'} trials "
            f"(ok={counts['ok']}, failed={counts['failed']}, lost={counts['lost']}, "
            f"queued={counts['queued']}, running={counts['running']})"
        ),
    ]

    rejections = data.get("verifier_rejections")
    if isinstance(rejections, dict):
        lines.append(
            f"Verifier: {rejections['total']} rejected "
            f"(static={rejections['static']}, audit={rejections['audit']})"
        )
    memory = data.get("search_memory")
    if isinstance(memory, dict):
        lines.append(
            f"Memory: {memory['rounds']} refreshes, "
            f"{memory['observations_since_refresh']} observations since refresh"
        )
        program = memory.get("program")
        if program:
            lines.append(
                f"  Program: v{program['version']} / {program['versions']} versions, "
                f"{program['rollbacks']} rollbacks"
                + (" (pending evaluation)" if program["pending_evaluation"] else "")
            )
        for category, items in (memory.get("scratchpad") or {}).items():
            if items:
                lines.append(f"  {category.replace('_', ' ')}: {'; '.join(items)}")

    proposer_usage = data.get("proposer_usage")
    if isinstance(proposer_usage, dict) and int(proposer_usage.get("requests", 0)) > 0:
        reqs = int(proposer_usage["requests"])
        in_tok = int(proposer_usage.get("input_tokens", 0))
        out_tok = int(proposer_usage.get("output_tokens", 0))
        cost = float(proposer_usage.get("cost", 0.0))
        lines.append(
            f"Proposer: {reqs} reqs, {in_tok} in / {out_tok} out tokens ({_format_cost(cost)})"
        )

    best = data.get("selected") or data.get("best")
    label = "Selected" if data.get("selected") is not None else "Best"
    if best is not None:
        score_text = _format_score(best["score"]) if best.get("score") is not None else "n/a"
        name = best.get("candidate_alias", best["candidate_id"])
        lines.append(f"{label}: {name}  score={score_text}  op={best['operator']}")
    else:
        lines.append(f"{label}: none")

    operators: dict[str, dict[str, int]] = data.get("operators", {})
    if operators:
        lines.append("")
        lines.append("Operators:")
        width = max(len(name) for name in operators)
        for name, stats in operators.items():
            lines.append(
                f"  {name:<{width}}  ok={stats['ok']}  "
                f"failed={stats['failed']}  lost={stats['lost']}"
            )

    leaderboard: list[dict[str, Any]] = data.get("leaderboard", [])
    if leaderboard:
        lines.append("")
        lines.append("Top candidates:")
        names = [str(row.get("candidate_alias", row["candidate_id"])) for row in leaderboard]
        id_width = max(len("candidate"), *(len(name) for name in names))
        score_strings = [_format_score(row["score"]) for row in leaderboard]
        score_width = max(len("score"), *(len(s) for s in score_strings))
        header = (
            f"  {'#':>2}  {'candidate':<{id_width}}  "
            f"{'score':>{score_width}}  {'reps':>4}  operator"
        )
        lines.append(header)
        for row, score_str, name in zip(leaderboard, score_strings, names, strict=True):
            marker = " ★" if row.get("selected") else ""
            lines.append(
                f"  {row['rank']:>2}  {name:<{id_width}}  "
                f"{score_str:>{score_width}}  {row['replicates']:>4}  {row['operator']}{marker}"
            )
    else:
        lines.append("")
        lines.append("Top candidates: none yet")

    return "\n".join(lines)


def _write_utf8(target: TextIO, text: str) -> None:
    buffer = getattr(target, "buffer", None)
    if buffer is None:
        target.write(text)
    else:
        target.flush()
        buffer.write(text.encode("utf-8"))
        buffer.flush()
    target.flush()


def _watch_signature(data: dict[str, Any], revision: int) -> tuple[Any, ...]:
    counts = data["counts"]
    selected = data.get("selected")
    leaderboard = data.get("leaderboard", [])
    proposer_usage = data.get("proposer_usage")
    usage_sig = (
        (
            int(proposer_usage.get("requests", 0)),
            int(proposer_usage.get("input_tokens", 0)),
            int(proposer_usage.get("output_tokens", 0)),
            float(proposer_usage.get("cost", 0.0)),
        )
        if isinstance(proposer_usage, dict)
        else None
    )
    return (
        revision,
        tuple((key, counts[key]) for key in sorted(counts)),
        (selected["candidate_id"], selected.get("score")) if selected is not None else None,
        tuple((row["candidate_id"], row["score"], row["replicates"]) for row in leaderboard),
        usage_sig,
        json.dumps(data.get("search_memory"), sort_keys=True),
        json.dumps(data.get("verifier_rejections"), sort_keys=True),
    )


def _local_watch_state(
    database: Path, campaign_id: str | None
) -> tuple[dict[str, Any], tuple[Any, ...]]:
    data = campaign_status(database, campaign_id)
    with _read(database) as db:
        row = db.execute(
            "SELECT COALESCE(MAX(id), 0) FROM swarm_events WHERE campaign_id=?",
            (data["campaign_id"],),
        ).fetchone()
        revision = int(row[0]) if row is not None else 0
    return data, _watch_signature(data, revision)


def _resolve_client_campaign_id(client: ResearchClient, campaign_id: str | None) -> str:
    if campaign_id is not None:
        return campaign_id
    ids: list[str] = []
    cursor: str | None = None
    while True:
        page = client.campaigns(cursor=cursor, limit=100)
        for item in page.get("items", []):
            ids.append(str(item["id"]))
        cursor = page.get("next_cursor")
        if not cursor:
            break
    if not ids:
        raise ValueError("No campaigns found")
    if len(ids) == 1:
        return ids[0]
    available = ", ".join(ids)
    raise ValueError(f"Multiple campaigns found; specify one of: {available}")


def _client_watch_state(
    client: ResearchClient, campaign_id: str | None
) -> tuple[dict[str, Any], tuple[Any, ...]]:
    resolved_id = _resolve_client_campaign_id(client, campaign_id)
    snapshot = client.snapshot(resolved_id)
    trials_payload = client.trials(resolved_id)
    trials_list: list[dict[str, Any]] = list(trials_payload.get("trials", []))

    objective = snapshot["research"]["objective"]["primary_metric"]
    metric_name = str(objective["name"])
    direction = str(objective["direction"])
    meter = snapshot["meter"]

    status_counts: dict[str, int] = {
        "ok": 0,
        "failed": 0,
        "lost": 0,
        "queued": 0,
        "running": 0,
    }
    op_counts: dict[str, dict[str, int]] = {}
    scored_by_candidate: dict[str, list[dict[str, Any]]] = {}
    trial_by_id: dict[str, dict[str, Any]] = {}

    for item in trials_list:
        trial_by_id[str(item["trial_id"])] = item
        status_name = str(item.get("status", ""))
        if status_name in status_counts:
            status_counts[status_name] += 1
        candidate_info = item.get("candidate") or {}
        op_name = str(candidate_info.get("operator") or "unknown")
        obs_status = item.get("observed_status") or (
            status_name if status_name in ("ok", "failed", "lost") else None
        )
        if obs_status in ("ok", "failed", "lost"):
            bucket = op_counts.setdefault(op_name, {"ok": 0, "failed": 0, "lost": 0, "total": 0})
            bucket[obs_status] += 1
            bucket["total"] += 1
        raw_score = item.get("score")
        if (
            obs_status == "ok"
            and isinstance(raw_score, (int, float))
            and not isinstance(raw_score, bool)
            and math.isfinite(raw_score)
        ):
            scored_by_candidate.setdefault(str(item["candidate_id"]), []).append(item)

    ordered_operators = dict(
        sorted(op_counts.items(), key=lambda item: (-item[1]["ok"], -item[1]["total"], item[0]))
    )

    selected_entry: dict[str, Any] | None = None
    rec_sel = snapshot.get("recorded_selection")
    if isinstance(rec_sel, dict):
        sel_tid = str(rec_sel["trial_id"])
        sel_cid = str(rec_sel["candidate_id"])
        trial_info = trial_by_id.get(sel_tid)
        cand_info = (trial_info.get("candidate") or {}) if trial_info else {}
        raw_diff = cand_info.get("diff")
        selected_entry = {
            "candidate_id": sel_cid,
            "candidate_alias": rec_sel.get("candidate_alias", sel_cid),
            "trial_id": sel_tid,
            "score": rec_sel.get("score"),
            "replicates": int(rec_sel.get("replicates") or 1),
            "operator": str(cand_info.get("operator") or "unknown"),
            "fidelity": (
                float(trial_info["fidelity"])
                if trial_info and trial_info.get("fidelity") is not None
                else 1.0
            ),
            "has_diff": bool(isinstance(raw_diff, str) and raw_diff.strip()),
        }

    ranked_rows: list[dict[str, Any]] = []
    for cid, items in scored_by_candidate.items():
        scores = [float(entry["score"]) for entry in items]
        mean_score = sum(scores) / len(scores)
        latest = items[-1]
        cand_info = latest.get("candidate") or {}
        raw_diff = cand_info.get("diff")
        ranked_rows.append(
            {
                "candidate_id": cid,
                "candidate_alias": latest.get("candidate_alias", cid),
                "trial_id": str(latest["trial_id"]),
                "score": mean_score,
                "replicates": len(items),
                "operator": str(cand_info.get("operator") or "unknown"),
                "fidelity": (
                    float(latest["fidelity"]) if latest.get("fidelity") is not None else 1.0
                ),
                "has_diff": bool(isinstance(raw_diff, str) and raw_diff.strip()),
            }
        )

    if direction == "minimize":
        ranked_rows.sort(key=lambda row: (row["score"], row["candidate_id"]))
    else:
        ranked_rows.sort(key=lambda row: (-row["score"], row["candidate_id"]))

    selected_candidate_id = selected_entry["candidate_id"] if selected_entry is not None else None
    leaderboard: list[dict[str, Any]] = []
    for index, row in enumerate(ranked_rows[:_LEADERBOARD_LIMIT], start=1):
        leaderboard.append(
            {
                "rank": index,
                **row,
                "selected": row["candidate_id"] == selected_candidate_id,
            }
        )

    best_entry = selected_entry
    if best_entry is None and leaderboard:
        top = leaderboard[0]
        best_entry = {
            "candidate_id": top["candidate_id"],
            "trial_id": top["trial_id"],
            "score": top["score"],
            "replicates": top["replicates"],
            "operator": top["operator"],
            "fidelity": top["fidelity"],
            "has_diff": top["has_diff"],
            "candidate_alias": top["candidate_alias"],
        }

    raw_proposer = snapshot.get("proposer_usage")
    if not isinstance(raw_proposer, dict):
        raw_proposer = meter.get("proposer_usage")
    proposer_usage: dict[str, int | float] = (
        {
            "requests": int(raw_proposer.get("requests", 0)),
            "input_tokens": int(raw_proposer.get("input_tokens", 0)),
            "output_tokens": int(raw_proposer.get("output_tokens", 0)),
            "cost": float(raw_proposer.get("cost", 0.0)),
        }
        if isinstance(raw_proposer, dict)
        else {"requests": 0, "input_tokens": 0, "output_tokens": 0, "cost": 0.0}
    )
    data: dict[str, Any] = {
        "campaign_id": resolved_id,
        "metric": metric_name,
        "direction": direction,
        "max_trials": int(meter["max_trials"]) if meter["max_trials"] is not None else None,
        "counts": {
            "trials": len(trials_list),
            "ok": status_counts["ok"],
            "failed": status_counts["failed"],
            "lost": status_counts["lost"],
            "queued": status_counts["queued"],
            "running": status_counts["running"],
            "attempts": int(meter["attempts"]),
        },
        "selected": selected_entry,
        "best": best_entry,
        "operators": ordered_operators,
        "leaderboard": leaderboard,
        "proposer_usage": proposer_usage,
    }
    for field in ("search_memory", "verifier_rejections"):
        if field in snapshot:
            data[field] = snapshot[field]
    raw_rev = snapshot.get("campaign_revision")
    revision = int(raw_rev) if isinstance(raw_rev, int) else 0
    return data, _watch_signature(data, revision)


def watch_campaign(
    database: Path | None,
    campaign_id: str | None,
    *,
    client: ResearchClient | None = None,
    interval: float = 1.0,
    once: bool = False,
    stream: TextIO | None = None,
) -> dict[str, Any]:
    """Poll and render compact campaign status snapshots until interrupted or once=True."""
    if isinstance(interval, bool) or not math.isfinite(interval) or interval <= 0:
        raise ValueError("--interval must be a positive finite number")
    if client is None and database is None:
        raise ValueError("Provide either a local database or a ResearchClient")

    target = stream if stream is not None else sys.stdout
    is_tty = bool(getattr(target, "isatty", lambda: False)())

    def _fetch(target_campaign: str | None) -> tuple[dict[str, Any], tuple[Any, ...]]:
        if client is not None:
            return _client_watch_state(client, target_campaign)
        assert database is not None
        return _local_watch_state(database, target_campaign)

    def _render_frame(snapshot_data: dict[str, Any], *, first: bool) -> str:
        body = render_status(snapshot_data) + "\n"
        if is_tty:
            return ("" if first else "\x1b[2J\x1b[H") + body
        return ("" if first else "\n") + body

    data, last_sig = _fetch(campaign_id)
    resolved_id = str(data["campaign_id"])
    _write_utf8(target, _render_frame(data, first=True))
    if once:
        return data

    try:
        while True:
            time.sleep(interval)
            next_data, next_sig = _fetch(resolved_id)
            if next_sig != last_sig:
                data = next_data
                last_sig = next_sig
                _write_utf8(target, _render_frame(data, first=False))
    except KeyboardInterrupt:
        return data
