# Kernel Benchmark Harness and Proxy Yardstick Gate

Autoresearch Swarm includes two zero-dependency building blocks for fast,
trustworthy kernel and multi-fidelity optimization campaigns:

- **Proxy Yardstick & Fidelity Correlation Gate** (`research_swarm.swarm.yardstick`):
  two-tier evaluation audit scheduling, pure-Python rank-correlation monitoring,
  and automatic proxy-gaming / drift detection.
- **Reusable GPU/Kernel Benchmark Harness** (`research_swarm.swarm.kernel_harness`):
  CUDA-synchronized and CPU-fallback benchmarking with numerical exactness
  checks, robust latency statistics, roofline bottleneck classification,
  Speed-of-Light (SOL) gaming guards, and Swarm JSON payload formatting.

Both modules use only core dependencies (Python stdlib + Pydantic). `torch` and
`triton` are imported lazily at runtime only when available.

---

## Proxy Yardstick & Fidelity Correlation Gate

Inspired by SkyOpt/DuoDiscover and AlphaEvolve two-tier evaluation, fast proxy
evaluators (smaller shapes, shorter runs, or cheaper surrogates) accelerate
search, but can drift or get gamed when candidates overfit the proxy.
`YardstickGate` schedules selective ground-truth audits and monitors whether
proxy rankings still predict real performance.

### Configuration (`YardstickConfig`)

| Field | Default | Meaning |
| --- | --- | --- |
| `direction` | `"maximize"` | Optimization direction (`"maximize"` or `"minimize"`). |
| `min_samples` | `5` | Minimum paired `(proxy, truth)` observations before leaving `"insufficient_samples"`. |
| `min_spearman` | `0.7` | Minimum acceptable Spearman rank correlation before flagging `"drifted"`. |
| `audit_every_n` | `5` | Periodic ground-truth audit cadence (every `N` proxy evaluations). |
| `audit_on_new_best` | `True` | Always audit when a candidate sets a new best proxy score. |
| `max_rank_inversion_rate` | `0.25` | Maximum allowed fraction of discordant pairs before flagging `"drifted"`. |
| `top_k` | `3` | Cutoff used for `top_k_agreement`. |
| `gaming_proxy_gain_threshold` | `0.10` | Minimum relative proxy gain over baseline that triggers gaming inspection if truth stalls or regresses. |
| `gaming_truth_tolerance` | `1e-9` | Tolerance for treating truth change as flat/regressed. |

### Fidelity Report (`FidelityReport`)

Every call to `record_truth(...)` or `report()` returns an immutable
`FidelityReport` with strict JSON serialization (`to_dict()`, `to_json()`):

- `status`:
  - `"insufficient_samples"`: fewer than `min_samples` paired audits recorded.
  - `"healthy"`: Spearman correlation and inversion rate are within thresholds and no proxy gaming is detected.
  - `"drifted"`: proxy correlation dropped below `min_spearman`, rank inversion rate exceeded `max_rank_inversion_rate`, or scores became constant.
  - `"gaming_suspected"`: the proxy-best candidate improved materially over baseline while ground truth regressed or stayed flat, or Spearman correlation went negative under proxy gains.
- `spearman`: pure-Python Spearman rank correlation (with midranks for ties).
- `kendall`: pure-Python Kendall tau-b (adjusted for ties).
- `top_k_agreement`: overlap fraction between top-`k` proxy and top-`k` truth candidates.
- `inversions`, `total_pairs`, `inversion_rate`: strict discordant pair counts.
- `gaming_candidates`, `warnings`: candidate IDs and diagnostic messages.

### Usage and Checkpointing

~~~python
from research_swarm.swarm.yardstick import YardstickConfig, YardstickGate

gate = YardstickGate(
    YardstickConfig(
        direction="maximize",
        min_samples=5,
        min_spearman=0.7,
        audit_every_n=5,
        audit_on_new_best=True,
    )
)

if gate.should_audit("cand-1", proxy_score=2.4):
    report = gate.record_truth("cand-1", truth_score=2.1)
    if report.status == "gaming_suspected":
        print("Audit warnings:", report.warnings)

# Save and restore across restarts
checkpoint = gate.to_json()
restored = YardstickGate.from_json(checkpoint)
~~~

---

## Reusable GPU/Kernel Benchmark Harness

Distilled from Blackwell Triton/CUDA kernel sprints, `kernel_harness.py`
standardizes accuracy gating, synchronized timing, roofline diagnostics, and
Swarm payload formatting.

### Configuration (`KernelBenchConfig`)

| Field | Default | Meaning |
| --- | --- | --- |
| `warmup_iters` | `5` | Unmeasured warmup calls before timing. |
| `bench_iters` | `20` | Measured iterations used for median/mean/IQR/p95 latency. |
| `rtol`, `atol` | `1e-3`, `1e-4` | Elementwise `allclose` tolerances. |
| `max_rel_l2` | `1e-2` | Maximum allowed relative L2 error `||cand - ref||_2 / ||ref||_2`. |
| `min_cos_sim` | `0.999` | Minimum allowed cosine similarity between candidate and reference. |
| `peak_bw_gbps` | `None` | Hardware peak memory bandwidth in GB/s (for roofline + SOL checks). |
| `peak_tflops` | `None` | Hardware peak compute throughput in TFLOPS (for roofline + SOL checks). |
| `sol_ceiling_factor` | `1.05` | Flags `sol_violation=True` if achieved BW or TFLOPS exceeds `1.05x` peak. |
| `compare_torch_compile` | `False` | Optionally benchmark a `torch.compile` baseline when PyTorch is available. |
| `device` | `"auto"` | `"auto"` uses CUDA when active CUDA tensors are present; `"cpu"` forces `perf_counter`. |

### Roofline Classification and SOL Guard

When `bytes_transferred` and/or `flops` are supplied to `benchmark_callable(...)`:

- Computes `achieved_bw_gbps`, `bw_utilization_pct`, `achieved_tflops`,
  `compute_utilization_pct`, and `arithmetic_intensity` (FLOPs/byte).
- Classifies `bottleneck` as:
  - `"accuracy"`: numerical check failed (NaN/Inf, shape mismatch, or error over threshold).
  - `"launch"`: both memory and compute utilization fall below `launch_bound_util_pct`.
  - `"memory"`: memory bandwidth utilization dominates compute utilization.
  - `"compute"`: compute utilization dominates memory bandwidth utilization.
  - `"balanced"`: memory and compute utilization are comparable.
- Sets `sol_violation=True` and marks `passed=False` if achieved bandwidth or
  TFLOPS exceeds `sol_ceiling_factor * peak` (catching un-synchronized launches,
  skipped work, or memoized output cheating).

### Swarm Evaluator Payload

`format_swarm_payload(result)` (or `result.to_swarm_payload()`) returns a
strict-JSON dictionary (`allow_nan=False` safe) with keys:

- `score`: `speedup_vs_reference` (default), throughput, or negative latency; `0.0` if `passed=False`.
- `metrics`: finite numeric metrics (`score`, `median_ms`, `mean_ms`, `iqr_ms`, `p95_ms`, speedups, roofline metrics, accuracy errors, `peak_vram_mb`).
- `telemetry`: device, bottleneck, SOL violation state, finiteness, and warnings.
- `passed`: boolean gate outcome.
- `failure_reason`: concise failure summary or `null`.

~~~python
from research_swarm.swarm.kernel_harness import KernelBenchConfig, benchmark_callable

result = benchmark_callable(
    candidate_kernel,
    matrix,
    vector,
    reference_fn=reference_kernel,
    bytes_transferred=bytes_moved,
    flops=total_flops,
    config=KernelBenchConfig(peak_bw_gbps=8000.0, peak_tflops=2250.0),
)
payload = result.to_swarm_payload()
~~~

---

## Runnable Example (`benchmarks/kernel_opt.py`)

Run the bundled matrix-vector reduction example directly on CPU (or CUDA if available):

~~~sh
uv run --no-sync python -m benchmarks.kernel_opt
uv run --no-sync python -m benchmarks.kernel_opt --include-gamer
uv run --no-sync python -m benchmarks.kernel_opt --json --rows 128 --cols 128
~~~

With `--include-gamer`, the demo injects a candidate that caches results on
small proxy shapes while regressing on full shapes, causing `YardstickGate` to
report `status="gaming_suspected"`.

## Verification

~~~sh
uv run --no-sync ruff check .
uv run --no-sync ruff format --check .
uv run --no-sync mypy src
uv run --no-sync pytest tests/swarm/test_yardstick.py tests/swarm/test_kernel_harness.py
~~~
