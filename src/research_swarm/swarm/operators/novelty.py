"""Pre-evaluation structural novelty rejection filter with zero external dependencies."""

from __future__ import annotations

import ast
import io
import json
import math
import re
import textwrap
import threading
import tokenize
from collections import Counter
from collections.abc import Mapping, Sequence

from research_swarm.swarm.interfaces import Candidate

_TOKEN_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*|\d+(?:\.\d+)?|[^\s\w]")
_SKIP_PY_TOKENS = frozenset(
    {
        tokenize.COMMENT,
        tokenize.NL,
        tokenize.NEWLINE,
        tokenize.INDENT,
        tokenize.DEDENT,
        tokenize.ENCODING,
        tokenize.ENDMARKER,
    }
)
Shingle = tuple[str, ...]
Fingerprint = frozenset[Shingle]


_AST = ast.AST
_MISSING = object()
_FIELD_CACHE: dict[type, tuple[str, tuple[tuple[str, str, str, str], ...]]] = {}


def _field_info(cls: type) -> tuple[str, tuple[tuple[str, str, str, str], ...]]:
    info = _FIELD_CACHE.get(cls)
    if info is None:
        info = (
            cls.__name__,
            tuple(
                (name, f".{name}", f".{name}[", f".{name}=") for name in getattr(cls, "_fields", ())
            ),
        )
        _FIELD_CACHE[cls] = info
    return info


def _walk_ast_tokens(node: ast.AST, out: list[str]) -> None:
    append = out.append
    cache_get = _FIELD_CACHE.get
    ast_type = _AST
    missing = _MISSING
    list_type = list

    def walk(cur: ast.AST) -> None:
        cls = type(cur)
        info = cache_get(cls)
        if info is None:
            info = _field_info(cls)
        name, fields = info
        append(name)
        for field_name, dot, bracket, eq in fields:
            value = getattr(cur, field_name, missing)
            if value is missing:
                continue
            if isinstance(value, ast_type):
                append(dot)
                walk(value)
            elif isinstance(value, list_type):
                if value:
                    append(bracket)
                    for item in value:
                        if isinstance(item, ast_type):
                            walk(item)
                        else:
                            append(repr(item))
                    append("]")
            elif value is not None:
                append(eq + repr(value))

    walk(node)


def _ast_tokens(source: str) -> list[str] | None:
    if not source or not source.strip():
        return None
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError, TypeError):
        return None
    tokens: list[str] = []
    _walk_ast_tokens(tree, tokens)
    return tokens


def _python_or_regex_tokens(text: str) -> list[str]:
    if not text or not text.strip():
        return []
    try:
        py_tokens: list[str] = []
        reader = io.StringIO(text).readline
        for tok in tokenize.generate_tokens(reader):
            if tok.type in _SKIP_PY_TOKENS:
                continue
            val = tok.string.strip()
            if val:
                py_tokens.append(val)
        if py_tokens:
            return py_tokens
    except (tokenize.TokenError, IndentationError, ValueError):
        pass
    return _TOKEN_RE.findall(text)


def _shingle_list(tokens: Sequence[str], k: int = 3, *, prefix: str | None = None) -> list[Shingle]:
    if not tokens:
        return []
    if len(tokens) < k:
        base = (prefix, *tokens) if prefix is not None else tuple(tokens)
        return [base]
    if prefix is not None:
        return [(prefix, *tokens[i : i + k]) for i in range(len(tokens) - k + 1)]
    return [tuple(tokens[i : i + k]) for i in range(len(tokens) - k + 1)]


def _code_tokens(text: str) -> list[str]:
    ast_toks = _ast_tokens(text)
    if ast_toks is not None:
        return ast_toks
    return _python_or_regex_tokens(text)


def _is_unified_diff(text: str) -> bool:
    has_minus = False
    has_plus = False
    has_hunk = False
    for line in text.splitlines():
        if line.startswith("--- "):
            has_minus = True
        elif line.startswith("+++ "):
            has_plus = True
        elif line.startswith("@@ "):
            has_hunk = True
        if has_minus and has_plus and has_hunk:
            return True
    return False


def _strip_diff_path(line: str, prefix: str, strip_prefix: str) -> str:
    raw = line[len(prefix) :].rstrip("\r\n").split("\t", 1)[0]
    if raw.startswith(strip_prefix):
        raw = raw[len(strip_prefix) :]
    return raw


def _diff_fingerprint(diff_text: str) -> Fingerprint:
    shingles: set[Shingle] = set()
    lines = diff_text.splitlines()
    current_path = "<diff>"
    added_lines: list[str] = []
    post_lines: list[str] = []

    def flush_hunk() -> None:
        if not added_lines and not post_lines:
            return
        added_block = textwrap.dedent("\n".join(added_lines))
        tokens = _ast_tokens(added_block)
        if tokens is None and post_lines:
            post_block = textwrap.dedent("\n".join(post_lines))
            tokens = _ast_tokens(post_block)
        if tokens is None:
            tokens = _python_or_regex_tokens(added_block or "\n".join(post_lines))
        shingles.update(_shingle_list(tokens, prefix=current_path))
        added_lines.clear()
        post_lines.clear()

    for line in lines:
        if line.startswith(("diff --git ", "index ", "old mode ", "new mode ")):
            continue
        if line.startswith("--- "):
            flush_hunk()
            continue
        if line.startswith("+++ "):
            current_path = _strip_diff_path(line, "+++ ", "b/")
            continue
        if line.startswith("@@ "):
            flush_hunk()
            continue
        if line.startswith("\\ No newline at end of file"):
            continue
        if line.startswith("+"):
            content = line[1:]
            added_lines.append(content)
            post_lines.append(content)
        elif line.startswith(" "):
            post_lines.append(line[1:])

    flush_hunk()
    return frozenset(shingles)


def _text_fingerprint(text: str) -> Fingerprint:
    if not text or not text.strip():
        return frozenset()
    if _is_unified_diff(text):
        fp = _diff_fingerprint(text)
        if fp:
            return fp
    tokens = _code_tokens(text)
    return frozenset(_shingle_list(tokens))


def _jaccard(fp_a: Fingerprint, fp_b: Fingerprint) -> float:
    len_a = len(fp_a)
    len_b = len(fp_b)
    if not len_a:
        return 1.0 if not len_b else 0.0
    if not len_b:
        return 0.0
    inter = len(fp_a & fp_b) if len_a <= len_b else len(fp_b & fp_a)
    union = len_a + len_b - inter
    return inter / union if union else 0.0


class NoveltyFilter:
    """Reject near-duplicate or AST-equivalent candidates before running expensive evals."""

    def __init__(
        self,
        threshold: float = 0.95,
        *,
        base_files: Mapping[str, str] | None = None,
        inverted_index: bool = True,
    ) -> None:
        if not math.isfinite(threshold) or not 0.0 <= threshold <= 1.0:
            raise ValueError("threshold must be finite and between 0 and 1")
        self.threshold = float(threshold)
        self.inverted_index = inverted_index
        self._postings: dict[Shingle, set[str]] = {}
        self._base_files: dict[str, str] | None = (
            dict(base_files) if base_files is not None else None
        )
        self._base_tokens: dict[str, list[str]] = (
            {path: _code_tokens(content) for path, content in base_files.items()}
            if base_files is not None
            else {}
        )
        self._base_counters: dict[str, Counter[Shingle]] = {
            path: Counter(_shingle_list(tokens, prefix=path))
            for path, tokens in self._base_tokens.items()
        }
        self._lock = threading.Lock()
        self._fingerprints: dict[str, Fingerprint] = {}
        self._exact: dict[Fingerprint, list[str]] = {}
        self._registration_order: dict[str, int] = {}

    def fingerprint(
        self,
        candidate: Candidate | str,
        *,
        files: Mapping[str, str] | None = None,
    ) -> Fingerprint:
        """Compute normalized structural shingle fingerprint for a candidate or source string."""
        if files is not None and self._base_files is not None:
            delta: set[Shingle] = set()
            for path in sorted(files):
                new_tokens = _code_tokens(files[path])
                base_tokens = self._base_tokens.get(path)
                if base_tokens is not None and new_tokens == base_tokens:
                    continue
                new_counts = Counter(_shingle_list(new_tokens, prefix=path))
                base_counts = self._base_counters.get(path, Counter())
                for shingle, count in (new_counts - base_counts).items():
                    if count > 0:
                        delta.add(("+", *shingle))
                for shingle, count in (base_counts - new_counts).items():
                    if count > 0:
                        delta.add(("-", *shingle))
            if not delta:
                return frozenset({("__ast_noop__",)})
            return frozenset(delta)

        if files is not None:
            combined: set[Shingle] = set()
            for path in sorted(files):
                combined.update(_shingle_list(_code_tokens(files[path]), prefix=path))
            return frozenset(combined)

        if isinstance(candidate, str):
            return _text_fingerprint(candidate)

        if candidate.diff:
            return _text_fingerprint(candidate.diff)
        if candidate.text:
            return _text_fingerprint(candidate.text)
        if candidate.params:
            canonical = json.dumps(candidate.params, sort_keys=True)
            return frozenset(_shingle_list(_TOKEN_RE.findall(canonical)))
        return frozenset({("__empty__",)})

    def similarity(
        self,
        candidate_a: Candidate | str,
        candidate_b: Candidate | str,
        *,
        files_a: Mapping[str, str] | None = None,
        files_b: Mapping[str, str] | None = None,
    ) -> float:
        """Return Jaccard similarity in [0.0, 1.0] over normalized structural shingles."""
        fp_a = self.fingerprint(candidate_a, files=files_a)
        fp_b = self.fingerprint(candidate_b, files=files_b)
        return _jaccard(fp_a, fp_b)

    def _store_locked(self, cid: str, fp: Fingerprint) -> None:
        previous = self._fingerprints.get(cid)
        if previous == fp:
            return
        if previous is not None:
            bucket = self._exact.get(previous)
            if bucket is not None:
                with_removed = [item for item in bucket if item != cid]
                if with_removed:
                    self._exact[previous] = with_removed
                else:
                    del self._exact[previous]
        if self.inverted_index and previous != fp:
            for shingle in previous or ():
                posting = self._postings[shingle]
                posting.remove(cid)
                if not posting:
                    del self._postings[shingle]
            for shingle in fp:
                self._postings.setdefault(shingle, set()).add(cid)
        self._registration_order.setdefault(cid, len(self._registration_order))
        self._fingerprints[cid] = fp
        bucket = self._exact.setdefault(fp, [])
        bucket.append(cid)
        if previous is not None:
            # Overwriting a dict key retains its original scan position.
            bucket.sort(key=self._registration_order.__getitem__)

    def _max_similarity_locked(
        self, fp: Fingerprint, *, exclude_id: str | None = None
    ) -> tuple[float, str | None]:
        exact_hits = self._exact.get(fp)
        if exact_hits:
            for cid in exact_hits:
                if exclude_id is None or cid != exclude_id:
                    return 1.0, cid
        if self.inverted_index:
            # All positive Jaccard matches share a shingle. Count exact
            # intersections; zero matches retain the first registration.
            intersections: dict[str, int] = {}
            for shingle in fp:
                for cid in self._postings.get(shingle, ()):
                    if cid != exclude_id:
                        intersections[cid] = intersections.get(cid, 0) + 1
            closest_id = next((cid for cid in self._fingerprints if cid != exclude_id), None)
            best_sim = 0.0
            for cid, overlap in intersections.items():
                sim = overlap / (len(fp) + len(self._fingerprints[cid]) - overlap)
                if sim > best_sim or (
                    sim == best_sim
                    and closest_id is not None
                    and self._registration_order[cid] < self._registration_order[closest_id]
                ):
                    best_sim, closest_id = sim, cid
            return best_sim, closest_id
        len_fp = len(fp)
        best_sim = 0.0
        closest_id = None
        for cid, existing in self._fingerprints.items():
            if exclude_id is not None and cid == exclude_id:
                continue
            len_ex = len(existing)
            if closest_id is not None:
                if not len_fp or not len_ex:
                    continue
                if len_fp <= len_ex:
                    if len_fp <= best_sim * len_ex:
                        continue
                elif len_ex <= best_sim * len_fp:
                    continue
            sim = _jaccard(fp, existing)
            if closest_id is None or sim > best_sim:
                best_sim = sim
                closest_id = cid
                if best_sim >= 1.0:
                    break
        return best_sim, closest_id

    def is_novel(
        self,
        candidate: Candidate | str,
        *,
        files: Mapping[str, str] | None = None,
    ) -> tuple[bool, float, str | None]:
        """Return (is_novel, max_similarity, closest_candidate_id) against registered archive."""
        fp = self.fingerprint(candidate, files=files)
        with self._lock:
            if not self._fingerprints:
                return True, 0.0, None
            max_sim, closest_id = self._max_similarity_locked(fp)
            return max_sim < self.threshold, max_sim, closest_id

    def register(
        self,
        candidate: Candidate | str,
        *,
        candidate_id: str | None = None,
        files: Mapping[str, str] | None = None,
    ) -> None:
        """Register a candidate's structural fingerprint in the seen archive."""
        fp = self.fingerprint(candidate, files=files)
        with self._lock:
            cid = candidate_id
            if cid is None:
                if isinstance(candidate, Candidate):
                    cid = candidate.candidate_id
                else:
                    cid = f"item-{len(self._fingerprints)}"
            self._store_locked(cid, fp)

    def check_and_register(
        self,
        candidate: Candidate,
        *,
        files: Mapping[str, str] | None = None,
    ) -> tuple[bool, float, str | None]:
        """Atomically test novelty and register candidate if accepted."""
        fp = self.fingerprint(candidate, files=files)
        with self._lock:
            if not self._fingerprints:
                self._store_locked(candidate.candidate_id, fp)
                return True, 0.0, None
            max_sim, closest_id = self._max_similarity_locked(fp, exclude_id=candidate.candidate_id)
            if max_sim < self.threshold:
                self._store_locked(candidate.candidate_id, fp)
                return True, max_sim, closest_id
            return False, max_sim, closest_id
