"""Runnable matrix-vector reduction kernel benchmark with Yardstick fidelity gating.

Demonstrates combining research_swarm.swarm.kernel_harness and
research_swarm.swarm.yardstick in a two-tier evaluation loop:
  - Tier 1 (proxy): smaller matrix shape and fewer benchmark iterations.
  - Tier 2 (truth): full matrix shape audited on periodic cadence and every
    new proxy best, with Spearman/Kendall/top-k fidelity and gaming checks.

Works out of the box on CPU with zero external dependencies and accelerates
automatically on CUDA when PyTorch with CUDA is installed.
"""

from __future__ import annotations

import argparse
import importlib
import json
import math
import operator
import random
from collections.abc import Callable, Sequence
from typing import Any, Literal

from research_swarm.swarm.kernel_harness import (
    DeviceRequest,
    KernelBenchConfig,
    benchmark_callable,
    format_swarm_payload,
)
from research_swarm.swarm.yardstick import YardstickConfig, YardstickGate

KernelFn = Callable[[Any, Any], Any]


def _try_torch() -> Any | None:
    try:
        return importlib.import_module("torch")
    except ImportError:
        return None


def _make_python_workload(rows: int, cols: int, seed: int) -> tuple[list[list[float]], list[float]]:
    rng = random.Random(seed)
    matrix = [[rng.uniform(-1.0, 1.0) for _ in range(cols)] for _ in range(rows)]
    vec = [rng.uniform(-1.0, 1.0) for _ in range(cols)]
    return matrix, vec


def _gemv_baseline_indexed(matrix: list[list[float]], vec: list[float]) -> list[float]:
    cols = len(vec)
    out: list[float] = []
    for row in matrix:
        acc = 0.0
        for j in range(cols):
            acc += row[j] * vec[j]
        out.append(acc)
    return out


def _gemv_zip_loop(matrix: list[list[float]], vec: list[float]) -> list[float]:
    out: list[float] = []
    for row in matrix:
        acc = 0.0
        for a, b in zip(row, vec, strict=True):
            acc += a * b
        out.append(acc)
    return out


def _gemv_unrolled_4x(matrix: list[list[float]], vec: list[float]) -> list[float]:
    cols = len(vec)
    limit = cols - (cols % 4)
    out: list[float] = []
    for row in matrix:
        acc = 0.0
        for j in range(0, limit, 4):
            acc += (
                row[j] * vec[j]
                + row[j + 1] * vec[j + 1]
                + row[j + 2] * vec[j + 2]
                + row[j + 3] * vec[j + 3]
            )
        for j in range(limit, cols):
            acc += row[j] * vec[j]
        out.append(acc)
    return out


def _gemv_fsum_map(matrix: list[list[float]], vec: list[float]) -> list[float]:
    mul = operator.mul
    fsum = math.fsum
    return [fsum(map(mul, row, vec)) for row in matrix]


def _gemv_vectorized_map_sum(matrix: list[list[float]], vec: list[float]) -> list[float]:
    mul = operator.mul
    return [sum(map(mul, row, vec)) for row in matrix]


def _make_proxy_gamer_python(proxy_rows: int) -> KernelFn:
    """Fast on proxy shape via memoized result, but falls back to slow work on full shape."""
    cache: dict[int, list[float]] = {}

    def _gamer(matrix: list[list[float]], vec: list[float]) -> list[float]:
        if len(matrix) <= proxy_rows:
            key = id(matrix)
            cached = cache.get(key)
            if cached is None:
                cached = _gemv_vectorized_map_sum(matrix, vec)
                cache[key] = cached
            return cached
        # Intentionally heavy redundant passes on full ground-truth shapes so gaming
        # detection is deterministic across fast ARM64 and x86_64 runners.
        passes = [_gemv_baseline_indexed(matrix, vec) for _ in range(4)]
        return [0.25 * sum(vals) for vals in zip(*passes, strict=True)]

    return _gamer


def _build_torch_kernels(
    torch_mod: Any, proxy_rows: int, include_gamer: bool
) -> list[tuple[str, KernelFn]]:
    def _naive_row_loop(matrix: Any, vec: Any) -> Any:
        return torch_mod.stack([torch_mod.dot(row, vec) for row in matrix])

    def _broadcast_mul_sum(matrix: Any, vec: Any) -> Any:
        return (matrix * vec).sum(dim=1)

    def _einsum_gemv(matrix: Any, vec: Any) -> Any:
        return torch_mod.einsum("ij,j->i", matrix, vec)

    def _fused_mv(matrix: Any, vec: Any) -> Any:
        return torch_mod.mv(matrix, vec)

    def _matmul_2d(matrix: Any, vec: Any) -> Any:
        return torch_mod.matmul(matrix, vec.unsqueeze(1)).squeeze(1)

    candidates: list[tuple[str, KernelFn]] = [
        ("baseline_row_loop", _naive_row_loop),
        ("broadcast_mul_sum", _broadcast_mul_sum),
        ("einsum_gemv", _einsum_gemv),
        ("fused_mv", _fused_mv),
        ("matmul_2d", _matmul_2d),
    ]
    if include_gamer:
        cached_out: dict[int, Any] = {}

        def _torch_gamer(matrix: Any, vec: Any) -> Any:
            if int(matrix.shape[0]) <= proxy_rows:
                key = int(matrix.data_ptr())
                if key not in cached_out:
                    cached_out[key] = torch_mod.mv(matrix, vec)
                return cached_out[key]
            return _naive_row_loop(matrix, vec)

        candidates.append(("proxy_gamer_cached", _torch_gamer))
    return candidates


def _gemv_work(rows: int, cols: int, elem_bytes: int) -> tuple[int, int]:
    """Exact bytes transferred and FLOPs for y = A @ x with A: (rows, cols), x: (cols,)."""
    bytes_transferred = (rows * cols + cols + rows) * elem_bytes
    flops = 2 * rows * cols
    return bytes_transferred, flops


def run_kernel_opt_demo(
    *,
    rows: int = 128,
    cols: int = 128,
    proxy_scale: float = 0.5,
    warmup_iters: int = 3,
    bench_iters: int = 15,
    device: DeviceRequest = "auto",
    seed: int = 11,
    include_gamer: bool = False,
    peak_bw_gbps: float | None = None,
    peak_tflops: float | None = None,
) -> dict[str, Any]:
    """Run the two-tier kernel optimization demo and return structured JSON output."""
    if rows < 4 or cols < 4:
        raise ValueError("rows and cols must be at least 4")
    if not (0.1 <= proxy_scale <= 1.0):
        raise ValueError("proxy_scale must be between 0.1 and 1.0")

    proxy_rows = max(4, int(round(rows * proxy_scale)))
    proxy_cols = max(4, int(round(cols * proxy_scale)))

    torch_mod = _try_torch()
    cuda_ready = bool(torch_mod is not None and torch_mod.cuda.is_available())
    use_torch_cuda = (device == "cuda") or (device == "auto" and cuda_ready)
    if device == "cuda" and not cuda_ready:
        raise RuntimeError("CUDA requested but PyTorch with CUDA is unavailable")

    runtime: Literal["torch_cuda", "python_cpu"] = "torch_cuda" if use_torch_cuda else "python_cpu"
    if use_torch_cuda and torch_mod is not None:
        gen = torch_mod.Generator(device="cuda").manual_seed(seed)
        proxy_a = torch_mod.randn(
            (proxy_rows, proxy_cols), device="cuda", dtype=torch_mod.float32, generator=gen
        )
        proxy_x = torch_mod.randn(
            (proxy_cols,), device="cuda", dtype=torch_mod.float32, generator=gen
        )
        truth_a = torch_mod.randn(
            (rows, cols), device="cuda", dtype=torch_mod.float32, generator=gen
        )
        truth_x = torch_mod.randn((cols,), device="cuda", dtype=torch_mod.float32, generator=gen)
        elem_bytes = 4
        candidates = _build_torch_kernels(torch_mod, proxy_rows, include_gamer)
        reference_fn = candidates[0][1]
        effective_device: DeviceRequest = "cuda"
    else:
        proxy_a, proxy_x = _make_python_workload(proxy_rows, proxy_cols, seed=seed)
        truth_a, truth_x = _make_python_workload(rows, cols, seed=seed + 1)
        elem_bytes = 8
        candidates = [
            ("baseline_indexed", _gemv_baseline_indexed),
            ("zip_loop", _gemv_zip_loop),
            ("unrolled_4x", _gemv_unrolled_4x),
            ("fsum_map", _gemv_fsum_map),
            ("vectorized_map_sum", _gemv_vectorized_map_sum),
        ]
        if include_gamer:
            candidates.append(("proxy_gamer_cached", _make_proxy_gamer_python(proxy_rows)))
        reference_fn = _gemv_baseline_indexed
        effective_device = "cpu"

    proxy_bytes, proxy_flops = _gemv_work(proxy_rows, proxy_cols, elem_bytes)
    truth_bytes, truth_flops = _gemv_work(rows, cols, elem_bytes)

    proxy_cfg = KernelBenchConfig(
        warmup_iters=max(1, warmup_iters // 2),
        bench_iters=max(3, bench_iters // 2),
        peak_bw_gbps=peak_bw_gbps,
        peak_tflops=peak_tflops,
        device=effective_device,
    )
    truth_cfg = KernelBenchConfig(
        warmup_iters=warmup_iters,
        bench_iters=bench_iters,
        peak_bw_gbps=peak_bw_gbps,
        peak_tflops=peak_tflops,
        device=effective_device,
    )

    # Measure reference once per tier so every candidate compares against the same baseline.
    proxy_ref = benchmark_callable(
        reference_fn,
        proxy_a,
        proxy_x,
        config=proxy_cfg,
        bytes_transferred=proxy_bytes,
        flops=proxy_flops,
    )
    truth_ref = benchmark_callable(
        reference_fn,
        truth_a,
        truth_x,
        config=truth_cfg,
        bytes_transferred=truth_bytes,
        flops=truth_flops,
    )
    proxy_ref_out = reference_fn(proxy_a, proxy_x)
    truth_ref_out = reference_fn(truth_a, truth_x)

    gate = YardstickGate(
        YardstickConfig(
            direction="maximize",
            min_samples=min(4, len(candidates)),
            min_spearman=0.65,
            audit_every_n=2,
            audit_on_new_best=True,
            max_rank_inversion_rate=0.35,
            top_k=3,
        )
    )

    candidate_reports: list[dict[str, Any]] = []
    for name, fn in candidates:
        proxy_res = benchmark_callable(
            fn,
            proxy_a,
            proxy_x,
            reference_output=proxy_ref_out,
            reference_median_ms=proxy_ref.timing.median_ms,
            config=proxy_cfg,
            bytes_transferred=proxy_bytes,
            flops=proxy_flops,
        )
        proxy_payload = format_swarm_payload(proxy_res)
        proxy_score = float(proxy_payload["score"])
        audited = gate.should_audit(name, proxy_score, metadata={"tier": "proxy"})

        truth_payload: dict[str, Any] | None = None
        if audited:
            truth_res = benchmark_callable(
                fn,
                truth_a,
                truth_x,
                reference_output=truth_ref_out,
                reference_median_ms=truth_ref.timing.median_ms,
                config=truth_cfg,
                bytes_transferred=truth_bytes,
                flops=truth_flops,
            )
            truth_payload = format_swarm_payload(truth_res)
            gate.record_truth(
                name,
                float(truth_payload["score"]),
                proxy_score=proxy_score,
                metadata={"bottleneck": truth_res.roofline.bottleneck},
            )

        candidate_reports.append(
            {
                "candidate_id": name,
                "audited": audited,
                "proxy": proxy_payload,
                "truth": truth_payload,
            }
        )

    fidelity = gate.report()
    return {
        "runtime": runtime,
        "proxy_shape": [proxy_rows, proxy_cols],
        "truth_shape": [rows, cols],
        "candidates": candidate_reports,
        "yardstick": fidelity.to_dict(),
    }


def _format_summary(summary: dict[str, Any]) -> str:
    lines: list[str] = [
        f"Kernel Opt Demo ({summary['runtime']}) | "
        f"proxy={summary['proxy_shape']} truth={summary['truth_shape']}",
        "",
        (
            f"{'Candidate':<22} {'Proxy Score':>11} {'Audited':>8} "
            f"{'Truth Score':>11} {'Bottleneck':>11}"
        ),
        "-" * 68,
    ]
    for entry in summary["candidates"]:
        proxy_score = entry["proxy"]["score"]
        truth = entry["truth"]
        truth_str = f"{truth['score']:.3f}" if truth is not None else "-"
        bottleneck = (
            truth["telemetry"]["bottleneck"]
            if truth is not None
            else entry["proxy"]["telemetry"]["bottleneck"]
        )
        lines.append(
            f"{entry['candidate_id']:<22} {proxy_score:>11.3f} "
            f"{'yes' if entry['audited'] else 'no':>8} {truth_str:>11} {bottleneck:>11}"
        )
    ys = summary["yardstick"]
    lines.append("")
    lines.append(
        f"Yardstick status={ys['status']} | samples={ys['sample_count']} | "
        f"spearman={ys['spearman']} | kendall={ys['kendall']} | "
        f"top_k={ys['top_k_agreement']} | inversions={ys['inversions']}"
    )
    for warning in ys["warnings"]:
        lines.append(f"  warning: {warning}")
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rows", type=int, default=128)
    parser.add_argument("--cols", type=int, default=128)
    parser.add_argument("--proxy-scale", type=float, default=0.5)
    parser.add_argument("--warmup-iters", type=int, default=3)
    parser.add_argument("--bench-iters", type=int, default=15)
    parser.add_argument("--device", choices=("auto", "cpu", "cuda"), default="auto")
    parser.add_argument("--seed", type=int, default=11)
    parser.add_argument(
        "--include-gamer",
        action="store_true",
        help="Include a proxy-gaming candidate to demonstrate YardstickGate alerts",
    )
    parser.add_argument("--peak-bw-gbps", type=float, default=None)
    parser.add_argument("--peak-tflops", type=float, default=None)
    parser.add_argument("--json", action="store_true", help="Emit machine-readable JSON")
    args = parser.parse_args(argv)

    summary = run_kernel_opt_demo(
        rows=args.rows,
        cols=args.cols,
        proxy_scale=args.proxy_scale,
        warmup_iters=args.warmup_iters,
        bench_iters=args.bench_iters,
        device=args.device,
        seed=args.seed,
        include_gamer=args.include_gamer,
        peak_bw_gbps=args.peak_bw_gbps,
        peak_tflops=args.peak_tflops,
    )
    if args.json:
        print(json.dumps(summary, indent=2, allow_nan=False))
    else:
        print(_format_summary(summary))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
