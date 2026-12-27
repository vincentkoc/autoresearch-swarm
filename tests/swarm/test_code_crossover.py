"""Tests for LLM proposer token accounting and multi-parent CodeCrossover synthesis."""

from __future__ import annotations

import difflib
import json
import sys
import threading
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from research_swarm.swarm.backends.local import LocalBackend
from research_swarm.swarm.interfaces import Attempt, CampaignSpec, Candidate, Result, Trial
from research_swarm.swarm.loop import SwarmLoop
from research_swarm.swarm.operators import (
    Anthropic,
    CodeCrossover,
    CodeDiff,
    Ollama,
    OpenAICompatible,
    SubprocessAgent,
    TextRewrite,
    UsageTotals,
)
from research_swarm.swarm.operators.config import SearchOptions
from research_swarm.swarm.operators.coordination import ContextPolicy
from research_swarm.swarm.operators.llm import _apply_unified_diff
from research_swarm.swarm.operators.portfolio import SearchPortfolio
from research_swarm.swarm.store import SQLiteStore
from research_swarm.swarm.worker import WorkerLoop

SPEC = CampaignSpec(
    campaign_id="crossover-test",
    metric="loss",
    direction="minimize",
    command=("train",),
    max_workers=2,
    max_trials=10,
    max_attempts=1,
)


def _start_server(
    handler_cls: type[BaseHTTPRequestHandler],
) -> tuple[ThreadingHTTPServer, threading.Thread, str]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread, f"http://127.0.0.1:{server.server_port}"


def _unified_diff(path: str, old: str, new: str) -> str:
    return "".join(
        difflib.unified_diff(
            old.splitlines(keepends=True),
            new.splitlines(keepends=True),
            fromfile=f"a/{path}",
            tofile=f"b/{path}",
        )
    )


def _obs(
    candidate: Candidate,
    score: float,
    *,
    attempt_id: str | None = None,
    fidelity: float = 1.0,
) -> Result:
    trial = Trial(
        trial_id=candidate.candidate_id,
        campaign_id=SPEC.campaign_id,
        candidate=replace(candidate, seed=None, fidelity=None),
        seed=0,
        fidelity=fidelity,
    )
    attempt = Attempt(
        attempt_id=attempt_id or f"att-{candidate.candidate_id}",
        trial=trial,
        worker_id="cpu",
        number=1,
        started_at=0.0,
    )
    return Result(attempt=attempt, status="ok", metrics={"loss": score}, cost=1.0)


# --- 1. Token & Request Usage Accounting ---


def test_usage_totals_thread_safe_accumulation() -> None:
    totals = UsageTotals()
    barrier = threading.Barrier(8)

    def worker() -> None:
        barrier.wait()
        for _ in range(50):
            totals.record(requests=1, input_tokens=10, output_tokens=5)

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert totals.to_dict() == {
        "requests": 400,
        "input_tokens": 4000,
        "output_tokens": 2000,
    }
    snap = totals.snapshot()
    assert (snap.requests, snap.input_tokens, snap.output_tokens) == (400, 4000, 2000)


async def test_ollama_records_prompt_and_eval_tokens() -> None:
    calls = 0

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            nonlocal calls
            calls += 1
            length = int(self.headers["Content-Length"])
            _ = self.rfile.read(length)
            body: dict[str, Any] = {"response": '{"content": "ok", "rationale": "r"}'}
            if calls == 1:
                body["prompt_eval_count"] = 120
                body["eval_count"] = 45
            payload = json.dumps(body).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, format: str, *args: object) -> None:
            return

    server, thread, base_url = _start_server(Handler)
    try:
        provider = Ollama("qwen2.5", base_url=base_url, timeout=5.0)
        schema = {"type": "object", "properties": {"content": {"type": "string"}}}
        assert await provider("p1", schema, 1) == '{"content": "ok", "rationale": "r"}'
        assert await provider("p2", schema, 2) == '{"content": "ok", "rationale": "r"}'
        assert provider.usage.to_dict() == {
            "requests": 2,
            "input_tokens": 120,
            "output_tokens": 45,
        }
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


async def test_openai_compatible_records_usage_tokens() -> None:
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers["Content-Length"])
            _ = self.rfile.read(length)
            payload = json.dumps(
                {
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": '{"content": "v2", "rationale": "better"}',
                            }
                        }
                    ],
                    "usage": {"prompt_tokens": 210, "completion_tokens": 64},
                }
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, format: str, *args: object) -> None:
            return

    server, thread, base_url = _start_server(Handler)
    try:
        provider = OpenAICompatible(
            "gpt-4o-mini", base_url=f"{base_url}/v1", api_key="sk-test", timeout=5.0
        )
        schema = {"type": "object", "properties": {"content": {"type": "string"}}}
        await provider("p1", schema, 1)
        await provider("p2", schema, 2)
        assert provider.usage.to_dict() == {
            "requests": 2,
            "input_tokens": 420,
            "output_tokens": 128,
        }
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


async def test_anthropic_records_usage_tokens() -> None:
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers["Content-Length"])
            _ = self.rfile.read(length)
            payload = json.dumps(
                {
                    "content": [
                        {
                            "type": "tool_use",
                            "id": "tu_1",
                            "name": "emit_proposal",
                            "input": {"content": "v2", "rationale": "claude"},
                        }
                    ],
                    "usage": {"input_tokens": 333, "output_tokens": 77},
                }
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, format: str, *args: object) -> None:
            return

    server, thread, base_url = _start_server(Handler)
    try:
        provider = Anthropic(
            "claude-sonnet-4-20250514", base_url=base_url, api_key="sk-ant-test", timeout=5.0
        )
        schema = {"type": "object", "properties": {"content": {"type": "string"}}}
        out = await provider("p1", schema, 1)
        assert json.loads(out) == {"content": "v2", "rationale": "claude"}
        assert provider.usage.to_dict() == {
            "requests": 1,
            "input_tokens": 333,
            "output_tokens": 77,
        }
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


async def test_subprocess_agent_records_optional_usage_and_request_count() -> None:
    with_usage_cmd = [
        sys.executable,
        "-c",
        (
            "import json, sys; _ = sys.stdin.read(); "
            "print(json.dumps({'content': 'hi', 'rationale': 'ok', "
            "'usage': {'input_tokens': 50, 'output_tokens': 12}}))"
        ),
    ]
    plain_cmd = [
        sys.executable,
        "-c",
        (
            "import json, sys; _ = sys.stdin.read(); "
            "print(json.dumps({'content': 'hi', 'rationale': 'ok'}))"
        ),
    ]
    schema = {
        "type": "object",
        "properties": {"content": {"type": "string"}, "rationale": {"type": "string"}},
    }

    agent_with_usage = SubprocessAgent(with_usage_cmd, timeout=10.0)
    raw = await agent_with_usage("prompt", schema, 1)
    assert json.loads(raw) == {"content": "hi", "rationale": "ok"}
    assert agent_with_usage.usage.to_dict() == {
        "requests": 1,
        "input_tokens": 50,
        "output_tokens": 12,
    }

    agent_plain = SubprocessAgent(plain_cmd, timeout=10.0)
    raw_plain = await agent_plain("prompt", schema, 1)
    assert json.loads(raw_plain) == {"content": "hi", "rationale": "ok"}
    assert agent_plain.usage.to_dict() == {
        "requests": 1,
        "input_tokens": 0,
        "output_tokens": 0,
    }


async def test_portfolio_proposer_usage_aggregates_and_deduplicates_shared_provider() -> None:
    class FakeProvider:
        def __init__(self, in_tok: int, out_tok: int) -> None:
            self.usage = UsageTotals()
            self._in = in_tok
            self._out = out_tok

        async def __call__(self, prompt: str, schema: dict[str, Any], seed: int) -> str:
            self.usage.record(requests=1, input_tokens=self._in, output_tokens=self._out)
            return json.dumps({"content": f"v-{seed}", "rationale": "step"})

    prov_a = FakeProvider(100, 20)
    prov_b = FakeProvider(40, 10)
    base_src = "LR = 0.1\nWD = 0.0\n"
    op_rewrite = TextRewrite(prov_a, "improve")
    op_code = CodeDiff(prov_a, "improve", path="train.py", source=base_src, revision="rev1")
    op_other = TextRewrite(prov_b, "improve")

    portfolio = SearchPortfolio(
        SPEC,
        {
            "llm-text-rewrite": op_rewrite,
            "llm-code-diff": op_code,
            "other-rewrite": op_other,
        },
    )

    await prov_a("a", {}, 1)
    await prov_a("b", {}, 2)
    await prov_b("c", {}, 3)

    assert op_rewrite.usage().to_dict() == {"requests": 2, "input_tokens": 200, "output_tokens": 40}
    assert op_code.usage().to_dict() == {"requests": 2, "input_tokens": 200, "output_tokens": 40}
    # prov_a is shared between op_rewrite and op_code and must NOT be double-counted.
    assert portfolio.proposer_usage() == {
        "requests": 3,
        "input_tokens": 240,
        "output_tokens": 50,
    }

    # Plain callable generate without .usage returns zero UsageTotals.
    async def plain_gen(prompt: str, schema: dict[str, Any], seed: int) -> str:
        return json.dumps({"content": "x", "rationale": "y"})

    assert TextRewrite(plain_gen, "obj").usage().to_dict() == {
        "requests": 0,
        "input_tokens": 0,
        "output_tokens": 0,
    }


async def test_swarm_loop_populates_run_summary_proposer_usage(tmp_path: Path) -> None:
    eval_script = (
        "import json, os; from pathlib import Path; "
        "trial=json.loads(Path(os.environ['SWARM_TRIAL']).read_text()); "
        "score=1.0 if trial['candidate']['text']=='v1' else 0.2; "
        "Path(os.environ['SWARM_METRICS']).write_text(json.dumps({'loss': score}))"
    )

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers["Content-Length"])
            _ = self.rfile.read(length)
            payload = json.dumps(
                {
                    "response": json.dumps({"content": "v2", "rationale": "refined"}),
                    "prompt_eval_count": 88,
                    "eval_count": 22,
                }
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, format: str, *args: object) -> None:
            return

    server, thread, base_url = _start_server(Handler)
    try:
        spec = CampaignSpec(
            campaign_id="usage-loop",
            metric="loss",
            direction="minimize",
            evaluation_mode="smoke",
            command=(sys.executable, "-c", eval_script),
            max_trials=2,
            max_workers=1,
            candidates=(Candidate(candidate_id="seed-1", text="v1"),),
        )
        provider = Ollama("qwen2.5", base_url=base_url, timeout=5.0)
        portfolio = SearchPortfolio(spec, {"llm-text-rewrite": TextRewrite(provider, "lower loss")})
        store = SQLiteStore(tmp_path / "swarm.sqlite")
        backend = LocalBackend(1)
        worker = WorkerLoop(store, backend, "w1")
        summary = await SwarmLoop(spec, store, backend, worker, proposer=portfolio).run()
        assert summary.trials == 2
        assert summary.proposer_usage == {
            "requests": 1,
            "input_tokens": 88,
            "output_tokens": 22,
        }

        # Default SeedProposer (without proposer_usage) keeps proposer_usage as None.
        seed_spec = replace(spec, campaign_id="seed-loop", max_trials=1)
        seed_summary = await SwarmLoop(seed_spec, store, backend, worker).run()
        assert seed_summary.proposer_usage is None
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


# --- 2. Multi-Parent CodeCrossover ---


async def test_code_crossover_synthesizes_two_parent_diffs_single_file() -> None:
    base_source = "LR = 0.1\nWD = 0.0\nEPOCHS = 5\n"
    parent_a_src = "LR = 0.01\nWD = 0.0\nEPOCHS = 5\n"
    parent_b_src = "LR = 0.1\nWD = 0.001\nEPOCHS = 5\n"
    diff_a = _unified_diff("train.py", base_source, parent_a_src)
    diff_b = _unified_diff("train.py", base_source, parent_b_src)

    parent_a = Candidate(
        candidate_id="cand-a",
        operator="llm-code-diff",
        family="lr-tune",
        diff=diff_a,
        source_revision="rev-1",
    )
    parent_b = Candidate(
        candidate_id="cand-b",
        operator="llm-code-diff",
        family="wd-tune",
        diff=diff_b,
        source_revision="rev-1",
    )

    captured_prompts: list[dict[str, Any]] = []

    async def fake_generate(prompt: str, schema: dict[str, Any], seed: int) -> str:
        payload = json.loads(prompt)
        captured_prompts.append(payload)
        assert schema == CodeDiff.schema
        # Combine parent_b's WD improvement onto parent_a's current_file.
        return json.dumps(
            {
                "before": "WD = 0.0",
                "after": "WD = 0.001",
                "rationale": "Combine parent_a LR=0.01 with parent_b WD=0.001",
            }
        )

    op = CodeCrossover(
        fake_generate,
        "minimize validation loss",
        path="train.py",
        source=base_source,
        revision="rev-1",
    )
    op.tell(_obs(parent_a, 0.42))
    op.tell(_obs(parent_b, 0.45))

    children = await op.propose(SPEC, [parent_a, parent_b], 1)
    assert len(children) == 1
    synth = children[0]
    assert synth.operator == "llm-code-crossover"
    assert synth.parents == ("cand-a", "cand-b")
    assert synth.text is None
    assert synth.source_revision == "rev-1"
    assert synth.diff is not None

    # Prompt received reconstructed files, diffs, and scores for BOTH parents.
    assert len(captured_prompts) == 1
    prompt_payload = captured_prompts[0]
    assert prompt_payload["parent_a"]["candidate_id"] == "cand-a"
    assert prompt_payload["parent_a"]["score"] == pytest.approx(0.42)
    assert prompt_payload["parent_a"]["diff"] == diff_a
    assert prompt_payload["parent_a"]["current_file"] == parent_a_src
    assert prompt_payload["parent_b"]["candidate_id"] == "cand-b"
    assert prompt_payload["parent_b"]["score"] == pytest.approx(0.45)
    assert prompt_payload["parent_b"]["diff"] == diff_b
    assert prompt_payload["parent_b"]["current_file"] == parent_b_src

    # Resulting unified diff applies cleanly to base and contains BOTH improvements.
    reconstructed = _apply_unified_diff({"train.py": base_source}, synth.diff)
    assert reconstructed["train.py"] == "LR = 0.01\nWD = 0.001\nEPOCHS = 5\n"


async def test_code_crossover_multi_file_synthesis(tmp_path: Path) -> None:
    train_base = "LR = 0.1\n"
    model_base = "HIDDEN = 64\n"
    (tmp_path / "train.py").write_text(train_base, encoding="utf-8")
    (tmp_path / "model.py").write_text(model_base, encoding="utf-8")

    diff_a = _unified_diff("train.py", train_base, "LR = 0.02\n")
    diff_b = _unified_diff("model.py", model_base, "HIDDEN = 128\n")
    parent_a = Candidate(candidate_id="pa", diff=diff_a, source_revision="r1", family="f1")
    parent_b = Candidate(candidate_id="pb", diff=diff_b, source_revision="r1", family="f2")

    captured: list[dict[str, Any]] = []

    async def gen(prompt: str, schema: dict[str, Any], seed: int) -> str:
        captured.append(json.loads(prompt))
        return json.dumps(
            {
                "edits": [{"path": "model.py", "before": "HIDDEN = 64", "after": "HIDDEN = 128"}],
                "rationale": "Port model capacity change onto parent_a",
            }
        )

    op = CodeCrossover(
        gen,
        "lower loss",
        paths=["train.py", "model.py"],
        repo_dir=tmp_path,
        revision="r1",
    )
    (synth,) = await op.propose(SPEC, [parent_a, parent_b], 1)
    assert synth.parents == ("pa", "pb")
    assert synth.diff is not None
    reconstructed = _apply_unified_diff(
        {"train.py": train_base, "model.py": model_base}, synth.diff
    )
    assert reconstructed == {"train.py": "LR = 0.02\n", "model.py": "HIDDEN = 128\n"}
    assert captured[0]["parent_a"]["current_files"]["train.py"] == "LR = 0.02\n"
    assert captured[0]["parent_b"]["current_files"]["model.py"] == "HIDDEN = 128\n"


async def test_code_crossover_prefers_distinct_families_and_handles_lt_two_parents() -> None:
    base_source = "A = 1\nB = 1\nC = 1\n"
    p1 = Candidate(
        candidate_id="p1",
        family="fam-1",
        diff=_unified_diff("m.py", base_source, "A = 2\nB = 1\nC = 1\n"),
        source_revision="r1",
    )
    p2 = Candidate(
        candidate_id="p2",
        family="fam-1",
        diff=_unified_diff("m.py", base_source, "A = 1\nB = 2\nC = 1\n"),
        source_revision="r1",
    )
    p3 = Candidate(
        candidate_id="p3",
        family="fam-2",
        diff=_unified_diff("m.py", base_source, "A = 1\nB = 1\nC = 2\n"),
        source_revision="r1",
    )

    calls = 0
    seen_pairs: list[tuple[str, str]] = []

    async def gen(prompt: str, schema: dict[str, Any], seed: int) -> str:
        nonlocal calls
        calls += 1
        data = json.loads(prompt)
        seen_pairs.append((data["parent_a"]["candidate_id"], data["parent_b"]["candidate_id"]))
        return json.dumps({"before": "C = 1", "after": "C = 2", "rationale": "merge"})

    op = CodeCrossover(gen, "improve", path="m.py", source=base_source, revision="r1")

    # Fewer than 2 distinct parents returns [] without calling the model.
    assert await op.propose(SPEC, [], 2) == []
    assert await op.propose(SPEC, [p1], 2) == []
    p1_dup = replace(p1, candidate_id="p1-copy")
    assert await op.propose(SPEC, [p1, p1_dup], 2) == []
    assert calls == 0

    # With [p1(fam-1), p2(fam-1), p3(fam-2)], cross-family pair (p1, p3) is selected first.
    (child_cand,) = await op.propose(SPEC, [p1, p2, p3], 1)
    assert seen_pairs == [("p1", "p3")]
    assert child_cand.parents == ("p1", "p3")


async def test_code_crossover_syntax_check_retry_and_deduplication() -> None:
    base_source = "X = 1\nY = 1\n"
    pa = Candidate(
        candidate_id="pa",
        diff=_unified_diff("m.py", base_source, "X = 2\nY = 1\n"),
        source_revision="r1",
    )
    pb = Candidate(
        candidate_id="pb",
        diff=_unified_diff("m.py", base_source, "X = 1\nY = 2\n"),
        source_revision="r1",
    )

    attempts = 0
    retry_prompts: list[dict[str, Any]] = []

    async def bad_syntax_then_fix(prompt: str, schema: dict[str, Any], seed: int) -> str:
        nonlocal attempts
        attempts += 1
        retry_prompts.append(json.loads(prompt))
        if attempts == 1:
            return json.dumps({"before": "Y = 1", "after": "Y = (", "rationale": "broken"})
        return json.dumps({"before": "Y = 1", "after": "Y = 2", "rationale": "fixed"})

    op = CodeCrossover(
        bad_syntax_then_fix,
        "improve",
        path="m.py",
        source=base_source,
        revision="r1",
        max_edit_retries=1,
    )
    (fixed,) = await op.propose(SPEC, [pa, pb], 1)
    assert attempts == 2
    assert "SyntaxError" in retry_prompts[1]["previous_error"]
    assert fixed.parents == ("pa", "pb")
    assert op.errors == 0

    # Deduplication when k=2 produces identical diffs.
    async def same_edit(prompt: str, schema: dict[str, Any], seed: int) -> str:
        return json.dumps({"before": "Y = 1", "after": "Y = 2", "rationale": "same"})

    op_dup = CodeCrossover(same_edit, "improve", path="m.py", source=base_source, revision="r1")
    deduped = await op_dup.propose(SPEC, [pa, pb], 2)
    assert len(deduped) == 1

    # No-op reproducing parent_a or parent_b diff is filtered out.
    async def revert_to_pb(prompt: str, schema: dict[str, Any], seed: int) -> str:
        return json.dumps({"before": "X = 2\nY = 1", "after": "X = 1\nY = 2", "rationale": "pb"})

    op_noop = CodeCrossover(revert_to_pb, "improve", path="m.py", source=base_source, revision="r1")
    assert await op_noop.propose(SPEC, [pa, pb], 1) == []


async def test_portfolio_gates_code_crossover_until_two_parents_exist() -> None:
    base_source = "X = 1\nY = 1\n"
    crossover_calls = 0

    async def diff_gen(prompt: str, schema: dict[str, Any], seed: int) -> str:
        return json.dumps({"before": "X = 1", "after": "X = 2", "rationale": "edit x"})

    async def cross_gen(prompt: str, schema: dict[str, Any], seed: int) -> str:
        nonlocal crossover_calls
        crossover_calls += 1
        payload = json.loads(prompt)
        if "X = 1" in payload["parent_a"]["current_file"]:
            return json.dumps({"before": "X = 1", "after": "X = 2", "rationale": "combine"})
        return json.dumps({"before": "Y = 1", "after": "Y = 2", "rationale": "combine"})

    op_diff = CodeDiff(diff_gen, "improve", path="m.py", source=base_source, revision="r1")
    op_cross = CodeCrossover(cross_gen, "improve", path="m.py", source=base_source, revision="r1")

    seed_a = Candidate(
        candidate_id="seed-a",
        diff=_unified_diff("m.py", base_source, "X = 2\nY = 1\n"),
        source_revision="r1",
    )
    seed_b = Candidate(
        candidate_id="seed-b",
        diff=_unified_diff("m.py", base_source, "X = 1\nY = 2\n"),
        source_revision="r1",
    )

    spec = replace(SPEC, candidates=())
    portfolio = SearchPortfolio(
        spec,
        {"llm-code-diff": op_diff, "llm-code-crossover": op_cross},
        context_policy=ContextPolicy(blind=False, coordination=False),
    )

    # With only 1 parent in archive, llm-code-crossover must NOT be called.
    archive_one = [_obs(seed_a, 0.5)]
    _ = await portfolio.ask(spec, archive_one, 1)
    assert crossover_calls == 0

    # Once a second distinct parent arrives, llm-code-crossover becomes eligible.
    archive_two = [*archive_one, _obs(seed_b, 0.4)]
    batch = await portfolio.ask(spec, archive_two, 1)
    assert crossover_calls == 1
    assert len(batch) == 1
    assert batch[0].operator == "llm-code-crossover"
    assert batch[0].parents == ("seed-b", "seed-a")
    assert batch[0].diff is not None
    assert _apply_unified_diff({"m.py": base_source}, batch[0].diff) == {"m.py": "X = 2\nY = 2\n"}


# --- 3. SearchOptions wiring for llm-code-crossover ---


def test_search_options_wires_code_crossover(tmp_path: Path) -> None:
    (tmp_path / "train.py").write_text("LR = 0.01\n", encoding="utf-8")
    (tmp_path / "model.py").write_text("D = 64\n", encoding="utf-8")
    spec = replace(SPEC, task_dir=str(tmp_path))

    # Inferred defaults when path is set.
    inferred = SearchOptions.model_validate(
        {"path": "train.py", "model": "qwen2.5", "objective": "lower loss"}
    )
    assert inferred.operators == ["llm-code-diff", "llm-code-crossover"]
    portfolio = inferred.build(spec)
    assert isinstance(portfolio.operators["llm-code-diff"], CodeDiff)
    assert isinstance(portfolio.operators["llm-code-crossover"], CodeCrossover)
    assert portfolio.operators["llm-code-diff"].revision == (
        portfolio.operators["llm-code-crossover"].revision
    )

    # Explicit llm-code-crossover with inline source + path.
    inline = SearchOptions.model_validate(
        {
            "operators": ["llm-code-crossover"],
            "path": "train.py",
            "source": "LR = 0.01\n",
            "revision": "rev-inline",
            "model": "qwen2.5",
            "objective": "lower loss",
        }
    ).build(spec)
    op_inline = inline.operators["llm-code-crossover"]
    assert isinstance(op_inline, CodeCrossover)
    assert op_inline.revision == "rev-inline"
    assert op_inline.source == "LR = 0.01\n"

    # Explicit llm-code-crossover with multi-file paths.
    multi = SearchOptions.model_validate(
        {
            "operators": ["llm-code-crossover"],
            "paths": ["train.py", "model.py"],
            "model": "qwen2.5",
            "objective": "lower loss",
        }
    ).build(spec)
    op_multi = multi.operators["llm-code-crossover"]
    assert isinstance(op_multi, CodeCrossover)
    assert op_multi.paths == ("train.py", "model.py")

    # Missing path / paths raises ValueError.
    with pytest.raises(ValueError, match="requires path or paths"):
        SearchOptions.model_validate(
            {
                "operators": ["llm-code-crossover"],
                "model": "qwen2.5",
                "objective": "lower loss",
            }
        ).build(spec)
