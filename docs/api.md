# Research HTTP API and MCP

`research serve` exposes an authenticated HTTP API over a local campaign
database. Pass `--token-file` before `serve` and `--db` after it. The service
binds to `127.0.0.1:8765` by default.

The root path (`GET /`) serves the campaign browser shell, and `GET /healthz`
confirms that the HTTP server answered. Both endpoints are public. All `/v1/*`
campaign endpoints require the bearer token from `--token-file`.

If an external supervisor manages the scheduler, consult it for the scheduler's
process status.

## Campaign routes

| Method & route | Result |
| --- | --- |
| `GET /v1/campaigns` | Campaign list with `cursor` and `limit` pagination |
| `GET /v1/campaigns/{id}/snapshot` | Captured trial history, scores and selection |
| `GET /v1/campaigns/{id}/view` | Standalone campaign HTML |
| `GET /v1/campaigns/{id}/budget` | Measured usage and active dispatch estimates |
| `GET /v1/campaigns/{id}/trials` | Recorded trials and attempt states for one campaign |
| `POST /v1/campaigns/{id}/candidates` | Submit a new candidate into the campaign queue |
| `GET /v1/events` | Events after a sequence number, optionally filtered by `campaign_id` |

### Submitting candidates over HTTP

`POST /v1/campaigns/{id}/candidates` accepts a JSON body matching
`CandidateSubmission`:

- Required: `candidate_id` (non-blank string, max 128 chars)
- Optional: `params` (object), `parents` (list of IDs), `operator` (default `"agent"`),
  `family` (default `"default"`), `text`, `diff`, `source_revision`, `seed` (int),
  `fidelity` (positive finite float).

Responses return `{"campaign_id", "trial_id", "candidate_id", "accepted"}`.
Invalid payloads return HTTP `400`, unknown campaigns return `404`, and
exhausted budgets, search-work caps or conflicting trial definitions return `409`.

### CLI and Python SDK

The CLI reads campaign data with `report`, `budget` and `events`. Supply
`--controller URL --token-file FILE` before the subcommand for HTTP access.

`ResearchClient` and `AsyncResearchClient` expose both read and write methods
locally or over HTTP:

- `campaigns(cursor=None, limit=100)`
- `snapshot(campaign_id)`
- `budget(campaign_id)`
- `trials(campaign_id)`
- `submit_candidate(campaign_id, candidate)`
- `events(after=0, limit=100, campaign_id=None)`

## Local stdio MCP server

Start the stdio MCP server against a local campaign database with:

~~~sh
research mcp --db .research/program.sqlite
~~~

Exposed tools:

| Tool | Access | Purpose |
| --- | --- | --- |
| `research_campaigns` | Read-only | List recorded campaigns |
| `research_campaign_snapshot` | Read-only | Read trial history, KPIs and selected candidate |
| `research_budget` | Read-only | Read measured cost and active reservations |
| `research_events` | Read-only | Read ordered campaign events |
| `research_trials` | Read-only | Read recorded trials and attempt outcomes for a campaign |
| `research_submit_candidate` | Write | Submit a candidate (params, text or unified diff) into a campaign queue |

## Multi-worker HTTP pools

Enable worker routes on `research serve` with `--worker-campaign` and a
separate `--worker-token-file` (distinct from the read/write API token):

- **Single enrolled worker**: Pass `--worker-id WORKER_ID` to restrict claims
  under that bearer token to one worker identity.
- **Multi-worker pool**: Omit `--worker-id` (or pass `--worker-id '*'`) to
  authorize a wildcard pool of workers sharing one campaign token. Each worker
  identifies itself when claiming work.
- **Programmatic multi-grant servers**: `campaign_app(reader, token, workers=[...])`
  accepts multiple `WorkerGrant(campaign_id, worker_id, token)` records across
  workers or campaigns.

A worker uses its grant bearer to claim an attempt or requeue expired attempts.
A successful claim returns an HMAC attempt token bound to `(campaign_id,
worker_id, attempt_id)` for heartbeats, result reporting and artifact upload.
The CLI handles this exchange with:

~~~sh
research --controller URL --token-file WORKER_TOKEN_FILE swarm worker SPEC --worker-id worker-1
~~~

## Opt-in shared campaign service mode

Start the multi-project campaign service with:

~~~sh
research serve --service-config service.yaml
~~~

When `--service-config` is passed, `GET /healthz` remains public (returning
`{"status": "alive", "mode": "service"}`), global `/v1/campaigns` and
`/v1/events` routes are disabled, and all operations are strictly scoped to
`/v1/projects/{project_id}/...` using that project's distinct bearer token.

| Method & route | Purpose |
| --- | --- |
| `GET /v1/projects/{project_id}` | Safe project metadata and limits (no host paths/secrets) |
| `POST /v1/projects/{project_id}/campaigns` | Create (and optionally start) a campaign with pinned revision and `Idempotency-Key` |
| `GET /v1/projects/{project_id}/campaigns` | Paginated list of campaigns in this project |
| `GET /v1/projects/{project_id}/campaigns/{campaign_id}` | Lifecycle state, provenance, exit reason and summary |
| `POST /v1/projects/{project_id}/campaigns/{campaign_id}/start` | Start a created campaign |
| `POST /v1/projects/{project_id}/campaigns/{campaign_id}/pause` | Gracefully pause a running campaign and flush checkpoints |
| `POST /v1/projects/{project_id}/campaigns/{campaign_id}/resume` | Resume a paused or failed campaign preserving trial IDs, cost and deadline |
| `POST /v1/projects/{project_id}/campaigns/{campaign_id}/cancel` | Permanently cancel a campaign |
| `GET /v1/projects/{project_id}/campaigns/{campaign_id}/snapshot` | Campaign snapshot |
| `GET /v1/projects/{project_id}/campaigns/{campaign_id}/budget` | Measured cost and dispatch estimates |
| `GET /v1/projects/{project_id}/campaigns/{campaign_id}/trials` | Paginated trials |
| `GET /v1/projects/{project_id}/campaigns/{campaign_id}/events` | Scoped lifecycle and campaign events |
| `POST /v1/projects/{project_id}/campaigns/{campaign_id}/candidates` | Submit a candidate (rejected with `409` once cancelled) |
| `GET /v1/projects/{project_id}/campaigns/{campaign_id}/result` | Selected candidate, provenance manifest and artifact list |
| `GET /v1/projects/{project_id}/campaigns/{campaign_id}/artifacts` | List campaign-scoped artifacts |
| `GET /v1/projects/{project_id}/campaigns/{campaign_id}/artifacts/{artifact_id}` | Stream verified artifact bytes with `X-Artifact-SHA256` |

CLI remote client commands use `--controller URL --token-file FILE service ...`:
`project`, `create`, `list`, `status`, `start`, `pause`, `resume`, `cancel`,
`wait`, `result`, `artifacts`, and `download`. See [`docs/service-mode.md`](service-mode.md)
for security boundaries, workspace staging, recovery semantics, and example systemd deployment.

The retired command-service protocol is documented with its matching
[controller revision](https://github.com/vincentkoc/autoresearch-swarm/blob/4c4a10ac104243e302bc3eb63b7150f9d9422e99/docs/api.md).
