---
name: swarm-run
description: "Run, resume, watch, scale across HTTP/SSH/WarmBackend worker pools, and steer live autoresearch-swarm campaigns via CLI or MCP."
---

# Swarm Run

Use this workflow to launch, monitor, scale, and steer `autoresearch-swarm` campaigns.

## 1. Run and Resume Locally

```sh
research run campaign.yaml --db .research/campaign.sqlite
```

Re-running the same command against the same `--db` resumes cleanly without repeating finished trials. Common runtime overrides (no YAML edits needed):

```sh
research run campaign.yaml --db .research/campaign.sqlite \
  --workers 4 --trials 30 --provider openai --model gpt-4o-mini
```

- Pass `--quiet` to suppress live progress lines on stderr.
- Pass `--retry-exhausted` to ask the proposer again after previous exhaustion.

## 2. Watch Live Progress

Monitor leaderboard, attempt states, and throughput in a separate terminal:

```sh
research watch --db .research/campaign.sqlite --interval 2.0
# Single non-blocking snapshot:
research watch --db .research/campaign.sqlite --once
```

Against a remote HTTP controller:

```sh
research --controller http://127.0.0.1:8765 --token-file api.token watch my-opt --once
```

## 3. Scale Execution Backends

### Persistent WarmBackend workers (zero cold-start)

For workloads implementing the JSONL warm loop (and not using `apply_diff: true`), pass `--warm` or set `options.backend.warm: true`:

```sh
research run benchmarks/code_opt.yaml --db .research/code_opt.sqlite --warm
```

### Plain OpenSSH worker pool (`SSHPoolBackend`)

Distribute trials over OpenSSH without a coordinator server:

```yaml
backend: research_swarm.swarm.backends.ssh_pool:from_spec
options:
  backend:
    hosts:
      - target: gpu-box-1
        task_dir: /srv/work/repo
      - target: gpu-box-2
        task_dir: /srv/work/repo
```

### Multi-worker HTTP pool

Start the authenticated controller with a separate worker token (`--worker-id '*'` authorizes a wildcard worker pool):

```sh
research --token-file api.token serve \
  --host 127.0.0.1 --port 8765 \
  --db .research/campaign.sqlite \
  --worker-campaign my-opt \
  --worker-token-file worker.token \
  --worker-id "*"
```

Enroll one or more workers against that controller:

```sh
research --controller http://127.0.0.1:8765 --token-file worker.token \
  swarm worker campaign.yaml --worker-id worker-1
```

## 4. Steer Live Campaigns (CLI & MCP)

Inject hand-crafted or agent-generated candidates directly into a running or resumable queue:

```sh
research submit my-opt --db .research/campaign.sqlite \
  --id manual-vectorized --diff candidate.diff --operator manual
```

Or expose typed stdio MCP tools to an external coding agent:

```sh
research mcp --db .research/campaign.sqlite
```

Available MCP tools: `research_campaigns`, `research_campaign_snapshot`, `research_budget`, `research_events`, `research_trials`, and `research_submit_candidate`.
