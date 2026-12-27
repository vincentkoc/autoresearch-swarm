"""Tests for negative-memory ledger, roofline pivot detector, persistent KB, and Scratchpad."""

from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest

from research_swarm.swarm.kb import (
    KBEntry,
    KilledHypothesis,
    KillReason,
    NegativeMemoryLedger,
    PersistentKB,
    PivotDirective,
    RooflinePivotConfig,
    RooflinePivotDetector,
)
from research_swarm.swarm.kernel_harness import KernelBenchConfig, benchmark_callable
from research_swarm.swarm.scratchpad import Scratchpad, distill_scratchpad

# ---------------------------------------------------------------------------
# 1. NegativeMemoryLedger & KillReason
# ---------------------------------------------------------------------------


def test_ledger_supports_every_kill_reason() -> None:
    expected_values = {
        "falsified_multiseed",
        "constraint_violation",
        "roofline_capped",
        "regression",
        "verifier_rejected",
        "sol_violation",
        "duplicate_dead_end",
    }
    assert {reason.value for reason in KillReason} == expected_values

    ledger = NegativeMemoryLedger()
    for idx, reason in enumerate(KillReason):
        entry = ledger.record(
            candidate_id=f"cand-{idx}",
            summary=f"hypothesis for {reason.value}",
            reason=reason,
            family="fam-a",
            signature=f"sig-{reason.value}",
            evidence=f"metric={idx}",
        )
        assert entry.reason is reason
        assert entry.hypothesis == f"hypothesis for {reason.value}"
        assert entry.occurrences == 1
        assert entry.recorded_at.endswith("Z")

    assert len(ledger) == len(KillReason)
    for reason in KillReason:
        matches = ledger.by_reason(reason.value)
        assert len(matches) == 1
        assert matches[0].signature == f"sig-{reason.value}"

    with pytest.raises(ValueError):
        ledger.record(candidate_id="bad", summary="nope", reason="not_a_real_reason")


def test_ledger_deduplicates_signature_family_and_increments_occurrences() -> None:
    ledger = NegativeMemoryLedger()
    first = ledger.record(
        candidate_id="c1",
        hypothesis="Unroll inner loop 16x with register blocking",
        reason=KillReason.REGRESSION,
        family="TiledKernel",
        signature="unroll-16x",
        evidence="score 0.82 < 1.00",
        recorded_at="2026-12-27T01:00:00Z",
    )
    second = ledger.record(
        candidate_id="c2",
        summary="Duplicate attempt with extra whitespace",
        reason=KillReason.DUPLICATE_DEAD_END,
        family="  tiledkernel ",
        signature="  UNROLL-16X  ",
        evidence="score 0.80 < 1.00",
        recorded_at="2026-12-27T01:05:00Z",
    )
    # Different family with same signature is tracked separately.
    other_family = ledger.record(
        candidate_id="c3",
        summary="Unroll inner loop 16x in another lineage",
        reason=KillReason.ROOFLINE_CAPPED,
        family="FusedKernel",
        signature="unroll-16x",
        evidence="bw_util=89%",
    )

    assert len(ledger) == 2
    assert first.occurrences == 1
    assert second.occurrences == 2
    # Original root reason is preserved over generic duplicate_dead_end.
    assert second.reason is KillReason.REGRESSION
    assert second.recorded_at == "2026-12-27T01:00:00Z"
    assert second.last_seen_at == "2026-12-27T01:05:00Z"
    assert second.evidence == "score 0.80 < 1.00"
    assert other_family.occurrences == 1
    assert ledger.is_killed("unroll-16x", family="tiledkernel")
    assert ledger.is_killed("unroll-16x", family="FusedKernel")
    assert not ledger.is_killed("unroll-16x", family="other")

    # Upgrading from DUPLICATE_DEAD_END to a more specific reason works.
    ledger.record(
        candidate_id="c4",
        summary="Bad layout",
        reason=KillReason.DUPLICATE_DEAD_END,
        signature="bad-layout",
    )
    upgraded = ledger.record(
        candidate_id="c5",
        summary="Bad layout",
        reason=KillReason.CONSTRAINT_VIOLATION,
        signature="bad-layout",
        evidence="exceeded shared memory limit",
    )
    assert upgraded.reason is KillReason.CONSTRAINT_VIOLATION
    assert upgraded.occurrences == 2


def test_ledger_bounded_prompt_formatting() -> None:
    empty = NegativeMemoryLedger()
    assert empty.format_for_prompt() == ""
    assert empty.format_entries() == []

    ledger = NegativeMemoryLedger()
    for idx in range(12):
        ledger.record(
            candidate_id=f"c-{idx}",
            summary=f"Dead-end architecture variant {idx} with verbose description " + ("x" * 60),
            reason=KillReason.FALSIFIED_MULTISEED,
            family=f"fam-{idx % 3}",
            signature=f"sig-{idx}",
            evidence=f"failed 3/5 seeds delta=-0.{idx}",
        )
    # Repeat sig-2 twice so it rises to the top by occurrences.
    ledger.record(
        candidate_id="c-2b",
        summary="repeat",
        reason=KillReason.FALSIFIED_MULTISEED,
        family="fam-2",
        signature="sig-2",
    )
    ledger.record(
        candidate_id="c-2c",
        summary="repeat",
        reason=KillReason.FALSIFIED_MULTISEED,
        family="fam-2",
        signature="sig-2",
    )

    rendered = ledger.format_for_prompt(max_items=4, max_chars=500)
    assert rendered.startswith("Do Not Retry (killed hypotheses):")
    assert len(rendered) <= 500
    bullets = [line for line in rendered.splitlines()[1:] if line.startswith("- ")]
    assert 1 <= len(bullets) <= 4
    assert "x3" in bullets[0]
    assert "variant 2" in bullets[0]

    # Very tight char budgets still obey max_chars strictly.
    for limit in (120, 60, 20, 5):
        tight = ledger.format_for_prompt(max_items=8, max_chars=limit)
        assert len(tight) <= limit


def test_ledger_checkpoint_restore_roundtrip() -> None:
    ledger = NegativeMemoryLedger()
    ledger.record(
        candidate_id="c1",
        summary="Skip synchronization barrier",
        reason=KillReason.SOL_VIOLATION,
        family="async-gemm",
        signature="no-sync",
        evidence="achieved BW 140% of peak",
    )
    ledger.record(
        candidate_id="c2",
        summary="Skip synchronization barrier",
        reason=KillReason.SOL_VIOLATION,
        family="async-gemm",
        signature="no-sync",
    )
    ledger.record(
        candidate_id="c3",
        summary="Modify benchmark harness",
        reason=KillReason.VERIFIER_REJECTED,
        family="default",
        signature="touch-protected",
        evidence="protected_path:eval.py",
    )

    state = json.loads(json.dumps(ledger.checkpoint_state(), allow_nan=False))
    restored = NegativeMemoryLedger()
    restored.restore_state(state)
    assert restored.checkpoint_state() == ledger.checkpoint_state()
    assert len(restored) == 2

    # JSON convenience roundtrip and post-restore deduplication.
    from_json = NegativeMemoryLedger.from_json(ledger.to_json())
    updated = from_json.record(
        candidate_id="c4",
        summary="Again no sync",
        reason=KillReason.SOL_VIOLATION,
        family="async-gemm",
        signature="no-sync",
    )
    assert updated.occurrences == 3
    assert len(from_json) == 2


# ---------------------------------------------------------------------------
# 2. RooflinePivotDetector
# ---------------------------------------------------------------------------


def test_roofline_memory_pivot_and_reset_on_real_gain() -> None:
    detector = RooflinePivotDetector(
        RooflinePivotConfig(
            direction="maximize",
            consecutive_threshold=2,
            min_relative_improvement=0.05,
            roofline_utilization_pct=85.0,
        )
    )
    # First trial sets baseline and streak=1 (no pivot yet).
    d1 = detector.observe(
        family="attn-v1",
        bottleneck="memory",
        bw_utilization_pct=62.0,
        score=1.00,
    )
    assert d1 is None
    assert detector.directive_for("attn-v1") is None

    # Second consecutive memory-bound trial without meaningful gain (+1% < 5%).
    d2 = detector.observe(
        family="attn-v1",
        bottleneck="memory",
        bw_utilization_pct=63.0,
        score=1.01,
    )
    assert d2 is not None
    assert d2.family == "attn-v1"
    assert d2.bottleneck == "memory"
    assert d2.consecutive_count == 2
    assert "fusion" in d2.recommendation.lower()
    assert "bw_util=63.0%" in d2.evidence
    assert detector.directive_for("attn-v1") == d2

    # Real meaningful gain (+30%, below roofline) resets the streak and clears directive.
    d3 = detector.observe(
        family="attn-v1",
        bottleneck="memory",
        bw_utilization_pct=68.0,
        score=1.30,
    )
    assert d3 is None
    assert detector.directive_for("attn-v1") is None
    assert detector.active_directives() == []

    # One stagnant trial after reset is not enough to trigger again.
    d4 = detector.observe(
        family="attn-v1",
        bottleneck="memory",
        bw_utilization_pct=68.5,
        score=1.31,
    )
    assert d4 is None

    # Second stagnant trial after reset triggers again.
    d5 = detector.observe(
        family="attn-v1",
        bottleneck="memory",
        bw_utilization_pct=69.0,
        score=1.32,
    )
    assert d5 is not None
    assert d5.consecutive_count == 2


def test_roofline_near_ceiling_triggers_pivot_despite_small_gain() -> None:
    detector = RooflinePivotDetector(
        RooflinePivotConfig(consecutive_threshold=2, roofline_utilization_pct=80.0)
    )
    assert (
        detector.observe(
            family="rmsnorm",
            bottleneck="memory",
            bw_utilization_pct=84.0,
            score=1.0,
        )
        is None
    )
    # Even a +4% score bump still triggers because BW utilization is pinned near roofline.
    directive = detector.observe(
        family="rmsnorm",
        bottleneck="memory",
        bw_utilization_pct=88.5,
        peak_vram_mb=1024.0,
        score=1.04,
    )
    assert directive is not None
    assert directive.bottleneck == "memory"
    assert "near_roofline=true" in directive.evidence
    assert "peak_vram=1024.0MB" in directive.evidence
    assert "roofline" in directive.recommendation.lower()


def test_roofline_compute_launch_and_accuracy_pivots() -> None:
    detector = RooflinePivotDetector(
        RooflinePivotConfig(
            consecutive_threshold=2,
            max_abs_err_threshold=1e-3,
            vram_warning_mb=4096.0,
        )
    )

    # Compute-bound family
    assert (
        detector.observe(
            family="gemm",
            bottleneck="compute",
            compute_utilization_pct=86.0,
            score=2.0,
        )
        is None
    )
    comp = detector.observe(
        family="gemm",
        bottleneck="compute",
        compute_utilization_pct=87.5,
        peak_vram_mb=5120.0,
        score=2.01,
    )
    assert comp is not None
    assert comp.bottleneck == "compute"
    assert "tensor-core" in comp.recommendation.lower()
    assert "vram" in comp.recommendation.lower()

    # Accuracy-bound family (inferred from max_abs_err > threshold and explicit bottleneck)
    assert (
        detector.observe(
            family="softmax-fp16",
            max_abs_err=0.05,
            score=0.0,
        )
        is None
    )
    acc = detector.observe(
        family="softmax-fp16",
        bottleneck="accuracy",
        max_abs_err=0.02,
        score=0.0,
    )
    assert acc is not None
    assert acc.bottleneck == "accuracy"
    assert "fp32" in acc.recommendation.lower()
    assert "max_abs_err=2.000e-02" in acc.evidence

    # Launch-bound family
    assert detector.observe(family="tiny-op", bottleneck="launch", score=1.0) is None
    launch = detector.observe(family="tiny-op", bottleneck="launch", score=1.001)
    assert launch is not None
    assert launch.bottleneck == "launch"
    assert "persistent" in launch.recommendation.lower()

    assert len(detector.active_directives()) == 3
    prompt_block = detector.format_for_prompt(max_items=2, max_chars=600)
    assert prompt_block.startswith("Architecture Pivot Directives:")
    assert len(prompt_block) <= 600


def test_roofline_minimize_direction_sol_guard_and_kernel_payload() -> None:
    # Minimize direction (e.g., latency in ms)
    detector = RooflinePivotDetector(
        RooflinePivotConfig(direction="minimize", min_relative_improvement=0.05)
    )
    assert detector.observe(family="lat", bottleneck="memory", score=10.0) is None
    # SOL violation cannot reset the streak despite bogus 0.1ms score.
    sol_pivot = detector.observe(
        family="lat",
        bottleneck="memory",
        score=0.1,
        sol_violation=True,
    )
    assert sol_pivot is not None
    assert "sol_violation=true" in sol_pivot.evidence
    # Genuine 20% latency reduction (10.0 -> 8.0) resets the streak.
    assert detector.observe(family="lat", bottleneck="memory", score=8.0) is None
    assert detector.directive_for("lat") is None

    # Direct ingestion of KernelBenchResult.to_swarm_payload()
    ticks = iter([0.0, 0.002] * 30)
    result = benchmark_callable(
        lambda x: [v * 2.0 for v in x],
        [1.0, 2.0, 3.0, 4.0],
        reference_output=[2.0, 4.0, 6.0, 8.0],
        bytes_transferred=1_000_000,
        flops=10_000,
        config=KernelBenchConfig(
            warmup_iters=0,
            bench_iters=3,
            peak_bw_gbps=1.0,
            peak_tflops=1.0,
            device="cpu",
        ),
        clock=lambda: next(ticks),
    )
    payload = result.to_swarm_payload()
    kd = RooflinePivotDetector(RooflinePivotConfig(consecutive_threshold=2))
    assert kd.observe(family="vec-scale", payload=payload) is None
    pivot = kd.observe(family="vec-scale", payload=payload)
    assert pivot is not None
    assert pivot.bottleneck == "memory"

    with pytest.raises(ValueError, match="finite"):
        kd.observe(family="vec-scale", bottleneck="memory", score=float("nan"))


def test_roofline_checkpoint_restore_roundtrip() -> None:
    detector = RooflinePivotDetector(
        RooflinePivotConfig(consecutive_threshold=3, roofline_utilization_pct=85.0)
    )
    detector.observe(family="f1", bottleneck="memory", bw_utilization_pct=50.0, score=1.0)
    detector.observe(family="f1", bottleneck="memory", bw_utilization_pct=51.0, score=1.01)
    assert detector.directive_for("f1") is None

    state = json.loads(json.dumps(detector.checkpoint_state(), allow_nan=False))
    restored = RooflinePivotDetector()
    restored.restore_state(state)
    assert restored.checkpoint_state() == detector.checkpoint_state()

    # Next stagnant trial hits threshold=3 identically on both instances.
    d_orig = detector.observe(family="f1", bottleneck="memory", bw_utilization_pct=52.0, score=1.01)
    d_rest = restored.observe(family="f1", bottleneck="memory", bw_utilization_pct=52.0, score=1.01)
    assert d_orig is not None
    assert d_rest == d_orig
    assert d_rest.consecutive_count == 3

    # from_json convenience check.
    cloned = RooflinePivotDetector.from_json(restored.to_json())
    assert cloned.directive_for("f1") == d_orig


# ---------------------------------------------------------------------------
# 3. PersistentKB
# ---------------------------------------------------------------------------


def test_persistent_kb_missing_file_persistence_dedup_and_filtering(tmp_path: Path) -> None:
    kb_path = tmp_path / "nested" / "hw_kb.jsonl"
    kb = PersistentKB(kb_path)

    # Non-existent file reads cleanly as empty without creating files.
    assert kb.load_all() == []
    assert kb.query(domain="matmul") == []
    assert kb.format_for_prompt() == ""
    assert len(kb) == 0
    assert not kb_path.exists()

    kb.add(
        kind="win",
        domain="matmul",
        hardware="B200",
        summary="Fuse bias+gelu epilogue into GEMM kernel",
        evidence="1.42x speedup, 81% BW util",
        source_campaign="camp-1",
        created_at="2026-12-27T01:00:00Z",
    )
    kb.add(
        kind="killed",
        domain="matmul",
        hardware="B200",
        summary="Split-K with k=16 causes atomic contention",
        evidence="regression: 0.65x vs baseline",
        source_campaign="camp-1",
        created_at="2026-12-27T01:10:00Z",
    )
    kb.add(
        kind="hardware_fact",
        domain="attention",
        hardware="H100",
        summary="Shared memory cap is 228KB per SM",
        evidence="Hopper datasheet",
        source_campaign="camp-2",
        created_at="2026-12-27T01:20:00Z",
    )

    # Duplicate (kind, domain, hardware, summary) with varied case/whitespace deduplicates.
    kb.add(
        kind="win",
        domain="  MATMUL ",
        hardware="b200",
        summary="fuse bias+gelu   epilogue into GEMM kernel",
        evidence="ignored duplicate",
        source_campaign="camp-3",
    )
    assert len(kb) == 3
    # Verify atomic write left no stray temp files.
    tmp_files = list(kb_path.parent.glob("*.tmp"))
    assert tmp_files == []

    # Restart: new PersistentKB instance loads persisted records cleanly.
    reopened = PersistentKB(kb_path)
    assert len(reopened) == 3
    b200_matmul = reopened.query(domain="matmul", hardware="B200")
    assert len(b200_matmul) == 2
    # Newest first order.
    assert b200_matmul[0].kind == "killed"
    assert b200_matmul[1].kind == "win"

    wins_only = reopened.query(domain="matmul", hardware="b200", kind="win", limit=1)
    assert len(wins_only) == 1
    assert wins_only[0].summary == "Fuse bias+gelu epilogue into GEMM kernel"

    facts = reopened.query(kind="hardware_fact")
    assert len(facts) == 1
    assert facts[0].hardware == "H100"

    prompt = reopened.format_for_prompt(domain="matmul", max_items=2, max_chars=400)
    assert prompt.startswith("Prior Cross-Run Knowledge:")
    assert "B200" in prompt
    assert len(prompt) <= 400


def test_persistent_kb_import_killed_and_concurrent_access(tmp_path: Path) -> None:
    kb_path = tmp_path / "shared_kb.jsonl"
    kb = PersistentKB(kb_path)

    ledger = NegativeMemoryLedger()
    ledger.record(
        candidate_id="c1",
        summary="FP16 accumulation overflows on long sequences",
        reason=KillReason.CONSTRAINT_VIOLATION,
        evidence="max_abs_err=4.2",
    )
    ledger.record(
        candidate_id="c2",
        summary="Warp size 16 unsupported",
        reason=KillReason.VERIFIER_REJECTED,
    )
    added = kb.import_killed(ledger, domain="attention", hardware="B200", source_campaign="c-run")
    assert added == 2
    # Re-importing the same ledger adds 0 duplicates.
    assert kb.import_killed(ledger, domain="attention", hardware="B200") == 0

    # Concurrent writers and readers stay consistent and parse cleanly.
    def _writer(worker_id: int) -> None:
        local_kb = PersistentKB(kb_path)
        for step in range(8):
            local_kb.add(
                KBEntry(
                    kind="win",
                    domain="conv",
                    hardware="B200",
                    summary=f"worker-{worker_id}-finding-{step}",
                    evidence=f"speedup=1.{step}",
                )
            )

    def _reader(_: int) -> int:
        local_kb = PersistentKB(kb_path)
        total = 0
        for _ in range(12):
            total += len(local_kb.load_all())
        return total

    with ThreadPoolExecutor(max_workers=6) as pool:
        writer_futs = [pool.submit(_writer, idx) for idx in range(3)]
        reader_futs = [pool.submit(_reader, idx) for idx in range(3)]
        for fut in writer_futs:
            fut.result()
        for fut in reader_futs:
            assert fut.result() >= 0

    final_entries = PersistentKB(kb_path).load_all()
    assert len(final_entries) == 2 + 3 * 8


# ---------------------------------------------------------------------------
# 4. Scratchpad Integration & Backward Compatibility
# ---------------------------------------------------------------------------


def test_scratchpad_backward_compatibility_and_with_memory(tmp_path: Path) -> None:
    # Legacy Scratchpad JSON (only 4 fields) validates cleanly and keeps 4-key prompt dict.
    legacy_json = json.dumps(
        {
            "working_hypotheses": ["try tiling"],
            "confirmed_insights": ["vectorized loads help"],
            "dead_ends": ["tiny blocks"],
            "next_directions": ["test 64x64 tile"],
        }
    )
    legacy = Scratchpad.model_validate_json(legacy_json)
    assert legacy.killed_hypotheses == []
    assert legacy.pivot_directives == []
    assert legacy.prior_kb_notes == []
    assert set(legacy.as_prompt_dict().keys()) == {
        "working_hypotheses",
        "confirmed_insights",
        "dead_ends",
        "next_directions",
    }

    # Wire deterministic memory primitives via with_memory().
    ledger = NegativeMemoryLedger()
    ledger.record(
        candidate_id="c1",
        summary="16x unroll spills registers",
        reason=KillReason.REGRESSION,
        family="gemm",
        evidence="0.72x",
    )

    detector = RooflinePivotDetector(RooflinePivotConfig(consecutive_threshold=2))
    detector.observe(family="gemm", bottleneck="memory", bw_utilization_pct=86.0, score=1.0)
    detector.observe(family="gemm", bottleneck="memory", bw_utilization_pct=87.0, score=1.01)

    kb = PersistentKB(tmp_path / "kb.jsonl")
    kb.add(
        kind="hardware_fact",
        domain="gemm",
        hardware="B200",
        summary="Use 128-byte aligned global loads",
    )

    enriched = legacy.with_memory(ledger=ledger, pivots=detector, kb_notes=kb)
    # Original Scratchpad is not mutated.
    assert legacy.killed_hypotheses == []
    assert len(enriched.killed_hypotheses) == 1
    assert len(enriched.pivot_directives) == 1
    assert len(enriched.prior_kb_notes) == 1

    prompt_dict = enriched.as_prompt_dict()
    assert set(prompt_dict.keys()) == {
        "working_hypotheses",
        "confirmed_insights",
        "dead_ends",
        "next_directions",
        "killed_hypotheses",
        "pivot_directives",
        "prior_kb_notes",
    }
    assert "16x unroll spills registers" in prompt_dict["killed_hypotheses"][0]
    assert "pivot:memory" in prompt_dict["pivot_directives"][0]
    assert "128-byte aligned global loads" in prompt_dict["prior_kb_notes"][0]

    # Partial with_memory updates preserve unspecified fields and can clear resolved pivots.
    detector.reset_family("gemm")
    updated = enriched.with_memory(pivots=detector)
    assert updated.pivot_directives == []
    assert updated.killed_hypotheses == enriched.killed_hypotheses
    assert updated.prior_kb_notes == enriched.prior_kb_notes
    assert "pivot_directives" not in updated.as_prompt_dict()

    # Also supports explicit sequences of PivotDirective / KBEntry / strings.
    manual = legacy.with_memory(
        ledger=["avoid naive atomicAdd"],
        pivots=[
            PivotDirective(
                family="attn",
                bottleneck="compute",
                consecutive_count=2,
                evidence="compute_util=89%",
                recommendation="Switch to BF16 tensor cores",
            )
        ],
        kb_notes=[
            KBEntry(
                kind="win",
                domain="attn",
                hardware="H100",
                summary="FlashAttention tiling cuts HBM reads",
            )
        ],
    )
    assert manual.killed_hypotheses == ["avoid naive atomicAdd"]
    assert "Switch to BF16 tensor cores" in manual.pivot_directives[0]
    assert "FlashAttention tiling" in manual.prior_kb_notes[0]


async def test_distill_scratchpad_preserves_deterministic_memory_across_llm_refresh() -> None:
    seen_prompts: list[dict[str, Any]] = []

    async def fake_generate(prompt: str, schema: dict[str, Any], seed: int) -> str:
        seen_prompts.append(json.loads(prompt))
        # LLM returns only core cognitive fields, omitting deterministic memory.
        return json.dumps(
            {
                "confirmed_insights": ["epilogue fusion improves throughput"],
                "next_directions": ["try FP8 activations"],
            }
        )

    previous = Scratchpad(
        confirmed_insights=["baseline verified"],
        killed_hypotheses=["[regression | gemm | x2] 16x unroll spills registers"],
        pivot_directives=["[pivot:memory | gemm | x2] Fuse epilogue ops"],
        prior_kb_notes=["[hardware_fact | gemm | B200] 128B aligned loads"],
    )

    refreshed = await distill_scratchpad(
        fake_generate,
        objective="maximize speedup",
        metric="score",
        direction="maximize",
        top_results=[{"candidate_id": "c1", "metrics": {"score": 1.4}}],
        recent_results=[{"candidate_id": "c2", "metrics": {"score": 1.1}}],
        recent_failures=[{"candidate_id": "c3", "error": "OOM"}],
        previous=previous,
    )

    assert "killed_hypotheses" in seen_prompts[0]["previous_scratchpad"]
    assert refreshed.confirmed_insights == ["epilogue fusion improves throughput"]
    assert refreshed.killed_hypotheses == previous.killed_hypotheses
    assert refreshed.pivot_directives == previous.pivot_directives
    assert refreshed.prior_kb_notes == previous.prior_kb_notes

    # Re-syncing with updated deterministic memory works cleanly.
    ledger = NegativeMemoryLedger()
    ledger.record(
        candidate_id="c9",
        summary="New falsified seed hypothesis",
        reason=KillReason.FALSIFIED_MULTISEED,
    )
    merged = refreshed.with_memory(ledger=ledger)
    assert len(merged.killed_hypotheses) == 1
    assert "New falsified seed hypothesis" in merged.killed_hypotheses[0]
    assert merged.pivot_directives == previous.pivot_directives


def test_killed_hypothesis_and_kb_entry_validation() -> None:
    entry = KilledHypothesis(
        candidate_id="c1",
        summary="Bad idea",
        reason=KillReason.REGRESSION,
        signature="bad-idea",
    )
    assert entry.family == "default"
    assert entry.format_line() == "[regression] Bad idea"

    with pytest.raises(TypeError):
        Scratchpad().with_memory(ledger="not-a-sequence")  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        Scratchpad().with_memory(pivots="not-a-sequence")  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        Scratchpad().with_memory(kb_notes="not-a-sequence")  # type: ignore[arg-type]
