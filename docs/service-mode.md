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

## Running behind private HTTPS / Tailscale

Bind the service to loopback (`127.0.0.1:8765`) under a dedicated service account and terminate TLS with Tailscale Serve or a private reverse proxy. See:

- [`examples/service/service.yaml.example`](../examples/service/service.yaml.example)
- [`examples/service/autoresearch-swarm.service`](../examples/service/autoresearch-swarm.service)

`ResearchClient.connect()` and `research service` enforce HTTPS for all non-loopback controller URLs.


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
