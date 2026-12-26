# Research benchmarks

Run these workloads from a source checkout. The program benchmark needs the
core dependencies. The two training workloads use the existing Torch extra.

~~~sh
uv sync --locked --group dev
uv run --no-sync python -m benchmarks program --budget 12 --seed 11
uv sync --locked --group dev --extra torch
uv run --no-sync python -m benchmarks mlp --device cpu --size small
uv run --no-sync python -m benchmarks nanogpt --device mps --size small
~~~

| Workload | Candidate | Search metric |
| --- | --- | --- |
| `code_opt` (`benchmarks/code_opt.yaml`) | Cumulative unified diff against `benchmarks/code_opt_target.py` | Correctness pass rate plus speed bonus (`score`), maximize |
| `program` | Four instructions that normalize a label | Fixed unit-test pass rate, maximize |
| `mlp` | Hidden width, activation and learning rate of a Torch MLP | Held-out quadrant classification accuracy, maximize |
| `nanogpt` | Three edited lines of a causal transformer's training program | Held-out next-token cross entropy, minimize |

Each model trains from scratch. Synthetic data generation is deterministic and
requires no external dataset. The device option selects CPU, MPS or CUDA. On a
provisioned GPU, use `--size full --device cuda` for the larger training budget.

The default output contains random and greedy runs. Random samples the search
space uniformly. Greedy mutates one field of the current incumbent and prefers
untried neighbors. Both start from the same candidate. Each proposal consumes
one trial, including an invalid response or timeout. The JSON includes each
candidate, raw score, running best, failure and elapsed seconds.

## Patchable code optimization (`benchmarks/code_opt.yaml`)

Unlike the fixed-vocabulary `program` table, `benchmarks/code_opt.yaml`
exercises real cumulative unified-diff hill-climbing over a pure-Python target
module (`benchmarks/code_opt_target.py`) that performs event-log deduplication
and group/tag query aggregation. The baseline implementation intentionally
contains three correctness edge-case bugs (equal-timestamp tie-breaking,
exclusive `min_value`, raw tag matching) and quadratic O(N^2 + Q*N) scans.

Run the included two-generation diff progression on persistent warm workers
(`WarmBackend`) with zero external dependencies:

~~~sh
uv run --no-sync research swarm run benchmarks/code_opt.yaml --db .research/code_opt.sqlite
~~~

The worker (`python -m benchmarks.code_opt`) supports both one-shot
`LocalBackend` (`SWARM_TRIAL` / `SWARM_METRICS`) and persistent JSONL
`WarmBackend` (`--warm` or `SWARM_WARM_WORKER=1`). For each trial, it applies
`candidate.diff` in an isolated temporary directory, runs 8 deterministic
correctness unit tests plus a fidelity-scaled micro-benchmark, and reports
`score`, `pass_rate`, and `elapsed_ms`. Unapplicable diffs, syntax errors, and
runtime exceptions are recorded cleanly as failed attempts (failure-as-data).

To let an LLM or external coding agent autonomously patch
`benchmarks/code_opt_target.py`, uncomment the `proposer` and `options.search`
block in `benchmarks/code_opt.yaml`. `llm-code-diff` reads the file directly
from `task_dir`/`repo_dir` (no inline source required) and works with
`openai` (OpenAI-compatible), `anthropic`, `ollama` (local or remote
`OLLAMA_HOST`), and `agent` (`claude`, `codex`, or any JSON-emitting CLI).

For a local LLM run on the equal-budget CLI suite, start Ollama with an installed model and pass its name.

~~~sh
uv run --no-sync python -m benchmarks program --strategy llm --model LOCAL_MODEL
uv run --no-sync python -m benchmarks nanogpt --strategy llm --model LOCAL_MODEL --device cpu
~~~

The program evaluator runs a candidate's instructions on fixed test cases.
The training-code evaluator applies the model's chosen source lines to the
optimizer and schedule. It trains a causal attention block on synthetic token
sequences. The edit vocabulary gives every search policy the same space.
Ollama receives search scores and previous edits. The report includes its
measured input and output tokens.

Compare policies with 12 trials per arm on seeds 11, 23 and 47. Fix the
profile and device across arms. Report all paired differences, ties and
failures with the running-best curves. This comparison controls the trial
budget. Elapsed time and LLM token usage are separate measurements.

Use `benchmarks.suite.run_search(task, policy, budget=12, seed=11)` to supply
another proposer. It receives the task, trial history and a seeded RNG, and
returns one candidate dictionary. A proposer can edit a recipe from its history
or reuse a dictionary between proposals. Each trial keeps the recipe submitted
for its score, including failed evaluations. For a campaign worker, use
`python -m benchmarks.trial TASK`. It reads `SWARM_TRIAL`, evaluates the
candidate's `params`, and writes one numeric metric to `SWARM_METRICS`.

## Calibration and held-out decisions

The CLI calibrates three fixed recipes on three seeds before its first search
trial. It fits target score against proxy score across recipe means. The
report includes the fitted slope, pooled within-recipe seed noise and measured
trials per second. A flat proxy produces a null slope. Calibration uses
separate examples and counts 18 measurements outside each arm's search budget.

Each arm nominates its best search candidate. The study compares this recipe
with the baseline on selection cases using paired seeds. An improvement must
exceed the estimated noise threshold. Then the study checks the candidate
and baseline on confirmation cases at the same fixed seed. A positive
held-out gain promotes the candidate. The JSON reports each arm's decision
and selected recipe. Proposers receive search history only.

The CLI stores the study in `.research/benchmarks/`. Use `--study FILE` to
choose its location. Reuse the file across arms and repeats so confirmation
scores and exposure counts survive restarts. A scorer failure consumes the
reserved look. A changed split, scorer revision or decision rule needs a new
calibration. Programmatic campaigns can call `benchmarks.study.run_campaign`
with a shared study. For swarm YAML, set
`panel_policy: benchmarks.study:worker_policy` with the benchmark trial command.

Use `--protocol v2` for the preregistered comparison with larger training
spaces and fresh data streams. The default `v1` reproduces the original
search space and seeds. Each protocol uses its own default study file.
The `confirmed_score` field reads the selected recipe's stored measurement.

[Confirmatory comparison protocol](protocol-v2.md)

[Campaign CLI comparison on fresh v1 panels](../docs/search-quality.md)

## Single-GPU CUDA qualification

Run the bounded nanoGPT campaign or reproduce the Qwen GGUF inference comparison
on one CUDA device. [RTX Spark measurements and commands](rtx-spark.md)
