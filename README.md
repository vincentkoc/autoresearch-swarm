![Watercolor of glass cat’s-eye marbles with red, blue, green and gold ribbons](https://raw.githubusercontent.com/vincentkoc/autoresearch-swarm/main/docs/images/autoresearch-swarm.jpg)

# Autoresearch Swarm

Test code changes, prompts or training recipes in parallel and see which one wins on your metric.

[![PyPI version](https://img.shields.io/pypi/v/autoresearch-swarm.svg)](https://pypi.org/project/autoresearch-swarm/)
[![CI on main](https://img.shields.io/github/actions/workflow/status/vincentkoc/autoresearch-swarm/ci.yml?branch=main&label=CI)](https://github.com/vincentkoc/autoresearch-swarm/actions/workflows/ci.yml)
[![MIT license](https://img.shields.io/badge/license-MIT-blue.svg)](https://github.com/vincentkoc/autoresearch-swarm/blob/main/LICENSE)
[![Sponsor](https://img.shields.io/badge/Sponsor-30363d?logo=githubsponsors)](https://github.com/sponsors/vincentkoc)

**English** · [简体中文](https://github.com/vincentkoc/autoresearch-swarm/blob/main/docs/i18n/README.zh-CN.md) · [日本語](https://github.com/vincentkoc/autoresearch-swarm/blob/main/docs/i18n/README.ja.md) · [한국어](https://github.com/vincentkoc/autoresearch-swarm/blob/main/docs/i18n/README.ko.md) · [Español](https://github.com/vincentkoc/autoresearch-swarm/blob/main/docs/i18n/README.es.md) · [Français](https://github.com/vincentkoc/autoresearch-swarm/blob/main/docs/i18n/README.fr.md) · [Deutsch](https://github.com/vincentkoc/autoresearch-swarm/blob/main/docs/i18n/README.de.md) · [Русский](https://github.com/vincentkoc/autoresearch-swarm/blob/main/docs/i18n/README.ru.md)

You set the score to optimize, the trial budget and the number of workers. Swarm keeps every candidate and attempt in SQLite, including failures. You can resume a run, trace a result back to its parents and inspect the winning patch before applying it.

## Try it on a CPU

Can you speed up a Python log query without changing its answers? This [example](https://github.com/vincentkoc/autoresearch-swarm/blob/main/benchmarks/code_opt.yaml) tests three supplied versions with two workers. It runs locally on Linux or macOS with Python 3.11+ and [uv](https://docs.astral.sh/uv/). No GPU, model download or API key required.

```sh
git clone https://github.com/vincentkoc/autoresearch-swarm.git
cd autoresearch-swarm
uv sync --locked --no-dev
uv run --no-sync research run benchmarks/code_opt.yaml --db .research/code_opt.sqlite
uv run --no-sync research status --db .research/code_opt.sqlite
```

Look for **`indexed-query`** at the top of the leaderboard. The score rewards speed only after all eight tests pass. Timings vary by machine.

| Candidate | Tests passed | What changed |
| --- | --- | --- |
| `baseline` | 4/8 | Scans the events for every query. |
| `fix-edge-cases` | 8/8 | Fixes ties, tag matching and the minimum value check. |
| `indexed-query` | 8/8 | Keeps those fixes and builds an index once for all queries. |

Run the same `research run` command again to resume without repeating completed trials. To see the patch and check whether it applies **without editing your files**:

```sh
uv run --no-sync research diff --db .research/code_opt.sqlite
uv run --no-sync research apply --db .research/code_opt.sqlite --dry-run
```

Removing `--dry-run` writes the patch to your working tree. Review it first. This example is a smoke test; for a separate check on held-out cases, try the [calibrated campaign](https://github.com/vincentkoc/autoresearch-swarm/blob/main/docs/run-a-campaign.md).

## Run for days or continue later

In a local campaign YAML, set `max_trials: null` and `max_hours: 72` to run
for up to three days without a trial limit. Set both to `null` for no trial
or wall-clock cutoff. Neither setting invents more candidates: a finite grid
still ends. Use a proposer that keeps finding work or a queue that waits for
submissions. Keep a cost cap when using paid models.

Stop the local coordinator with Ctrl-C, then rerun the same command and database.
To raise a ceiling, edit the YAML and run `research run campaign.yaml --db swarm.sqlite --extend`.
Hours are **total wall time since creation**, including pauses, not hours added
on each restart. For shared runs, [pause, extend and resume](docs/service-mode.md)
without creating a new campaign.

## Run your own experiment

- **Choose a workload.** Start with the [CLI recipes](https://github.com/vincentkoc/autoresearch-swarm/blob/main/docs/cli-recipes.md) or compare [benchmarks](https://github.com/vincentkoc/autoresearch-swarm/blob/main/benchmarks/README.md) for code, classification and language models.
- **Propose candidates.** Supply patches yourself, use the [agent skills](https://github.com/vincentkoc/autoresearch-swarm/tree/main/skills) or configure a local or hosted model. Remote providers may receive code and incur charges. Run only workloads you trust.
- **Watch the run.** Use `research watch` for live updates. The [operator guide](https://github.com/vincentkoc/autoresearch-swarm/blob/main/docs/operator-guide.md) covers budgets, retries and evaluation. The [design guide](https://github.com/vincentkoc/autoresearch-swarm/blob/main/docs/design.md) explains how Swarm selects candidates.
- **Connect workers and agents.** Use the [HTTP API and MCP tools](https://github.com/vincentkoc/autoresearch-swarm/blob/main/docs/api.md) or run a [shared service](https://github.com/vincentkoc/autoresearch-swarm/blob/main/docs/service-mode.md) for multiple projects.

## Explore the results

In this synthetic [campaign](https://github.com/vincentkoc/autoresearch-swarm/blob/main/docs/campaign-view.md), four models propose changes to a character language model’s training recipe. Match each dot to the model that proposed the change using the colors in the leaderboard. The scores illustrate the interface, not model performance.

GPT-5.4 · Claude Sonnet 4.6 · Gemini 3.1 Pro · DeepSeek V4 Flash

![Four model colors on the validation loss chart and the five highest-ranked training recipes](https://raw.githubusercontent.com/vincentkoc/autoresearch-swarm/main/docs/images/campaign-overview.png)

Explore the [experiment graph](https://github.com/vincentkoc/autoresearch-swarm/blob/main/docs/experiment-graph.md) with a [600-record sample](https://github.com/vincentkoc/autoresearch-swarm/tree/main/examples/graph_inventory).

## Development

```sh
uv run ruff check .
uv run ruff format --check .
uv run mypy src
uv run python -m pytest
```

[Contributing](https://github.com/vincentkoc/autoresearch-swarm/blob/main/CONTRIBUTING.md) · [Release guide](https://github.com/vincentkoc/autoresearch-swarm/blob/main/docs/releasing.md) · [Overprint UI](https://github.com/vincentkoc/autoresearch-swarm/blob/main/docs/overprint-ui.md)

Inspired by [Andrej Karpathy’s autoresearch](https://github.com/karpathy/autoresearch). Independent implementation under the MIT license.
