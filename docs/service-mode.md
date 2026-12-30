# Shared campaign service mode

Standalone local execution (`research run`, `research swarm run`, `research serve --db ...`) remains a first-class, service-independent workflow. Shared service mode is an explicit opt-in mode (`research serve --service-config PATH`) for remotely creating, supervising, pausing, resuming, cancelling, and inspecting complete campaigns across separate server-registered projects.

## Architecture

- **Registry**: `service.sqlite` (schema v1, separate from every campaign's `swarm.sqlite`). Stores project-scoped campaign definitions, idempotency keys, staging provenance, lifecycle intent (`desired_state`), runtime state (`runtime_state`), monotonic fencing `generation`, and expiring supervisor leases.
- **Per-campaign engine**: Each campaign has its own `campaigns/<project_id>/<campaign_id>/swarm.sqlite` (existing campaign schema v1, unchanged) and runs its existing `SwarmLoop` coordinator via `run_spec_async()`.
- **Supervisor & process isolation**: `CampaignSupervisor` runs in the HTTP service process only to reconcile leases and concurrency limits. It **never** executes generated workloads or `SwarmLoop` inside the HTTP/Gateway process. Each running campaign launches an isolated child subprocess (`python -m research_swarm.service.runner`) using `research_swarm.swarm.process.start_group(..., observe_closure=True)` and its owner-socket `_process_guard.py`.
  - Pause/cancel/shutdown sends `SIGTERM` to the runner group while the guard stays alive; the runner cancels its coordinator task so `WorkerLoop.run_once` records `lost`/`cancelled`, `SwarmLoop.run` flushes search checkpoints, and `backend.close()` unwinds.
  - Closing the owner socket (or a `SIGKILL` crash of the supervisor) triggers `_process_guard.py` to `killpg(SIGKILL)` the owned session, preventing orphaned grandchildren without PID-reuse kills or unrelated process signals.
  - On restart, the supervisor automatically claims and resumes campaigns with `desired_state == "running"` without resetting trial IDs, `max_hours` deadline, spent cost, retry history, or checkpoints. `paused`, `cancelled`, `completed`, and `failed` campaigns are never silently restarted.
  - When a running attempt is cancelled by pause/shutdown and `max_attempts >= 2`, the trial requeues under the same trial ID on resume. When `max_attempts == 1`, the cancelled attempt consumes its sole allowed try and is recorded as `lost`.

## Trust boundaries and limits

**Subprocess separation is NOT an OS sandbox.** A runner profile executes server-approved commands under the service account's operating-system privileges. Use a dedicated low-privilege OS user, private state directories (`0700`), strict network/firewall controls, and container/VM isolation when running untrusted workloads.

- **Server-registered profiles only**: Clients select a registered `runner_id` within an authorized `project_id`, a pinned revision, objective, candidates/search space, and project-approved budgets. Arbitrary `command`, `task_dir`, `backend`, `worker`, `proposer`, and `options` fields are rejected (`422`).
- **Environment stripping**: Child runners receive a minimal environment (`PATH`, scoped `HOME`/`TMPDIR`, locale, `PYTHONPATH`/`VIRTUAL_ENV` if set) plus keys explicitly listed in `runner.env_allowlist`. Secret loaders (`LD_PRELOAD`, `PYTHONPATH`, `SWARM_*`, etc.) cannot be allowlisted.
- **No global reads or secret leakage**: `GET /healthz` returns only `{"status":"alive","mode":"service"}`. Global `/v1/campaigns` and `/v1/events` routes are disabled in service mode. Every `/v1/projects/{project_id}/...` route enforces its project's distinct owner-only bearer token file (`0600`). API responses omit host filesystem paths, token paths, raw tokens, and supervisor ownership IDs.
- **Remote compute limits**: Existing backend factories (`LocalBackend`, `WarmBackend`, `SSHPoolBackend`, `SkyPilotBackend`) can be configured server-side in a `RunnerProfile`. Service mode does **not** implement arbitrary remote GPU provisioning, multi-node data staging, or container/cgroup sandboxing; configure dedicated hosts/environments on the server side.

## Workspace staging and provenance

`stage_campaign_workspace()` never mutates an approved source repository or worktree and never copies live SQLite/WAL/SHM files (`*.sqlite`, `*.sqlite-wal`, `*.sqlite-shm`, `*.db*`, `*.wal`, `*.shm`).

- **Git repositories**: When `require_pinned_revision: true` (default), clients must supply a lowercase hexadecimal commit SHA (mutable refs such as `HEAD` are rejected). Files are extracted via `git archive --format=tar <commit>` with strict member validation (no absolute paths, `..`, duplicates, symlinks, hardlinks, FIFOs, or device nodes) and size/file-count caps.
- **Plain directories**: Traversed with `O_NOFOLLOW` directory descriptors. Symlinks, hardlinks (`st_nlink != 1`), and special files are rejected. If `require_pinned_revision: true`, clients must supply a matching `sha256:<64-hex>` manifest digest.
- **Two-layer immutability**:
  1. Content-addressed snapshot under `<state_dir>/staged/<project_id>/<manifest_digest>/` with read-only files (`0444`) and `manifest.json` provenance.
  2. Per-campaign isolated writable workspace copy under `<state_dir>/campaigns/<project_id>/<campaign_id>/workspace/` containing no symlinks to the original repository or snapshot.

## Lifecycle, idempotency, and artifacts

- `POST /v1/projects/{project_id}/campaigns` supports `Idempotency-Key` (header or body field). Identical replays return `200` with `idempotent_replay: true`. Conflicting definitions under the same `campaign_id` or `Idempotency-Key` return `409`.
- Lifecycle transitions:
  - `created` -> `start` -> `running`
  - `running` -> `pause` -> `paused` (waits for graceful unwind and checkpoint flush)
  - `paused` or `completed` due to a trial or time limit -> `extend` -> `paused`
  - `paused` or `failed` -> `resume` -> `running`
  - `created`, `running`, `paused`, or `failed` -> `cancel` -> `cancelled` (terminal; rejects `start`, `resume`, and candidate submission with `409`)
- `GET .../artifacts` and `GET .../artifacts/{artifact_id}` serve only verified content-addressed files inside that campaign's `swarm.sqlite.files` directory with an `X-Artifact-SHA256` header (`sha256:<64-hex>`). `ResearchClient.download_campaign_artifact()` verifies the SHA-256 digest before atomically moving the file into place.

### Raising trial and time limits

Use `service extend` to give the same campaign more budget. Pause a running
campaign first and check that `runtime_state` is `paused`. You can also extend
a `completed` campaign **only** if it stopped at its trial or time limit. An
extension leaves the campaign paused; `resume` is a separate decision.

```sh
service() {
  research --controller https://service.example.ts.net \
    --token-file ~/.config/research/example-project.token service "$@"
}
# request.yaml names campaign_id: run-1 and the approved runner and revision.
service create example-project --file request.yaml --max-trials 20 --max-hours 2 --start
# After the trial cap is reached, or after pausing:
service status example-project run-1
service extend example-project run-1 --max-trials 40 --max-hours 6
service resume example-project run-1
```

Both numbers are **absolute ceilings**, not increments. The example permits 40
trials total, not 60. Hours count from the original start, including pauses:
after five hours, a six-hour limit leaves one hour. Raise at least one ceiling;
omit any dimension you want to keep unchanged. You cannot lower a limit, reset
the clock, or restore a finite limit after removing it.

`POST /v1/projects/{project_id}/campaigns/{campaign_id}/extend` takes a JSON
object such as `{"max_trials":40,"max_hours":6}`. The same budget fields work in
the create request file. On create, numeric flags override the corresponding
numeric fields in the file. Both `ResearchClient` and `AsyncResearchClient`
accept `extend_campaign(project_id, campaign_id, request)` with this object.

Project ceilings default to 100 trials and 24 hours. To permit unlimited trials
or time, the operator must explicitly set `max_trials_limit: null` or
`max_hours_limit: null`, respectively, under the project in the service YAML.
This permits the choice; it does not request it. On create or extend, pass
`--unlimited-trials` or `--unlimited-hours` (JSON: `"unlimited_trials": true`
or `"unlimited_hours": true`). Never pair an unlimited flag with a number for
the same dimension, including one in the create file. For example,
`service extend example-project run-1 --unlimited-trials --max-hours 12`
removes the trial ceiling but retains a deadline. Other stop conditions and
project controls still apply.

## Publishing campaigns run elsewhere

A campaign can run normally on any machine, with that machine's own keys and
hardware, and still appear on the shared service. The machine connects out to the
service; the service never connects to it. Enable this per project:

```yaml
projects:
  example-project:
    # ...existing project settings...
    allow_published: true          # default false
    max_published_bytes: 268435456 # default 256 MiB
```

Then, on the machine running the campaign:

```sh
research run spec.yaml --db local.sqlite \
  --publish https://service.example.ts.net --project example-project \
  --publish-token-file ~/.config/research/example-project.token
# or, alongside an already running job:
research publish --db local.sqlite --campaign CAMPAIGN_ID \
  --service https://service.example.ts.net --project example-project \
  --token-file ~/.config/research/example-project.token --every 30
```

`research publish` copies the campaign with SQLite's online backup API (other
campaigns in the same file are removed from the copy) and uploads it with
`PUT /v1/projects/{project_id}/published/{campaign_id}` only when its evidence
revision (events, trials, observations) changed. Unreachable or failing services are
retried with backoff; the local campaign never waits on them. With `--every` it
exits once the campaign completes, or after `--idle-exit` seconds (default 900)
without progress or active trials. `research run --publish` uploads in the
background and makes a final bounded attempt when the run ends.

The service streams the upload into the project's state directory (`413` above the
size cap), opens it read-only with `trusted_schema=OFF`, runs `quick_check`, rejects
views, triggers, generated columns, unknown tables and WAL-mode files, and requires
exactly that campaign (`400` otherwise). An upload whose evidence counters are lower
than the stored copy returns `409`; otherwise the stored copy is replaced atomically.
The campaign is listed with `desired_state` and `runtime_state` `published`, and its
provenance records the reported `host_label`, upload time, revision and SHA-256.
Every read route works unchanged; `start`, `pause`, `extend`, `resume`, `cancel` and candidate
submission return `409`, as does publishing over a campaign the service runs itself.

The service only sees what the publishing machine reports: published results are
not reproduced or verified server-side and are tagged with the machine's
self-reported label. Artifact files stay on the publishing machine.

## Authenticated review evidence

All review routes use the existing project bearer/admin authorization and resolve
the campaign through that project's registry before opening its database. Successful
responses use `Cache-Control: no-store`. Unknown campaigns, candidates, or trials
return `404`; missing/invalid tokens return `401` and another project's token
returns `403`.

- `GET /v1/projects/{project_id}/campaigns/{campaign_id}/candidate?identifier=...`
  uses the same exact ID / campaign-wide alias resolution as `CampaignReader.candidate`.
  Exact IDs take precedence. An ambiguous base alias returns `400` with the
  disambiguated IDs/aliases in `detail`; unknown identifiers return `404`.
  The response is `{campaign_id, candidate_id, candidate_alias, candidate}`.
  `candidate` is the full stored JSON recipe, including params, parents, operator,
  family, text, diff, source_revision, seed, and fidelity where stored. It is not a
  diff preview or a bounded report projection.
- `GET /v1/projects/{project_id}/campaigns/{campaign_id}/trials/{trial_id}/evidence?limit=25&cursor=...`
  returns exactly `{campaign_id, trial_id, candidate, trial, attempts, total, next_cursor}`:
  - `campaign_id`, `trial_id`: the requested durable identities.
  - `candidate`: the complete stored candidate JSON, without projected aliases.
  - `trial`: the stored trial record: `trial_id`, `campaign_id`, `candidate_id`,
    `seed`, `fidelity`, `status`, and `attempt_count`.
  - `attempts`: an array ordered by increasing attempt `number`, containing each
    stored record's `attempt_id`, `trial_id`, `number`, `worker_id`,
    `started_at`, `heartbeat_at`, `reserve`, `cost`, and `observation`.
    Timestamps remain UTC epoch seconds. `observation` is decoded stored JSON,
    or `null` while unfinished. Failed, lost, and successful attempts all appear.
    Stored observation fields include `status`, `metrics`, `error`, `logs`,
    `feedback`, `failure_class`, `cost`, `input_tokens`, `output_tokens`,
    `peak_vram_mib`, and `elapsed_seconds` where recorded. Historical missing
    fields remain absent; arbitrary additional diagnostic keys and nested feedback
    are preserved. Nothing is summarized, truncated, or inferred.
  - `total`: the number of attempts in the cursor's bounded traversal, including
    those on preceding pages; not the number of successful trials.
  - `next_cursor`: an opaque continuation string, or `null` after the last page.

Page size defaults to 25 and must be 1–100 (`422` outside that range). Cursors
bind to project, campaign, and trial and pin the highest attempt number visible
on the initial request. Malformed or mismatched cursors return `400` (overlong
query strings return `422`). Changing page size is allowed. Later retries do not
extend an existing traversal; omit the cursor to refresh. Each response is read
in one SQLite transaction, but multiple pages are **not** a historical snapshot:
an unfinished observation may finish and the trial state may change between pages.
An empty trial returns `attempts: []`, `total: 0`, `next_cursor: null`.

These endpoints read saved evidence only; they do not load configuration, token
files, environment values, or arbitrary artifact paths into the response. Evidence
itself is unredacted: workloads must not write secrets into candidate text, logs,
or feedback. Page size bounds record count, not bytes per record. The API cannot
recover diagnostics already discarded by a producer. No campaign schema changes
or migrations are performed by these readers.

Use the existing `GET .../events?after=...&campaign_after=...&limit=...` route for
the separately paginated lifecycle and campaign event streams; trial evidence
does not duplicate events or imply a new feedback-submission endpoint.

## Remote workers: trials on enrolled machines

A runner profile with `execution: remote` keeps the campaign on the service but runs
every trial on an enrolled worker, for example a Mac on the same tailnet. Workers
connect **out** to the service over HTTPS; the service never opens a connection, SSH
session or command on a worker.

- **The service** owns campaign state, search (operator, model and parent selection),
  archive, budgets, leases and the leaderboard. Its coordinator child never executes a
  trial and, for remote runners, never calls a model API, so it needs no provider keys.
- **A worker** claims one attempt at a time. An `evaluate` claim runs a stored candidate
  (seeds, submitted candidates, replicates, retries). A `propose` claim carries the
  bounded context the arm's operator would see: search settings, objective, editable
  path(s), `program_file` text, the chosen parent recipes with their diffs, and an
  excerpt of the best and most recent observations (search metric only). The worker runs
  the existing operator locally with its **own** provider credentials, evaluates the
  candidate it produced and reports candidate, observation and proposer token usage
  together.
- **Validation**: the service accepts a proposal only for the ticket the attempt holds.
  Parents must come from that ticket; a code diff may only touch the editable path(s),
  must apply to the pinned snapshot and must build on the campaign revision; text,
  diff and params are size-limited. The candidate keeps the ticket's ID and arm.
- **Workspace**: workers use their own clone. Before the first trial of a campaign the
  worker checks that the pinned commit exists in `--repo` and that its tree equals the
  campaign's, exports that commit (never the working tree, index or untracked files)
  into a private cache and verifies the export against the service's manifest digest.
  On any mismatch it refuses to run and reports the attempt as failed. Nothing is
  uploaded or downloaded.
- **Leases**: a worker heartbeats through proposal and evaluation. If it goes offline,
  its attempt expires after `worker_lease_seconds` and is requeued under the same trial
  ID; a late report from the expired attempt is rejected. A trial is never lost or
  counted twice.

### Configure a remote runner

```yaml
worker_lease_seconds: 60.0

runners:
  mac-llm:
    execution: remote
    worker_labels: [macos-arm64]   # a worker must present every label
    command: [python3, eval.py]    # runs on the worker, in its export of the commit
    apply_diff: true
    evaluation_mode: direct
    max_workers: 4                 # concurrent remote attempts per campaign
    trial_timeout_seconds: 600.0
    proposal_timeout_seconds: 300.0
    search:
      objective: Make train.py reach a lower validation loss.
      path: train.py
      program_file: program.md
      operators: [llm-code-diff, llm-code-crossover]
      models:                      # names only; endpoints and keys stay on workers
        - anthropic:claude-sonnet-4-5
        - openai:gpt-5

projects:
  example-project:
    workspace: /var/lib/autoresearch-swarm/repos/example-project
    allowed_runners: [mac-llm]
    require_git: true              # required for remote runners
    require_pinned_revision: true  # required for remote runners
    workers:
      - worker_id: studio-macos-arm64
        token_file: /etc/autoresearch-swarm/tokens/example-project-studio.worker-token
        labels: [macos-arm64]
```

Each enrollment's token file (`0600`) must differ from every project, admin and other
worker token. `worker_id: "*"` lets a pool share one bearer. With `require_auth: false`
the claim route accepts unauthenticated workers, but every attempt route still requires
the attempt-scoped token returned by the claim, so one worker cannot report another's
attempt.

Remote runners reject settings that would make the service call a model or choose where
a worker sends its credentials: `proposer` hooks, promotion audit models, and in
`search` (or any `models` entry) `host`, `port`, `base_url`, `api_key_env`,
`agent_command`, `binary`, `extra_args`, the `agent` provider, `scratchpad_interval`,
`evolve_program` and `novelty_threshold`. `backend`, `worker`, warm backends and
calibrated panels are also rejected.

### Run a worker on a Mac

```sh
git clone https://github.com/example/example-project ~/src/example-project
git -C ~/src/example-project fetch origin   # the campaign's pinned commit must be present

op run --env-file ~/.config/research-swarm/worker.env -- \
  research --token-file ~/.config/research-swarm/example-project.worker-token \
    swarm worker \
    --service https://research.example-tailnet.ts.net \
    --project example-project \
    --runner mac-llm \
    --repo ~/src/example-project \
    --worker-id studio-macos-arm64 \
    --labels macos-arm64
```

The host platform label (for example `macos-arm64`) is always sent; `--labels` adds more
(comma separated or repeated). `--worker-id` defaults to the short host name plus that
label. Use `--provider-base-url PROVIDER=URL` for a worker-local endpoint such as a
proxy; Ollama uses `OLLAMA_HOST` or `127.0.0.1:11434` on the worker. `--once` claims a
single attempt. The workspace cache defaults to `~/.cache/research-swarm/worker`.

**Key handling.** Provider keys live only in the worker's own environment or keychain,
for example injected by `op run` from 1Password (`worker.env` holds references such as
`ANTHROPIC_API_KEY=op://Private/Anthropic/credential`) or used by a logged-in
`claude`/`codex` CLI provider. The service sends provider and model names but never an
endpoint or key variable name, and the worker never sends its environment. Trial
commands run with a minimal environment (`PATH`, a private `HOME` and `TMPDIR`, locale,
`PYTHONPATH`/`VIRTUAL_ENV`) plus the runner's `env_allowlist`, from which credential-like
names (`*KEY`, `*TOKEN`, `*SECRET`, `*PASSWORD`, `*CREDENTIALS`, `OP_*`, `AWS_*`,
`GH_*`) are always dropped, so an evaluation cannot print a key into the logs it
reports. Evaluations still run as the worker's OS user; use a dedicated macOS account
for untrusted workloads.

To keep a worker running, save a LaunchAgent as
`~/Library/LaunchAgents/org.autoresearch-swarm.worker.plist` and load it with
`launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/org.autoresearch-swarm.worker.plist`:

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN"
  "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>org.autoresearch-swarm.worker</string>
  <key>ProgramArguments</key>
  <array>
    <string>/opt/homebrew/bin/op</string><string>run</string>
    <string>--env-file</string><string>/Users/me/.config/research-swarm/worker.env</string>
    <string>--</string>
    <string>/Users/me/.local/bin/research</string>
    <string>--token-file</string>
    <string>/Users/me/.config/research-swarm/example-project.worker-token</string>
    <string>swarm</string><string>worker</string>
    <string>--service</string><string>https://research.example-tailnet.ts.net</string>
    <string>--project</string><string>example-project</string>
    <string>--runner</string><string>mac-llm</string>
    <string>--repo</string><string>/Users/me/src/example-project</string>
    <string>--worker-id</string><string>studio-macos-arm64</string>
  </array>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>StandardErrorPath</key><string>/Users/me/Library/Logs/research-swarm-worker.log</string>
</dict>
</plist>
```

`op run` needs a 1Password service account token (or the unlocked desktop app) in the
LaunchAgent's environment; alternatively put keys in the login keychain and read them
from a small wrapper script. `SIGTERM` (`launchctl bootout`) stops the worker after it
reports its current attempt as cancelled; a remaining attempt requeues.

### Limits

- Proposals on workers do not run service-side scratchpad distillation, program
  evolution, novelty filtering or failure-diagnosis repair, and do not receive
  coordinator rationales or contrastive pairs; the operator rebuilds its memory from the
  archive excerpt. Blind context policies retrieve lineage from that excerpt.
- A worker runs one attempt at a time; run more worker processes (distinct
  `--worker-id`) for more parallelism, up to the campaign's `max_workers`.
- The archive excerpt holds up to 8 best and 24 most recent observations and the claim
  context is capped at 4 MiB.
- Workers trust the service with code execution: the runner command and the produced
  candidate run in the worker's clone export under its OS user.

## Running behind private HTTPS / Tailscale

Bind the service to loopback (`127.0.0.1:8765`) under a dedicated service account and terminate TLS with Tailscale Serve or a private reverse proxy. See:

- [`examples/service/service.yaml.example`](../examples/service/service.yaml.example)
- [`examples/service/autoresearch-swarm.service`](../examples/service/autoresearch-swarm.service)

`ResearchClient.connect()` and `research service` enforce HTTPS for all non-loopback controller URLs.

### Open access on a trusted private network

Set `require_auth: false` in the service config to turn off bearer authentication.
Every route then acts with admin scope: anyone who can reach the port can list and
read all projects and also create, start, pause, extend, resume and cancel campaigns and
submit candidates, which run approved commands and may spend model or compute budget.
The web workbench skips sign-in and loads every project; API clients may omit the
`Authorization` header (a presented one is ignored). Token files stay configured, so
setting `require_auth: true` again restores per-project and admin scopes unchanged.

Only use this behind an access-controlled network such as a Tailscale tailnet with
Serve, never with Tailscale Funnel or another public listener. The default is `true`.


### Reviewing saved campaign evidence

The service workbench selects the newest created campaign, not the alphabetically
first ID. The campaign picker includes lifecycle state and loads additional runs
on demand. Existing API callers retain ID ordering unless they request
`order=newest`; newest-first cursors are scoped to the project and ordering.

Use **Evidence** for full stored candidate/trial payloads, paged attempt history,
full event payloads, run results, budgets, snapshot omission metadata, and artifact
inventory. Report drawers offer bounded previews; missing producer provenance is
not reconstructed. Switching project or disconnecting clears the evidence view.
All reads remain bearer-authenticated in the parent shell; credentials are never
sent to the report iframe or placed in links, browser storage, or downloaded HTML.
