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

- **Server-registered profiles only**: Clients select a registered `runner_id` within an authorized `project_id`, a pinned revision, objective, candidates/search space, and bounded budgets. Arbitrary `command`, `task_dir`, `backend`, `worker`, `proposer`, and `options` fields are rejected (`422`).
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
  - `paused` or `failed` -> `resume` -> `running`
  - `created`, `running`, `paused`, or `failed` -> `cancel` -> `cancelled` (terminal; rejects `start`, `resume`, and candidate submission with `409`)
- `GET .../artifacts` and `GET .../artifacts/{artifact_id}` serve only verified content-addressed files inside that campaign's `swarm.sqlite.files` directory with an `X-Artifact-SHA256` header (`sha256:<64-hex>`). `ResearchClient.download_campaign_artifact()` verifies the SHA-256 digest before atomically moving the file into place.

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
Every read route works unchanged; `start`, `pause`, `resume`, `cancel` and candidate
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

## Running behind private HTTPS / Tailscale

Bind the service to loopback (`127.0.0.1:8765`) under a dedicated service account and terminate TLS with Tailscale Serve or a private reverse proxy. See:

- [`examples/service/service.yaml.example`](../examples/service/service.yaml.example)
- [`examples/service/autoresearch-swarm.service`](../examples/service/autoresearch-swarm.service)

`ResearchClient.connect()` and `research service` enforce HTTPS for all non-loopback controller URLs.

### Open access on a trusted private network

Set `require_auth: false` in the service config to turn off bearer authentication.
Every route then acts with admin scope: anyone who can reach the port can list and
read all projects and also create, start, pause, resume and cancel campaigns and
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
