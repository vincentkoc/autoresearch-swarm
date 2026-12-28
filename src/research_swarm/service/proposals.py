"""Service side of remote proposals: bounded context out, validated candidates in.

The service never calls a model for a remote runner. A worker that claims a
proposal ticket receives the context the arm's operator would see on the
coordinator: the search settings, research program, the ticket's parent recipes
and a bounded archive excerpt. It returns the candidate it produced, which is
validated here against the ticket, the editable paths and the pinned snapshot
before the store materializes it.
"""

from __future__ import annotations

import json
import math
from collections.abc import Sequence
from dataclasses import asdict
from pathlib import Path, PurePosixPath
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, StrictInt

from research_swarm.swarm.diff import (
    DiffError,
    apply_unified_diff,
    extract_diff_paths,
    validate_relative_path,
)
from research_swarm.swarm.interfaces import CampaignSpec, Candidate, Result
from research_swarm.swarm.operators.config import LlmArm, SearchOptions, search_options
from research_swarm.swarm.operators.llm import _compact_feedback
from research_swarm.swarm.remote_proposals import (
    MAX_TICKET_PARENTS,
    ProposalStore,
    is_proposal_ticket,
)

MAX_PROPOSAL_TEXT_BYTES = 1024 * 1024
MAX_PROPOSAL_PARAMS_BYTES = 64 * 1024
MAX_PROGRAM_BYTES = 64 * 1024
MAX_CONTEXT_BYTES = 4 * 1024 * 1024
ARCHIVE_RECENT = 24
ARCHIVE_TOP = 8
_CODE_OPERATORS = frozenset({"llm-code-diff", "llm-code-crossover"})


class ProposalRejected(ValueError):
    """A reported proposal does not fit the claimed ticket or the campaign."""


class ProposedCandidate(BaseModel):
    """The recipe a worker produced for its claimed ticket. ID and operator are fixed."""

    model_config = ConfigDict(extra="forbid")

    parents: tuple[str, ...] = Field(min_length=1, max_length=MAX_TICKET_PARENTS)
    family: str = Field(min_length=1, max_length=256)
    params: dict[str, Any] = Field(default_factory=dict)
    text: str | None = Field(default=None, max_length=MAX_PROPOSAL_TEXT_BYTES)
    diff: str | None = Field(default=None, max_length=MAX_PROPOSAL_TEXT_BYTES)
    source_revision: str | None = Field(default=None, max_length=128)


class ProposerUsage(BaseModel):
    model_config = ConfigDict(extra="forbid")

    requests: StrictInt = Field(default=0, ge=0)
    input_tokens: StrictInt = Field(default=0, ge=0)
    output_tokens: StrictInt = Field(default=0, ge=0)


def search_arm(spec: CampaignSpec, name: str) -> tuple[SearchOptions, LlmArm]:
    options = search_options(spec)
    for arm in options.llm_arms():
        if arm.name == name:
            return options, arm
    raise ProposalRejected(f"Campaign has no LLM arm {name!r}")


def search_settings(spec: CampaignSpec) -> dict[str, Any]:
    """The merged raw search mapping the worker validates into SearchOptions."""
    raw = spec.options.get("search")
    settings: dict[str, Any] = {**spec.search, **(raw if isinstance(raw, dict) else {})}
    settings.setdefault("space", spec.search_space)
    settings.setdefault("min_replicates", max(2, spec.min_replicates, spec.confirmation_replicates))
    copied: dict[str, Any] = json.loads(json.dumps(settings, allow_nan=False))
    return copied


def _snapshot_file(snapshot_dir: Path, rel_path: str, limit: int) -> str:
    files = (snapshot_dir / "files").resolve(strict=True)
    target = (files / PurePosixPath(validate_relative_path(rel_path))).resolve(strict=True)
    if not target.is_relative_to(files) or not target.is_file():
        raise ProposalRejected(f"Editable path {rel_path!r} is not in the pinned snapshot")
    with target.open("rb") as stream:
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise ProposalRejected(f"{rel_path!r} exceeds the {limit}-byte proposal context limit")
    return data.decode("utf-8")


def _program(options: SearchOptions, snapshot_dir: Path) -> str | None:
    if options.program_file is None:
        return None
    if Path(options.program_file).is_absolute():
        raise ProposalRejected("Remote runners need a program_file inside the workspace")
    try:
        return _snapshot_file(snapshot_dir, options.program_file, MAX_PROGRAM_BYTES)
    except (OSError, UnicodeDecodeError):
        return None


def _excerpt(text: str | None, limit: int) -> str | None:
    return None if text is None else text[-limit:]


def _archive_entry(spec: CampaignSpec, result: Result) -> dict[str, Any]:
    trial = result.attempt.trial
    value = result.metrics.get(spec.metric)
    return {
        "attempt_id": result.attempt.attempt_id,
        "trial_id": trial.trial_id,
        "number": result.attempt.number,
        "seed": trial.seed,
        "fidelity": trial.fidelity,
        "candidate": asdict(trial.candidate),
        "status": result.status,
        # Held-out and auxiliary measurements stay out of proposal context.
        "metrics": {spec.metric: value} if value is not None and math.isfinite(value) else {},
        "error": _excerpt(result.error, 1024),
        "logs": [entry[-1024:] for entry in result.logs[-2:]],
        "feedback": _compact_feedback(result.feedback) or {},
        "failure_class": result.failure_class,
    }


def archive_excerpt(spec: CampaignSpec, results: Sequence[Result]) -> list[dict[str, Any]]:
    """The best and most recent observations, in archive order."""
    usable = [
        (index, result)
        for index, result in enumerate(results)
        if not is_proposal_ticket(result.attempt.trial.candidate)
    ]
    sign = 1.0 if spec.direction == "minimize" else -1.0
    scored = sorted(
        (
            (sign * result.metrics[spec.metric], index)
            for index, result in usable
            if result.status == "ok" and math.isfinite(result.metrics.get(spec.metric, math.nan))
        ),
    )
    chosen = {index for _, index in scored[:ARCHIVE_TOP]}
    chosen.update(index for index, _ in usable[-ARCHIVE_RECENT:])
    return [_archive_entry(spec, result) for index, result in usable if index in chosen]


def proposal_context(
    spec: CampaignSpec,
    store: ProposalStore,
    ticket: Candidate,
    snapshot_dir: Path,
) -> dict[str, Any]:
    """Everything a worker needs to run the ticket's arm locally. No credentials."""
    options, arm = search_arm(spec, ticket.operator)
    found = store.candidates(spec.campaign_id, ticket.parents)
    parents = [asdict(found[cid]) for cid in ticket.parents if cid in found]
    if not parents:
        raise ProposalRejected("Proposal ticket parents are missing")
    context: dict[str, Any] = {
        "arm": arm.name,
        "operator": arm.operator,
        "ticket": ticket.candidate_id,
        "search": search_settings(spec),
        "program": _program(options, snapshot_dir),
        "parents": parents,
        "archive": archive_excerpt(spec, store.results(spec.campaign_id)),
        "proposal_timeout_seconds": spec.proposal_timeout_seconds,
        "seed": spec.seed,
    }
    while len(json.dumps(context, allow_nan=False)) > MAX_CONTEXT_BYTES and context["archive"]:
        context["archive"] = context["archive"][1:]
    return context


def materialize(
    spec: CampaignSpec,
    store: ProposalStore,
    ticket: Candidate,
    proposed: ProposedCandidate,
    snapshot_dir: Path,
    revision: str,
) -> Candidate:
    """Validate a worker's proposal for its ticket and return the candidate to store."""
    if not is_proposal_ticket(ticket):
        raise ProposalRejected("This attempt evaluates a stored candidate; it takes no proposal")
    options, arm = search_arm(spec, ticket.operator)
    if not set(proposed.parents) <= set(ticket.parents):
        raise ProposalRejected("Proposal parents must come from the claimed ticket")
    found = store.candidates(spec.campaign_id, proposed.parents)
    if len(found) != len(set(proposed.parents)) or any(
        is_proposal_ticket(parent) for parent in found.values()
    ):
        raise ProposalRejected("Proposal parents must be stored candidates")
    try:
        params_bytes = len(json.dumps(proposed.params, allow_nan=False, sort_keys=True))
    except (TypeError, ValueError) as error:
        raise ProposalRejected("Proposal params must be finite JSON") from error
    if params_bytes > MAX_PROPOSAL_PARAMS_BYTES:
        raise ProposalRejected("Proposal params exceed the size limit")
    for value in (proposed.text, proposed.diff):
        if value is not None and len(value.encode("utf-8")) > MAX_PROPOSAL_TEXT_BYTES:
            raise ProposalRejected("Proposal text or diff exceeds the size limit")
    base_revision = options.revision or revision
    if arm.operator in _CODE_OPERATORS:
        if not proposed.diff or proposed.text is not None:
            raise ProposalRejected("Code proposals carry a diff and no text")
        if proposed.source_revision != base_revision:
            raise ProposalRejected("Code proposals must build on the campaign revision")
        allowed = [validate_relative_path(p) for p in (options.paths or [options.path or ""])]
        try:
            touched = {validate_relative_path(p) for p in extract_diff_paths(proposed.diff)}
        except (DiffError, ValueError) as error:
            raise ProposalRejected(f"Malformed proposal diff: {error}") from error
        if not touched or not touched <= set(allowed):
            raise ProposalRejected(
                "Proposal diff may only change the editable path(s): " + ", ".join(allowed)
            )
        try:
            base = (
                {allowed[0]: options.source}
                if options.source is not None
                else {
                    path: _snapshot_file(snapshot_dir, path, MAX_PROPOSAL_TEXT_BYTES)
                    for path in allowed
                }
            )
            apply_unified_diff(base, proposed.diff)
        except (DiffError, OSError, UnicodeDecodeError) as error:
            raise ProposalRejected(f"Proposal diff does not apply to the snapshot: {error}") from (
                error
            )
    else:
        if proposed.diff is not None:
            raise ProposalRejected(f"{arm.operator} proposals carry no diff")
        parent_revisions = {parent.source_revision for parent in found.values()}
        if proposed.source_revision not in {None, base_revision, *parent_revisions}:
            raise ProposalRejected("Proposal source_revision is not the campaign revision")
    return Candidate(
        candidate_id=ticket.candidate_id,
        operator=ticket.operator,
        parents=proposed.parents,
        family=proposed.family,
        params=proposed.params,
        text=proposed.text,
        diff=proposed.diff,
        source_revision=proposed.source_revision,
    )
