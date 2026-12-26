---
name: swarm-inspect
description: "Inspect autoresearch-swarm leaderboards, proposer token usage and cost, candidate diffs, export HTML reports, and safely apply winning patches."
---

# Swarm Inspect

Use this workflow to audit campaign results, inspect diffs and proposer spend, export shareable views, and safely land winning changes.

## 1. Review Leaderboard and Operator Breakdown

```sh
research status --db .research/campaign.sqlite
# Machine-readable JSON output for scripts:
research status --db .research/campaign.sqlite --json
```

Check:
- Selected or top-ranked candidate ID, replicate count, and metric delta over baseline.
- Per-operator (and per-model `<operator>@<label>`) hit rates and failure counts.
- Persisted proposer token totals (requests, input tokens, output tokens).

## 2. Audit Proposer Cost and Event Trail

```sh
research budget my-opt --db .research/campaign.sqlite
research events --campaign my-opt --db .research/campaign.sqlite --limit 50
```

Verify measured resource/proposer costs against `max_cost` and confirm no unexpected failed or lost attempts.

## 3. Export Campaign Reports

Export a standalone interactive HTML campaign view (lineage, scores, diffs, and usage) or an SVG hill-climb chart:

```sh
research report view --db .research/campaign.sqlite \
  --campaign my-opt --output .research/my-opt.html

research report plot --db .research/campaign.sqlite \
  --campaign my-opt --output .research/my-opt.svg
```

Note: `report view` and `report plot` refuse to overwrite an existing `--output` file.

## 4. Inspect and Safely Land the Winning Diff

1. Read the full unified diff of the winning (or chosen `--candidate`) patch:

```sh
research diff --db .research/campaign.sqlite
research diff --db .research/campaign.sqlite --candidate <candidate_id>
```

2. Always validate and simulate the patch first with `--dry-run`:

```sh
research apply --db .research/campaign.sqlite --dir . --dry-run
```

3. Once the diff looks sound and `--dry-run` succeeds cleanly, apply it to your working tree:

```sh
research apply --db .research/campaign.sqlite --dir .
```

4. Run the repository's full test suite, linter, and independent confirmation benchmark on the patched working tree before committing.
