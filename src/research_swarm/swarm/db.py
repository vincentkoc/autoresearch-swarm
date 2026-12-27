"""SQLite connection policy and schema migrations for local swarm databases."""

from __future__ import annotations

import json
import sqlite3
import time
from collections.abc import Iterator
from contextlib import closing, contextmanager
from decimal import Decimal
from pathlib import Path
from typing import Literal

Schema = Literal["queue", "panels"]
BUSY_TIMEOUT_MS = 15_000
SCHEMA_VERSION = 1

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


def _enable_wal(db: sqlite3.Connection) -> None:
    # SQLite can return BUSY without calling its busy handler when two first
    # openers both try to upgrade the journal mode. Retry only that upgrade.
    deadline = time.monotonic() + BUSY_TIMEOUT_MS / 1000
    while True:
        try:
            if db.execute("PRAGMA journal_mode").fetchone()[0] == "wal":
                return
            mode = db.execute("PRAGMA journal_mode=WAL").fetchone()[0]
            if mode != "wal":
                raise sqlite3.OperationalError(f"Cannot enable WAL (journal_mode={mode})")
            return
        except sqlite3.OperationalError as exc:
            if (
                getattr(exc, "sqlite_errorcode", 0) & 0xFF != sqlite3.SQLITE_BUSY
                or time.monotonic() >= deadline
            ):
                raise
            time.sleep(0.01)


@contextmanager
def connection(
    path: Path,
    *,
    schema: Schema | None = None,
    write: bool = False,
    read_only: bool = False,
    existing: bool = False,
) -> Iterator[sqlite3.Connection]:
    """Open a scoped transaction. Readers of archived queues never create or migrate files."""
    mode = "ro" if read_only else "rw" if existing else "rwc"
    target = path if mode == "rwc" else path.resolve().as_uri() + "?mode=" + mode
    with (
        closing(sqlite3.connect(target, uri=mode != "rwc", timeout=BUSY_TIMEOUT_MS / 1000)) as db,
        db,
    ):
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        if not read_only:
            # Refuse incompatible files before changing journal mode.
            _validate(db, schema)
            _enable_wal(db)
        db.execute("PRAGMA synchronous=NORMAL")
        migrate = schema is not None and not read_only
        db.execute("BEGIN IMMEDIATE" if write or migrate else "BEGIN")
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
