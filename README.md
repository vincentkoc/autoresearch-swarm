# Autoresearch Swarm

Run a bounded search over prompts, code patches or training recipes. A Python
coordinator fills worker slots, records each attempt in SQLite and selects
candidates using the campaign's metric. A panel policy measures whether a
search improvement holds on independent examples.

Inspired by [Andrej Karpathy's autoresearch](https://github.com/karpathy/autoresearch).
The implementation is original and MIT-licensed.

## Five-minute CPU quickstart

From the root of a source checkout on Linux or macOS, use uv and Python 3.11
or newer. This example scores three text-normalization programs on local CPU
workers. It uses the base dependencies and needs no model download or API key.

~~~sh
uv sync --locked --no-dev
uv run --no-sync python -m research_swarm swarm run benchmarks/program.yaml --db .research/program.sqlite
~~~

The JSON summary should show `trials: 3`, `attempts: 3` and `failed: 0`.
Look under `selected.result.attempt.trial.candidate.candidate_id` for
`normalized`, the program that passes every search case. Run the same command
again to resume. The winner and attempt count stay the same.

To run the real patchable code-optimization benchmark with persistent warm
workers (`WarmBackend`), execute:

~~~sh
uv run --no-sync research swarm run benchmarks/code_opt.yaml --db .research/code_opt.sqlite
~~~

This applies cumulative unified diffs against `benchmarks/code_opt_target.py`
(fixing correctness edge cases in generation 1 and eliminating quadratic loops
in generation 2) and selects `indexed-query`.

To inspect scores and selection history in a browser, export the campaign to a
new HTML file:

~~~sh
uv run --no-sync research report view --db .research/program.sqlite \
  --campaign program-normalization --output .research/program.html
~~~

## Capabilities

- **Focused CLI and SQLite queue**: `uv run --no-sync research --help` exposes
  9 top-level commands across 14 executable paths (`swarm {run,worker,notify,advise}`,
  `init`, `serve`, `mcp`, `report {plot,view}`, `campaign gc`, `budget`,
  `events`, `artifact {upload,download}`). Legacy `reactive`, `engine` and
  `project` stacks and compatibility shims have been removed. The campaign
  database keeps six tables (`projects`, `campaigns`, `candidates`, `trials`,
  `attempts`, `events`); panel studies keep two tables in their sidecar
  database; optional notifications live in `<campaign-db>.notifications.sqlite`.
- **Pluggable LLM and coding-agent proposers**: `options.search` and
  `research swarm advise` support `ollama` (local or remote `host`/`OLLAMA_HOST`),
  `openai` (OpenAI or any OpenAI-compatible server), `anthropic`, and `agent`
  (external CLI agents such as `claude` or `codex`).
- **Cumulative multi-generation and multi-file code diffs**: `llm-code-diff`
  reads target files directly from `repo_dir`/`task_dir` via `path` or `paths`
  (no inline source in YAML), reconstructs each parent's patched state, and
  emits cumulative unified diffs against the pinned base revision.
- **Persistent warm workers and plain SSH pools**: Set `options.backend.warm: true`
  to reuse persistent JSONL worker processes across trials with zero cold-start
  overhead, or dispatch to plain SSH hosts via `SSHPoolBackend` without AWS EC2
  or systemd keeper requirements.
- **Write-capable HTTP API, MCP tools and worker pools**: `research serve`
  serves campaign reads, trial listings (`GET /v1/campaigns/{id}/trials`),
  candidate submission (`POST /v1/campaigns/{id}/candidates`), and multi-worker
  HTTP pools (optional `--worker-id`). `research mcp` exposes the matching
  stdio tools, including `research_trials` and `research_submit_candidate`.

[Run a campaign](docs/run-a-campaign.md) · [Operator guide](docs/operator-guide.md) · [Campaign ops](docs/campaign-ops.md) · [Design](docs/design.md)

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
target `benchmarks/code_opt_target.py` with `ollama`, `openai`, `anthropic`
or an external `agent` CLI.

[Benchmark commands and comparison protocol](benchmarks/README.md)

## Project and operator references

| Task | Reference |
| --- | --- |
| Write a campaign and interpret selection | [Run a campaign](docs/run-a-campaign.md) |
| Inspect attempts, budgets and panel exposures | [Operator guide](docs/operator-guide.md) |
| Extend a proposer, backend or evaluator | [Swarm design](docs/design.md) |
| Upload and retrieve local campaign artifacts | [Artifact storage](docs/r2.md) |
| Read/write HTTP API, MCP tools and worker pools | [HTTP API & MCP](docs/api.md) · [Qualification history](docs/implementation.md) |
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
