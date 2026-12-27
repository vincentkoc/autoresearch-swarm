# Negative-Memory Ledger, Roofline Pivots, and Persistent Cross-Run KB

Autoresearch Swarm provides three deterministic memory primitives in
`research_swarm.swarm.kb` that complement the periodic LLM `Scratchpad`:

- **Killed-Hypothesis Negative-Memory Ledger** (`KillReason`, `KilledHypothesis`,
  `NegativeMemoryLedger`): tracks falsified, constraint-violating, or
  roofline-capped dead ends with `(family, signature)` deduplication and
  strictly bounded "Do Not Retry" prompt formatting.
- **Roofline / Bottleneck Architecture-Pivot Detector** (`RooflinePivotConfig`,
  `PivotDirective`, `RooflinePivotDetector`): detects consecutive stagnant or
  roofline-saturated trials per lineage and emits concrete architecture-level
  pivot directives instead of further parameter micro-tuning.
- **Cross-Run Persistent Knowledge Base** (`KBEntry`, `PersistentKB`): atomic
  JSONL-backed store of verified wins, killed dead ends, and hardware facts
  persisted across campaigns.

All three integrate directly with `Scratchpad` via `Scratchpad.with_memory(...)`
while keeping legacy 4-field `Scratchpad` JSON 100% backward compatible.

---

## 1. Killed-Hypothesis Negative-Memory Ledger

LLM proposers frequently rediscover the same dead ends across iterations unless
failed ideas are recorded explicitly with their failure evidence. `NegativeMemoryLedger`
captures structured kill records without bloating prompts.

### `KillReason` Values

| Reason | Meaning |
| --- | --- |
| `falsified_multiseed` | Looked promising on one seed or proxy but failed multi-seed confirmation. |
| `constraint_violation` | Exceeded memory, latency, accuracy, or domain constraints. |
| `roofline_capped` | Saturated hardware bandwidth/compute ceiling with no headroom left. |
| `regression` | Strictly worse than baseline or parent incumbent. |
| `verifier_rejected` | Blocked by static diff guards or LLM promotion auditing. |
| `sol_violation` | Exceeded Speed-of-Light hardware ceiling (invalid timing or skipped work). |
| `duplicate_dead_end` | Repeated an already-eliminated approach. |

### Deduplication, Prompt Rendering, and Checkpointing

Repeated kills sharing the same normalized `(family, signature)` increment
`occurrences` and update `last_seen_at` instead of emitting duplicate bullets.
`format_for_prompt(max_items=8, max_chars=1500)` renders a strictly bounded
`Do Not Retry (killed hypotheses):` section ordered by recurrence and recency.

```python
from research_swarm.swarm.kb import KillReason, NegativeMemoryLedger

ledger = NegativeMemoryLedger()
ledger.record(
    candidate_id="cand-12",
    summary="16x inner-loop unroll spills registers on B200",
    reason=KillReason.REGRESSION,
    family="gemm-tiled",
    signature="unroll-16x",
    evidence="speedup=0.72x vs baseline",
)

prompt_block = ledger.format_for_prompt(max_items=8, max_chars=1500)

# Persist and restore across campaign restarts
state = ledger.checkpoint_state()
restored = NegativeMemoryLedger.from_state(state)
```

---

## 2. Roofline / Bottleneck Architecture-Pivot Detector

Inspired by ForgeKernel M0 bottleneck diagnosis, `RooflinePivotDetector` tracks
consecutive trial telemetry per `family` (`bottleneck`, `bw_utilization_pct`,
`compute_utilization_pct`, `peak_vram_mb`, `max_abs_err`, `sol_violation`, and
`score`) — either as keyword arguments or directly from
`KernelBenchResult.to_swarm_payload()`.

### Configuration (`RooflinePivotConfig`)

| Field | Default | Meaning |
| --- | --- | --- |
| `direction` | `"maximize"` | Primary score direction (`"maximize"` or `"minimize"`). |
| `consecutive_threshold` | `2` | Consecutive stagnant or near-roofline trials before emitting a pivot. |
| `min_relative_improvement` | `0.02` | Minimum relative gain over family best to count as real progress and reset the streak. |
| `min_absolute_improvement` | `1e-9` | Minimum absolute delta required for meaningful improvement. |
| `roofline_utilization_pct` | `80.0` | BW/compute utilization % treated as near hardware roofline. |
| `max_abs_err_threshold` | `None` | Optional error ceiling that classifies trials as `"accuracy"` bound when exceeded. |
| `vram_warning_mb` | `None` | Optional VRAM ceiling that appends memory-footprint reduction guidance. |

### Trigger & Reset Semantics

- Emits a `PivotDirective(family, bottleneck, consecutive_count, evidence, recommendation)`
  when at least `consecutive_threshold` consecutive trials in a family hit the
  same bottleneck (`"memory"`, `"compute"`, `"launch"`, or `"accuracy"`) without
  meaningful primary improvement, or while pinned at or above `roofline_utilization_pct`.
- Resets the streak and clears the active directive when a trial achieves a
  meaningful primary improvement below the hardware roofline.
- Ignores `sol_violation=True` scores for best-score updates so invalid timings
  cannot mask a bottleneck streak.

```python
from research_swarm.swarm.kb import RooflinePivotConfig, RooflinePivotDetector

detector = RooflinePivotDetector(
    RooflinePivotConfig(
        direction="maximize", consecutive_threshold=2, roofline_utilization_pct=80.0
    )
)

detector.observe(family="rmsnorm", bottleneck="memory", bw_utilization_pct=85.0, score=1.10)
directive = detector.observe(
    family="rmsnorm", bottleneck="memory", bw_utilization_pct=87.5, score=1.11
)
if directive is not None:
    print(directive.recommendation)

# Checkpoint and restore across restarts
saved = detector.checkpoint_state()
restored = RooflinePivotDetector.from_state(saved)
```

---

## 3. Cross-Run Persistent Hardware/Domain Knowledge Base

Inspired by ForgeKernel `hw_kb/`, `PersistentKB` stores verified cross-campaign
findings in an atomic JSONL file (`kb_path`).

- Supports three entry kinds: `"win"`, `"killed"`, and `"hardware_fact"`.
- Deduplicates identical `(kind, domain, hardware, summary)` tuples cleanly.
- Safe under concurrent readers and missing files: reading a non-existent path
  returns an empty list without creating files, and writes use a sibling lock
  plus temp-file `fsync` + `os.replace`.

```python
from pathlib import Path
from research_swarm.swarm.kb import PersistentKB

kb = PersistentKB(Path(".swarm/hw_kb.jsonl"))
kb.add(
    kind="win",
    domain="matmul",
    hardware="B200",
    summary="Fuse bias+gelu epilogue into GEMM kernel",
    evidence="1.42x speedup, 81% BW util",
    source_campaign="matmul-sprint-01",
)

# Query newest-first in a later campaign
notes = kb.query(domain="matmul", hardware="B200", limit=5)
prompt_section = kb.format_for_prompt(domain="matmul", hardware="B200", max_items=8, max_chars=1500)
```

---

## 4. `Scratchpad` Integration

`Scratchpad` includes three optional list fields defaulting to empty lists:
`killed_hypotheses`, `pivot_directives`, and `prior_kb_notes`.

- Existing 4-field `Scratchpad` JSON validates unchanged, and `as_prompt_dict()`
  omits the three new keys whenever they are empty.
- `distill_scratchpad(...)` preserves deterministic memory fields from `previous`
  even when the LLM refresh only emits the core cognitive fields.
- `Scratchpad.with_memory(ledger=..., pivots=..., kb_notes=...)` merges live
  deterministic memory cleanly without mutating the original `Scratchpad`:

```python
from research_swarm.swarm.scratchpad import Scratchpad

pad = Scratchpad(confirmed_insights=["vectorized 128B loads improve occupancy"])
enriched = pad.with_memory(ledger=ledger, pivots=detector, kb_notes=kb)
prompt_payload = enriched.as_prompt_dict()
```

## Verification

```sh
uv run --no-sync ruff check .
uv run --no-sync ruff format --check .
uv run --no-sync mypy src
PYTHONPATH="$PWD/src" uv run --no-sync python -m pytest tests/swarm/test_kb_and_negative_memory.py tests/swarm/test_search_memory.py -q
```
