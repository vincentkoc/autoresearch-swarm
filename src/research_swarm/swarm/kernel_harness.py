"""Reusable GPU/kernel benchmark harness with roofline and SOL gaming checks.

Distilled from Blackwell Triton/CUDA kernel optimization sprints, this module
benchmarks candidate callables on CUDA (with torch.cuda.synchronize and peak
VRAM tracking when PyTorch + CUDA are available) or on CPU (clean perf_counter
fallback with zero mandatory dependencies). It validates numerical exactness,
computes robust latency distributions (median, mean, IQR, p95), classifies
roofline bottlenecks, flags Speed-of-Light (SOL) violations, and formats clean
Swarm evaluator JSON payloads.
"""

from __future__ import annotations

import importlib
import json
import math
import time
from collections.abc import Callable, Mapping, Sequence
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

BottleneckKind = Literal["accuracy", "memory", "compute", "launch", "balanced"]
DeviceKind = Literal["cuda", "cpu"]
DeviceRequest = Literal["auto", "cuda", "cpu"]
ScoreMode = Literal["speedup", "throughput", "neg_latency"]

_UNSET: Any = object()
_EPS = 1e-12


def _try_import_torch() -> Any | None:
    """Lazily import torch only when installed at runtime."""
    try:
        return importlib.import_module("torch")
    except ImportError:
        return None


def _is_torch_tensor(value: Any, torch_mod: Any | None) -> bool:
    if torch_mod is None:
        return False
    tensor_type = getattr(torch_mod, "Tensor", None)
    return isinstance(tensor_type, type) and isinstance(value, tensor_type)


def _cuda_available(torch_mod: Any | None) -> bool:
    if torch_mod is None:
        return False
    cuda = getattr(torch_mod, "cuda", None)
    if cuda is None:
        return False
    is_avail = getattr(cuda, "is_available", None)
    return bool(callable(is_avail) and is_avail())


def _contains_cuda_tensor(value: Any, torch_mod: Any | None) -> bool:
    if torch_mod is None:
        return False
    if _is_torch_tensor(value, torch_mod):
        return bool(getattr(value, "is_cuda", False))
    if isinstance(value, Mapping):
        return any(_contains_cuda_tensor(v, torch_mod) for v in value.values())
    if isinstance(value, (list, tuple)):
        return any(_contains_cuda_tensor(v, torch_mod) for v in value)
    return False


def _cuda_sync(torch_mod: Any | None, use_cuda: bool) -> None:
    if use_cuda and torch_mod is not None:
        torch_mod.cuda.synchronize()


class KernelBenchConfig(BaseModel):
    """Configuration for kernel benchmarking, numerical checks, and roofline analysis."""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    warmup_iters: int = Field(default=5, ge=0)
    bench_iters: int = Field(default=20, ge=1)
    rtol: float = Field(default=1e-3, ge=0.0)
    atol: float = Field(default=1e-4, ge=0.0)
    max_rel_l2: float = Field(default=1e-2, ge=0.0)
    min_cos_sim: float = Field(default=0.999, ge=-1.0, le=1.0)
    peak_bw_gbps: float | None = Field(default=None, gt=0.0)
    peak_tflops: float | None = Field(default=None, gt=0.0)
    sol_ceiling_factor: float = Field(default=1.05, gt=0.0)
    compare_torch_compile: bool = False
    device: DeviceRequest = "auto"
    launch_bound_util_pct: float = Field(default=10.0, ge=0.0, le=100.0)
    bottleneck_ratio: float = Field(default=1.25, gt=1.0)
    launch_overhead_us: float = Field(default=15.0, ge=0.0)


class TimingStats(BaseModel):
    """Summary statistics for per-iteration latency measurements in milliseconds."""

    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)

    median_ms: float = Field(ge=0.0)
    mean_ms: float = Field(ge=0.0)
    iqr_ms: float = Field(ge=0.0)
    p95_ms: float = Field(ge=0.0)
    min_ms: float = Field(ge=0.0)
    max_ms: float = Field(ge=0.0)
    iters: int = Field(ge=1)


class AccuracyMetrics(BaseModel):
    """Numerical exactness comparison between candidate and reference outputs."""

    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)

    passed: bool
    finite: bool
    shape_match: bool
    allclose: bool
    max_abs_err: float | None = None
    rel_l2_err: float | None = None
    cos_sim: float | None = None
    num_elements: int = Field(default=0, ge=0)
    failure_reason: str | None = None


class RooflineAnalysis(BaseModel):
    """Roofline utilization, bottleneck classification, and SOL ceiling check."""

    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)

    bytes_transferred: int | None = Field(default=None, ge=0)
    flops: int | None = Field(default=None, ge=0)
    arithmetic_intensity: float | None = None
    achieved_bw_gbps: float | None = None
    bw_utilization_pct: float | None = None
    achieved_tflops: float | None = None
    compute_utilization_pct: float | None = None
    bottleneck: BottleneckKind
    sol_violation: bool = False
    sol_violation_reason: str | None = None


class KernelBenchResult(BaseModel):
    """Complete result from benchmarking a kernel or vectorized callable."""

    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)

    passed: bool
    failure_reason: str | None = None
    device: DeviceKind
    timing: TimingStats
    reference_timing: TimingStats | None = None
    speedup_vs_reference: float | None = None
    torch_compile_timing: TimingStats | None = None
    speedup_vs_torch_compile: float | None = None
    accuracy: AccuracyMetrics | None = None
    peak_vram_mb: float | None = None
    roofline: RooflineAnalysis
    warmup_iters: int = Field(ge=0)
    bench_iters: int = Field(ge=1)
    warnings: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return self.model_dump(mode="json")

    def to_json(self, *, indent: int | None = None) -> str:
        return json.dumps(self.to_dict(), indent=indent, allow_nan=False)

    def to_swarm_payload(
        self,
        *,
        score: float | None = None,
        score_mode: ScoreMode = "speedup",
    ) -> dict[str, Any]:
        return format_swarm_payload(self, score=score, score_mode=score_mode)


def _percentile(sorted_values: Sequence[float], pct: float) -> float:
    """Linear-interpolated percentile on a non-empty sorted sequence."""
    n = len(sorted_values)
    if n == 1:
        return sorted_values[0]
    pos = (pct / 100.0) * (n - 1)
    lower = int(math.floor(pos))
    upper = int(math.ceil(pos))
    if lower == upper:
        return sorted_values[lower]
    weight = pos - lower
    return sorted_values[lower] + weight * (sorted_values[upper] - sorted_values[lower])


def compute_timing_stats(samples_ms: Sequence[float]) -> TimingStats:
    """Compute median, mean, IQR, p95, min, and max from latency samples (ms)."""
    if not samples_ms:
        raise ValueError("samples_ms must be non-empty")
    cleaned: list[float] = []
    for sample in samples_ms:
        val = float(sample)
        if not math.isfinite(val) or val < 0.0:
            raise ValueError(f"Timing sample must be finite and non-negative, got {sample!r}")
        cleaned.append(val)
    ordered = sorted(cleaned)
    q1 = _percentile(ordered, 25.0)
    median = _percentile(ordered, 50.0)
    q3 = _percentile(ordered, 75.0)
    p95 = _percentile(ordered, 95.0)
    mean = sum(ordered) / len(ordered)
    return TimingStats(
        median_ms=round(median, 6),
        mean_ms=round(mean, 6),
        iqr_ms=round(max(0.0, q3 - q1), 6),
        p95_ms=round(p95, 6),
        min_ms=round(ordered[0], 6),
        max_ms=round(ordered[-1], 6),
        iters=len(ordered),
    )


def _extract_flat_structure(value: Any, torch_mod: Any | None) -> tuple[Any, list[float]]:
    """Extract a canonical shape descriptor and flattened float list from nested outputs."""
    if _is_torch_tensor(value, torch_mod):
        shape = tuple(int(dim) for dim in value.shape)
        raw = value.detach().cpu().reshape(-1).tolist()
        return shape, [float(x) for x in raw]
    tolist = getattr(value, "tolist", None)
    if callable(tolist) and hasattr(value, "shape"):
        raw_shape = value.shape
        shape = tuple(int(dim) for dim in raw_shape) if isinstance(raw_shape, tuple) else ()
        raw_list = tolist()
        inferred_shape = shape if shape else _extract_flat_structure(raw_list, torch_mod)[0]
        return inferred_shape, _flatten_python(raw_list)
    if isinstance(value, bool):
        raise TypeError("Boolean outputs are not supported as numeric kernel outputs")
    if isinstance(value, (int, float)):
        return (), [float(value)]
    if isinstance(value, Mapping):
        keys = tuple(sorted(str(k) for k in value))
        sub_shapes: list[tuple[str, Any]] = []
        flat: list[float] = []
        for key in keys:
            s, f = _extract_flat_structure(value[key], torch_mod)
            sub_shapes.append((key, s))
            flat.extend(f)
        return ("dict", tuple(sub_shapes)), flat
    if isinstance(value, (list, tuple)):
        if not value:
            return (0,), []
        sub_shapes_list: list[Any] = []
        flat_list: list[float] = []
        for item in value:
            s, f = _extract_flat_structure(item, torch_mod)
            sub_shapes_list.append(s)
            flat_list.extend(f)
        first = sub_shapes_list[0]
        if all(s == first for s in sub_shapes_list) and isinstance(first, tuple):
            return (len(value), *first), flat_list
        return ("seq", tuple(sub_shapes_list)), flat_list
    if isinstance(value, memoryview):
        return _extract_flat_structure(value.tolist(), torch_mod)
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        return _extract_flat_structure(list(value), torch_mod)
    raise TypeError(f"Unsupported kernel output type: {type(value).__name__}")


def _flatten_python(obj: Any) -> list[float]:
    if isinstance(obj, bool):
        raise TypeError("Boolean outputs are not supported as numeric kernel outputs")
    if isinstance(obj, (int, float)):
        return [float(obj)]
    if isinstance(obj, (list, tuple)):
        out: list[float] = []
        for item in obj:
            out.extend(_flatten_python(item))
        return out
    raise TypeError(f"Unsupported nested numeric element type: {type(obj).__name__}")


def _compare_torch_tensors(
    candidate: Any,
    reference: Any,
    torch_mod: Any,
    *,
    rtol: float,
    atol: float,
    max_rel_l2: float,
    min_cos_sim: float,
) -> AccuracyMetrics:
    cand_shape = tuple(int(d) for d in candidate.shape)
    ref_shape = tuple(int(d) for d in reference.shape)
    if cand_shape != ref_shape:
        return AccuracyMetrics(
            passed=False,
            finite=bool(torch_mod.isfinite(candidate).all().item()),
            shape_match=False,
            allclose=False,
            num_elements=int(candidate.numel()),
            failure_reason=f"shape_mismatch: candidate {cand_shape} != reference {ref_shape}",
        )

    num_elements = int(candidate.numel())
    cand_f64 = candidate.detach().to(dtype=torch_mod.float64).reshape(-1)
    ref_f64 = reference.detach().to(dtype=torch_mod.float64, device=cand_f64.device).reshape(-1)

    cand_finite = bool(torch_mod.isfinite(cand_f64).all().item())
    ref_finite = bool(torch_mod.isfinite(ref_f64).all().item())
    if not cand_finite or not ref_finite:
        who = "candidate" if not cand_finite else "reference"
        return AccuracyMetrics(
            passed=False,
            finite=False,
            shape_match=True,
            allclose=False,
            num_elements=num_elements,
            failure_reason=f"non_finite_output: {who} output contains NaN or Inf",
        )

    if num_elements == 0:
        return AccuracyMetrics(
            passed=True,
            finite=True,
            shape_match=True,
            allclose=True,
            max_abs_err=0.0,
            rel_l2_err=0.0,
            cos_sim=1.0,
            num_elements=0,
        )

    diff = cand_f64 - ref_f64
    abs_diff = torch_mod.abs(diff)
    max_abs_err = float(abs_diff.max().item())
    allclose = bool((abs_diff <= (atol + rtol * torch_mod.abs(ref_f64))).all().item())

    diff_l2 = float(torch_mod.linalg.vector_norm(diff).item())
    ref_l2 = float(torch_mod.linalg.vector_norm(ref_f64).item())
    cand_l2 = float(torch_mod.linalg.vector_norm(cand_f64).item())
    dot = float(torch_mod.dot(cand_f64, ref_f64).item())

    return _finalize_accuracy(
        num_elements=num_elements,
        max_abs_err=max_abs_err,
        allclose=allclose,
        diff_l2=diff_l2,
        ref_l2=ref_l2,
        cand_l2=cand_l2,
        dot=dot,
        rtol=rtol,
        atol=atol,
        max_rel_l2=max_rel_l2,
        min_cos_sim=min_cos_sim,
    )


def _finalize_accuracy(
    *,
    num_elements: int,
    max_abs_err: float,
    allclose: bool,
    diff_l2: float,
    ref_l2: float,
    cand_l2: float,
    dot: float,
    rtol: float,
    atol: float,
    max_rel_l2: float,
    min_cos_sim: float,
) -> AccuracyMetrics:
    rel_l2_err: float | None = (
        (0.0 if diff_l2 <= _EPS else None) if ref_l2 <= _EPS else diff_l2 / ref_l2
    )

    if cand_l2 <= _EPS and ref_l2 <= _EPS:
        cos_sim = 1.0
    elif cand_l2 <= _EPS or ref_l2 <= _EPS:
        cos_sim = 0.0
    else:
        raw_cos = dot / (cand_l2 * ref_l2)
        cos_sim = max(-1.0, min(1.0, raw_cos))

    reasons: list[str] = []
    if not allclose:
        reasons.append(f"max_abs_err={max_abs_err:.3e} exceeded atol={atol:.3e}/rtol={rtol:.3e}")
    if rel_l2_err is None:
        reasons.append(f"rel_l2_err undefined (reference norm is 0, diff_l2={diff_l2:.3e})")
    elif rel_l2_err > max_rel_l2:
        reasons.append(f"rel_l2_err={rel_l2_err:.3e} > max_rel_l2={max_rel_l2:.3e}")
    if cos_sim < min_cos_sim:
        reasons.append(f"cos_sim={cos_sim:.6f} < min_cos_sim={min_cos_sim:.6f}")

    passed = not reasons
    return AccuracyMetrics(
        passed=passed,
        finite=True,
        shape_match=True,
        allclose=allclose,
        max_abs_err=max_abs_err,
        rel_l2_err=rel_l2_err,
        cos_sim=cos_sim,
        num_elements=num_elements,
        failure_reason=f"accuracy_failed: {'; '.join(reasons)}" if reasons else None,
    )


def compare_outputs(
    candidate: Any,
    reference: Any,
    *,
    rtol: float = 1e-3,
    atol: float = 1e-4,
    max_rel_l2: float = 1e-2,
    min_cos_sim: float = 0.999,
) -> AccuracyMetrics:
    """Compare candidate output against reference for finiteness and numerical exactness."""
    torch_mod = _try_import_torch()
    if _is_torch_tensor(candidate, torch_mod) and _is_torch_tensor(reference, torch_mod):
        return _compare_torch_tensors(
            candidate,
            reference,
            torch_mod,
            rtol=rtol,
            atol=atol,
            max_rel_l2=max_rel_l2,
            min_cos_sim=min_cos_sim,
        )

    cand_shape, cand_vals = _extract_flat_structure(candidate, torch_mod)
    ref_shape, ref_vals = _extract_flat_structure(reference, torch_mod)
    cand_finite = all(math.isfinite(v) for v in cand_vals)
    ref_finite = all(math.isfinite(v) for v in ref_vals)

    if cand_shape != ref_shape or len(cand_vals) != len(ref_vals):
        return AccuracyMetrics(
            passed=False,
            finite=cand_finite and ref_finite,
            shape_match=False,
            allclose=False,
            num_elements=len(cand_vals),
            failure_reason=f"shape_mismatch: candidate {cand_shape} != reference {ref_shape}",
        )

    if not cand_finite or not ref_finite:
        who = "candidate" if not cand_finite else "reference"
        return AccuracyMetrics(
            passed=False,
            finite=False,
            shape_match=True,
            allclose=False,
            num_elements=len(cand_vals),
            failure_reason=f"non_finite_output: {who} output contains NaN or Inf",
        )

    n = len(cand_vals)
    if n == 0:
        return AccuracyMetrics(
            passed=True,
            finite=True,
            shape_match=True,
            allclose=True,
            max_abs_err=0.0,
            rel_l2_err=0.0,
            cos_sim=1.0,
            num_elements=0,
        )

    max_abs_err = 0.0
    allclose = True
    diff_sq = 0.0
    ref_sq = 0.0
    cand_sq = 0.0
    dot = 0.0
    for c, r in zip(cand_vals, ref_vals, strict=True):
        d = abs(c - r)
        if d > max_abs_err:
            max_abs_err = d
        if d > atol + rtol * abs(r):
            allclose = False
        diff_sq += (c - r) * (c - r)
        ref_sq += r * r
        cand_sq += c * c
        dot += c * r

    return _finalize_accuracy(
        num_elements=n,
        max_abs_err=max_abs_err,
        allclose=allclose,
        diff_l2=math.sqrt(diff_sq),
        ref_l2=math.sqrt(ref_sq),
        cand_l2=math.sqrt(cand_sq),
        dot=dot,
        rtol=rtol,
        atol=atol,
        max_rel_l2=max_rel_l2,
        min_cos_sim=min_cos_sim,
    )


def analyze_roofline(
    *,
    median_ms: float,
    bytes_transferred: int | None = None,
    flops: int | None = None,
    peak_bw_gbps: float | None = None,
    peak_tflops: float | None = None,
    sol_ceiling_factor: float = 1.05,
    accuracy_passed: bool = True,
    launch_bound_util_pct: float = 10.0,
    bottleneck_ratio: float = 1.25,
    launch_overhead_us: float = 15.0,
) -> RooflineAnalysis:
    """Compute achieved bandwidth/TFLOPS, roofline bottleneck, and SOL violation flag."""
    if not math.isfinite(median_ms) or median_ms < 0.0:
        raise ValueError(f"median_ms must be finite and non-negative, got {median_ms!r}")
    if bytes_transferred is not None and bytes_transferred < 0:
        raise ValueError("bytes_transferred must be non-negative")
    if flops is not None and flops < 0:
        raise ValueError("flops must be non-negative")

    median_s = median_ms / 1000.0
    achieved_bw_gbps: float | None = None
    bw_utilization_pct: float | None = None
    achieved_tflops: float | None = None
    compute_utilization_pct: float | None = None
    arithmetic_intensity: float | None = None

    if bytes_transferred is not None and bytes_transferred > 0 and median_s > 0.0:
        achieved_bw_gbps = (bytes_transferred / median_s) / 1e9
        if peak_bw_gbps is not None:
            bw_utilization_pct = (achieved_bw_gbps / peak_bw_gbps) * 100.0

    if flops is not None and flops > 0 and median_s > 0.0:
        achieved_tflops = (flops / median_s) / 1e12
        if peak_tflops is not None:
            compute_utilization_pct = (achieved_tflops / peak_tflops) * 100.0

    if bytes_transferred is not None and bytes_transferred > 0 and flops is not None:
        arithmetic_intensity = flops / bytes_transferred

    ceiling_pct = sol_ceiling_factor * 100.0
    sol_reasons: list[str] = []
    if bw_utilization_pct is not None and bw_utilization_pct > ceiling_pct:
        sol_reasons.append(
            f"achieved bandwidth {achieved_bw_gbps:.2f} GB/s ({bw_utilization_pct:.1f}% of peak) "
            f"exceeds SOL ceiling {ceiling_pct:.1f}%"
        )
    if compute_utilization_pct is not None and compute_utilization_pct > ceiling_pct:
        sol_reasons.append(
            f"achieved compute {achieved_tflops:.2f} TFLOPS "
            f"({compute_utilization_pct:.1f}% of peak) exceeds SOL ceiling {ceiling_pct:.1f}%"
        )
    sol_violation = bool(sol_reasons)
    sol_violation_reason = f"sol_violation: {'; '.join(sol_reasons)}" if sol_reasons else None

    bottleneck: BottleneckKind
    if not accuracy_passed:
        bottleneck = "accuracy"
    elif bw_utilization_pct is not None and compute_utilization_pct is not None:
        if max(bw_utilization_pct, compute_utilization_pct) < launch_bound_util_pct:
            bottleneck = "launch"
        elif bw_utilization_pct >= compute_utilization_pct * bottleneck_ratio:
            bottleneck = "memory"
        elif compute_utilization_pct >= bw_utilization_pct * bottleneck_ratio:
            bottleneck = "compute"
        else:
            bottleneck = "balanced"
    elif bw_utilization_pct is not None:
        bottleneck = "launch" if bw_utilization_pct < launch_bound_util_pct else "memory"
    elif compute_utilization_pct is not None:
        bottleneck = "launch" if compute_utilization_pct < launch_bound_util_pct else "compute"
    elif median_ms * 1000.0 <= launch_overhead_us:
        bottleneck = "launch"
    else:
        bottleneck = "balanced"

    return RooflineAnalysis(
        bytes_transferred=bytes_transferred,
        flops=flops,
        arithmetic_intensity=(
            round(arithmetic_intensity, 6) if arithmetic_intensity is not None else None
        ),
        achieved_bw_gbps=(round(achieved_bw_gbps, 6) if achieved_bw_gbps is not None else None),
        bw_utilization_pct=(
            round(bw_utilization_pct, 4) if bw_utilization_pct is not None else None
        ),
        achieved_tflops=(round(achieved_tflops, 6) if achieved_tflops is not None else None),
        compute_utilization_pct=(
            round(compute_utilization_pct, 4) if compute_utilization_pct is not None else None
        ),
        bottleneck=bottleneck,
        sol_violation=sol_violation,
        sol_violation_reason=sol_violation_reason,
    )


def _time_callable(
    fn: Callable[..., Any],
    args: tuple[Any, ...],
    call_kwargs: dict[str, Any],
    *,
    warmup_iters: int,
    bench_iters: int,
    torch_mod: Any | None,
    use_cuda: bool,
    clock: Callable[[], float],
) -> tuple[TimingStats, float | None, Any]:
    last_output: Any = None
    for _ in range(warmup_iters):
        last_output = fn(*args, **call_kwargs)
    _cuda_sync(torch_mod, use_cuda)

    if use_cuda and torch_mod is not None:
        reset_fn = getattr(torch_mod.cuda, "reset_peak_memory_stats", None)
        if callable(reset_fn):
            reset_fn()

    samples_ms: list[float] = []
    for _ in range(bench_iters):
        _cuda_sync(torch_mod, use_cuda)
        t0 = clock()
        last_output = fn(*args, **call_kwargs)
        _cuda_sync(torch_mod, use_cuda)
        t1 = clock()
        samples_ms.append(max(0.0, (t1 - t0) * 1000.0))

    peak_vram_mb: float | None = None
    if use_cuda and torch_mod is not None:
        max_mem_fn = getattr(torch_mod.cuda, "max_memory_allocated", None)
        if callable(max_mem_fn):
            peak_bytes = float(max_mem_fn())
            peak_vram_mb = round(peak_bytes / (1024.0 * 1024.0), 4)

    return compute_timing_stats(samples_ms), peak_vram_mb, last_output


def benchmark_callable(
    candidate_fn: Callable[..., Any],
    *args: Any,
    reference_fn: Callable[..., Any] | None = None,
    reference_output: Any = _UNSET,
    reference_median_ms: float | None = None,
    config: KernelBenchConfig | None = None,
    bytes_transferred: int | None = None,
    flops: int | None = None,
    kwargs: dict[str, Any] | None = None,
    clock: Callable[[], float] | None = None,
) -> KernelBenchResult:
    """Benchmark candidate_fn with accuracy, timing, roofline, and SOL checks.

    Automatically synchronizes CUDA and collects peak VRAM when torch + CUDA
    are available and active; otherwise falls back cleanly to CPU perf_counter
    timing with zero mandatory dependencies.
    """
    cfg = config or KernelBenchConfig()
    call_kwargs = dict(kwargs) if kwargs is not None else {}
    timer = clock or time.perf_counter
    warnings: list[str] = []

    torch_mod = _try_import_torch()
    cuda_ready = _cuda_available(torch_mod)
    if cfg.device == "cuda":
        if not cuda_ready:
            raise RuntimeError("CUDA device requested, but torch with CUDA is unavailable")
        use_cuda = True
    elif cfg.device == "cpu":
        use_cuda = False
    else:
        use_cuda = cuda_ready and (
            _contains_cuda_tensor(args, torch_mod) or _contains_cuda_tensor(call_kwargs, torch_mod)
        )

    expected_output = reference_output
    if expected_output is _UNSET and reference_fn is not None:
        expected_output = reference_fn(*args, **call_kwargs)
        _cuda_sync(torch_mod, use_cuda)

    cand_timing, peak_vram_mb, cand_output = _time_callable(
        candidate_fn,
        args,
        call_kwargs,
        warmup_iters=cfg.warmup_iters,
        bench_iters=cfg.bench_iters,
        torch_mod=torch_mod,
        use_cuda=use_cuda,
        clock=timer,
    )
    if (
        cfg.device == "auto"
        and not use_cuda
        and cuda_ready
        and _contains_cuda_tensor(cand_output, torch_mod)
    ):
        # Candidate allocated CUDA outputs from non-CUDA args; re-time with CUDA sync.
        use_cuda = True
        cand_timing, peak_vram_mb, cand_output = _time_callable(
            candidate_fn,
            args,
            call_kwargs,
            warmup_iters=cfg.warmup_iters,
            bench_iters=cfg.bench_iters,
            torch_mod=torch_mod,
            use_cuda=True,
            clock=timer,
        )

    accuracy: AccuracyMetrics | None = None
    if expected_output is not _UNSET:
        accuracy = compare_outputs(
            cand_output,
            expected_output,
            rtol=cfg.rtol,
            atol=cfg.atol,
            max_rel_l2=cfg.max_rel_l2,
            min_cos_sim=cfg.min_cos_sim,
        )

    ref_timing: TimingStats | None = None
    effective_ref_ms = reference_median_ms
    if reference_fn is not None and effective_ref_ms is None:
        ref_timing, _, _ = _time_callable(
            reference_fn,
            args,
            call_kwargs,
            warmup_iters=cfg.warmup_iters,
            bench_iters=cfg.bench_iters,
            torch_mod=torch_mod,
            use_cuda=use_cuda,
            clock=timer,
        )
        effective_ref_ms = ref_timing.median_ms

    speedup_vs_ref: float | None = None
    if effective_ref_ms is not None and effective_ref_ms > 0.0 and cand_timing.median_ms > 0.0:
        speedup_vs_ref = round(effective_ref_ms / cand_timing.median_ms, 6)

    compile_timing: TimingStats | None = None
    speedup_vs_compile: float | None = None
    if cfg.compare_torch_compile:
        compile_target = reference_fn or candidate_fn
        compile_fn = getattr(torch_mod, "compile", None) if torch_mod is not None else None
        if not callable(compile_fn):
            warnings.append("compare_torch_compile requested but torch.compile is unavailable")
        else:
            try:
                compiled = compile_fn(compile_target)
                compile_timing, _, _ = _time_callable(
                    compiled,
                    args,
                    call_kwargs,
                    warmup_iters=max(cfg.warmup_iters, 2),
                    bench_iters=cfg.bench_iters,
                    torch_mod=torch_mod,
                    use_cuda=use_cuda,
                    clock=timer,
                )
                if compile_timing.median_ms > 0.0 and cand_timing.median_ms > 0.0:
                    speedup_vs_compile = round(compile_timing.median_ms / cand_timing.median_ms, 6)
            except Exception as exc:
                warnings.append(f"torch.compile baseline failed: {type(exc).__name__}: {exc}")

    accuracy_ok = accuracy is None or accuracy.passed
    roofline = analyze_roofline(
        median_ms=cand_timing.median_ms,
        bytes_transferred=bytes_transferred,
        flops=flops,
        peak_bw_gbps=cfg.peak_bw_gbps,
        peak_tflops=cfg.peak_tflops,
        sol_ceiling_factor=cfg.sol_ceiling_factor,
        accuracy_passed=accuracy_ok,
        launch_bound_util_pct=cfg.launch_bound_util_pct,
        bottleneck_ratio=cfg.bottleneck_ratio,
        launch_overhead_us=cfg.launch_overhead_us,
    )

    failures: list[str] = []
    if accuracy is not None and not accuracy.passed and accuracy.failure_reason:
        failures.append(accuracy.failure_reason)
    if roofline.sol_violation and roofline.sol_violation_reason:
        failures.append(roofline.sol_violation_reason)
        warnings.append(roofline.sol_violation_reason)

    passed = accuracy_ok and not roofline.sol_violation
    failure_reason = "; ".join(failures) if failures else None

    return KernelBenchResult(
        passed=passed,
        failure_reason=failure_reason,
        device="cuda" if use_cuda else "cpu",
        timing=cand_timing,
        reference_timing=ref_timing,
        speedup_vs_reference=speedup_vs_ref,
        torch_compile_timing=compile_timing,
        speedup_vs_torch_compile=speedup_vs_compile,
        accuracy=accuracy,
        peak_vram_mb=peak_vram_mb,
        roofline=roofline,
        warmup_iters=cfg.warmup_iters,
        bench_iters=cfg.bench_iters,
        warnings=tuple(warnings),
    )


def format_swarm_payload(
    result: KernelBenchResult,
    *,
    score: float | None = None,
    score_mode: ScoreMode = "speedup",
) -> dict[str, Any]:
    """Format a KernelBenchResult as a strict-JSON Swarm evaluator payload.

    Returns a dictionary with keys: score, metrics, telemetry, passed,
    and failure_reason. Failed runs report score=0.0 unless overridden.
    """
    if score is not None:
        if not math.isfinite(score):
            raise ValueError(f"Override score must be finite, got {score!r}")
        computed_score = float(score)
    elif not result.passed:
        computed_score = 0.0
    elif score_mode == "speedup":
        if result.speedup_vs_reference is not None:
            computed_score = result.speedup_vs_reference
        else:
            computed_score = 1000.0 / max(result.timing.median_ms, 1e-6)
    elif score_mode == "throughput":
        computed_score = 1000.0 / max(result.timing.median_ms, 1e-6)
    elif score_mode == "neg_latency":
        computed_score = -result.timing.median_ms
    else:
        raise ValueError(f"Unsupported score_mode: {score_mode!r}")

    computed_score = round(computed_score, 6)
    metrics: dict[str, float] = {
        "score": computed_score,
        "median_ms": result.timing.median_ms,
        "mean_ms": result.timing.mean_ms,
        "iqr_ms": result.timing.iqr_ms,
        "p95_ms": result.timing.p95_ms,
    }
    optional_metrics: dict[str, float | None] = {
        "speedup_vs_reference": result.speedup_vs_reference,
        "speedup_vs_torch_compile": result.speedup_vs_torch_compile,
        "peak_vram_mb": result.peak_vram_mb,
        "achieved_bw_gbps": result.roofline.achieved_bw_gbps,
        "bw_utilization_pct": result.roofline.bw_utilization_pct,
        "achieved_tflops": result.roofline.achieved_tflops,
        "compute_utilization_pct": result.roofline.compute_utilization_pct,
        "arithmetic_intensity": result.roofline.arithmetic_intensity,
    }
    if result.accuracy is not None:
        optional_metrics["max_abs_err"] = result.accuracy.max_abs_err
        optional_metrics["rel_l2_err"] = result.accuracy.rel_l2_err
        optional_metrics["cos_sim"] = result.accuracy.cos_sim

    for key, value in optional_metrics.items():
        if value is not None and math.isfinite(value):
            metrics[key] = round(float(value), 6)

    telemetry: dict[str, Any] = {
        "device": result.device,
        "bottleneck": result.roofline.bottleneck,
        "sol_violation": result.roofline.sol_violation,
        "sol_violation_reason": result.roofline.sol_violation_reason,
        "accuracy_passed": result.accuracy.passed if result.accuracy is not None else None,
        "finite": result.accuracy.finite if result.accuracy is not None else None,
        "warmup_iters": result.warmup_iters,
        "bench_iters": result.bench_iters,
        "warnings": list(result.warnings),
    }

    return {
        "score": computed_score,
        "metrics": metrics,
        "telemetry": telemetry,
        "passed": result.passed,
        "failure_reason": result.failure_reason,
    }
