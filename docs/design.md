# Autoresearch Swarm design

A campaign searches for a better recipe under a fixed objective and budget.
The coordinator asks for candidates, sends trials to workers, and compares
the resulting measurements. A workload supplies its own model and scorer.

[Run a campaign](run-a-campaign.md) · [Operate a campaign](operator-guide.md)

## Workloads

| Shape | Candidate | Trial | Objective example |
| --- | --- | --- | --- |
| LLM-only | Prompt or small program | Apply the artifact to fixed cases on CPU | Test pass rate |
| GPU-only | Model and optimizer parameters | Train and evaluate a model | Classification accuracy |
| LLM+GPU | A change to training code | Apply the edit, train and evaluate | Next-token validation loss |

An LLM can propose a candidate in the first or third workload.
It receives the task description and a bounded search history.
The worker runs the resulting candidate under the same scorer as its peers.

## Campaign contract

The YAML spec supplies the task, objective, capacity and stop conditions.
Python callers use the same fields on `CampaignSpec`.
The path to the YAML file provides the base for its task directory.

| Field | Meaning |
| --- | --- |
| `campaign_id` | Durable identity of this search |
| `metric`, `direction` | Numeric output and whether to maximize or minimize it |
| `evaluation_mode` | `auto` (resolving to `direct` or `calibrated`), or explicit `direct`/`smoke`/`calibrated` |
| `task_dir`, `command` | Working directory and argument vector for a trial |
| `candidates`, `search_space`, `search` | Named starting recipes, finite grid dimensions, or adaptive search/ensemble configuration |
| `verify` | Optional anti-reward-hacking static diff guards and LLM promotion auditor |
| `seed`, `fidelity` | Default random seed and amount of work for a trial |
| `max_trials`, `max_workers` | Total distinct trials (`null` for no ceiling) and concurrent work |
| `max_hours` | Wall-clock limit for new work, measured from campaign creation |
| `max_attempts` | Maximum executions of each trial, including the first |
| `trial_timeout_seconds` | Workload deadline |
| `proposal_timeout_seconds` | Proposal deadline |
| `target` | Optional stopping score in the declared direction |
| `top_k`, `min_replicates`, `min_delta` | Default ranking and replacement rule |
| `max_cost` and prices | Dispatch limit and rates for measured usage |

A campaign can select a proposer, backend, worker, selection policy and panel
policy by importable factory name. The backend sets up execution, while the
panel policy owns the evaluation split and the held-out decision.

The store keeps the effective campaign spec. Resuming with the same campaign
ID uses the recorded definition. A conflicting definition requires a new ID.

## Records

### Candidate

A candidate contains parameters, an optional text artifact or diff, and a
source revision when the task uses one. The task decides how to apply these
inputs. An optimizer can produce the same type of record as an LLM.

Each candidate has an ID, family, operator and parent IDs. Lineage describes
derivation. A parent link makes no claim about measured improvement.

### Trial

A trial binds one candidate to a campaign, seed and fidelity.
The loop derives a stable trial ID from these values.
Submitting the same trial again leaves one queue entry.

A different seed measures another draw from training randomness.
A different fidelity changes the work performed.
A retry of a failed attempt uses the original trial.

### Attempt

An attempt records one claim of a trial. It has an attempt ID, worker ID,
number and start time. The worker renews its heartbeat during execution.

An attempt produces an observation with a status, metrics, diagnostic
output and measured usage. Failed and lost attempts remain in the archive.

`Result.elapsed_seconds` optionally records the worker-measured monotonic wall
duration of `backend.execute`, including backend startup and cancellation cleanup.
It excludes queue/proposal time, the pre-execution hook and result callback delays.
Each concurrent attempt/retry owns its clock. The existing observation JSON stores
this additive field; older observations default to `None`. A failed hook or heartbeat
expiry without a worker measurement leaves it unavailable. HTTP claims advertise
`execution_timing` so new workers omit the field for older strict report endpoints;
new endpoints accept missing timing from older workers. Schema and protocol versions
are unchanged. SSH/SkyPilot backend responses retain their old wire shape; the
calling worker measures the complete backend execution instead. Timing is diagnostic,
not a client-supplied override of billing: the existing meter and controller-owned
charge calculation retain their semantics.

| Status | Interpretation |
| --- | --- |
| `ok` | The task produced its required metric and completed |
| `failed` | The execution reported a failure, such as a nonzero exit or invalid metric |
| `lost` | The worker or backend lost the execution, including an expired heartbeat |

## Control loop

~~~text
load spec and open queue
calibrate the panel policy
restore observations and the incumbent
while work remains:
    read completed attempts in event order
    tell the proposer and update selection (running promotion audit and panels when configured)
    ask for candidates up to available capacity
    filter proposals through static diff guards before submission
    submit approved trials and start workers for queued trials
    wait for a worker result or observe work owned elsewhere
report the archive and selected trial
~~~

Available capacity depends on the backend, active workers, queued work and
remaining trial budget. A large requested batch cannot override those limits.

The default proposer consumes named candidates and the finite grid.
A custom proposer receives the spec, archive and requested batch size.
It can return fewer candidates when an operator times out or exhausts its
space. The coordinator continues processing already submitted work.

Each accepted attempt reaches `tell`. A proposer can use failures to change
its next proposal. A failed recipe does not require a human decision before
other trials can finish.

The loop can resume after interruption. It restores archived observations,
reads existing trial IDs and recovers the selected trial from SQLite.
Replaying a completed finite campaign reuses its recorded trials.
Resuming preserves the original wall-clock deadline. After that deadline,
the queue refuses new claims and the coordinator collects active attempts.

### Extending a campaign

A normal resume still checks the saved spec. An explicit extension may only
increase `max_trials` or `max_hours`, including removing either ceiling. It
cannot change the workload, cost ceiling, workers, revision or search strategy.
The saved creation event remains the time origin. A 72-hour ceiling includes
paused time; if the campaign was created four days ago, use 168 total hours to
allow another three days. No time limit means no deadline for **new** work;
per-attempt timeouts still apply.

The service serializes extensions with pause, resume and worker claims in the
registry. Only a fully paused campaign or one completed at its trial or time
limit is eligible. An extension records the new absolute ceilings and leaves
it paused. An explicit resume starts a runner which reconciles the queue with
the registry before scheduling new work. Retrying a staged extension cannot
add the same hours twice. The original create request stays unchanged for
idempotency; use the status `budget` field for current ceilings.

### Search memory recovery

`SearchPortfolio` checkpoints its distilled scratchpad, refresh round and observation
window counters, per-operator window hit counts, and the complete `ProgramEvolver`
history, active/best versions, best hit rate, rollback count and pending-evaluation
flag. These are search-only state: held-out scores are not added to proposal memory.

Checkpoints identify an exact prefix of accepted attempt results. Resume first replays
that prefix to reconstruct archives, novelty registrations and measured bandit history,
then restores memory counters and strategy state, and finally replays newer results.
This avoids counting pre-checkpoint observations again in the current refresh window.
The loop checkpoints after observing results, after proposal calls (including a
timeout/interruption that unwinds the call), and on clean completion. An interrupted
meta-refresh restores its pre-refresh memory, retaining the window needed for
rollback evaluation; any provider usage is still accounted separately. A hard kill
during a proposal can lose memory updates since the last checkpoint; accepted trial
results remain durable and are replayed. In-flight provider calls are not resumed.

The existing events table gains an additive nullable `payload` JSON column, with
`kind=search_checkpoint` distinguishing the memory record. Panel evidence and usage
retain their dedicated columns and accounting semantics. The six tables and schema
version 1 remain unchanged. Read-only inspection of older files returns unavailable
memory without migrating them; opening the writable store installs the additive column.

Verifier rejection events use `verifier_static_rejected` and
`verifier_audit_rejected` kinds with candidate identity, reason and flags in
`payload`. Counts represent rejection decisions, not unique recipes or failed trials;
static rejects never spend trial budget. Audit rejects are loaded before selection on
resume, preserving exclusion without another audit call. Historical rejections from
before this event logging was introduced cannot be reconstructed.

## Queue and result publication

SQLite serializes claims and results. The swarm store uses six tables.

| Table | Content |
| --- | --- |
| `swarm_projects` | Project IDs and optional source snapshots |
| `swarm_campaigns` | Campaign spec, panel study binding and selected trial |
| `swarm_candidates` | Campaign-scoped recipe and ancestry |
| `swarm_trials` | Seed, fidelity, state and attempt count |
| `swarm_attempts` | Worker claim, heartbeat, reservation, cost and observation |
| `swarm_events` | Ordered changes for a campaign |

A claim checks concurrency and budget in the same write transaction that
moves a queued trial to running. The worker receives its attempt only after
the store records the claim.

~~~text
queued -> running -> ok             on success
                  -> queued         on failure or loss with tries remaining
                  -> failed or lost on the last try
~~~

A heartbeat updates the active attempt. Once an observation exists, a late
heartbeat or result cannot replace it. This prevents an old worker from
overwriting an accepted retry.

Heartbeat expiry records a lost attempt. A missing heartbeat alone cannot
establish that the workload has stopped. Tasks must tolerate duplicate
execution and keep outputs separate until the store accepts a result.

## Workload interface

The worker starts the task with its argument vector in `task_dir`. The task can be an
ordinary Python program, a training binary or a project-specific evaluator.
The swarm package does not need to import that project's model.

| Environment variable | Content |
| --- | --- |
| `SWARM_TRIAL` | Path to the JSON trial envelope |
| `SWARM_METRICS` | Destination for the numeric metrics object |
| `SWARM_FEEDBACK` | Optional destination for structured diagnostics, per-case scores, and behavioral descriptors |
| `SWARM_USAGE` | Optional destination for measured resource counters |
| `SWARM_DATA` | Path to staged inputs when the backend provides one |

The envelope includes the candidate, seed, fidelity and trial ID.
For example, a classifier could write this metrics object.

~~~json
{"accuracy": 0.875, "validation_examples": 256}
~~~

The declared metric must have a finite numeric value. The backend records
diagnostics from stdout and stderr. A nonzero exit, missing metric or timeout
produces a failed attempt.

Use the trial seed for stochastic training and record the source revision
needed to reconstruct a candidate. The workload owns its dataset, splits,
aggregation convention and treatment of missing examples.

Use separate attempt output locations for artifacts that can conflict.
The local backend removes its temporary trial envelope and output files
after it reads the result. A workload that needs a persistent checkpoint
writes it to a durable project path.

### Local diff workspaces

With local `apply_diff` execution, each attempt gets a full copied task tree before
its diff is applied, including baseline attempts without a diff. Unchanged
evaluators and helper modules remain in the trial tree when they resolve
`__file__` to locate imports or source files. A symlink overlay is not safe here:
resolving an unchanged evaluator would otherwise select the unmodified source.
Cache/environment exclusions and the service staging policy for database-named
files (`.sqlite`, `.sqlite3`, `.db`) and journal suffixes apply to trial workspaces.
These files are excluded rather than copied. Copies cost time and disk
proportional to the included task tree; keep large immutable datasets outside it
and use `SWARM_DATA` where appropriate, including read-only database datasets.
Source-provided symlinks are preserved, but patches through a directory symlink
escaping the copied tree are rejected without modifying the source,
and absolute references to original files are not rewritten: this is workspace
materialization, not an OS sandbox. Shared-service staging rejects source symlinks.

### Warm worker protocol

When `options.backend.warm: true` is set (or `research_swarm.swarm.backends.warm:from_spec`
is configured), `WarmBackend` sets `SWARM_WARM_WORKER=1` and keeps up to `slots`
persistent child processes alive across sequential trials over JSONL stdin/stdout.
Each request line on stdin is `{"attempt_id": "...", "trial": {...}}`. The worker
replies with one JSON line on stdout containing `attempt_id`, `status` (`ok` or `failed`),
and either `metrics` (finite numbers including the objective metric) or `error` plus
optional `logs` and usage counters. A timeout, crash or malformed protocol line
terminates that worker's process group and spawns a fresh worker for the next trial.

## Worker resources

A worker claims one trial, executes it with a backend and reports its
result. It releases its allocation after the attempt. Subprocess lifetime
belongs to the backend.

The local POSIX backend starts a guard to lead each command's process group.
The guard ends the group when the command exits or its socket to the worker
closes, including on timeout, cancellation or worker death. This also
releases output pipes held by children in the group. The backend keeps a
bounded tail of stdout and stderr.

The optional resource pool reserves CPU slots, LLM slots, token allowances
and GPU memory before a queue claim. Each pool tracks its own allocations
in memory. A GPU profile with no recorded peak reserves the device's
configured memory budget for one fit. When a fit reports a higher peak,
the pool budgets that peak for active fits of the same profile on the same
device before admitting new work.

A backend with explicit device binding can execute on the chosen device.
The training command must respect that binding.
Record device and workload size when comparing throughput.

## Meter

The cost meter combines elapsed execution time and token counts.
All configured prices use the same currency.

~~~text
compute cost = elapsed seconds × slot price per hour / 3600
input cost   = input tokens × input price per million / 1000000
output cost  = output tokens × output price per million / 1000000
attempt cost = compute cost + input cost + output cost
~~~

At claim time, the store checks recorded charges and in-flight estimates.
The estimate uses the configured time allowance and expected token counts.
Measured charges replace the estimate when execution finishes.

During a running attempt, a heartbeat can record accrued cost. If the worker
disappears, the store retains the amount it has observed.
Provider billing can include additional charges outside these inputs.

A zero hourly rate is appropriate for a local comparison that reports time
separately. It cannot estimate the cost of running the same workload on a
different backend.

## Search and population

The archive retains all observations. Ranking starts with successful
observations of the objective. The default population groups them by
candidate and fidelity, with one measurement per distinct seed.

A candidate must have enough distinct seeds for the configured replicate
count. The population ranks eligible candidates at the highest eligible
fidelity by mean score. With one worker and `top_k: 1`, an exact tie keeps
the first candidate observed at that fidelity. Otherwise candidate ID breaks the tie.

~~~text
candidate A at fidelity 0.25, seed 11
candidate A at fidelity 1.00, seed 11
candidate A at fidelity 1.00, seed 23
~~~

Only the last two observations contribute to A's full-fidelity mean.
Repeating the first observation cannot supply a second full-fidelity seed.

### In-memory archive indexes

`Population(spec, incremental_index=True)` is the default. It indexes eligible
candidate groups by fidelity and current family, caches each group's exact `fmean`,
and exposes an append-only archive through a fixed-length read-only `Sequence`.
Creating an archive view and reading its length do not copy earlier observations;
retained views do not grow when observations arrive. Slices produce tuples. Views
retain the backing archive, so keeping an old view also keeps newer observations
alive. They are sequences, not tuples or serialized snapshots.

`ranked()` still returns a new list at the highest eligible fidelity and costs
O(M log M) after invalidation for M eligible groups on that frontier, plus O(F)
to select among F eligible fidelities. Cached calls still copy M references.
`iter_ranked()` yields the same order lazily, and `top()` uses it. Consume the
iterator before the next `add()`; it is not a concurrent snapshot. The first query
builds a heap in O(M), then changed groups push versioned entries in O(log M).
Stale entries are skipped and periodically compacted with an O(M) rebuild; this
is not a worst-case constant-time update/query guarantee. Full traversal remains
output-sized, and many stale entries or rejected nominations can require a long
scan. Group recomputation reads that group's distinct seeds (O(R)), preserving
`fmean` and representative-trial semantics rather than changing floating-point
aggregation. A family replacement touches that candidate's eligible fidelities,
including replacement metadata carried by failed observations. Constraints remain
permanently disqualifying at the affected fidelity. Indexes rebuild from ordinary
observation replay; nothing new is persisted.

`NoveltyFilter(inverted_index=True)` is also the default. Exact fingerprint lookup
handles identical structures; shingle postings then compute exact intersection
counts for every positive-Jaccard match. Candidates with no shared shingles have
similarity zero; the earliest registration wins all ties, including zero and empty
fingerprints. Overwriting an ID removes its old postings without changing its
registration order. Threshold zero/one and atomic check-and-register keep the same
contracts. This is **not approximate LSH** and does not report a false maximum of
zero or admit a duplicate due to a probabilistic miss.

Novelty query work is proportional to query shingles plus their posting lengths
and matching candidates, with additional memory proportional to registered shingle
memberships. Exact duplicate buckets preserve registration ordering; overwriting an
ID can still scan/sort its old/new duplicate buckets. Unchanged registrations are
no-ops. Dense/common shingles can still touch the entire archive and may be
slower than the exhaustive size-pruned scan. Set `inverted_index=False` to use that
scan, or `incremental_index=False` to use the original population scan and tuple
snapshots. These constructor flags are fixed for the instance lifetime; they are
not live switches. Campaign/YAML wiring is separate from these APIs.

Local synthetic tests in `tests/swarm/test_archive_indexes.py` compare both paths,
including replay, seed overwrites, constraints, family changes and serial/parallel
ties. They count touched work instead of asserting wall-clock timings; they do not
qualify a native/provider workload or guarantee sublinear behavior for every archive.

Operators produce children by changing parameters, rewriting an artifact,
editing code, combining parents or drawing a new seed. An operator name in
the candidate record lets the campaign measure which changes paid off.

Model-backed operators (`llm-text-rewrite`, `llm-code-diff`, `llm-code-crossover`,
`llm-choice-rewrite`) and `research swarm advise` share pluggable structured-output
providers configured in `search` / `options.search` or via CLI flags:

- `ollama` — local or remote Ollama (`host`, `port`, `base_url`, or `OLLAMA_HOST`).
- `openai`, `gemini`, `openrouter` — OpenAI and OpenAI-compatible Chat Completions
  endpoints (`base_url`, `api_key_env`, `json_mode`: `json_schema` | `json_object` | `none`).
- `anthropic` — Anthropic Messages API (`api_key_env`, forced `emit_proposal` tool use).
- `claude-cli`, `codex-cli` — native Claude Code and Codex CLI structured-output providers.
- `agent` — external CLI coding agents via `agent_command` receiving
  `{"prompt", "schema", "seed"}` on stdin and returning JSON on stdout.

Configure `search.models` to run a heterogeneous multi-model ensemble: each model entry
registers its own bandit arms so `OperatorBandit` shifts proposal budget toward the
highest-yielding provider/operator combinations. Bundled skills under `skills/`
(`swarm-setup`, `swarm-run`, `swarm-inspect`) guide external coding agents through
campaign setup, execution, and result inspection.

#### Reasoning effort and service priority per model

A `search.models` entry is either a plain `provider:model` string or a mapping. A
mapping can set `reasoning` (`none` | `minimal` | `low` | `medium` | `high` |
`xhigh`) and `priority` (`default` | `flex` | `fast` | `ultrafast`). It can also set
its own `price_per_million_input_tokens` and `price_per_million_output_tokens`:

```yaml
search:
  models:
    - mistral:mistral-medium-3-5             # plain strings keep working
    - {provider: openai, model: gpt-5.5, reasoning: high, priority: fast,
       price_per_million_input_tokens: 2.5, price_per_million_output_tokens: 20}
    - {provider: openai, model: gpt-5.5, priority: ultrafast}
    - {provider: anthropic, model: claude-opus-5-5, reasoning: xhigh}
    - {provider: codex-cli, model: gpt-5.5, reasoning: medium, priority: flex}
```

Campaign specs and service `runners.*.search` validate each entry against its
provider. An unsupported level or tier is a configuration error; it is never
dropped silently. Requests send these fields:

| Provider | `reasoning` | `fast` | `ultrafast` | `flex` |
| --- | --- | --- | --- | --- |
| `openai` | `reasoning_effort` (all six) | `service_tier: priority` | priority + `reasoning_effort: none` | `service_tier: flex` |
| `openrouter` | `reasoning.effort` (all six) | `provider.sort: throughput` | throughput + effort `none` | rejected |
| `anthropic` | `output_config.effort` (`low`–`xhigh`) | `speed: fast` | fast + effort `low` | rejected |
| `gemini` | `reasoning_effort` (`none`–`high`) | rejected | rejected | rejected |
| `mistral` | `reasoning_effort` (`none`, `low`, `medium`, `high`) | rejected | rejected | rejected |
| `deepseek` | `none` → `thinking: disabled`; others → `thinking: enabled` + `reasoning_effort` | rejected | rejected | rejected |
| `xai` | `reasoning_effort` (`none`, `low`–`xhigh`) | rejected | rejected | rejected |
| `ollama` | `think`: `none` → `false`, `low`/`medium`/`high` | rejected | rejected | rejected |
| `codex-cli` | `-c model_reasoning_effort=…` (`minimal`–`xhigh`) | `-c service_tier="fast"` | fast + effort `low` | `-c service_tier="flex"` |
| `claude-cli` | `--effort` (`low`–`xhigh`) | rejected | rejected | rejected |
| `agent` | rejected | rejected | rejected | rejected |

No provider documents a tier faster than its priority tier. OpenAI accepts
`service_tier: fast` as an alias of `priority`. `ultrafast` therefore means the
fast tier plus the provider's lowest reasoning effort. An explicit effort above
`low` with `ultrafast` is rejected; use `fast` to keep a higher effort. `default`
leaves the provider default unchanged. Mistral's legacy `prompt_mode: reasoning` is
deprecated and is not used.

Support for a level can still vary by model. For example, some OpenAI models reject
`minimal`, and several Gemini models cannot disable thinking. Reasoning models can
also reject a custom `temperature`. If a provider returns a client error (400, 403,
404 or 422) for a request that carries these settings, the provider raises
`ProviderError`. The error includes the HTTP status, the effective settings and
the provider's message. The operator counts the failed proposal and the campaign
continues.

The effective settings appear in the arm label, for example
`llm-code-diff@openai:gpt-5.5·high·fast` or
`llm-code-diff@openai:gpt-5.5·none·ultrafast`, so trial provenance names them.
`RunSummary.proposer_models` and the service run summary report, for each label,
the provider, model, reasoning, priority, requests and tokens from the current
process. When a model sets its own prices, its tokens are charged at those rates
rather than the campaign-wide `price_per_million_*` rates. That cost counts toward
`max_cost`. On remote runners the enrolled worker sends the model's reasoning and
priority fields with its own key and reports only token counts; the service prices
those tokens at the arm's model rates, so a worker never sets the charged cost.

`CodeDiff` (`llm-code-diff`) and `CodeCrossover` (`llm-code-crossover`) read one file
(`path`) or multiple files (`paths`) directly from `repo_dir` (defaulting to `task_dir`)
without inlining source in YAML. On multi-generation hill-climbing, they apply parent diffs
onto the pinned base revision so the provider inspects the current source plus
`previous_diff`, validates Python syntax, and emits cumulative unified diffs against the
base revision.

A multi-fidelity policy can run inexpensive trials first and promote a
fraction to a higher rung. An island policy can choose parents from several
families. A paired-seed comparison can request another replicate before a
gain becomes eligible for promotion.

### Evolutionary archives, novelty, and meta-learning

Workloads can emit structured JSON diagnostics (such as per-case scores, error traces,
and numeric behavioral descriptors) to `SWARM_FEEDBACK`, persisted on `Result.feedback`.
Search modules build on this feedback and lineage graph:

- **Pareto frontier & complementary crossover** (`pareto_parents`, `complementary_pair`):
  Retain non-dominated candidates across metrics or per-case scores and pair parents
  with complementary strengths.
- **Clade-Metaproductivity (CMP)** (`clade_metaproductivity`, `island_parents`):
  Score lineages by descendant improvement rate as well as own score so productive
  branches keep receiving search budget.
- **MAP-Elites behavioral archive** (`MapElitesGrid`): Maintain an adaptive 1D/2D
  quality-diversity archive partitioned by behavioral descriptors with optional
  synchronous island ring migration.
- **Novelty filtering & meta-learning**: Reject structurally duplicate proposals
  before spending evaluation budget, periodically distill search history into a
  compact meta-scratchpad, and co-evolve `program.md` strategy prompts across
  generations.

### Anti-reward-hacking verifier gate

Campaigns can declare a `verify:` block (`VerifierConfig`) to defend against
evaluator tampering and reward hacking in two stages:

1. **Pre-submission static gate (`StaticVerifier`)**: Runs in `SwarmLoop.run()`
   before a proposed candidate is admitted to SQLite or dispatched to workers.
   Inspects touched diff paths and newly added `+` lines (ignoring context and
   removed `-` lines) to reject edits to `protected_paths` (glob/prefix patterns),
   diffs exceeding `max_diff_lines` (added + removed), added lines matching
   `forbid_patterns` (defaulting to `SWARM_METRICS`, `SWARM_FEEDBACK`, and
   `SWARM_USAGE`), and optional `forbid_dynamic_exec` (`eval`/`exec`/`__import__`
   in Python diffs).
2. **Pre-promotion audit gate (`AuditVerifier`)**: When `audit_provider` (and
   `audit_model` where required) is configured, runs an independent LLM auditor
   in `SwarmLoop._select()` before promoting a new challenger to incumbent.
   Returns strict JSON `{"approved", "reason", "flags"}` and fails closed on
   timeout, provider error, or malformed output. Rejected candidates are added
   to `_rejected` so selection falls through cleanly to the next eligible candidate.

## Evaluation panels

A panel lists stable IDs for evaluation members. Use subject IDs when
examples from the same subject would leak information between splits.
Check those IDs against the training manifest before the first trial.

| Split | Purpose |
| --- | --- |
| Training | Fit a candidate's model |
| Calibration proxy | Measure known variants with the proxy protocol |
| Calibration target | Measure the same variants with the target protocol |
| Search | Rank proposed candidates |
| Selection | Compare a nominated candidate against the incumbent |
| Confirmation | Check that the gain survives on independent cases |

The study rejects duplicate IDs within and across the declared splits.
The evaluator receives the declared member list for its role.
A workload must use that list when it computes the score. Look counts
record evaluation reservations by role.

To verify training exclusion for an observed fit, compare the IDs of all
rows the workload used for training with the split lists. Each ID should
belong to the training manifest and be absent from every evaluation panel.
The generated MLP identifies both training and evaluation rows as
`mlp/<data stream>/<row offset>`.

### Calibration

A research campaign requires a panel policy. It calibrates before its first
proposal or dispatch. Measure the reference and at least two other known
recipes with at least two distinct seeds. Pair each proxy measurement with a
target measurement for the same recipe and seed.

For a dispatch smoke test, the spec can set `evaluation_mode: smoke`.
The summary identifies this mode. It ranks direct measurements and excludes
held-out panels.

For each recipe, compute the mean proxy score and mean target score across
seeds. Fit a line across the recipe means.

~~~text
target mean = intercept + slope × proxy mean
~~~

The slope gives the fitted change in target score per unit of proxy change.
The intercept accounts for a difference in scale or origin. If every recipe
has the same proxy mean, the slope and intercept are undefined.

For each recipe, compute the sample variance of its target scores across the
same set of seeds. `seed_noise` is the square root of the mean of those
variances, in target-score units. Constant scores within every recipe give
zero observed spread. A campaign without a recorded fit has no estimate.
Each recipe and seed contributes one target score, so variance between
repeated evaluations at a fixed recipe and seed remains unmeasured.

`trials` counts proxy and target measurements. Four recipes and three seeds
give 24 measurements. The 12 target scores enter the noise estimate. A fresh
fit reports seconds per trial and trials per second. A fit recovered from
scores without elapsed times leaves both values unavailable.

### Selection and confirmation

The study measures challenger and reference on selection cases at the same
seeds. It orients each difference so a positive gain is better.
The mean gain must exceed the configured minimum and noise threshold.

A selection winner receives one confirmation look at the fixed confirmation
seed. Its gain must exceed the minimum on that panel. The study caches each
recipe's confirmation score for later comparisons. An unsuccessful decision
leaves the incumbent in place.

The benchmark nominates one finalist per arm at the end of its search budget.
The swarm loop can nominate a candidate when a new result changes its
ranking. After a rejection, it can consider the next eligible candidate.
Held-out scoring runs off the event loop so other workers can heartbeat.
Both routes use the same study decision.

### Exposure history

Reserve a look before exposing a scorer to the cases. Count a failed
evaluation if the cases could already have been read.
A search dispatch can reserve its look before the worker starts.

The sidecar SQLite file records look counts, calibration and held-out
decisions. Its lock serializes calibration and promotion decisions.
A unique confirmation row per recipe prevents two workers from obtaining
a second look after a crash.

If the confirmation call fails after reservation, the look is consumed.
Reopening the file preserves that outcome. A stored successful decision
can be replayed without exposing the panel again.

Look limits are warnings. Counts remain available across runs that share
the same study. Resume a bound campaign with its original study. If the
scorer revision, split, calibration recipes or decision rule changes,
start a new campaign and study so calibration precedes the new comparison.

## Backends and data

Local execution uses either per-trial subprocess slots (`LocalBackend`) or
persistent warm worker pools (`WarmBackend` via `options.backend.warm: true`).
A local command can train on CPU, MPS or CUDA when its environment supports
the requested device. The command owns framework-specific device setup.

An SSH pool (`SSHPoolBackend`) assigns work to configured hosts over OpenSSH.
Each host requires only `target`, `task_dir` and SSH access (plus optional
`python` and `device`).

A managed-job backend (`SkyPilotBackend`) hands an attempt to SkyPilot and
observes its terminal state. A recoverable placement failure or preemption can
yield a lost observation. The queue's retry allowance bounds subsequent attempts.

Keep provider lifecycle decisions separate from task execution failures.
A failed attempt consumes one try. Removing a shared data volume or host
is a distinct operator action.

## Evidence and comparison

Every policy comparison needs a metric direction, a baseline, a fixed
search budget, data splits and seeds. Use the same starting candidate for
all arms. Keep failed attempts in the result.

The benchmark suite supplies random sampling and greedy one-field mutation.
It prints raw scores and a running best. This curve is monotone by
construction. It shows when the best search observation changed.

Separate the search curve from the selected candidate, its held-out gain
and its cost. An apparent improvement late in a long search can disappear
on confirmation.

Report paired results across seeds, including ties and regressions.
Include the device, training profile, trial count and elapsed time.
For an LLM proposer, include its model and observed token counts.

A local smoke run verifies that the task can execute and emit its metric.
Scientific comparisons require the stated evaluation protocol and enough
independent measurements for the question being asked.

[Benchmark workloads and comparison protocol](../benchmarks/README.md) · [Measured outcomes and outstanding qualifications](run-a-campaign.md#report-what-the-run-qualifies)

### Bounded report evidence

The four-view report accepts a validated `initial_tab` (`overview`, `trials`,
`lineage`, or `brain`; default `overview`). Navigation, dock and panel visibility
are rendered consistently before JavaScript runs; startup initializes that view's layout.

Candidate detail uses one explicit primary receipt in the selected comparison cohort:
the earliest plotted best observation, or (without a plotted score) the latest captured
cohort receipt. Score, status, time, secondary metrics and feedback come from that same
receipt. The drawer identifies its receipt, trial, seed and cohort. A later captured
receipt is identified separately, including failures; it cannot replace the best
receipt's diagnostics. Best observations are not replicate means or held-out wins.
A candidate without captured evidence in that cohort stays unscored, even if another
cohort has a successful result.

`capture(..., focus_candidate=canonical_id, comparison_digest=selected_digest)`
prioritizes a bounded explicit-parent ancestry window before recent receipts fill the
projection. It preserves selection, baseline, best and ordinal-sample anchors and adds
up to 18 focused receipts across up to 18 ancestry candidates (100 ancestry checks,
50 candidates and 50 observation receipts overall). Each focused candidate first gets
its best successful cohort receipt, or latest receipt if no successful score exists.
Remaining reserved space includes later receipts separately. Cycles terminate; missing
parents remain missing. IDs and parents are never reconstructed from aliases or prefixes.
The projection discloses the focus cohort, bounds, pending ancestry references and omitted
latest receipts; candidate/observation totals still describe the complete stored archive.
The snapshot is not the full stored-detail API, nor does capture bound SQLite's scalar
history scans. A hosted drawer reveals a “Full evidence” action only after the parent
announces live mode; it sends the canonical candidate ID to the host, never credentials.

## Extension points

| Interface | Responsibility |
| --- | --- |
| `Proposer` | Ask for a bounded batch and consume each result |
| `Operator` | Derive children from parent candidates |
| `Backend` | Advertise capacity and execute one claimed attempt |
| `Worker` | Claim, heartbeat, execute and report |
| `CandidateVerifier` | Reject tampered diffs pre-submission and audit promotions pre-incumbent |
| `Evaluator` | Read the stage's numeric metrics |
| `Meter` | Estimate dispatch cost and price measured usage |
| `Store` | Persist trials, claims, observations, selection and events |

## Shared campaign service mode

Standalone local execution remains independent and unchanged. An opt-in
multi-project service mode (`research serve --service-config PATH`) adds a
separate `service.sqlite` lifecycle registry, project-scoped HTTP APIs, safe
immutable workspace staging, and a restart-safe supervisor that executes each
campaign's existing `SwarmLoop` inside a guarded child process
(`research_swarm.swarm.process.start_group(..., observe_closure=True)`).
See [shared service mode](service-mode.md) for lifecycle, fencing, provenance,
trust boundaries, and deployment guidance.

## Compatibility

For current YAML campaigns, inspect the queue's trials, attempts and events.
[Operator guide](operator-guide.md)

For archived controller records, use the reference from the revision that
produced them. The hosted adapter and the later control CLI and gateway each
have a versioned guide. [Hosted controller](https://github.com/vincentkoc/autoresearch-swarm/tree/b8b44174b925483c8b202163fef12b733517fa49/docs) · [Control CLI](https://github.com/vincentkoc/autoresearch-swarm/blob/b64212b0fea869e166cbd954bccb273ba65ade80/docs/agent-control.md) · [Gateway actions](https://github.com/vincentkoc/autoresearch-swarm/blob/b64212b0fea869e166cbd954bccb273ba65ade80/docs/orchestration.md)
