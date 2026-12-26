---
name: swarm-setup
description: "Configure and scaffold an autoresearch-swarm campaign on any repository with isolated diff evaluation, metric parsing, and single-model or multi-model ensemble proposers."
---

# Swarm Setup

Use this workflow to configure a reproducible `autoresearch-swarm` optimization campaign on any repository.

## 1. Install and Verify

From a source checkout (Python 3.11+ and `uv`):

```sh
uv sync --locked --no-dev
uv run --no-sync research --help
```

Or install into an existing project environment with `uv pip install autoresearch-swarm`.

## 2. Inspect Target Files and Evaluator

Before writing campaign YAML:

1. Identify the minimal set of editable target files (`search.path` or `search.paths`). Keep scope tight so diffs stay focused and reviewable.
2. Run the evaluation command once manually to confirm exit code `0`, runtime per trial, and exact metric output format.
3. Decide how the primary metric is collected:
   - **Regex extraction (`metric_regex`)**: simplest for existing benchmark scripts that print a metric line (e.g. `score: 0.9123`). Use one capturing group for the float.
   - **Structured JSON (`SWARM_METRICS`)**: for custom harnesses that read `SWARM_TRIAL` and write `{"metric": value}` to `SWARM_METRICS`.
4. Enable `apply_diff: true` for code-patching campaigns so `LocalBackend` evaluates each candidate diff inside an isolated symlink-overlay workspace without mutating your working tree.

## 3. Scaffold Campaign YAML

Generate a starter YAML file with `research new` (`code`, `script`, or `params` templates):

```sh
research new campaign.yaml --template code \
  --id my-opt \
  --target src/hot_path.py \
  --command "python bench.py" \
  --metric throughput \
  --direction maximize \
  --metric-regex "throughput:\s*([0-9eE.+-]+)"
```

## 4. Configure Providers or a Multi-Model Ensemble

### Single provider

Supported `search.provider` values:

- API presets: `openai`, `anthropic`, `gemini`, `openrouter`, `ollama` (require `model` and matching API key env var unless loopback).
- Native CLI coding agents: `claude-cli` and `codex-cli` (`model` is optional; uses each CLI's configured default when omitted).
- Custom external command: `agent` (requires `agent_command`).

```yaml
search:
  provider: claude-cli
  paths: [src/hot_path.py]
  objective: "Maximize throughput while preserving all unit tests."
```

### Heterogeneous multi-model ensemble

Set `search.models` to mix fast/cheap and frontier models (or CLI agents). `SearchPortfolio` builds named per-model bandit arms (`<operator>@<label>`) and routes trials by measured gain-per-cost while aggregating proposer token usage across every model:

```yaml
campaign_id: hot-path-ensemble
metric: throughput
direction: maximize
command: [python, bench.py]
apply_diff: true
metric_regex: "throughput:\\s*([0-9eE.+-]+)"
max_trials: 24
max_workers: 2
max_cost: 5.0
trial_timeout_seconds: 120
search:
  paths: [src/hot_path.py]
  objective: "Maximize throughput without breaking correctness."
  models:
    - openai:gpt-4o-mini
    - gemini:gemini-2.5-flash
    - name: frontier
      provider: anthropic
      model: claude-sonnet-4-6
      operators: [llm-code-diff, llm-code-crossover]
    - claude-cli
    - codex-cli:gpt-5.3-codex
```

## 5. Sanity-Check Before Scaling

Run a 2–4 trial smoke check with `--trials 4 --workers 1` before committing a larger budget, and store the SQLite queue in a dedicated path such as `.research/<campaign>.sqlite`.
