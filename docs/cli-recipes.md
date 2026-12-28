# CLI recipes and benchmarks

Start with the [CPU example](../README.md) and run these commands from the repository root.

## Start a campaign

Scaffold a new campaign YAML in seconds with `research new` (`code`, `script`,
or `params` templates):

~~~sh
uv run --no-sync research new exp.yaml --template code --target app.py \
  --command "python eval.py" --metric score
~~~

For a fresh run, override worker and trial limits without editing YAML. The
second command shows how to submit your own `my_patch.diff` to an active
campaign with budget remaining. Run it separately, not after the demo finishes.

~~~sh
uv run --no-sync research run benchmarks/code_opt.yaml --db .research/custom.sqlite \
  --workers 2 --trials 6 --warm --quiet

uv run --no-sync research submit code-opt-log-query --db .research/custom.sqlite \
  --id hand-tuned --diff my_patch.diff --operator manual
~~~

To try the panel-calibrated program normalization benchmark and export an
interactive HTML report:

~~~sh
uv run --no-sync python -m research_swarm swarm run benchmarks/program.yaml --db .research/program.sqlite
uv run --no-sync research report view --db .research/program.sqlite \
  --campaign program-normalization --output .research/program.html
~~~

## Capabilities

- **CLI and SQLite queue**: `research new`, `research run`,
  `research status`, `research watch`, `research diff`, `research apply`, and
  `research submit` cover the full scaffold-optimize-monitor-apply loop alongside
  `swarm {run,worker,advise}`, `init`, `serve`, `mcp`, `report {plot,view}`,
  `budget`, `events`, and `artifact {upload,download}`. Every campaign lives in
  a SQLite database with tables for the core records (`projects`, `campaigns`, `candidates`,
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
  without starting a fresh process for each trial, or fan out across dedicated hosts over plain
  OpenSSH via `SSHPoolBackend`.
- **Write-capable HTTP API, live Web UI, MCP server, and multi-worker pools**:
  `research serve` exposes campaign reads, trial listings
  (`GET /v1/campaigns/{id}/trials`), candidate submission
  (`POST /v1/campaigns/{id}/candidates`), wildcard multi-worker HTTP pools, and a
  zero-CDN campaign browser with an optional 3-second auto-refresh toggle and a
  collapsed candidate submission drawer. The browser and offline reports use
  [Overprint](overprint-ui.md), with embedded Geist fonts and Pop, Mono, Night
  and Ink themes. `research mcp` exposes the matching
  stdio tools (including `research_trials` and `research_submit_candidate`) for
  coding agents.

[Run a campaign](run-a-campaign.md) · [Operator guide](operator-guide.md) · [Design](design.md)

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

[Benchmark commands and comparison protocol](../benchmarks/README.md)
