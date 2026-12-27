"""Single- and multi-file cumulative code evolution and crossover operators."""

from __future__ import annotations

import asyncio
import difflib
import json
import math
import threading
from collections.abc import Mapping, Sequence
from concurrent.futures import Future
from pathlib import Path
from socket import gaierror
from typing import Any

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from research_swarm.swarm.archive import ArchiveRecord, complementary_pair
from research_swarm.swarm.diff import (
    DiffError as _RejectedEdit,
)
from research_swarm.swarm.diff import (
    apply_unified_diff,
    load_repo_file,
    resolve_revision,
    validate_relative_path,
)
from research_swarm.swarm.interfaces import CampaignSpec, Candidate, Result
from research_swarm.swarm.loop import candidate_key
from research_swarm.swarm.operators.llm import (
    _MIN_RETRY_BUDGET_SECONDS,
    TextRewrite,
    _format_edit_error,
)
from research_swarm.swarm.operators.novelty import NoveltyFilter
from research_swarm.swarm.operators.params import child
from research_swarm.swarm.operators.providers import Generate, ProviderError


class SourceEdit(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    before: str = Field(min_length=1, max_length=65536)
    after: str = Field(max_length=65536)
    rationale: str = Field(min_length=1, max_length=1024)


class FileEdit(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    path: str = Field(min_length=1, max_length=1024)
    before: str = Field(min_length=1, max_length=65536)
    after: str = Field(max_length=65536)


class MultiFileEdit(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    edits: list[FileEdit] = Field(min_length=1, max_length=32)
    rationale: str = Field(min_length=1, max_length=1024)


class CodeDiff(TextRewrite):
    name = "llm-code-diff"
    schema = SourceEdit.model_json_schema()
    instruction = (
        "Copy one exact, unique substring of current_file into before. "
        "Put its replacement in after, preserving indentation. "
        "The substitution is applied on top of current_file."
    )

    def __init__(
        self,
        generate: Generate,
        objective: str,
        *,
        path: str | None = None,
        source: str | None = None,
        revision: str | None = None,
        repo_dir: Path | None = None,
        paths: Sequence[str] | None = None,
        concurrency: int = 4,
        max_edit_retries: int = 1,
        top_k_memory: int = 5,
        novelty_threshold: float | None = None,
        novelty_filter: NoveltyFilter | None = None,
    ) -> None:
        super().__init__(
            generate,
            objective,
            concurrency=concurrency,
            max_edit_retries=max_edit_retries,
            top_k_memory=top_k_memory,
            novelty_filter=novelty_filter,
        )
        if path is not None and paths is not None:
            raise ValueError("specify either path or paths, not both")
        if path is None and paths is None:
            raise ValueError("expected a relative source path or paths")

        resolved_paths: list[str]
        if paths is not None:
            if not paths:
                raise ValueError("paths must be non-empty")
            resolved_paths = [validate_relative_path(item) for item in paths]
            if len(set(resolved_paths)) != len(resolved_paths):
                raise ValueError("paths must not contain duplicates")
            if source is not None and len(resolved_paths) > 1:
                raise ValueError("inline source cannot be combined with multiple paths")
        else:
            assert path is not None
            resolved_paths = [validate_relative_path(path)]

        base_files: dict[str, str] = {}
        if source is not None:
            base_files[resolved_paths[0]] = source
        else:
            if repo_dir is None:
                raise ValueError("expected inline source or repo_dir")
            for rel_path in resolved_paths:
                base_files[rel_path] = load_repo_file(repo_dir, rel_path)

        if revision is not None and not revision:
            raise ValueError("expected a non-empty base revision")
        resolved_revision = (
            revision if revision is not None else resolve_revision(base_files, repo_dir)
        )

        self.paths: tuple[str, ...] = tuple(resolved_paths)
        self.base_files: dict[str, str] = base_files
        self.repo_dir = repo_dir
        self.path = self.paths[0]
        self.source = self.base_files[self.path]
        self.revision = resolved_revision
        if self.novelty_filter is None and novelty_threshold is not None:
            self.novelty_filter = NoveltyFilter(novelty_threshold, base_files=self.base_files)
        self._multi_file = len(self.paths) > 1
        if self._multi_file:
            self.schema = MultiFileEdit.model_json_schema()
            self.instruction = (
                "Return one or more edits in edits, each naming an allowed path from paths, "
                "one exact, unique substring of current_files[path] in before, and its "
                "replacement preserving indentation in after, plus a brief rationale. "
                "Edits are applied cumulatively on top of current_files."
            )

    def _current_files(self, parent: Candidate) -> dict[str, str]:
        if parent.source_revision not in (None, self.revision):
            raise _RejectedEdit("code parent belongs to another base revision")
        if parent.diff:
            return apply_unified_diff(self.base_files, parent.diff)
        return dict(self.base_files)

    def _register_novelty(self, candidate: Candidate) -> None:
        if self.novelty_filter is None:
            return
        files: dict[str, str] | None = None
        try:
            files = self._current_files(candidate)
        except _RejectedEdit:
            files = None
        self.novelty_filter.register(candidate, files=files)

    def _source(self, parent: Candidate) -> dict[str, Any]:
        current = self._current_files(parent)
        if self._multi_file:
            return {
                "paths": list(self.paths),
                "base_revision": self.revision,
                "current_files": current,
                "previous_diff": parent.diff,
            }
        return {
            "path": self.path,
            "base_revision": self.revision,
            "current_file": current[self.path],
            "previous_diff": parent.diff,
        }

    def _apply_edit_with_files(
        self, parent: Candidate, raw: str
    ) -> tuple[str, str, dict[str, str]] | None:
        current = self._current_files(parent)
        edits: list[tuple[str, str, str]]
        rationale: str
        if self._multi_file:
            parsed = MultiFileEdit.model_validate_json(raw)
            edits = [(item.path, item.before, item.after) for item in parsed.edits]
            rationale = parsed.rationale
        else:
            single = SourceEdit.model_validate_json(raw)
            edits = [(self.path, single.before, single.after)]
            rationale = single.rationale

        updated = dict(current)
        for target_path, before, after in edits:
            if target_path not in updated:
                allowed = ", ".join(self.paths)
                raise _RejectedEdit(
                    f"edit path {target_path!r} is not in allowed paths ({allowed})"
                )
            matches = updated[target_path].count(before)
            if matches != 1:
                raise _RejectedEdit(
                    f"before substring in {target_path!r} matched {matches} times "
                    "(must match exactly 1 time)"
                )
            updated[target_path] = updated[target_path].replace(before, after, 1)

        for target_path in self.paths:
            if target_path.endswith(".py") and updated[target_path] != current[target_path]:
                try:
                    compile(updated[target_path], target_path, "exec", dont_inherit=True)
                except SyntaxError as exc:
                    line_info = f" at line {exc.lineno}" if exc.lineno is not None else ""
                    raise _RejectedEdit(
                        f"SyntaxError in {target_path!r}{line_info}: {exc.msg}"
                    ) from exc

        chunks: list[str] = []
        for target_path in self.paths:
            base_text = self.base_files[target_path]
            new_text = updated[target_path]
            if new_text == base_text:
                continue
            lines = difflib.unified_diff(
                base_text.splitlines(keepends=True),
                new_text.splitlines(keepends=True),
                fromfile=f"a/{target_path}",
                tofile=f"b/{target_path}",
            )
            chunks.append(
                "".join(
                    line if line.endswith("\n") else line + "\n\\ No newline at end of file\n"
                    for line in lines
                )
            )
        diff = "".join(chunks)
        if not diff:
            return None
        return diff, rationale, updated

    def _apply_edit(self, parent: Candidate, raw: str) -> tuple[str, str] | None:
        applied = self._apply_edit_with_files(parent, raw)
        if applied is None:
            return None
        diff, rationale, _ = applied
        return diff, rationale

    def _edit(self, parent: Candidate, raw: str) -> Candidate | None:
        applied = self._apply_edit_with_files(parent, raw)
        if applied is None:
            return None
        diff, rationale, updated = applied
        if diff == parent.diff:
            return None
        proposed = child(parent, self.name, diff=diff, text=None, source_revision=self.revision)
        self._check_novelty(proposed, files=updated)
        self._remember_rationale(proposed.candidate_id, rationale)
        return proposed


class CodeCrossover(CodeDiff):
    """Multi-parent LLM code synthesis combining complementary parent diffs."""

    name = "llm-code-crossover"
    instruction = (
        "Synthesize the best complementary improvements from parent_a and parent_b cleanly "
        "onto parent_a's current_file. Copy one exact, unique substring of parent_a's "
        "current_file into before and put its combined replacement in after, preserving "
        "indentation, plus a brief rationale."
    )

    def __init__(
        self,
        generate: Generate,
        objective: str,
        *,
        path: str | None = None,
        source: str | None = None,
        revision: str | None = None,
        repo_dir: Path | None = None,
        paths: Sequence[str] | None = None,
        concurrency: int = 4,
        max_edit_retries: int = 1,
        top_k_memory: int = 5,
        novelty_threshold: float | None = None,
        novelty_filter: NoveltyFilter | None = None,
    ) -> None:
        super().__init__(
            generate,
            objective,
            path=path,
            source=source,
            revision=revision,
            repo_dir=repo_dir,
            paths=paths,
            concurrency=concurrency,
            max_edit_retries=max_edit_retries,
            top_k_memory=top_k_memory,
            novelty_threshold=novelty_threshold,
            novelty_filter=novelty_filter,
        )
        if self._multi_file:
            self.instruction = (
                "Synthesize the best complementary improvements from parent_a and parent_b cleanly "
                "onto parent_a's current_files. Return one or more edits in edits, each naming an "
                "allowed path from paths, one exact, unique substring of parent_a's "
                "current_files[path] in before, and its combined replacement preserving "
                "indentation in after, plus a brief rationale. Edits are applied cumulatively "
                "on top of parent_a's current_files."
            )
        else:
            self.instruction = type(self).instruction

    def _pairs_for_spec(
        self, spec: CampaignSpec, parents: Sequence[Candidate]
    ) -> list[tuple[Candidate, Candidate]]:
        fallback = self._select_pairs(parents)
        if not fallback:
            return []
        by_id: dict[str, Candidate] = {}
        records: list[ArchiveRecord] = []
        with self._lock:
            scored = self._scored.get(spec.campaign_id, {})
            for parent in parents:
                if parent.candidate_id in by_id:
                    continue
                by_id[parent.candidate_id] = parent
                fb = self._parent_feedback_locked(spec.campaign_id, parent)
                if fb is None or "case_scores" not in fb:
                    continue
                rec = scored.get(candidate_key(parent))
                measured = self._recipe_score(spec, rec) if rec is not None else None
                score = measured[1] if measured is not None else 0.0
                records.append(
                    ArchiveRecord(
                        candidate_id=parent.candidate_id,
                        score=score,
                        parents=parent.parents,
                        feedback=fb,
                    )
                )
        if len(records) < 2:
            return fallback
        pair_ids = complementary_pair(records)
        if pair_ids is None:
            return fallback
        cand_a = by_id.get(pair_ids[0])
        cand_b = by_id.get(pair_ids[1])
        if cand_a is None or cand_b is None:
            return fallback
        target_ids = {cand_a.candidate_id, cand_b.candidate_id}
        ordered = [(cand_a, cand_b)]
        ordered.extend(
            pair for pair in fallback if {pair[0].candidate_id, pair[1].candidate_id} != target_ids
        )
        return ordered

    @staticmethod
    def _select_pairs(parents: Sequence[Candidate]) -> list[tuple[Candidate, Candidate]]:
        unique_parents: list[Candidate] = []
        seen_keys: set[str] = set()
        for parent in parents:
            pkey = candidate_key(parent)
            if pkey not in seen_keys:
                seen_keys.add(pkey)
                unique_parents.append(parent)
        if len(unique_parents) < 2:
            return []
        ranked: list[tuple[int, int, int, tuple[Candidate, Candidate]]] = []
        for i, parent_a in enumerate(unique_parents):
            for j in range(i + 1, len(unique_parents)):
                parent_b = unique_parents[j]
                diff_family = parent_a.family != parent_b.family
                diff_patch = parent_a.diff != parent_b.diff
                if diff_family and diff_patch:
                    tier = 0
                elif diff_family:
                    tier = 1
                elif diff_patch:
                    tier = 2
                else:
                    tier = 3
                ranked.append((tier, i, j, (parent_a, parent_b)))
        ranked.sort(key=lambda row: (row[0], row[1], row[2]))
        return [row[3] for row in ranked]

    def _parent_summary_locked(
        self,
        spec: CampaignSpec,
        parent: Candidate,
        current_files: Mapping[str, str],
    ) -> dict[str, Any]:
        rec = self._scored.get(spec.campaign_id, {}).get(candidate_key(parent))
        score: float | None = None
        rationale = self._rationales.get(parent.candidate_id)
        if rec is not None:
            measured = self._recipe_score(spec, rec)
            if measured is not None:
                score = measured[1]
            if rationale is None:
                rationale = rec.get("rationale")
        summary: dict[str, Any] = {
            "candidate_id": parent.candidate_id,
            "family": parent.family,
            "operator": parent.operator,
            "params": dict(parent.params),
            "score": score,
            "rationale": rationale,
            "diff": parent.diff,
        }
        parent_feedback = self._parent_feedback_locked(spec.campaign_id, parent)
        if parent_feedback is not None:
            summary["feedback"] = parent_feedback
        if self._multi_file:
            summary["paths"] = list(self.paths)
            summary["current_files"] = dict(current_files)
        else:
            summary["path"] = self.path
            summary["current_file"] = current_files[self.path]
        return summary

    def _edit_pair(self, parent_a: Candidate, parent_b: Candidate, raw: str) -> Candidate | None:
        applied = self._apply_edit_with_files(parent_a, raw)
        if applied is None:
            return None
        diff, rationale, updated = applied
        if diff == parent_a.diff or diff == parent_b.diff:
            return None
        proposed = child(
            parent_a,
            self.name,
            parents=(parent_a.candidate_id, parent_b.candidate_id),
            diff=diff,
            text=None,
            source_revision=self.revision,
        )
        self._check_novelty(proposed, files=updated)
        self._remember_rationale(proposed.candidate_id, rationale)
        return proposed

    async def _one_pair(
        self,
        spec: CampaignSpec,
        parent_a: Candidate,
        parent_b: Candidate,
        sequence: int,
        *,
        slot_index: int = 0,
        batch_size: int = 1,
        deadline: float | None = None,
    ) -> Candidate | None:
        if not all(self._context_parent_allowed(p) for p in (parent_a, parent_b)):
            return None
        files_a = self._current_files(parent_a)
        files_b = self._current_files(parent_b)
        with self._lock:
            recent_rows = tuple(self._recent.get(spec.campaign_id, ()))
            recent_failures = list(self._recent_failures.get(spec.campaign_id, ()))
            rejected_edits = list(self._rejected_edits.get(spec.campaign_id, ()))
            best_so_far = self._best_so_far_locked(spec)
            summary_a = self._parent_summary_locked(spec, parent_a, files_a)
            summary_b = self._parent_summary_locked(spec, parent_b, files_b)
            scratchpad = self._scratchpad
            research_program = self._research_program
            contrastive_pairs = list(self._contrastive_pairs)
            lineage_trajectories = list(self._lineage_trajectories)
            adaptive_guidance = dict(self._adaptive_guidance) if self._adaptive_guidance else None
        recent: list[dict[str, Any]] = []
        for row in recent_rows:
            metrics = row["metrics"]
            search_metrics = {spec.metric: metrics[spec.metric]} if spec.metric in metrics else {}
            recent.append({**row, "metrics": search_metrics})
        source = (
            {
                "paths": list(self.paths),
                "base_revision": self.revision,
                "current_files": files_a,
                "previous_diff": parent_a.diff,
            }
            if self._multi_file
            else {
                "path": self.path,
                "base_revision": self.revision,
                "current_file": files_a[self.path],
                "previous_diff": parent_a.diff,
            }
        )
        context: dict[str, Any] = {
            "objective": self.objective,
            "metric": spec.metric,
            "direction": spec.direction,
            "operator": self.name,
            "base_revision": self.revision,
            "best_so_far": best_so_far,
            "parent_a": summary_a,
            "parent_b": summary_b,
            "source": source,
            "recent_results": recent,
            "recent_failures": recent_failures,
            "batch_slot": {
                "index": slot_index,
                "of": batch_size,
                "angle": "combine_simplify",
                "guidance": (
                    "Synthesize complementary improvements from both parent_a and parent_b cleanly "
                    "onto parent_a's current files."
                ),
            },
            "instruction": self.instruction,
        }
        if scratchpad is not None:
            sp_dict = scratchpad.as_prompt_dict()
            if any(sp_dict.values()):
                context["scratchpad"] = sp_dict
        if research_program:
            context["research_program"] = research_program
        if contrastive_pairs:
            context["contrastive_pairs"] = contrastive_pairs
        if lineage_trajectories:
            context["lineage_trajectories"] = lineage_trajectories
        if adaptive_guidance:
            context["adaptive_search"] = adaptive_guidance
        if rejected_edits:
            context["recent_rejected_edits"] = rejected_edits
        context = self._private_context(context)
        prompt_context = context
        for attempt in range(self.max_edit_retries + 1):
            raw = await self.generate(json.dumps(prompt_context), self.schema, spec.seed + sequence)
            try:
                return self._edit_pair(parent_a, parent_b, raw)
            except (_RejectedEdit, ValidationError) as exc:
                error_message = (
                    "proposal not admitted; return a valid, distinct proposal"
                    if self.context_policy.blind
                    else _format_edit_error(exc)
                )
                self._record_rejected_edit(spec.campaign_id, error_message)
                can_retry = attempt < self.max_edit_retries and (
                    deadline is None
                    or (asyncio.get_running_loop().time() + _MIN_RETRY_BUDGET_SECONDS) < deadline
                )
                if not can_retry:
                    raise
                prompt_context = {
                    **context,
                    "previous_error": error_message,
                    "retry_instruction": (
                        "Your previous synthesis proposal was rejected with previous_error. "
                        "Fix the JSON schema, exact substring match against parent_a's current "
                        "file(s), allowed path, Python syntax, or structural novelty and return a "
                        "valid, distinct proposal."
                    ),
                }
        return None

    def _start_pair(
        self,
        spec: CampaignSpec,
        parent_a: Candidate,
        parent_b: Candidate,
        sequence: int,
        timeout: float,
        *,
        slot_index: int = 0,
        batch_size: int = 1,
    ) -> asyncio.Future[Candidate | None]:
        result: Future[Candidate | None] = Future()
        result.set_running_or_notify_cancel()

        async def request() -> Candidate | None:
            deadline = asyncio.get_running_loop().time() + timeout
            async with asyncio.timeout(timeout):
                return await self._one_pair(
                    spec,
                    parent_a,
                    parent_b,
                    sequence,
                    slot_index=slot_index,
                    batch_size=batch_size,
                    deadline=deadline,
                )

        def run() -> None:
            try:
                try:
                    candidate = asyncio.run(request())
                finally:
                    self._slots.release()
            except (Exception, asyncio.CancelledError, KeyboardInterrupt, SystemExit) as exc:
                result.set_exception(exc)
            except BaseException as exc:
                result.set_exception(exc)
                raise
            else:
                result.set_result(candidate)

        try:
            threading.Thread(target=run, name=self.name, daemon=True).start()
        except RuntimeError:
            self._slots.release()
            raise
        wrapped = asyncio.wrap_future(result)
        wrapped.add_done_callback(lambda f: None if f.cancelled() else f.exception())
        return wrapped

    async def propose(
        self,
        spec: CampaignSpec,
        parents: Sequence[Candidate],
        k: int,
        *,
        failure: Result | None = None,
    ) -> list[Candidate]:
        del failure
        timeout = spec.proposal_timeout_seconds
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("proposal timeout must be finite and positive")
        if k <= 0 or len(parents) < 2:
            return []
        for parent in parents:
            self._register_novelty(parent)
        pairs = self._pairs_for_spec(spec, parents)
        if not pairs:
            return []
        end = asyncio.get_running_loop().time() + timeout
        reserved = 0
        for _ in range(min(k, self.concurrency)):
            if not self._slots.acquire(blocking=False):
                break
            reserved += 1
        jobs = []
        unstarted = reserved
        try:
            for i in range(reserved):
                unstarted -= 1
                self._sequence += 1
                parent_a, parent_b = pairs[i % len(pairs)]
                jobs.append(
                    self._start_pair(
                        spec,
                        parent_a,
                        parent_b,
                        self._sequence,
                        timeout,
                        slot_index=i,
                        batch_size=reserved,
                    )
                )
        finally:
            for _ in range(unstarted):
                self._slots.release()
        if not jobs:
            return []
        done, pending = await asyncio.wait(
            jobs, timeout=max(0, end - asyncio.get_running_loop().time())
        )
        self.timeouts += len(pending)
        batch: list[Candidate] = []
        seen_keys: set[str] = set()
        for job in jobs:
            if job not in done:
                continue
            error = job.exception()
            if isinstance(error, (TimeoutError, httpx.TimeoutException)):
                self.timeouts += 1
            elif isinstance(
                error,
                (
                    httpx.HTTPError,
                    ConnectionError,
                    gaierror,
                    ValidationError,
                    _RejectedEdit,
                    ProviderError,
                ),
            ):
                self.errors += 1
            elif error is not None:
                raise error
            elif (candidate := job.result()) is not None:
                key = candidate_key(candidate)
                if key not in seen_keys:
                    seen_keys.add(key)
                    batch.append(candidate)
        return batch
