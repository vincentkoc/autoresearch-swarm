"""Inspect, apply, and submit candidate unified diffs from the CLI."""

from __future__ import annotations

import os
import tempfile
from contextlib import suppress
from pathlib import Path, PurePosixPath
from typing import Any

from research_swarm.api.campaign import CandidateSubmission, submit_candidate
from research_swarm.swarm.canonical import strict_json_loads
from research_swarm.swarm.cli_status import (
    _decode_candidate,
    _ensure_database_exists,
    _load_results,
    _load_saved_spec,
    _ranked_population,
    _resolve_campaign_id,
)
from research_swarm.swarm.diff import (
    apply_unified_diff as _apply_unified_diff,
)
from research_swarm.swarm.diff import (
    extract_diff_paths,
)
from research_swarm.swarm.names import resolve_candidate_id
from research_swarm.swarm.report import _read, read_candidate_aliases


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

        resolved_candidate = (
            resolve_candidate_id(candidate_id, read_candidate_aliases(db, resolved_campaign))
            if candidate_id is not None
            else None
        )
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
    return extract_diff_paths(diff_text, strict=True)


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
