# Autoresearch Swarm

Run bounded parallel optimization over code patches, prompts, or training recipes.
A local-first Python coordinator fills worker slots, persists every candidate and
attempt in SQLite, selects winners on your metric, and lets you inspect and apply
the winning diff directly from the CLI. Optional panel policies verify that search
gains hold on independent held-out examples.

Inspired by [Andrej Karpathy's autoresearch](https://github.com/karpathy/autoresearch).
Original MIT-licensed implementation.

## Five-minute CPU quickstart

From a source checkout on Linux or macOS (Python 3.11+ and `uv`), run the
patchable code-optimization benchmark with persistent warm workers
(`WarmBackend`). It uses only base dependencies and requires no model download
or API key.

~~~sh
uv sync --locked --no-dev
uv run --no-sync research run benchmarks/code_opt.yaml --db .research/code_opt.sqlite
~~~

This applies cumulative unified diffs against `benchmarks/code_opt_target.py`
(fixing correctness edge cases in generation 1 and eliminating quadratic loops
in generation 2) and selects `indexed-query`. Re-run the same command to resume
cleanly without repeating finished trials.

Then inspect or monitor the leaderboard live, review the winning unified diff,
and preview or apply it straight onto your working tree:

~~~sh
# Campaign progress, operator breakdown, and top-5 leaderboard (add --json for scripts)
uv run --no-sync research status --db .research/code_opt.sqlite

# Live terminal monitor (works with --db or --controller + --token-file; add --once for a snapshot)
uv run --no-sync research watch --db .research/code_opt.sqlite --once

# Raw unified diff of the winning candidate (pipeable to git apply)
uv run --no-sync research diff --db .research/code_opt.sqlite

# Validate and preview the patch without modifying files (drop --dry-run to apply)
uv run --no-sync research apply --db .research/code_opt.sqlite --dry-run
~~~

Scaffold a new campaign YAML in seconds with `research new` (`code`, `script`,
or `params` templates):

~~~sh
uv run --no-sync research new exp.yaml --template code --target app.py \
  --command "python eval.py" --metric score
~~~

Override concurrency, trial budget, warm workers, or model settings on the fly
without editing YAML, or inject candidates directly from scripts and agents:

~~~sh
uv run --no-sync research run benchmarks/code_opt.yaml --db .research/code_opt.sqlite \
  --workers 2 --trials 6 --warm --quiet

uv run --no-sync research submit code-opt-log-query --db .research/code_opt.sqlite \
  --id hand-tuned --diff my_patch.diff --operator manual
~~~

To try the panel-calibrated program normalization benchmark and export an
interactive HTML report:

~~~sh
uv run --no-sync research run benchmarks/program.yaml --db .research/program.sqlite
uv run --no-sync research report view --db .research/program.sqlite \
  --campaign program-normalization --output .research/program.html
~~~

## Capabilities

- **Dead-simple CLI workflow & SQLite queue**: `research new`, `research run`,
  `research status`, `research watch`, `research diff`, `research apply`, and
  `research submit` cover the full scaffold-optimize-monitor-apply loop alongside
  `swarm {run,worker,advise}`, `init`, `serve`, `mcp`, `report {plot,view}`,
  `budget`, `events`, and `artifact {upload,download}`. Every campaign lives in
  a portable six-table SQLite database (`projects`, `campaigns`, `candidates`,
  `trials`, `attempts`, `events`).
- **Pluggable LLM, native CLI, and multi-model ensemble proposers**:
  `search` / `options.search` and `research swarm advise` work with `ollama`
  (local or remote `host` / `OLLAMA_HOST`), `openai` (and OpenAI-compatible
  endpoints such as vLLM or LiteLLM), `anthropic`, `gemini`, `openrouter`,
  native `claude-cli` and `codex-cli` providers, and custom `agent` CLIs.
  Configure `search.models` to run a heterogeneous multi-model ensemble bandit
  across provider/model arms, or use the bundled coding-agent skills in
  `skills/` (`swarm-setup`, `swarm-run`, `swarm-inspect`).
- **Cumulative code diffs, rich feedback, and evolutionary archives**:
  `llm-code-diff` and `llm-code-crossover` read target files directly from
  `repo_dir`/`task_dir` via `path` or `paths`, reconstruct each parent's
  patched state, and emit cumulative unified diffs against the pinned base
  revision. Workloads can write structured diagnostics, per-case scores, and
  behavioral descriptors to `SWARM_FEEDBACK` to drive Pareto frontier selection,
  Clade-Metaproductivity (CMP) lineage scoring, adaptive MAP-Elites archives
  with island ring migration, pre-evaluation structural novelty rejection,
  periodic meta-scratchpad distillation, and co-evolving `program.md` strategy
  prompts.
- **Anti-reward-hacking verifier gate**: Add a `verify:` block to campaign YAML
  to enforce deterministic pre-submission static diff guards (`protected_paths`,
  `max_diff_lines`, default `SWARM_METRICS`/`SWARM_FEEDBACK`/`SWARM_USAGE`
  spoofing patterns, optional `forbid_dynamic_exec`) before workers execute, and
  an optional fail-closed independent LLM auditor (`audit_provider` /
  `audit_model`) before promoting a challenger to incumbent.
- **Persistent warm workers and plain SSH pools**: Enable `options.backend.warm: true`
  (or pass `--warm`) to reuse persistent JSONL worker processes across trials
  with zero cold-start overhead, or fan out across dedicated hosts over plain
  OpenSSH via `SSHPoolBackend`.
- **Write-capable HTTP API, live Web UI, MCP server, and multi-worker pools**:
  `research serve` exposes campaign reads, trial listings
  (`GET /v1/campaigns/{id}/trials`), candidate submission
  (`POST /v1/campaigns/{id}/candidates`), wildcard multi-worker HTTP pools, and a
  zero-CDN campaign browser with an optional 3-second auto-refresh toggle and a
  collapsed candidate submission drawer. The browser and offline reports use
  [Overprint](docs/overprint-ui.md), with embedded Geist fonts and Pop, Mono, Night
  and Ink themes. `research mcp` exposes the matching
  stdio tools (including `research_trials` and `research_submit_candidate`) for
  coding agents.

[Run a campaign](docs/run-a-campaign.md) · [Operator guide](docs/operator-guide.md) · [Design](docs/design.md)

## Benchmarks

| Workload | Measurement |
| --- | --- |
| Patchable code optimization (`benchmarks/code_opt.yaml`) | Correctness pass rate plus throughput bonus on patched Python code |
| Program optimization (`benchmarks/program.yaml`) | Fraction of fixed unit tests passed |
| MLP sweep | Classification accuracy on held-out synthetic points |
| Causal language model | Next-token validation loss after a training-code edit |

The `program`, `mlp` and `nanogpt` benchmarks include random and greedy
baselines at the same trial budget. Run the training tasks on CPU or MPS with
the small profile, or CUDA with the full profile. Autonomous code-diff runs can
target `benchmarks/code_opt_target.py` with `ollama`, `openai`, `anthropic`,
`gemini`, `openrouter`, `claude-cli`, `codex-cli`, or an external `agent` CLI.

[Benchmark commands and comparison protocol](benchmarks/README.md)

## Project and operator references

| Task | Reference |
| --- | --- |
| Write a campaign and interpret selection | [Run a campaign](docs/run-a-campaign.md) |
| Inspect attempts, budgets and panel exposures | [Operator guide](docs/operator-guide.md) |
| Extend a proposer, backend or evaluator | [Swarm design](docs/design.md) |
| Read/write HTTP API, MCP tools and worker pools | [HTTP API & MCP](docs/api.md) |
| Opt-in multi-project shared campaign service mode | [Shared service mode](docs/service-mode.md) |
| Publish a release | [Release guide](docs/releasing.md) |

## Explore recorded experiments

The controller campaign workspace displays score history, lineage and
activity. The experiment inventory lays out explicit parent links and
supports pan, zoom and pinning. The example below contains 600 synthetic
records across six research areas.

![Symmetric ring layout of synthetic experiment records](docs/images/symmetric-ring.png)

[Campaign workspace](docs/campaign-view.md) · [Experiment inventory](docs/experiment-graph.md) · [Generate the sample](examples/graph_inventory)

## Development

~~~sh
uv run ruff check .
uv run ruff format --check .
uv run mypy src
uv run python -m pytest
~~~

[Contributing](CONTRIBUTING.md)
