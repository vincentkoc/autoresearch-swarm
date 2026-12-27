# Scaling swarms

## Part 1: store backend shim and SQLite contention

The default remains file-backed SQLite, with the same six tables and schema
version 1. No database service or new dependency is required.

### Opening and registering stores

~~~python
from research_swarm.swarm.store_backend import StoreOptions, open_store

options = StoreOptions(batched_heartbeats=True, cadenced_checkpoints=True)
store = open_store("campaign.sqlite", options=options)
~~~

Bare strings and `Path` objects select SQLite. A SQLite URL uses
`sqlite:///relative.sqlite` or `sqlite:////absolute/path.sqlite`;
URL paths are percent-decoded. Use a `Path` for literal colon-containing
filenames. In-memory SQLite targets, authorities and URL query settings are rejected:
each operation owns a connection, so persistence requires a file.

~~~python
from research_swarm.swarm.store_backend import register_store_backend
from my_installed_shim import postgres_factory

register_store_backend("postgresql", postgres_factory)
store = open_store("postgresql://configured-service/campaign", options=options)
~~~

A factory receives the original target and keyword-only `options` and returns a
`CampaignStoreBackend`. Registration is explicit, process-local and case-insensitive;
no URL imports code or installs packages. Unknown schemes raise an actionable error
without echoing credentials. Isolated `StoreRegistry` instances support tests and
applications; duplicate registration requires explicit `replace=True`.

The runtime-checkable protocol extends the existing ports. Its canonical names
remain `campaign_spec`, `submit`, `claim`, `report` and `select`, alongside
checkpoint, usage, panel and attempt-access methods. Shims must preserve atomic
admission, budget reservation, stale-attempt fencing and append-ordered results.
Runtime protocol checks verify members, not their transactional semantics.

`run_spec(spec, target, store_options=options)` and `run_campaign` open stores through
the registry; `SwarmLoop` and `WorkerLoop` keep their existing structural ports.
Candidate submission, CLI initialization and local artifact/HTTP worker store
construction also use the factory. The CLI's database argument, report reader and
artifact directory layout remain local-file interfaces; this is not remote report
or artifact support. No Postgres, Turso, DuckDB or Redis implementation ships here.

### SQLite tuning and safe retries

| Option | Default | Disable / adjust |
| --- | ---: | --- |
| `busy_timeout_ms` | 30000 | 0 disables SQLite's busy wait |
| `wal_autocheckpoint` | 1000 | 0 disables automatic WAL checkpoints |
| `cache_size_kib` | 16384 | 0 retains SQLite's connection default |
| `temp_store_memory` | true | false uses SQLite's default |
| `batched_heartbeats` | true | false writes each heartbeat |
| `heartbeat_min_interval_seconds` | 2.0 | 0 disables debounce |
| `cadenced_checkpoints` | true | false checkpoints each result |
| `checkpoint_every_n_results` | 5 | 1 checkpoints each result |
| `checkpoint_min_interval_seconds` | 5.0 | 0 checkpoints on every opportunity |
| `write_retry_attempts` | 5 | 0 propagates the first BUSY error |

`SQLiteStore(path, options=options)` applies settings to every owned connection;
existing `SQLiteStore(path)` calls need no changes. Low-level `connection(path)`
without options retains its original 15-second timeout for other consumers.
The page-cache budget is per active connection, not a reserved process-wide cache.

Retries cover only schema-validation reads, WAL setup and initial transaction lock
acquisition. Exponential jitter starts at 5–10 ms and is capped at 250 ms per retry.
Each SQLite call can additionally wait the configured busy timeout. Exhausted BUSY
errors and all non-BUSY errors propagate. Transaction bodies, callbacks, proposal
iterators and commits are never replayed; rollback remains SQLite's transaction
boundary. SQLite still has one writer: tuning is not unlimited write concurrency.

### Heartbeats and lease safety

Redundant heartbeats verify the live attempt in SQLite before skipping the write;
a separate process completing or expiring an attempt is never hidden by a local
success cache. The first heartbeat, increased cumulative cost, changed progress
marker, elapsed interval or `force=True` causes a write. Costs never decrease.

~~~python
from research_swarm.swarm.store_backend import HeartbeatUpdate

store.heartbeat(attempt_id, cost=1.25, force=True)
accepted = store.batch_heartbeat(
    [
        HeartbeatUpdate(first_id, cost=1.25, progress="step-2"),
        HeartbeatUpdate(second_id, cost=0.75),
    ]
)
~~~

A batch validates before writing and commits its due updates in one transaction;
its return value maps attempt IDs to acceptance. Duplicate IDs are rejected.
The progress-marker cache holds at most 1,024 attempts and is not persisted telemetry;
use result feedback or workload artifacts for durable progress.

Local workers cap debounce at their configured renewal interval, including tiny
leases. HTTP heartbeats force renewal because the remote lease duration is not
negotiated. Custom worker integrations must likewise call
`set_heartbeat_interval(renewal_seconds)` before claiming, or use `force=True` / disable
debounce. Keep the renewal interval below the expiry timeout with operational margin.

### Search checkpoint durability

Intermediate result checkpoints flush after either the result-count threshold or
elapsed interval, evaluated when results are consumed. There is no background timer.
Every proposal call still checkpoints on unwind: distillation/program changes are
not necessarily reproducible from results alone. Selection changes flush before
publication. Completion, pause, cancellation and exceptions flush the latest fully
restored proposer state, and `loop.flush_search_checkpoint()` provides an explicit
synchronous boundary. A failed restore or partially applied proposer result never
replaces the existing checkpoint.

Results and usage remain independently durable. After a hard kill, resume restores
the checkpoint's exact result prefix, then replays the durable tail once. A hard
kill can lose uncheckpointed in-flight proposal state as before. Checkpoint cadence
does not delay result publication, lease renewal or terminal attempt fencing.

### Qualification

`tests/swarm/test_store_scaling.py` uses synthetic public fixtures: 24 independent
thread-local stores claim, heartbeat and finish 96 trials against one local SQLite
file, using a 5 ms busy timeout and 30 retries to exercise contention. Tests also
hold a real writer lock to observe BUSY retries, verify exhaustion
and rollback, and cover short leases and interrupted-checkpoint recovery. This is a
correctness stress test, not evidence of throughput or reliability at 500 workers;
qualify the intended host, filesystem, lease settings and workload separately.
