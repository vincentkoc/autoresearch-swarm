"""Periodic meta-scratchpad distillation and co-evolving research strategy documents."""

from __future__ import annotations

import json
import math
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, ConfigDict, Field

from research_swarm.swarm.interfaces import Direction
from research_swarm.swarm.kb import (
    KBEntry,
    NegativeMemoryLedger,
    PersistentKB,
    PivotDirective,
    RooflinePivotDetector,
)

if TYPE_CHECKING:
    from research_swarm.swarm.operators.providers import Generate

_DEFAULT_MAX_PROGRAM_CHARS = 4000


def _excerpt(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    marker = "\n...[truncated]"
    return text[: max(0, limit - len(marker))] + marker


def _clean_items(items: Sequence[str], *, max_items: int, max_item_chars: int) -> list[str]:
    cleaned: list[str] = []
    seen: set[str] = set()
    for raw in items:
        text = " ".join(raw.split())
        if not text:
            continue
        if len(text) > max_item_chars:
            text = text[: max(0, max_item_chars - 3)].rstrip() + "..."
        if text in seen:
            continue
        seen.add(text)
        cleaned.append(text)
        if len(cleaned) >= max_items:
            break
    return cleaned


def _sanitize_result_rows(
    rows: Sequence[Mapping[str, Any]],
    *,
    metric: str,
    limit: int,
) -> list[dict[str, Any]]:
    sanitized: list[dict[str, Any]] = []
    for row in list(rows)[:limit]:
        entry: dict[str, Any] = {}
        for key, value in row.items():
            if key == "metrics" and isinstance(value, Mapping):
                if metric in value:
                    entry["metrics"] = {metric: value[metric]}
                else:
                    entry["metrics"] = {}
            elif key in ("selection", "confirmation"):
                continue
            else:
                entry[key] = value
        sanitized.append(entry)
    return sanitized


class Scratchpad(BaseModel):
    """Structured research memory distilled periodically across swarm trials."""

    model_config = ConfigDict(extra="forbid", strict=True)

    working_hypotheses: list[str] = Field(default_factory=list)
    confirmed_insights: list[str] = Field(default_factory=list)
    dead_ends: list[str] = Field(default_factory=list)
    next_directions: list[str] = Field(default_factory=list)
    killed_hypotheses: list[str] = Field(default_factory=list)
    pivot_directives: list[str] = Field(default_factory=list)
    prior_kb_notes: list[str] = Field(default_factory=list)

    def as_prompt_dict(
        self,
        *,
        max_items: int = 8,
        max_item_chars: int = 240,
    ) -> dict[str, list[str]]:
        """Return a cleanly bounded dictionary suitable for LLM proposer prompts."""
        payload: dict[str, list[str]] = {
            "working_hypotheses": _clean_items(
                self.working_hypotheses,
                max_items=max_items,
                max_item_chars=max_item_chars,
            ),
            "confirmed_insights": _clean_items(
                self.confirmed_insights,
                max_items=max_items,
                max_item_chars=max_item_chars,
            ),
            "dead_ends": _clean_items(
                self.dead_ends,
                max_items=max_items,
                max_item_chars=max_item_chars,
            ),
            "next_directions": _clean_items(
                self.next_directions,
                max_items=max_items,
                max_item_chars=max_item_chars,
            ),
        }
        for field_name, raw_items in (
            ("killed_hypotheses", self.killed_hypotheses),
            ("pivot_directives", self.pivot_directives),
            ("prior_kb_notes", self.prior_kb_notes),
        ):
            cleaned = _clean_items(
                raw_items,
                max_items=max_items,
                max_item_chars=max_item_chars,
            )
            if cleaned:
                payload[field_name] = cleaned
        return payload

    def with_memory(
        self,
        *,
        ledger: NegativeMemoryLedger | Sequence[str] | None = None,
        pivots: RooflinePivotDetector | Sequence[PivotDirective | str] | None = None,
        kb_notes: PersistentKB | Sequence[KBEntry | str] | None = None,
        max_items: int = 8,
        max_item_chars: int = 240,
    ) -> Scratchpad:
        """Return a copy merging deterministic ledger, pivot, and KB memory."""
        if ledger is None:
            killed = _clean_items(
                self.killed_hypotheses,
                max_items=max_items,
                max_item_chars=max_item_chars,
            )
        elif isinstance(ledger, NegativeMemoryLedger):
            killed = ledger.format_entries(
                max_items=max_items,
                max_item_chars=max_item_chars,
            )
        elif isinstance(ledger, str):
            raise TypeError("ledger must be a NegativeMemoryLedger or sequence of strings")
        else:
            killed = _clean_items(
                ledger,
                max_items=max_items,
                max_item_chars=max_item_chars,
            )

        if pivots is None:
            pivot_lines = _clean_items(
                self.pivot_directives,
                max_items=max_items,
                max_item_chars=max_item_chars,
            )
        elif isinstance(pivots, RooflinePivotDetector):
            pivot_lines = pivots.format_entries(
                max_items=max_items,
                max_item_chars=max_item_chars,
            )
        elif isinstance(pivots, str):
            raise TypeError("pivots must be a RooflinePivotDetector or sequence")
        else:
            raw_pivots = [
                item.format_line(max_chars=max_item_chars)
                if isinstance(item, PivotDirective)
                else item
                for item in pivots
            ]
            pivot_lines = _clean_items(
                raw_pivots,
                max_items=max_items,
                max_item_chars=max_item_chars,
            )

        if kb_notes is None:
            kb_lines = _clean_items(
                self.prior_kb_notes,
                max_items=max_items,
                max_item_chars=max_item_chars,
            )
        elif isinstance(kb_notes, PersistentKB):
            kb_lines = kb_notes.format_entries(
                limit=max_items,
                max_item_chars=max_item_chars,
            )
        elif isinstance(kb_notes, str):
            raise TypeError("kb_notes must be a PersistentKB or sequence")
        else:
            raw_notes = [
                item.format_line(max_chars=max_item_chars) if isinstance(item, KBEntry) else item
                for item in kb_notes
            ]
            kb_lines = _clean_items(
                raw_notes,
                max_items=max_items,
                max_item_chars=max_item_chars,
            )

        return self.model_copy(
            update={
                "killed_hypotheses": killed,
                "pivot_directives": pivot_lines,
                "prior_kb_notes": kb_lines,
            }
        )


class ProgramRevision(BaseModel):
    """Structured LLM revision of a Karpathy-style program.md strategy document."""

    model_config = ConfigDict(extra="forbid", strict=True)

    program: str = Field(min_length=1, max_length=16384)
    rationale: str = Field(min_length=1, max_length=1024)


@dataclass(frozen=True)
class ProgramVersion:
    """One recorded revision in the co-evolving strategy history."""

    version: int
    content: str
    rationale: str
    hit_rate: float | None = None


class ProgramState(BaseModel):
    """Complete strategy state, including the pending rollback decision."""

    model_config = ConfigDict(extra="forbid", strict=True)
    history: list[ProgramVersion]
    active_version: ProgramVersion | None
    best_version: ProgramVersion | None
    best_hit_rate: float | None
    pending_evaluation: bool
    rollbacks: int = Field(ge=0)


async def distill_scratchpad(
    generate: Generate,
    *,
    objective: str,
    metric: str,
    direction: Direction,
    top_results: Sequence[Mapping[str, Any]],
    recent_results: Sequence[Mapping[str, Any]],
    recent_failures: Sequence[Mapping[str, Any]],
    previous: Scratchpad | None = None,
    seed: int = 0,
) -> Scratchpad:
    """Distill top/recent results and failures into a concise structured Scratchpad."""
    prompt: dict[str, Any] = {
        "instruction": (
            "Distill the campaign's experimental evidence into a concise structured research "
            "scratchpad. Preserve validated lessons in confirmed_insights, record approaches that "
            "repeatedly failed or regressed in dead_ends, maintain active working_hypotheses, "
            "and propose high-leverage next_directions."
        ),
        "objective": objective,
        "metric": metric,
        "direction": direction,
        "previous_scratchpad": previous.as_prompt_dict() if previous is not None else None,
        "top_results": _sanitize_result_rows(top_results, metric=metric, limit=8),
        "recent_results": _sanitize_result_rows(recent_results, metric=metric, limit=12),
        "recent_failures": _sanitize_result_rows(recent_failures, metric=metric, limit=8),
    }
    raw = await generate(json.dumps(prompt), Scratchpad.model_json_schema(), seed)
    parsed = Scratchpad.model_validate_json(raw)
    if previous is not None:
        parsed = parsed.model_copy(
            update={
                "killed_hypotheses": [*previous.killed_hypotheses, *parsed.killed_hypotheses],
                "pivot_directives": [*previous.pivot_directives, *parsed.pivot_directives],
                "prior_kb_notes": [*previous.prior_kb_notes, *parsed.prior_kb_notes],
            }
        )
    return Scratchpad(**parsed.as_prompt_dict())


class ProgramEvolver:
    """Load and optionally co-evolve a research strategy prompt with hit-rate rollback."""

    def __init__(
        self,
        *,
        program_file: str | Path | None = None,
        program: str | None = None,
        evolve: bool = False,
        base_dir: str | Path | None = None,
        max_chars: int = _DEFAULT_MAX_PROGRAM_CHARS,
    ) -> None:
        if program_file is not None and program is not None:
            raise ValueError("specify either program_file or program, not both")
        if max_chars < 64:
            raise ValueError("max_chars must be at least 64")

        initial_content: str | None = None
        self.program_path: Path | None = None
        if program_file is not None:
            path = Path(program_file)
            if not path.is_absolute() and base_dir is not None:
                path = Path(base_dir) / path
            self.program_path = path
            initial_content = path.read_text(encoding="utf-8")
        elif program is not None:
            initial_content = program

        self.evolve = evolve
        self.max_chars = max_chars
        self.history: list[ProgramVersion] = []
        self.rollbacks = 0
        self._active_version: ProgramVersion | None = None
        self._best_version: ProgramVersion | None = None
        self._best_hit_rate: float | None = None
        self._pending_evaluation = False

        if initial_content is not None and initial_content.strip():
            v0 = ProgramVersion(version=0, content=initial_content.strip(), rationale="initial")
            self.history.append(v0)
            self._active_version = v0
            self._best_version = v0

    def checkpoint_state(self) -> dict[str, Any]:
        return {
            "history": [asdict(version) for version in self.history],
            "active_version": asdict(self._active_version) if self._active_version else None,
            "best_version": asdict(self._best_version) if self._best_version else None,
            "best_hit_rate": self._best_hit_rate,
            "pending_evaluation": self._pending_evaluation,
            "rollbacks": self.rollbacks,
        }

    def restore_state(self, state: dict[str, Any]) -> None:
        saved = ProgramState.model_validate_json(json.dumps(state, allow_nan=False))
        self.history = saved.history
        self._active_version = saved.active_version
        self._best_version = saved.best_version
        self._best_hit_rate = saved.best_hit_rate
        self._pending_evaluation = saved.pending_evaluation
        self.rollbacks = saved.rollbacks

    @property
    def current_program(self) -> str | None:
        return self._active_version.content if self._active_version is not None else None

    @property
    def current_version(self) -> int | None:
        return self._active_version.version if self._active_version is not None else None

    @property
    def best_version(self) -> ProgramVersion | None:
        return self._best_version

    @property
    def best_hit_rate(self) -> float | None:
        return self._best_hit_rate

    def prompt_text(self) -> str | None:
        content = self.current_program
        if not content:
            return None
        return _excerpt(content, self.max_chars)

    def _record_active_hit_rate(self, hit_rate: float) -> None:
        if self._active_version is None:
            return
        updated = replace(self._active_version, hit_rate=hit_rate)
        self._active_version = updated
        for idx, item in enumerate(self.history):
            if item.version == updated.version:
                self.history[idx] = updated
                break

    def evaluate_window(self, hit_rate: float) -> bool:
        """Record window hit rate and roll back if the evolved strategy regressed."""
        if not math.isfinite(hit_rate):
            raise ValueError("hit_rate must be finite")
        self._record_active_hit_rate(float(hit_rate))
        if self._pending_evaluation:
            self._pending_evaluation = False
            if (
                self._best_version is not None
                and self._best_hit_rate is not None
                and hit_rate < self._best_hit_rate
            ):
                self._active_version = self._best_version
                self.rollbacks += 1
                return True
            if self._active_version is not None:
                self._best_version = self._active_version
                self._best_hit_rate = float(hit_rate)
            return False

        if self._active_version is not None and (
            self._best_hit_rate is None or hit_rate >= self._best_hit_rate
        ):
            self._best_version = self._active_version
            self._best_hit_rate = float(hit_rate)
        return False

    async def step(
        self,
        generate: Generate,
        *,
        objective: str,
        metric: str,
        direction: Direction,
        scratchpad: Scratchpad | None,
        operator_hit_rates: Mapping[str, float],
        window_hit_rate: float,
        seed: int = 0,
    ) -> str | None:
        """Evaluate the last window, roll back on regression, or evolve a new strategy version."""
        rolled_back = self.evaluate_window(window_hit_rate)
        if not self.evolve or rolled_back:
            return self.current_program

        recent_history = [
            {
                "version": ver.version,
                "rationale": ver.rationale,
                "hit_rate": ver.hit_rate,
            }
            for ver in self.history[-4:]
        ]
        prompt: dict[str, Any] = {
            "instruction": (
                "Refine the research strategy document (program.md) to improve candidate hit rate "
                "for the objective. Incorporate confirmed insights and avoid dead ends from the "
                "scratchpad and operator hit rates. Keep instructions concise and actionable."
            ),
            "objective": objective,
            "metric": metric,
            "direction": direction,
            "current_program": self.prompt_text(),
            "scratchpad": scratchpad.as_prompt_dict() if scratchpad is not None else None,
            "operator_hit_rates": {
                k: round(float(v), 4) for k, v in operator_hit_rates.items() if math.isfinite(v)
            },
            "window_hit_rate": round(float(window_hit_rate), 4),
            "version_history": recent_history,
        }
        raw = await generate(json.dumps(prompt), ProgramRevision.model_json_schema(), seed)
        revision = ProgramRevision.model_validate_json(raw)
        new_content = _excerpt(revision.program.strip(), self.max_chars)
        new_version = ProgramVersion(
            version=len(self.history),
            content=new_content,
            rationale=revision.rationale.strip(),
        )
        self.history.append(new_version)
        self._active_version = new_version
        self._pending_evaluation = True
        return self.current_program
