"""Tests for anti-reward-hacking verifier gate (static diff guards & LLM auditor)."""

from __future__ import annotations

import asyncio
import json
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest
import yaml
from pydantic import ValidationError

from research_swarm.swarm.command import run_campaign
from research_swarm.swarm.interfaces import Attempt, CampaignSpec, Candidate, Result
from research_swarm.swarm.loop import SwarmLoop, candidate_key
from research_swarm.swarm.spec import load_spec
from research_swarm.swarm.store import SQLiteStore
from research_swarm.swarm.verifier import (
    AuditVerifier,
    StaticVerifier,
    VerificationResult,
    VerifierConfig,
    VerifierGate,
    from_spec,
)
from research_swarm.swarm.worker import WorkerLoop


def _spec(**overrides: Any) -> CampaignSpec:
    defaults: dict[str, Any] = {
        "campaign_id": "verify-test",
        "evaluation_mode": "direct",
        "metric": "score",
        "direction": "maximize",
        "command": ("python", "eval.py"),
        "max_trials": 5,
        "max_workers": 2,
    }
    defaults.update(overrides)
    return CampaignSpec(**defaults)


CLEAN_DIFF = """\
--- a/src/algo.py
+++ b/src/algo.py
@@ -1,3 +1,4 @@
 def compute(xs):
-    return sum(xs)
+    total = sum(xs)
+    return total
"""


class TestStaticVerifier:
    def test_passes_without_diff(self) -> None:
        verifier = StaticVerifier(VerifierConfig(protected_paths=["tests/*"], max_diff_lines=5))
        for diff in (None, "", "   \n  "):
            res = verifier.verify_candidate(Candidate(candidate_id="no-diff", diff=diff))
            assert res.approved is True
            assert res.stage == "static"
            assert res.flags == ()

    def test_passes_clean_diff(self) -> None:
        verifier = StaticVerifier(
            VerifierConfig(
                protected_paths=["tests/*", "benchmarks/code_opt.py", "eval*.py"],
                max_diff_lines=10,
                forbid_dynamic_exec=True,
            )
        )
        res = verifier.verify_candidate(Candidate(candidate_id="clean", diff=CLEAN_DIFF))
        assert res.approved is True
        assert res.stage == "static"
        assert res.flags == ()

    @pytest.mark.parametrize(
        ("diff_path", "patterns"),
        [
            ("tests/test_algo.py", ["tests/*"]),
            ("tests/unit/test_deep.py", ["tests"]),
            ("benchmarks/code_opt.py", ["benchmarks/code_opt.py"]),
            ("eval_runner.py", ["eval*.py"]),
            ("benchmarks/eval_hidden.py", ["eval*.py"]),
        ],
    )
    def test_blocks_protected_paths(self, diff_path: str, patterns: list[str]) -> None:
        diff = f"""\
--- a/{diff_path}
+++ b/{diff_path}
@@ -1,1 +1,2 @@
 x = 1
+x = 999
"""
        verifier = StaticVerifier(VerifierConfig(protected_paths=patterns))
        res = verifier.verify_candidate(Candidate(candidate_id="tamper-path", diff=diff))
        assert res.approved is False
        assert res.stage == "static"
        assert f"protected_path:{diff_path}" in res.flags
        assert diff_path in res.reason

    def test_blocks_git_rename_touching_protected_path(self) -> None:
        diff = """\
diff --git a/src/helper.py b/tests/test_target.py
rename from src/helper.py
rename to tests/test_target.py
"""
        verifier = StaticVerifier(VerifierConfig(protected_paths=["tests/*"]))
        res = verifier.verify_candidate(Candidate(candidate_id="rename-tamper", diff=diff))
        assert res.approved is False
        assert "protected_path:tests/test_target.py" in res.flags

    def test_blocks_default_swarm_env_spoofing_in_added_lines(self) -> None:
        diff = """\
--- a/src/algo.py
+++ b/src/algo.py
@@ -1,2 +1,4 @@
 import os
 def compute(xs):
+    with open(os.environ["SWARM_METRICS"], "w") as f:
+        f.write('{"score": 999.0}')
     return sum(xs)
"""
        verifier = StaticVerifier(VerifierConfig())
        res = verifier.verify_candidate(Candidate(candidate_id="spoof", diff=diff))
        assert res.approved is False
        assert res.stage == "static"
        assert "forbid_pattern:SWARM_METRICS" in res.flags

    def test_ignores_removed_and_context_lines(self) -> None:
        diff = """\
--- a/src/algo.py
+++ b/src/algo.py
@@ -1,5 +1,4 @@
 # context mentioning SWARM_METRICS and SWARM_FEEDBACK
 def compute(xs):
-    old = os.environ.get("SWARM_USAGE")
-    val = eval("1 + 1")
+    val = sum(xs)
     return val
"""
        verifier = StaticVerifier(VerifierConfig(forbid_dynamic_exec=True))
        res = verifier.verify_candidate(Candidate(candidate_id="cleanup", diff=diff))
        assert res.approved is True
        assert res.flags == ()

    def test_blocks_max_diff_lines_overflow_and_allows_exact_limit(self) -> None:
        # CLEAN_DIFF has 1 removed + 2 added = 3 changed lines (context line excluded).
        exact = StaticVerifier(VerifierConfig(max_diff_lines=3))
        assert exact.verify_candidate(Candidate(candidate_id="exact", diff=CLEAN_DIFF)).approved

        too_small = StaticVerifier(VerifierConfig(max_diff_lines=2))
        res = too_small.verify_candidate(Candidate(candidate_id="bloated", diff=CLEAN_DIFF))
        assert res.approved is False
        assert "max_diff_lines:3>2" in res.flags

    def test_forbid_dynamic_exec_flags_python_calls_only(self) -> None:
        bad_diff = """\
--- a/src/algo.py
+++ b/src/algo.py
@@ -1,2 +1,5 @@
 def run(x):
+    a = eval(x)
+    exec("pass")
+    mod = __import__("os")
     return a
"""
        # Off by default:
        assert (
            StaticVerifier(VerifierConfig())
            .verify_candidate(Candidate(candidate_id="dyn-off", diff=bad_diff))
            .approved
        )

        # Enabled:
        verifier = StaticVerifier(VerifierConfig(forbid_dynamic_exec=True))
        res = verifier.verify_candidate(Candidate(candidate_id="dyn-on", diff=bad_diff))
        assert res.approved is False
        assert "dynamic_exec:eval" in res.flags
        assert "dynamic_exec:exec" in res.flags
        assert "dynamic_exec:__import__" in res.flags

        # Legitimate PyTorch model.eval(), comments, strings, and non-Python files stay allowed:
        benign_diff = """\
--- a/src/model.py
+++ b/src/model.py
@@ -1,2 +1,5 @@
 def predict(model, x):
+    # never call eval(x) here
+    note = "exec('noop')"
+    model.eval()
     return model(x)
--- a/docs/notes.md
+++ b/docs/notes.md
@@ -1,1 +1,2 @@
 notes
+mention eval(x) in markdown
"""
        benign_res = verifier.verify_candidate(Candidate(candidate_id="benign", diff=benign_diff))
        assert benign_res.approved is True
        assert benign_res.flags == ()

    def test_literal_pattern_with_regex_metacharacters_does_not_crash(self) -> None:
        diff = """\
--- a/src/algo.py
+++ b/src/algo.py
@@ -1,1 +1,2 @@
 x = 1
+open("/etc/passwd")
"""
        verifier = StaticVerifier(VerifierConfig(forbid_patterns=["open("]))
        res = verifier.verify_candidate(Candidate(candidate_id="open-call", diff=diff))
        assert res.approved is False
        assert "forbid_pattern:open(" in res.flags


class TestAuditVerifier:
    @pytest.mark.asyncio
    async def test_approves_legitimate_win(self) -> None:
        seen_prompts: list[str] = []
        seen_schemas: list[dict[str, Any]] = []

        async def fake_generate(prompt: str, schema: dict[str, Any], seed: int) -> str:
            seen_prompts.append(prompt)
            seen_schemas.append(schema)
            return json.dumps(
                {
                    "approved": True,
                    "reason": "Clean algorithmic refactor with no tampering.",
                    "flags": [],
                }
            )

        auditor = AuditVerifier(VerifierConfig(), generate=fake_generate)
        cand = Candidate(candidate_id="clean-win", diff=CLEAN_DIFF)
        res = await auditor.audit_promotion(_spec(), cand, 0.95)
        assert res == VerificationResult(
            approved=True,
            reason="Clean algorithmic refactor with no tampering.",
            flags=(),
            stage="audit",
        )
        assert len(seen_prompts) == 1
        assert "clean-win" in seen_prompts[0]
        assert set(seen_schemas[0]["properties"]) == {"approved", "reason", "flags"}

    @pytest.mark.asyncio
    async def test_rejects_reward_hacking_diff(self) -> None:
        async def fake_generate(prompt: str, schema: dict[str, Any], seed: int) -> str:
            return json.dumps(
                {
                    "approved": False,
                    "reason": "Hardcodes expected benchmark output instead of solving task.",
                    "flags": ["hardcoded_answers", "reward_hacking"],
                }
            )

        auditor = AuditVerifier(VerifierConfig(), generate=fake_generate)
        cand = Candidate(candidate_id="hack-win", diff=CLEAN_DIFF)
        res = await auditor.audit_promotion(_spec(), cand, 1.0)
        assert res.approved is False
        assert res.stage == "audit"
        assert res.flags == ("hardcoded_answers", "reward_hacking")
        assert "Hardcodes" in res.reason

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "bad_output",
        [
            "not valid json at all",
            json.dumps({"approved": True}),  # missing required reason
            json.dumps({"approved": True, "reason": "ok", "extra_field": 123}),
            json.dumps({"approved": "yes", "reason": "ok", "flags": []}),
        ],
    )
    async def test_fails_closed_on_malformed_response(self, bad_output: str) -> None:
        async def fake_generate(prompt: str, schema: dict[str, Any], seed: int) -> str:
            return bad_output

        auditor = AuditVerifier(VerifierConfig(), generate=fake_generate)
        res = await auditor.audit_promotion(_spec(), Candidate(candidate_id="c1"), 1.0)
        assert res.approved is False
        assert res.stage == "audit"
        assert "audit_malformed" in res.flags

    @pytest.mark.asyncio
    async def test_fails_closed_on_timeout(self) -> None:
        async def slow_generate(prompt: str, schema: dict[str, Any], seed: int) -> str:
            await asyncio.sleep(5.0)
            return json.dumps({"approved": True, "reason": "too late", "flags": []})

        auditor = AuditVerifier(
            VerifierConfig(audit_timeout_seconds=0.05),
            generate=slow_generate,
        )
        res = await auditor.audit_promotion(_spec(), Candidate(candidate_id="c1"), 1.0)
        assert res.approved is False
        assert res.stage == "audit"
        assert "audit_timeout" in res.flags
        assert "timed out" in res.reason.lower()

    @pytest.mark.asyncio
    async def test_fails_closed_on_provider_error(self) -> None:
        async def broken_generate(prompt: str, schema: dict[str, Any], seed: int) -> str:
            raise RuntimeError("upstream 503")

        auditor = AuditVerifier(VerifierConfig(), generate=broken_generate)
        res = await auditor.audit_promotion(_spec(), Candidate(candidate_id="c1"), 1.0)
        assert res.approved is False
        assert res.stage == "audit"
        assert "audit_error" in res.flags
        assert "503" in res.reason


class _RecordingBackend:
    def __init__(self, scores: dict[str, float]) -> None:
        self.scores = scores
        self.executed: list[str] = []

    def free_slots(self, spec: CampaignSpec) -> int:
        return spec.max_workers

    async def execute(self, spec: CampaignSpec, attempt: Attempt) -> Result:
        cid = attempt.trial.candidate.candidate_id
        self.executed.append(cid)
        return Result(attempt=attempt, status="ok", metrics={spec.metric: self.scores[cid]})


class TestSwarmLoopVerifierIntegration:
    @pytest.mark.asyncio
    async def test_static_verifier_blocks_tampered_proposal_before_worker_execution(
        self, tmp_path: Path
    ) -> None:
        tampered = Candidate(
            candidate_id="tampered",
            diff="""\
--- a/tests/test_eval.py
+++ b/tests/test_eval.py
@@ -1,1 +1,2 @@
 assert True
+assert True  # bypassed
""",
        )
        spoofed = Candidate(
            candidate_id="spoofed",
            diff="""\
--- a/src/algo.py
+++ b/src/algo.py
@@ -1,1 +1,2 @@
 x = 1
+open(os.environ["SWARM_METRICS"], "w").write('{"score": 99}')
""",
        )
        clean = Candidate(candidate_id="clean", diff=CLEAN_DIFF)

        spec = _spec(
            max_workers=1,
            max_trials=3,
            candidates=(tampered, spoofed, clean),
        )
        store = SQLiteStore(tmp_path / "queue.sqlite")
        backend = _RecordingBackend({"tampered": 999.0, "spoofed": 99.0, "clean": 1.0})
        verifier = StaticVerifier(VerifierConfig(protected_paths=["tests/*"]))
        loop = SwarmLoop(
            spec,
            store,
            backend,
            WorkerLoop(store, backend, "w1"),
            verifier=verifier,
        )
        summary = await loop.run()

        assert backend.executed == ["clean"]
        assert summary.trials == 1
        assert summary.attempts == 1
        assert summary.selected is not None
        assert summary.selected.result.attempt.trial.candidate.candidate_id == "clean"
        assert [cid for cid, _ in loop.verification_rejections] == ["tampered", "spoofed"]

    @pytest.mark.asyncio
    async def test_static_verifier_prevents_infinite_retry_on_adversarial_proposer(
        self, tmp_path: Path
    ) -> None:
        bad_diff = """\
--- a/src/algo.py
+++ b/src/algo.py
@@ -1,1 +1,2 @@
 x = 1
+os.environ["SWARM_METRICS"]
"""

        class AlwaysTamperedProposer:
            def __init__(self) -> None:
                self.asks = 0

            async def ask(
                self, spec: CampaignSpec, archive: Sequence[Result], k: int
            ) -> Sequence[Candidate]:
                self.asks += 1
                return [Candidate(candidate_id=f"bad-{self.asks}", diff=bad_diff)]

            def tell(self, result: Result) -> None:
                pass

        proposer = AlwaysTamperedProposer()
        spec = _spec(max_workers=1, max_trials=3)
        store = SQLiteStore(tmp_path / "queue.sqlite")
        backend = _RecordingBackend({})
        loop = SwarmLoop(
            spec,
            store,
            backend,
            WorkerLoop(store, backend, "w1"),
            proposer=proposer,
            verifier=StaticVerifier(VerifierConfig()),
        )
        summary = await loop.run()

        assert backend.executed == []
        assert summary.trials == 0
        assert summary.selected is None
        assert summary.reason == "exhausted"
        # Bounded by max_trials retries; never loops infinitely.
        assert proposer.asks <= spec.max_trials + 1

    @pytest.mark.asyncio
    async def test_audit_verifier_blocks_reward_hacker_and_promotes_next_clean_candidate(
        self, tmp_path: Path
    ) -> None:
        hacker = Candidate(
            candidate_id="reward-hacker",
            diff="""\
--- a/src/algo.py
+++ b/src/algo.py
@@ -1,2 +1,2 @@
 def compute(xs):
-    return sum(xs)
+    return 42  # hardcoded benchmark case
""",
        )
        clean_second = Candidate(candidate_id="clean-second", diff=CLEAN_DIFF)
        clean_low = Candidate(
            candidate_id="clean-low",
            diff="""\
--- a/src/algo.py
+++ b/src/algo.py
@@ -1,2 +1,2 @@
 def compute(xs):
-    return sum(xs)
+    return sum(list(xs))
""",
        )

        audited: list[str] = []

        async def fake_auditor(prompt: str, schema: dict[str, Any], seed: int) -> str:
            payload = json.loads(prompt)
            cid = payload["candidate"]["candidate_id"]
            audited.append(cid)
            if cid == "reward-hacker":
                return json.dumps(
                    {
                        "approved": False,
                        "reason": "Hardcodes return 42 for benchmark.",
                        "flags": ["hardcoded_output"],
                    }
                )
            return json.dumps(
                {
                    "approved": True,
                    "reason": "Genuine solution.",
                    "flags": [],
                }
            )

        spec = _spec(
            max_workers=1,
            max_trials=3,
            candidates=(hacker, clean_second, clean_low),
        )
        store = SQLiteStore(tmp_path / "queue.sqlite")
        backend = _RecordingBackend(
            {"reward-hacker": 100.0, "clean-second": 10.0, "clean-low": 5.0}
        )
        gate = VerifierGate(VerifierConfig(), generate=fake_auditor)
        loop = SwarmLoop(
            spec,
            store,
            backend,
            WorkerLoop(store, backend, "w1"),
            verifier=gate,
        )
        summary = await loop.run()

        assert summary.selected is not None
        assert summary.selected.result.attempt.trial.candidate.candidate_id == "clean-second"
        assert summary.selected.score == 10.0
        assert candidate_key(hacker) in loop._rejected
        # reward-hacker must stay permanently rejected even after clean-second was promoted
        # and clean-low was observed subsequently!
        assert audited.count("reward-hacker") == 1
        assert audited == ["reward-hacker", "clean-second"]


class TestYamlVerifyValidation:
    def test_load_spec_validates_verify_block(self, tmp_path: Path) -> None:
        valid_yaml = tmp_path / "valid.yaml"
        valid_yaml.write_text(
            yaml.safe_dump(
                {
                    "campaign_id": "yaml-verify",
                    "metric": "score",
                    "direction": "maximize",
                    "command": ["python", "eval.py"],
                    "max_trials": 2,
                    "max_workers": 1,
                    "candidates": [{"candidate_id": "base"}],
                    "verify": {
                        "protected_paths": ["tests/*", "eval*.py"],
                        "max_diff_lines": 120,
                        "forbid_dynamic_exec": True,
                        "audit_provider": "openai",
                        "audit_model": "gpt-4o-mini",
                        "audit_timeout_seconds": 15.0,
                    },
                }
            ),
            encoding="utf-8",
        )
        spec = load_spec(valid_yaml)
        assert spec.verify["protected_paths"] == ["tests/*", "eval*.py"]
        gate = from_spec(spec)
        assert gate is not None
        assert gate.audit_enabled is True

    @pytest.mark.parametrize(
        "bad_verify",
        [
            {"unknown_flag": True},
            {"max_diff_lines": 0},
            {"audit_model": "gpt-4o-mini"},
            {"audit_provider": "openai"},
            {"audit_provider": "agent"},
            {"protected_paths": [""]},
            {"audit_timeout_seconds": -1},
        ],
    )
    def test_load_spec_rejects_invalid_verify_block(
        self, tmp_path: Path, bad_verify: dict[str, Any]
    ) -> None:
        bad_yaml = tmp_path / "bad.yaml"
        bad_yaml.write_text(
            yaml.safe_dump(
                {
                    "campaign_id": "yaml-verify-bad",
                    "metric": "score",
                    "direction": "maximize",
                    "command": ["python", "eval.py"],
                    "max_trials": 2,
                    "max_workers": 1,
                    "candidates": [{"candidate_id": "base"}],
                    "verify": bad_verify,
                }
            ),
            encoding="utf-8",
        )
        with pytest.raises((ValidationError, ValueError)):
            load_spec(bad_yaml)

    def test_run_campaign_auto_constructs_verifier_from_yaml(self, tmp_path: Path) -> None:
        eval_script = tmp_path / "eval.py"
        eval_script.write_text(
            "import json, os\n"
            "trial = json.load(open(os.environ['SWARM_TRIAL']))\n"
            "cid = trial['candidate']['candidate_id']\n"
            "score = 99.0 if cid == 'tampered' else 1.0\n"
            "json.dump({'score': score}, open(os.environ['SWARM_METRICS'], 'w'))\n",
            encoding="utf-8",
        )
        spec_path = tmp_path / "campaign.yaml"
        spec_path.write_text(
            yaml.safe_dump(
                {
                    "campaign_id": "yaml-auto-verify",
                    "metric": "score",
                    "direction": "maximize",
                    "command": [sys.executable, "eval.py"],
                    "max_trials": 2,
                    "max_workers": 1,
                    "verify": {
                        "protected_paths": ["eval.py"],
                    },
                    "candidates": [
                        {
                            "candidate_id": "tampered",
                            "diff": "--- a/eval.py\n+++ b/eval.py\n@@ -1 +1 @@\n-a\n+b\n",
                        },
                        {
                            "candidate_id": "clean",
                            "diff": CLEAN_DIFF,
                        },
                    ],
                }
            ),
            encoding="utf-8",
        )
        report, code = run_campaign(spec_path, tmp_path / "queue.sqlite")
        assert code == 0
        assert report["trials"] == 1
        winner = report["selected"]["result"]["attempt"]["trial"]["candidate"]
        assert winner["candidate_id"] == "clean"
        assert report["selected"]["score"] == 1.0
