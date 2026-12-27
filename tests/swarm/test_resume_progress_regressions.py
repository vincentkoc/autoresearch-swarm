"""Progress, verifier recovery, and focused coverage of recent backend fixes."""

from __future__ import annotations

import io
import json
import random
import sys
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from research_swarm.swarm.backends.local import LocalBackend
from research_swarm.swarm.cli_ux import campaign_status, make_progress_printer, render_status
from research_swarm.swarm.interfaces import Candidate
from research_swarm.swarm.loop import SwarmLoop
from research_swarm.swarm.operators.novelty import NoveltyFilter, _jaccard
from research_swarm.swarm.operators.providers import ClaudeCLI
from research_swarm.swarm.store import SQLiteStore
from research_swarm.swarm.verifier import VerifierConfig, VerifierGate
from research_swarm.swarm.worker import WorkerLoop
from tests.swarm.test_cli_ux import _cli, _make_result, _write_param_campaign
from tests.swarm.test_local_backend import make_attempt, make_spec
from tests.swarm.test_verifier import _RecordingBackend, _spec


@pytest.mark.parametrize("entry", [["run"], ["swarm", "run"]])
@pytest.mark.parametrize("quiet", [True, False])
def test_both_run_commands_emit_elapsed_progress_and_respect_quiet(
    tmp_path: Path,
    entry: list[str],
    quiet: bool,
) -> None:
    spec = _write_param_campaign(tmp_path)
    args = [*entry, str(spec), "--db", str(tmp_path / "queue.sqlite")]
    if quiet:
        args.append("--quiet")
    code, out, err = _cli(args)
    assert code == 0, err
    assert json.loads(out)["attempts"] == 4
    if quiet:
        assert err == ""
    else:
        assert err.count("elapsed=") == 4
        assert "[4/5]" in err and "★ BEST" in err


def test_progress_elapsed_uses_measured_result_not_callback_time() -> None:
    stream = io.StringIO()
    printer = make_progress_printer(stream=stream)
    assert printer is not None
    printer(replace(_make_result("ok", metrics={"score": 1.0}), elapsed_seconds=6.0), None, 1, 3)
    printer(
        replace(_make_result("bad", status="failed", error="bad score"), elapsed_seconds=1.25),
        None,
        2,
        3,
    )
    printer(_make_result("old", metrics={"score": 1.0}), None, 3, 3)
    lines = stream.getvalue().splitlines()
    assert "elapsed=6.0s" in lines[0]
    assert "elapsed=1.2s" in lines[1]
    assert "elapsed=" not in lines[2]


async def test_static_and_audit_rejections_survive_resume_without_reauditing(
    tmp_path: Path,
) -> None:
    audit_calls: list[str] = []

    async def audit(prompt: str, schema: dict[str, Any], seed: int) -> str:
        audit_calls.append(prompt)
        return json.dumps({"approved": False, "reason": "untrusted improvement", "flags": []})

    candidate = Candidate(candidate_id="audit-reject", text="suspicious result")
    tamper = Candidate(
        candidate_id="static-reject",
        diff="--- a/eval.py\n+++ b/eval.py\n@@ -1 +1 @@\n-x = 1\n+x = 999\n",
    )
    spec = _spec(max_workers=1, max_trials=2, candidates=(tamper, candidate))
    store = SQLiteStore(tmp_path / "queue.sqlite")
    backend = _RecordingBackend({"audit-reject": 99.0})
    verifier = VerifierGate(VerifierConfig(protected_paths=["eval.py"]), generate=audit)

    def loop() -> SwarmLoop:
        reopened = SQLiteStore(store.path)
        return SwarmLoop(
            spec,
            reopened,
            backend,
            WorkerLoop(reopened, backend, "w"),
            verifier=verifier,
        )

    summary = await loop().run()
    assert summary.trials == summary.attempts == 1
    assert summary.selected is None
    assert len(audit_calls) == 1
    counts = {"static": 1, "audit": 1, "total": 2}
    assert campaign_status(store.path)["verifier_rejections"] == counts
    await loop().run()
    assert len(audit_calls) == 1
    status = campaign_status(store.path)
    assert status["verifier_rejections"] == counts
    assert "Verifier: 2 rejected (static=1, audit=1)" in render_status(status)


@pytest.mark.parametrize("lightweight", [True, False])
async def test_claude_lightweight_flags_reach_real_child(tmp_path: Path, lightweight: bool) -> None:
    child = tmp_path / "provider.py"
    child.write_text(
        "#!" + sys.executable + "\n"
        "import json, sys\n"
        "args = sys.argv[1:]\n"
        f"assert ('--tools' in args) is {lightweight!r}\n"
        f"assert ('--strict-mcp-config' in args) is {lightweight!r}\n"
        f"assert ('--disable-slash-commands' in args) is {lightweight!r}\n"
        f"assert ('--no-session-persistence' in args) is {lightweight!r}\n"
        "if '--tools' in args: assert args[args.index('--tools') + 1] == ''\n"
        "assert args[args.index('--effort') + 1] == 'low'\n"
        "assert args[args.index('--model') + 1] == 'synthetic'\n"
        "assert 'task' in args[-1]\n"
        "print(json.dumps({'content': 'result', 'rationale': 'test'}))\n",
        encoding="utf-8",
    )
    child.chmod(0o755)
    provider = ClaudeCLI(
        model="synthetic",
        binary=str(child),
        lightweight=lightweight,
        effort=" low ",
        timeout=5,
    )
    raw = await provider(
        "task",
        {
            "type": "object",
            "properties": {"content": {"type": "string"}},
        },
        1,
    )
    assert json.loads(raw)["content"] == "result"


async def test_overlay_src_import_precedes_original_and_keeps_inherited_pythonpath(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project = tmp_path / "project"
    src = project / "src"
    src.mkdir(parents=True)
    (src / "synthetic_model.py").write_text("VALUE = 1\n", encoding="utf-8")
    inherited = tmp_path / "inherited"
    inherited.mkdir()
    (inherited / "synthetic_helper.py").write_text("VALUE = 3\n", encoding="utf-8")
    monkeypatch.setenv("PYTHONPATH", str(src) + ":" + str(inherited))
    program = (
        "import json, os, synthetic_model, synthetic_helper; from pathlib import Path; "
        "assert Path(synthetic_model.__file__).parent == Path.cwd() / 'src'; "
        "Path(os.environ['SWARM_METRICS']).write_text("
        "json.dumps({'gain': synthetic_model.VALUE + synthetic_helper.VALUE}))"
    )
    spec = replace(make_spec(project, program), apply_diff=True)
    attempt = make_attempt()
    candidate = replace(
        attempt.trial.candidate,
        diff="--- a/src/synthetic_model.py\n+++ b/src/synthetic_model.py\n"
        "@@ -1 +1 @@\n-VALUE = 1\n+VALUE = 7\n",
    )
    attempt = replace(attempt, trial=replace(attempt.trial, candidate=candidate))
    result = await LocalBackend(1).execute(spec, attempt)
    assert result.status == "ok", result.error
    assert result.metrics == {"gain": 10}
    assert (src / "synthetic_model.py").read_text() == "VALUE = 1\n"


def test_novelty_index_matches_exhaustive_scan_after_replacements_and_exclusions() -> None:
    rng = random.Random(19)
    flt = NoveltyFilter(0.8)
    fingerprints = [
        frozenset((str(i),) for i in rng.sample(range(40), rng.randrange(41))) for _ in range(80)
    ] + [frozenset(), frozenset()]
    for index, fp in enumerate(fingerprints):
        flt._store_locked(f"c{index % 25}", fp)
        for query in (fp, fingerprints[index // 2]):
            for excluded in (None, f"c{index % 25}"):
                actual, closest = flt._max_similarity_locked(query, exclude_id=excluded)
                eligible = {
                    cid: _jaccard(query, existing)
                    for cid, existing in flt._fingerprints.items()
                    if cid != excluded
                }
                assert actual == max(eligible.values(), default=0.0)
                if eligible:
                    assert closest in eligible
                    assert eligible[closest] == actual
        # Replacing a candidate must remove the old exact-index entry.
        for key, bucket in flt._exact.items():
            assert bucket
            assert all(flt._fingerprints[cid] == key for cid in bucket)


def test_novelty_exact_ties_keep_original_registration_order_after_overwrite() -> None:
    flt = NoveltyFilter(0.8)
    first = Candidate(candidate_id="first", text="alpha beta gamma delta")
    second = Candidate(candidate_id="second", text="one two three four")
    third = replace(second, candidate_id="third")
    for candidate in (first, second, third):
        flt.register(candidate)
    flt.register(replace(first, text=second.text))
    assert flt.is_novel(second) == (False, 1.0, "first")
    assert flt.check_and_register(second) == (False, 1.0, "first")
    # Moving out of and back into a bucket must not change original precedence.
    flt.register(first)
    assert flt.is_novel(second) == (False, 1.0, "second")
    flt.register(replace(first, text=second.text))
    assert flt.is_novel(third) == (False, 1.0, "first")
