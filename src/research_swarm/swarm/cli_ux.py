"""Ergonomic CLI helpers for live progress, status, diff, apply, submit and overrides."""

from __future__ import annotations

import copy
import json
import math
import os
import re
import shlex
import sqlite3
import sys
import tempfile
import time
from collections.abc import Callable
from contextlib import suppress
from dataclasses import replace
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any, Literal, TextIO

import yaml
from pydantic import TypeAdapter

from research_swarm.api.campaign import CandidateSubmission, submit_candidate
from research_swarm.swarm import command as swarm_command
from research_swarm.swarm.canonical import strict_json_loads
from research_swarm.swarm.db import read_proposer_usage
from research_swarm.swarm.interfaces import Attempt, CampaignSpec, Candidate, Result, Trial
from research_swarm.swarm.operators.llm import (
    _HUNK_HEADER,
    _apply_unified_diff,
    _parse_diff_header_path,
    _validate_relative_path,
)
from research_swarm.swarm.population import Population, Ranked
from research_swarm.swarm.report import _read
from research_swarm.swarm.spec import load_spec

if TYPE_CHECKING:
    from research_swarm.client import ResearchClient

TemplateName = Literal["code", "script", "params"]

_MAX_ERROR_CHARS = 80
_LEADERBOARD_LIMIT = 5
_VALID_TEMPLATES: tuple[TemplateName, ...] = ("code", "script", "params")
_VALID_DIRECTIONS: tuple[Literal["maximize", "minimize"], ...] = ("maximize", "minimize")
_VALID_PROVIDERS: tuple[str, ...] = ("ollama", "openai", "anthropic", "agent")
_DEFAULT_MODELS: dict[str, str] = {
    "openai": "gpt-5-mini",
    "anthropic": "claude-sonnet-4-5",
    "ollama": "qwen2.5-coder:14b",
}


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
    max_trials: int,
    *,
    metric: str | None = None,
) -> str:
    """Format one crisp stderr progress line for a completed attempt."""
    candidate = result.attempt.trial.candidate
    status_label = "fail" if result.status == "failed" else result.status
    parts: list[str] = [f"[{completed}/{max_trials}] {status_label:<4}"]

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
) -> Callable[[Result, Ranked | None, int, int], None] | None:
    """Return a stderr progress callback, or None when quiet mode is enabled."""
    if quiet:
        return None
    target = stream if stream is not None else sys.stderr

    def _emit(result: Result, incumbent: Ranked | None, completed: int, max_trials: int) -> None:
        line = format_trial_progress(result, incumbent, completed, max_trials, metric=metric) + "\n"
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
    }


def render_status(data: dict[str, Any]) -> str:
    """Render a campaign status dictionary into a readable terminal summary."""
    counts = data["counts"]
    lines = [
        f"Campaign: {data['campaign_id']}",
        f"Metric:   {data['metric']} ({data['direction']})",
        (
            f"Progress: {counts['trials']}/{data['max_trials']} trials "
            f"(ok={counts['ok']}, failed={counts['failed']}, lost={counts['lost']}, "
            f"queued={counts['queued']}, running={counts['running']})"
        ),
    ]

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
        lines.append(f"{label}: {best['candidate_id']}  score={score_text}  op={best['operator']}")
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
        id_width = max(len("candidate"), *(len(str(row["candidate_id"])) for row in leaderboard))
        score_strings = [_format_score(row["score"]) for row in leaderboard]
        score_width = max(len("score"), *(len(s) for s in score_strings))
        header = (
            f"  {'#':>2}  {'candidate':<{id_width}}  "
            f"{'score':>{score_width}}  {'reps':>4}  operator"
        )
        lines.append(header)
        for row, score_str in zip(leaderboard, score_strings, strict=True):
            marker = " ★" if row.get("selected") else ""
            lines.append(
                f"  {row['rank']:>2}  {row['candidate_id']:<{id_width}}  "
                f"{score_str:>{score_width}}  {row['replicates']:>4}  {row['operator']}{marker}"
            )
    else:
        lines.append("")
        lines.append("Top candidates: none yet")

    return "\n".join(lines)


def candidate_diff(
    database: Path,
    campaign_id: str | None = None,
    candidate_id: str | None = None,
) -> tuple[str, str, str]:
    """Return (campaign_id, candidate_id, diff_text) for the selected or specified candidate."""
    _ensure_database_exists(database)
    with _read(database) as db:
        resolved_campaign = _resolve_campaign_id(db, campaign_id)
        camp_row = db.execute(
            "SELECT spec, selected_trial_id FROM swarm_campaigns WHERE campaign_id=?",
            (resolved_campaign,),
        ).fetchone()
        assert camp_row is not None

        resolved_candidate = candidate_id
        if resolved_candidate is None:
            selected_trial_id: str | None = camp_row["selected_trial_id"]
            if selected_trial_id is not None:
                trial_row = db.execute(
                    "SELECT candidate_id FROM swarm_trials WHERE campaign_id=? AND trial_id=?",
                    (resolved_campaign, selected_trial_id),
                ).fetchone()
                if trial_row is not None:
                    resolved_candidate = str(trial_row["candidate_id"])
            if resolved_candidate is None:
                spec = _load_saved_spec(camp_row["spec"])
                results = _load_results(db, resolved_campaign)
                ranked = _ranked_population(spec, results)
                if ranked:
                    resolved_candidate = ranked[0].result.attempt.trial.candidate.candidate_id
            if resolved_candidate is None:
                raise ValueError(
                    f"No selected or scored candidate found in campaign {resolved_campaign!r}"
                )

        cand_row = db.execute(
            "SELECT payload FROM swarm_candidates WHERE campaign_id=? AND candidate_id=?",
            (resolved_campaign, resolved_candidate),
        ).fetchone()
        if cand_row is None:
            raise ValueError(
                f"Unknown candidate {resolved_candidate!r} in campaign {resolved_campaign!r}"
            )
        candidate = _decode_candidate(cand_row["payload"])
        if not candidate.diff or not candidate.diff.strip():
            raise ValueError(
                f"Candidate {resolved_candidate!r} in campaign {resolved_campaign!r} "
                "has no unified diff"
            )
        return resolved_campaign, resolved_candidate, candidate.diff


def _extract_diff_paths(diff_text: str) -> list[str]:
    """Parse and validate every target file path referenced by a unified diff."""
    lines = diff_text.splitlines(keepends=True)
    idx = 0
    paths: list[str] = []
    seen: set[str] = set()
    while idx < len(lines):
        if lines[idx].startswith(("diff --git ", "index ", "old mode ", "new mode ")):
            idx += 1
            continue
        from_path = _parse_diff_header_path(lines[idx], "--- ", "a/")
        idx += 1
        if idx >= len(lines):
            raise ValueError("truncated unified diff header")
        to_path = _parse_diff_header_path(lines[idx], "+++ ", "b/")
        idx += 1
        if from_path != to_path:
            raise ValueError("unified diff file rename is not supported")
        normalized = _validate_relative_path(from_path)
        if normalized != from_path:
            raise ValueError(f"expected a canonical relative source path, got {from_path!r}")
        if from_path not in seen:
            seen.add(from_path)
            paths.append(from_path)

        saw_hunk = False
        while idx < len(lines) and lines[idx].startswith("@@ "):
            match = _HUNK_HEADER.match(lines[idx])
            if match is None:
                raise ValueError("malformed unified diff hunk header")
            old_count = int(match.group(2)) if match.group(2) is not None else 1
            new_count = int(match.group(4)) if match.group(4) is not None else 1
            idx += 1
            saw_hunk = True
            seen_old = 0
            seen_new = 0
            while seen_old < old_count or seen_new < new_count:
                if idx >= len(lines):
                    raise ValueError("truncated unified diff hunk")
                raw_line = lines[idx]
                idx += 1
                if raw_line.startswith("\\ No newline at end of file"):
                    continue
                if not raw_line or raw_line[0] not in (" ", "-", "+"):
                    raise ValueError("invalid line prefix in unified diff hunk")
                tag = raw_line[0]
                if tag in (" ", "-"):
                    seen_old += 1
                if tag in (" ", "+"):
                    seen_new += 1
            if idx < len(lines) and lines[idx].startswith("\\ No newline at end of file"):
                idx += 1
        if not saw_hunk:
            raise ValueError("unified diff file section contained no hunks")
    if not paths:
        raise ValueError("unified diff contained no file patches")
    return paths


def _atomic_write_text(path: Path, content: str) -> None:
    mode = path.stat().st_mode & 0o777
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp_path, mode)
        os.replace(tmp_path, path)
    except BaseException:
        with suppress(OSError):
            tmp_path.unlink()
        raise


def apply_candidate_diff(
    database: Path,
    *,
    campaign_id: str | None = None,
    candidate_id: str | None = None,
    directory: Path = Path("."),
    dry_run: bool = False,
) -> dict[str, Any]:
    """Safely apply a candidate's unified diff to files under directory."""
    resolved_campaign, resolved_candidate, diff_text = candidate_diff(
        database, campaign_id, candidate_id
    )
    root = directory.expanduser().resolve()
    if not root.is_dir():
        raise ValueError(f"Target directory does not exist: {directory}")

    target_paths = _extract_diff_paths(diff_text)
    base_files: dict[str, str] = {}
    resolved_targets: dict[str, Path] = {}
    for rel_path in target_paths:
        raw_target = root / PurePosixPath(rel_path)
        if raw_target.is_symlink():
            raise ValueError(f"Refusing to patch symlink target {rel_path!r}")
        resolved = raw_target.resolve()
        if not resolved.is_relative_to(root):
            raise ValueError(f"Target path {rel_path!r} escapes {directory}")
        if not resolved.is_file():
            raise ValueError(f"Target file {rel_path!r} does not exist inside {directory}")
        base_files[rel_path] = resolved.read_text(encoding="utf-8")
        resolved_targets[rel_path] = resolved

    updated_files = _apply_unified_diff(base_files, diff_text)

    if not dry_run:
        for rel_path in target_paths:
            _atomic_write_text(resolved_targets[rel_path], updated_files[rel_path])

    return {
        "campaign_id": resolved_campaign,
        "candidate_id": resolved_candidate,
        "files": list(target_paths),
        "dry_run": dry_run,
        "applied": not dry_run,
    }


def submit_cli_candidate(
    database: Path,
    campaign_id: str,
    *,
    candidate_id: str,
    params_json: str | None = None,
    diff_file: Path | None = None,
    text_file: Path | None = None,
    operator: str = "cli",
    family: str = "default",
    seed: int | None = None,
    fidelity: float | None = None,
) -> dict[str, Any]:
    """Submit a candidate from CLI arguments into a local campaign SQLite queue."""
    _ensure_database_exists(database)
    params: dict[str, Any] = {}
    if params_json is not None:
        parsed = strict_json_loads(params_json)
        if not isinstance(parsed, dict):
            raise ValueError("--params must be a JSON object")
        params = dict(parsed)
    diff_text = diff_file.read_text(encoding="utf-8") if diff_file is not None else None
    text_body = text_file.read_text(encoding="utf-8") if text_file is not None else None
    submission = CandidateSubmission(
        candidate_id=candidate_id,
        params=params,
        operator=operator,
        family=family,
        text=text_body,
        diff=diff_text,
        seed=seed,
        fidelity=fidelity,
    )
    return submit_candidate(database, campaign_id, submission)


def apply_spec_overrides(
    spec: CampaignSpec,
    *,
    workers: int | None = None,
    trials: int | None = None,
    provider: str | None = None,
    model: str | None = None,
    warm: bool = False,
) -> CampaignSpec:
    """Return a copy of spec with CLI overrides applied without mutating YAML."""
    max_workers = spec.max_workers
    if workers is not None:
        if workers < 1:
            raise ValueError("--workers must be a positive integer")
        max_workers = workers
    max_trials = spec.max_trials
    if trials is not None:
        if trials < 1:
            raise ValueError("--trials must be a positive integer")
        max_trials = trials

    options = copy.deepcopy(spec.options)
    if (
        workers is not None
        and isinstance(options.get("backend"), dict)
        and "slots" in options["backend"]
    ):
        options["backend"]["slots"] = max_workers
    if warm:
        backend_opts = dict(options.get("backend", {}))
        backend_opts["warm"] = True
        options["backend"] = backend_opts
    if provider is not None or model is not None:
        search_opts = dict(options.get("search", {}))
        if provider is not None:
            search_opts["provider"] = provider
        if model is not None:
            search_opts["model"] = model
        options["search"] = search_opts

    return replace(spec, max_workers=max_workers, max_trials=max_trials, options=options)


def run_spec_overrides(
    path: Path,
    database: Path,
    *,
    retry_exhausted: bool = False,
    workers: int | None = None,
    trials: int | None = None,
    provider: str | None = None,
    model: str | None = None,
    warm: bool = False,
    quiet: bool = False,
) -> tuple[dict[str, Any], int]:
    """Run a YAML campaign with optional in-memory CLI overrides."""
    has_overrides = any(
        (
            workers is not None,
            trials is not None,
            provider is not None,
            model is not None,
            warm,
        )
    )
    on_result = None if quiet else make_progress_printer()
    if not has_overrides:
        return swarm_command.run_campaign(
            path, database, retry_exhausted=retry_exhausted, on_result=on_result
        )
    spec = apply_spec_overrides(
        load_spec(path),
        workers=workers,
        trials=trials,
        provider=provider,
        model=model,
        warm=warm,
    )
    return swarm_command.run_spec(
        spec, database, retry_exhausted=retry_exhausted, on_result=on_result
    )


def scaffold_campaign_yaml(
    *,
    template: Literal["code", "script", "params"] = "code",
    campaign_id: str | None = None,
    target: str | None = None,
    command: str | None = None,
    metric: str | None = None,
    direction: Literal["maximize", "minimize"] = "maximize",
    provider: str = "openai",
    model: str | None = None,
    metric_regex: str | None = None,
) -> str:
    """Generate a clean, runnable campaign YAML for code, script, or params templates."""
    if template not in _VALID_TEMPLATES:
        raise ValueError(
            f"Unknown template {template!r}; choose from: {', '.join(_VALID_TEMPLATES)}"
        )
    if direction not in _VALID_DIRECTIONS:
        raise ValueError(
            f"Unknown direction {direction!r}; choose from: {', '.join(_VALID_DIRECTIONS)}"
        )

    resolved_id = (campaign_id if campaign_id is not None else f"{template}-opt").strip()
    if not resolved_id:
        raise ValueError("campaign_id must not be blank")

    resolved_metric = (metric if metric is not None else "score").strip()
    if not resolved_metric:
        raise ValueError("metric must not be blank")

    resolved_regex: str | None
    if metric_regex is not None:
        if not metric_regex:
            raise ValueError("metric_regex must be a non-empty regular expression")
        try:
            re.compile(metric_regex, re.MULTILINE)
        except re.error as exc:
            raise ValueError(f"Invalid metric_regex {metric_regex!r}: {exc}") from exc
        resolved_regex = metric_regex
    elif template in ("code", "script"):
        resolved_regex = rf"{re.escape(resolved_metric)}:\s*([0-9eE.+-]+)"
    else:
        resolved_regex = None

    default_target = {"code": "app.py", "script": "train.py", "params": "eval.py"}[template]
    resolved_target = (target if target is not None else default_target).strip()
    if not resolved_target:
        raise ValueError("target must not be blank")

    if command is not None:
        resolved_command = shlex.split(command)
        if not resolved_command:
            raise ValueError("command must not be empty")
    elif template == "code":
        resolved_command = ["python", "eval.py"]
    else:
        resolved_command = ["python", resolved_target]

    data: dict[str, Any] = {
        "campaign_id": resolved_id,
        "metric": resolved_metric,
        "direction": direction,
        "command": resolved_command,
    }

    if template == "code":
        if provider not in _VALID_PROVIDERS:
            raise ValueError(
                f"Unknown provider {provider!r}; choose from: {', '.join(_VALID_PROVIDERS)}"
            )
        data["apply_diff"] = True
        data["metric_regex"] = resolved_regex
        data["max_trials"] = 20
        data["max_workers"] = 2
        search_cfg: dict[str, Any] = {"provider": provider}
        if provider == "agent":
            if model is not None:
                cleaned_model = model.strip()
                if not cleaned_model:
                    raise ValueError("model must not be blank")
                search_cfg["model"] = cleaned_model
            search_cfg["agent_command"] = ["claude", "-p", "--output-format", "text"]
        else:
            resolved_model = model.strip() if model is not None else _DEFAULT_MODELS[provider]
            if not resolved_model:
                raise ValueError("model must not be blank")
            search_cfg["model"] = resolved_model
        search_cfg["paths"] = [resolved_target]
        verb = "Maximize" if direction == "maximize" else "Minimize"
        search_cfg["objective"] = f"{verb} {resolved_metric} by improving {resolved_target}."
        data["search"] = search_cfg
    elif template == "script":
        data["metric_regex"] = resolved_regex
        data["proposer"] = "queue"
        data["max_trials"] = 20
        data["max_workers"] = 1
    else:
        if resolved_regex is not None:
            data["metric_regex"] = resolved_regex
        data["max_trials"] = 20
        data["max_workers"] = 2
        data["search_space"] = {
            "lr": [0.001, 0.003, 0.01, 0.03],
            "batch_size": [16, 32, 64],
            "dropout": [0.0, 0.1, 0.2],
        }
        data["search"] = {"operators": ["param-mutate", "crossover"]}

    return yaml.safe_dump(data, sort_keys=False)


def write_scaffold_campaign(
    output: Path,
    *,
    template: Literal["code", "script", "params"] = "code",
    campaign_id: str | None = None,
    target: str | None = None,
    command: str | None = None,
    metric: str | None = None,
    direction: Literal["maximize", "minimize"] = "maximize",
    provider: str = "openai",
    model: str | None = None,
    metric_regex: str | None = None,
    force: bool = False,
) -> dict[str, str]:
    """Scaffold and write a campaign YAML file, refusing to overwrite without force."""
    default_id = output.stem.strip()
    resolved_id = campaign_id if campaign_id is not None else (default_id or f"{template}-opt")
    content = scaffold_campaign_yaml(
        template=template,
        campaign_id=resolved_id,
        target=target,
        command=command,
        metric=metric,
        direction=direction,
        provider=provider,
        model=model,
        metric_regex=metric_regex,
    )
    if output.exists() and not force:
        raise ValueError(
            f"Refusing to overwrite existing file: {output} (pass --force to overwrite)"
        )
    output.parent.mkdir(parents=True, exist_ok=True)
    if force:
        output.write_text(content, encoding="utf-8", newline="\n")
    else:
        try:
            with output.open("x", encoding="utf-8", newline="\n") as handle:
                handle.write(content)
        except FileExistsError as exc:
            raise ValueError(
                f"Refusing to overwrite existing file: {output} (pass --force to overwrite)"
            ) from exc
    return {
        "path": str(output),
        "template": template,
        "campaign_id": resolved_id.strip(),
    }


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
        "max_trials": int(meter["max_trials"]),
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
