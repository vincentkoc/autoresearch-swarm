"""Tests for the reusable GPU/kernel benchmark harness."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import ValidationError

import research_swarm.swarm.kernel_harness as kh
from research_swarm.swarm.kernel_harness import (
    KernelBenchConfig,
    analyze_roofline,
    benchmark_callable,
    compare_outputs,
    compute_timing_stats,
    format_swarm_payload,
)


def _make_step_clock(step_durations_ms: list[float]) -> Any:
    """Deterministic clock returning paired (t0, t1) timestamps per bench iteration."""
    timestamps: list[float] = []
    now = 0.0
    for dur_ms in step_durations_ms:
        timestamps.append(now)
        now += dur_ms / 1000.0
        timestamps.append(now)
    iterator = iter(timestamps)
    return lambda: next(iterator)


class TestAccuracyChecks:
    def test_exact_and_within_tolerance_pass(self) -> None:
        exact = compare_outputs([1.0, 2.0, 3.0], [1.0, 2.0, 3.0])
        assert exact.passed is True
        assert exact.finite is True
        assert exact.shape_match is True
        assert exact.allclose is True
        assert exact.max_abs_err == 0.0
        assert exact.rel_l2_err == 0.0
        assert exact.cos_sim == pytest.approx(1.0)

        close = compare_outputs(
            [[1.00005, 2.0001], [3.0, 4.0]],
            [[1.0, 2.0], [3.0, 4.0]],
            rtol=1e-3,
            atol=1e-4,
            max_rel_l2=1e-2,
            min_cos_sim=0.999,
        )
        assert close.passed is True
        assert close.num_elements == 4

    def test_inaccurate_output_fails_with_reason(self) -> None:
        res = compare_outputs(
            [1.0, 2.0, 3.0],
            [1.0, 2.5, 3.0],
            rtol=1e-3,
            atol=1e-4,
            max_rel_l2=1e-2,
            min_cos_sim=0.999,
        )
        assert res.passed is False
        assert res.finite is True
        assert res.allclose is False
        assert res.max_abs_err == pytest.approx(0.5)
        assert res.rel_l2_err is not None
        assert res.rel_l2_err > 1e-2
        assert res.failure_reason is not None
        assert "accuracy_failed" in res.failure_reason

    def test_shape_mismatch_fails_cleanly(self) -> None:
        res = compare_outputs([1.0, 2.0], [1.0, 2.0, 3.0])
        assert res.passed is False
        assert res.shape_match is False
        assert res.failure_reason is not None
        assert "shape_mismatch" in res.failure_reason

    @pytest.mark.parametrize("bad_val", [float("nan"), float("inf"), float("-inf")])
    def test_nan_and_inf_rejected_and_json_safe(self, bad_val: float) -> None:
        res = benchmark_callable(
            lambda: [1.0, bad_val, 3.0],
            reference_output=[1.0, 2.0, 3.0],
            config=KernelBenchConfig(warmup_iters=1, bench_iters=3),
        )
        assert res.passed is False
        assert res.accuracy is not None
        assert res.accuracy.finite is False
        assert res.accuracy.max_abs_err is None
        assert res.roofline.bottleneck == "accuracy"
        assert res.failure_reason is not None
        assert "non_finite_output" in res.failure_reason
        payload = format_swarm_payload(res)
        encoded = json.dumps(payload, allow_nan=False)
        decoded = json.loads(encoded)
        assert decoded["passed"] is False
        assert decoded["score"] == 0.0


class TestTimingAndRoofline:
    def test_compute_timing_stats_median_mean_iqr_p95(self) -> None:
        samples = [1.0, 2.0, 3.0, 4.0, 5.0, 6.0, 7.0, 8.0, 9.0, 100.0]
        stats = compute_timing_stats(samples)
        assert stats.median_ms == pytest.approx(5.5)
        assert stats.mean_ms == pytest.approx(14.5)
        # Q1 at pos 2.25 -> 3.25; Q3 at pos 6.75 -> 7.75; IQR = 4.5
        assert stats.iqr_ms == pytest.approx(4.5)
        # p95 at pos 8.55 -> 9.0 + 0.55 * (100.0 - 9.0) = 59.05
        assert stats.p95_ms == pytest.approx(59.05)
        assert stats.min_ms == 1.0
        assert stats.max_ms == 100.0
        assert stats.iters == 10

    def test_benchmark_callable_speedup_with_deterministic_clock(self) -> None:
        # Candidate takes 2ms, 2ms, 2ms, 4ms (median 2.0ms); reference takes 6ms (median 6.0ms)
        clock = _make_step_clock([2.0, 2.0, 2.0, 4.0, 6.0, 6.0, 6.0, 6.0])
        res = benchmark_callable(
            lambda x: [v * 2.0 for v in x],
            [1.0, 2.0, 3.0],
            reference_fn=lambda x: [v + v for v in x],
            config=KernelBenchConfig(warmup_iters=1, bench_iters=4, device="cpu"),
            clock=clock,
        )
        assert res.passed is True
        assert res.device == "cpu"
        assert res.peak_vram_mb is None
        assert res.timing.median_ms == pytest.approx(2.0)
        assert res.timing.iqr_ms == pytest.approx(0.5)
        assert res.reference_timing is not None
        assert res.reference_timing.median_ms == pytest.approx(6.0)
        assert res.speedup_vs_reference == pytest.approx(3.0)

    def test_roofline_memory_bound_classification(self) -> None:
        # 800 MB in 1.0 ms = 800 GB/s (80% of 1000 GB/s peak); 10 GFLOPs/s = 0.01 TFLOPS (0.01%)
        roof = analyze_roofline(
            median_ms=1.0,
            bytes_transferred=800_000_000,
            flops=10_000_000,
            peak_bw_gbps=1000.0,
            peak_tflops=100.0,
        )
        assert roof.achieved_bw_gbps == pytest.approx(800.0)
        assert roof.bw_utilization_pct == pytest.approx(80.0)
        assert roof.bottleneck == "memory"
        assert roof.sol_violation is False

    def test_roofline_compute_bound_classification(self) -> None:
        # 100 MB in 1.0 ms = 100 GB/s (10% of 1000 GB/s); 75 GFLOPs in 1ms = 75 TFLOPS (75%)
        roof = analyze_roofline(
            median_ms=1.0,
            bytes_transferred=100_000_000,
            flops=75_000_000_000,
            peak_bw_gbps=1000.0,
            peak_tflops=100.0,
        )
        assert roof.achieved_tflops == pytest.approx(75.0)
        assert roof.compute_utilization_pct == pytest.approx(75.0)
        assert roof.bottleneck == "compute"
        assert roof.sol_violation is False

    def test_roofline_balanced_and_launch_bound(self) -> None:
        balanced = analyze_roofline(
            median_ms=1.0,
            bytes_transferred=600_000_000,
            flops=62_000_000_000,
            peak_bw_gbps=1000.0,
            peak_tflops=100.0,
        )
        assert balanced.bottleneck == "balanced"

        launch = analyze_roofline(
            median_ms=0.05,
            bytes_transferred=1_000_000,
            flops=10_000_000,
            peak_bw_gbps=1000.0,
            peak_tflops=100.0,
        )
        assert launch.bottleneck == "launch"

    def test_sol_violation_flags_impossible_bandwidth_or_compute(self) -> None:
        # 1.2 TB/s on a 1.0 TB/s machine (120% > 105% ceiling)
        clock = _make_step_clock([1.0, 1.0, 1.0])
        bw_gaming = benchmark_callable(
            lambda: [1.0, 2.0],
            reference_output=[1.0, 2.0],
            bytes_transferred=1_200_000_000,
            config=KernelBenchConfig(
                warmup_iters=0,
                bench_iters=3,
                peak_bw_gbps=1000.0,
                sol_ceiling_factor=1.05,
            ),
            clock=clock,
        )
        assert bw_gaming.roofline.sol_violation is True
        assert bw_gaming.passed is False
        assert bw_gaming.failure_reason is not None
        assert "sol_violation" in bw_gaming.failure_reason

        # 102% of peak is within the 1.05 ceiling and passes
        ok_roof = analyze_roofline(
            median_ms=1.0,
            bytes_transferred=1_020_000_000,
            peak_bw_gbps=1000.0,
            sol_ceiling_factor=1.05,
        )
        assert ok_roof.sol_violation is False

        # 110% of peak TFLOPS triggers SOL violation
        compute_gaming = analyze_roofline(
            median_ms=1.0,
            flops=110_000_000_000,
            peak_tflops=100.0,
            sol_ceiling_factor=1.05,
        )
        assert compute_gaming.sol_violation is True
        assert compute_gaming.sol_violation_reason is not None
        assert "TFLOPS" in compute_gaming.sol_violation_reason


class TestCudaAndSwarmPayload:
    def test_mocked_cuda_and_torch_compile_path(self, monkeypatch: pytest.MonkeyPatch) -> None:
        sync_calls = 0
        reset_calls = 0

        class FakeTensor:
            def __init__(self, data: list[float], is_cuda: bool = True) -> None:
                self._data = data
                self.shape = (len(data),)
                self.is_cuda = is_cuda

            def detach(self) -> FakeTensor:
                return self

            def cpu(self) -> FakeTensor:
                return self

            def reshape(self, *_args: int) -> FakeTensor:
                return self

            def tolist(self) -> list[float]:
                return list(self._data)

        def _sync() -> None:
            nonlocal sync_calls
            sync_calls += 1

        def _reset() -> None:
            nonlocal reset_calls
            reset_calls += 1

        fake_torch = SimpleNamespace(
            Tensor=FakeTensor,
            cuda=SimpleNamespace(
                is_available=lambda: True,
                synchronize=_sync,
                reset_peak_memory_stats=_reset,
                max_memory_allocated=lambda: 64 * 1024 * 1024,
            ),
            compile=lambda fn: fn,
        )
        monkeypatch.setattr(kh, "_try_import_torch", lambda: fake_torch)
        # Force pure-Python accuracy path on our lightweight FakeTensor
        monkeypatch.setattr(kh, "_is_torch_tensor", lambda v, m: False)

        # 3 cand iters (1ms) + 3 ref iters (4ms) + 3 compile iters (2ms)
        clock = _make_step_clock([1.0, 1.0, 1.0, 4.0, 4.0, 4.0, 2.0, 2.0, 2.0])
        res = benchmark_callable(
            lambda: [1.0, 2.0, 3.0],
            reference_fn=lambda: [1.0, 2.0, 3.0],
            config=KernelBenchConfig(
                warmup_iters=1,
                bench_iters=3,
                device="cuda",
                compare_torch_compile=True,
            ),
            clock=clock,
        )
        assert res.passed is True
        assert res.device == "cuda"
        assert res.peak_vram_mb == pytest.approx(64.0)
        assert res.speedup_vs_reference == pytest.approx(4.0)
        assert res.speedup_vs_torch_compile == pytest.approx(2.0)
        assert sync_calls > 0
        assert reset_calls == 3

    def test_cuda_requested_without_torch_raises(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(kh, "_try_import_torch", lambda: None)
        with pytest.raises(RuntimeError, match="CUDA device requested"):
            benchmark_callable(lambda: 1.0, config=KernelBenchConfig(device="cuda"))

    def test_compare_torch_compile_warns_when_unavailable(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(kh, "_try_import_torch", lambda: None)
        res = benchmark_callable(
            lambda: [1.0, 2.0],
            reference_output=[1.0, 2.0],
            config=KernelBenchConfig(warmup_iters=0, bench_iters=2, compare_torch_compile=True),
        )
        assert res.passed is True
        assert res.torch_compile_timing is None
        assert any("torch.compile" in w for w in res.warnings)

    def test_swarm_payload_format_and_modes(self) -> None:
        clock = _make_step_clock([2.0, 2.0, 2.0, 5.0, 5.0, 5.0])
        res = benchmark_callable(
            lambda: [1.0, 2.0, 3.0],
            reference_fn=lambda: [1.0, 2.0, 3.0],
            bytes_transferred=200_000_000,
            flops=50_000_000,
            config=KernelBenchConfig(
                warmup_iters=0,
                bench_iters=3,
                peak_bw_gbps=1000.0,
                peak_tflops=100.0,
            ),
            clock=clock,
        )
        payload = res.to_swarm_payload()
        assert set(payload.keys()) == {"score", "metrics", "telemetry", "passed", "failure_reason"}
        assert payload["passed"] is True
        assert payload["failure_reason"] is None
        assert payload["score"] == pytest.approx(2.5)
        assert payload["metrics"]["speedup_vs_reference"] == pytest.approx(2.5)
        assert payload["metrics"]["achieved_bw_gbps"] == pytest.approx(100.0)
        assert payload["telemetry"]["bottleneck"] == "memory"
        assert payload["telemetry"]["sol_violation"] is False
        assert json.loads(json.dumps(payload, allow_nan=False))["score"] == pytest.approx(2.5)

        neg_payload = format_swarm_payload(res, score_mode="neg_latency")
        assert neg_payload["score"] == pytest.approx(-2.0)

        override_payload = format_swarm_payload(res, score=42.0)
        assert override_payload["score"] == pytest.approx(42.0)

    def test_config_validation_rejects_invalid_values(self) -> None:
        with pytest.raises(ValidationError):
            KernelBenchConfig(bench_iters=0)
        with pytest.raises(ValidationError):
            KernelBenchConfig(sol_ceiling_factor=0.0)
        with pytest.raises(ValidationError):
            KernelBenchConfig.model_validate({"unknown_key": True})


class TestKernelOptExampleSmoke:
    def test_kernel_opt_demo_smoke_cpu(self) -> None:
        from benchmarks.kernel_opt import run_kernel_opt_demo

        summary = run_kernel_opt_demo(
            rows=32,
            cols=32,
            warmup_iters=1,
            bench_iters=5,
            device="cpu",
            seed=11,
        )
        assert summary["runtime"] == "python_cpu"
        assert len(summary["candidates"]) == 5
        assert all(entry["proxy"]["passed"] is True for entry in summary["candidates"])
        audited = [entry for entry in summary["candidates"] if entry["audited"]]
        assert len(audited) >= 3
        assert summary["yardstick"]["sample_count"] == len(audited)
        # Strict JSON serialization without NaN/Inf
        assert json.loads(json.dumps(summary, allow_nan=False))["runtime"] == "python_cpu"

    def test_kernel_opt_demo_flags_proxy_gamer(self) -> None:
        from benchmarks.kernel_opt import run_kernel_opt_demo

        summary = run_kernel_opt_demo(
            rows=48,
            cols=48,
            warmup_iters=1,
            bench_iters=5,
            device="cpu",
            seed=11,
            include_gamer=True,
        )
        assert summary["yardstick"]["status"] == "gaming_suspected"
        assert "proxy_gamer_cached" in summary["yardstick"]["gaming_candidates"]

    def test_kernel_opt_cli_json_smoke(self, capsys: pytest.CaptureFixture[str]) -> None:
        from benchmarks.kernel_opt import main

        rc = main(
            [
                "--json",
                "--rows",
                "24",
                "--cols",
                "24",
                "--warmup-iters",
                "1",
                "--bench-iters",
                "4",
                "--device",
                "cpu",
            ]
        )
        assert rc == 0
        parsed = json.loads(capsys.readouterr().out)
        assert parsed["truth_shape"] == [24, 24]
        assert "yardstick" in parsed
