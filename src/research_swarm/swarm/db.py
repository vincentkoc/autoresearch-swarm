"""SQLite connection policy and schema migrations for local swarm databases."""

from __future__ import annotations

import json
import random
import sqlite3
import time
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal, TypeVar

from research_swarm.swarm.store_backend import StoreOptions

Schema = Literal["queue", "panels"]
BUSY_TIMEOUT_MS = 15_000
SCHEMA_VERSION = 1
_T = TypeVar("_T")
_JITTER = random.Random()

QUEUE_SCHEMA = """
CREATE TABLE IF NOT EXISTS swarm_projects (project_id TEXT PRIMARY KEY, snapshot TEXT);
CREATE TABLE IF NOT EXISTS swarm_campaigns (
    campaign_id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES swarm_projects,
    spec TEXT NOT NULL,
    selected_trial_id TEXT REFERENCES swarm_trials
);
CREATE TABLE IF NOT EXISTS swarm_candidates (
    campaign_id TEXT NOT NULL REFERENCES swarm_campaigns,
    candidate_id TEXT NOT NULL,
    payload TEXT NOT NULL,
    PRIMARY KEY (campaign_id, candidate_id)
);
CREATE TABLE IF NOT EXISTS swarm_trials (
    trial_id TEXT PRIMARY KEY,
    campaign_id TEXT NOT NULL,
    candidate_id TEXT NOT NULL,
    seed INTEGER NOT NULL,
    fidelity REAL NOT NULL,
    status TEXT NOT NULL DEFAULT 'queued',
    attempt_count INTEGER NOT NULL DEFAULT 0,
    FOREIGN KEY (campaign_id, candidate_id) REFERENCES swarm_candidates
);
CREATE INDEX IF NOT EXISTS swarm_trial_queue ON swarm_trials(campaign_id, status);
CREATE TABLE IF NOT EXISTS swarm_attempts (
    attempt_id TEXT PRIMARY KEY,
    trial_id TEXT NOT NULL REFERENCES swarm_trials,
    number INTEGER NOT NULL,
    worker_id TEXT NOT NULL,
    started_at REAL NOT NULL,
    heartbeat_at REAL NOT NULL,
    reserve REAL NOT NULL,
    cost REAL NOT NULL DEFAULT 0,
    observation TEXT,
    UNIQUE (trial_id, number)
);
CREATE TABLE IF NOT EXISTS swarm_events (
    id INTEGER PRIMARY KEY,
    campaign_id TEXT NOT NULL REFERENCES swarm_campaigns,
    kind TEXT NOT NULL,
    at REAL NOT NULL,
    trial_id TEXT REFERENCES swarm_trials,
    attempt_id TEXT REFERENCES swarm_attempts,
    score REAL,
    replicates INTEGER,
    proposed_count INTEGER,
    accepted_count INTEGER
);
CREATE INDEX IF NOT EXISTS swarm_event_order ON swarm_events(campaign_id, kind, id);
CREATE UNIQUE INDEX IF NOT EXISTS swarm_workload_start ON swarm_events(attempt_id)
    WHERE kind='workload_started';
"""
_PANEL_SCHEMA = """
CREATE TABLE IF NOT EXISTS panel_state (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS panel_looks (
    id INTEGER PRIMARY KEY, role TEXT NOT NULL, candidate TEXT NOT NULL, seed INTEGER NOT NULL,
    score REAL);
CREATE UNIQUE INDEX IF NOT EXISTS confirm_once ON panel_looks(candidate) WHERE role='confirmation';
"""

_SCHEMAS = {
    "queue": QUEUE_SCHEMA,
    "panels": _PANEL_SCHEMA,
}


class LegacyDatabaseError(ValueError):
    """The selected file belongs to the retired controller."""


def _validate(db: sqlite3.Connection, schema: Schema | None) -> int:
    version = db.execute("PRAGMA user_version").fetchone()[0]
    if (
        schema == "queue"
        and db.execute(
            "SELECT 1 FROM sqlite_schema WHERE type='table' AND name IN ('workspaces','records')"
        ).fetchone()
    ):
        raise LegacyDatabaseError(
            "Legacy control database. Use its original release to read it "
            "and a fresh database path for this campaign."
        )
    if version < 0 or version > SCHEMA_VERSION:
        raise ValueError(f"Unsupported {schema or 'swarm'} database schema version {version}")
    return int(version)


_QUEUE_COLUMNS: dict[str, dict[str, str]] = {
    "swarm_projects": {"snapshot": "TEXT"},
    "swarm_campaigns": {
        "ranking": "TEXT",
        "exhausted_after": "INTEGER",
        "panel_binding": "TEXT",
    },
    "swarm_events": {
        "score": "REAL",
        "replicates": "INTEGER",
        "proposed_count": "INTEGER",
        "accepted_count": "INTEGER",
        "panel_evidence": "TEXT",
        "proposer_usage": "TEXT",
        "payload": "TEXT",
    },
}


def _ensure_queue_columns(db: sqlite3.Connection) -> None:
    for table, additions in _QUEUE_COLUMNS.items():
        present = {row["name"] for row in db.execute(f"PRAGMA table_info({table})")}
        for name, kind in additions.items():
            if name not in present:
                db.execute(f"ALTER TABLE {table} ADD COLUMN {name} {kind}")


def _migrate_v1(db: sqlite3.Connection, schema: Schema) -> None:
    # executescript commits an existing transaction before running its first statement.
    # Execute complete statements so triggers, additive upgrades and the version commit together.
    statement = ""
    for line in _SCHEMAS[schema].splitlines(keepends=True):
        statement += line
        if sqlite3.complete_statement(statement):
            db.execute(statement)
            statement = ""
    if schema == "queue":
        _ensure_queue_columns(db)
        db.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS swarm_panel_outcome ON swarm_events"
            "(campaign_id,kind,json_extract(panel_evidence,'$.key')) "
            "WHERE panel_evidence IS NOT NULL"
        )


def proposer_usage_totals(
    db: sqlite3.Connection, campaign_id: str
) -> tuple[int, int, int, Decimal]:
    """Read cumulative proposer usage (requests, input_tokens, output_tokens, cost)."""
    columns = {row["name"] for row in db.execute("PRAGMA table_info(swarm_events)")}
    if "proposer_usage" not in columns:
        return 0, 0, 0, Decimal(0)
    rows = db.execute(
        "SELECT proposer_usage FROM swarm_events "
        "WHERE campaign_id=? AND kind='proposer_usage' AND proposer_usage IS NOT NULL",
        (campaign_id,),
    ).fetchall()
    requests = 0
    input_tokens = 0
    output_tokens = 0
    cost = Decimal(0)
    for row in rows:
        data = json.loads(row[0])
        requests += int(data.get("requests", 0))
        input_tokens += int(data.get("input_tokens", 0))
        output_tokens += int(data.get("output_tokens", 0))
        cost += Decimal(str(data.get("cost", 0.0)))
    return requests, input_tokens, output_tokens, cost


def read_proposer_usage(db: sqlite3.Connection, campaign_id: str) -> dict[str, int | float]:
    """Return cumulative persisted proposer usage for a campaign without mutating schema."""
    requests, input_tokens, output_tokens, cost = proposer_usage_totals(db, campaign_id)
    return {
        "requests": requests,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "cost": float(cost),
    }


def read_proposer_models(db: sqlite3.Connection, campaign_id: str) -> dict[str, dict[str, Any]]:
    """Aggregate per-model proposer usage across all persisted proposer_usage events."""
    columns = {row["name"] for row in db.execute("PRAGMA table_info(swarm_events)")}
    if "proposer_usage" not in columns:
        return {}
    rows = db.execute(
        "SELECT proposer_usage FROM swarm_events "
        "WHERE campaign_id=? AND kind='proposer_usage' AND proposer_usage IS NOT NULL "
        "ORDER BY id",
        (campaign_id,),
    ).fetchall()
    totals: dict[str, dict[str, Any]] = {}
    for row in rows:
        data = json.loads(row[0])
        models = data.get("models")
        if not isinstance(models, dict):
            continue
        for label, item in models.items():
            if not isinstance(item, dict):
                continue
            entry = totals.get(label)
            if entry is None:
                entry = {
                    "provider": item.get("provider"),
                    "model": item.get("model"),
                    "reasoning": item.get("reasoning"),
                    "priority": item.get("priority", "default"),
                    "requests": 0,
                    "input_tokens": 0,
                    "output_tokens": 0,
                }
                totals[label] = entry
            else:
                for meta in ("provider", "model", "reasoning", "priority"):
                    if item.get(meta) is not None:
                        entry[meta] = item[meta]
            entry["requests"] += int(item.get("requests", 0))
            entry["input_tokens"] += int(item.get("input_tokens", 0))
            entry["output_tokens"] += int(item.get("output_tokens", 0))
    return totals


def retry_busy(operation: Callable[[], _T], *, attempts: int = 5) -> _T:
    """Retry only a caller-proven safe operation, never a transaction body.

    ``attempts`` counts retries after the initial call. SQLite's busy handler may
    wait busy_timeout_ms on each call; backoff adds at most 250 ms per retry.
    Non-BUSY errors (including LOCKED) and exhausted BUSY errors propagate intact.
    """
    if type(attempts) is not int or not 0 <= attempts <= 100:
        raise ValueError("attempts must be an integer between 0 and 100")
    for retry in range(attempts + 1):
        try:
            return operation()
        except sqlite3.OperationalError as exc:
            if (
                getattr(exc, "sqlite_errorcode", 0) & 0xFF != sqlite3.SQLITE_BUSY
                or retry == attempts
            ):
                raise
            ceiling = min(0.25, 0.01 * 2 ** min(retry, 5))
            time.sleep(_JITTER.uniform(ceiling / 2, ceiling))
    raise AssertionError("unreachable")


def _enable_wal(db: sqlite3.Connection, *, attempts: int) -> None:
    def enable() -> None:
        if db.execute("PRAGMA journal_mode").fetchone()[0] == "wal":
            return
        mode = db.execute("PRAGMA journal_mode=WAL").fetchone()[0]
        if mode != "wal":
            raise sqlite3.OperationalError(f"Cannot enable WAL (journal_mode={mode})")

    retry_busy(enable, attempts=attempts)


@contextmanager
def connection(
    path: Path,
    *,
    schema: Schema | None = None,
    write: bool = False,
    read_only: bool = False,
    existing: bool = False,
    options: StoreOptions | None = None,
) -> Iterator[sqlite3.Connection]:
    """Open a scoped transaction. Readers of archived queues never create or migrate files."""
    mode = "ro" if read_only else "rw" if existing else "rwc"
    target = path if mode == "rwc" else path.resolve().as_uri() + "?mode=" + mode
    timeout_ms = options.busy_timeout_ms if options is not None else BUSY_TIMEOUT_MS
    retries = options.write_retry_attempts if options is not None else 5
    with (
        closing(sqlite3.connect(target, uri=mode != "rwc", timeout=timeout_ms / 1000)) as db,
        db,
    ):
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        db.execute(f"PRAGMA busy_timeout={timeout_ms}")
        if not read_only:
            # Refuse incompatible files before changing journal mode.
            retry_busy(lambda: _validate(db, schema), attempts=retries)
            _enable_wal(db, attempts=retries)
        db.execute("PRAGMA synchronous=NORMAL")
        if options is not None:
            if options.cache_size_kib:
                db.execute(f"PRAGMA cache_size={-options.cache_size_kib}")
            db.execute(f"PRAGMA temp_store={'MEMORY' if options.temp_store_memory else 'DEFAULT'}")
            db.execute(f"PRAGMA wal_autocheckpoint={options.wal_autocheckpoint}")
        migrate = schema is not None and not read_only
        # Acquire the writer lock before any caller code. Never replay yielded
        # operations, generators, side effects, or a commit with uncertain outcome.
        retry_busy(
            lambda: db.execute("BEGIN IMMEDIATE" if write or migrate else "BEGIN"),
            attempts=retries,
        )
        if schema is not None and migrate:
            version = _validate(db, schema)
            # Version zero covers fresh files and the original unversioned layouts.
            # Existing component tables may share a database with the requested layout.
            roots: dict[Schema, str] = {
                "queue": "swarm_campaigns",
                "panels": "panel_state",
            }
            tables = {
                row[0] for row in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")
            }
            if version == 0:
                for layout, root in roots.items():
                    if layout == schema or root in tables:
                        _migrate_v1(db, layout)
                db.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
            elif roots[schema] not in tables:
                _migrate_v1(db, schema)
            elif schema == "queue":
                _ensure_queue_columns(db)
        yield db
