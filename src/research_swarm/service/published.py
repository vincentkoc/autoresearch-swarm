"""Validate untrusted campaign databases published by machines running campaigns locally."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from research_swarm.publish import campaign_revision
from research_swarm.swarm.db import SCHEMA_VERSION

SQLITE_MAGIC = b"SQLite format 3\x00"
# Tables a local campaign database may hold. Anything else (views, triggers,
# virtual or generated columns, foreign tables) is rejected before any read route runs.
ALLOWED_TABLES = frozenset(
    {
        "swarm_projects",
        "swarm_campaigns",
        "swarm_candidates",
        "swarm_trials",
        "swarm_attempts",
        "swarm_events",
        "panel_state",
        "panel_looks",
        "sqlite_sequence",
        "sqlite_stat1",
        "sqlite_stat4",
    }
)
REQUIRED_TABLES = frozenset(
    {"swarm_campaigns", "swarm_candidates", "swarm_trials", "swarm_attempts", "swarm_events"}
)


@dataclass(frozen=True)
class PublishedUpload:
    revision: dict[str, int]
    spec: dict[str, Any]
    selected_trial_id: str | None
    campaign_state: str
    trials: int


def _reject(message: str) -> ValueError:
    return ValueError(f"Invalid published campaign: {message}")


def _check_structure(db: sqlite3.Connection, campaign_id: str) -> tuple[dict[str, Any], str | None]:
    result = db.execute("PRAGMA quick_check").fetchall()
    if [tuple(row) for row in result] != [("ok",)]:
        raise _reject("database integrity check failed")
    version = int(db.execute("PRAGMA user_version").fetchone()[0])
    if not 0 < version <= SCHEMA_VERSION:
        raise _reject(f"unsupported schema version {version}")
    tables: set[str] = set()
    for kind, name, table in db.execute("SELECT type, name, tbl_name FROM sqlite_schema"):
        if kind == "table":
            tables.add(name)
        elif kind != "index":
            raise _reject(f"{kind} objects are not accepted")
        if table not in ALLOWED_TABLES:
            raise _reject(f"unexpected table {table!r}")
    if not tables >= REQUIRED_TABLES:
        raise _reject("not a campaign database")
    for table in tables:
        if any(row[6] != 0 for row in db.execute(f"PRAGMA table_xinfo({table})")):
            raise _reject("generated or hidden columns are not accepted")
    rows = db.execute("SELECT campaign_id, spec, selected_trial_id FROM swarm_campaigns").fetchall()
    if [row[0] for row in rows] != [campaign_id]:
        raise _reject(f"database must contain exactly campaign {campaign_id!r}")
    spec = json.loads(rows[0][1])
    if not isinstance(spec, dict):
        raise _reject("campaign spec must be an object")
    return spec, rows[0][2]


def inspect_upload(path: Path, campaign_id: str) -> PublishedUpload:
    """Open an uploaded copy read-only and prove it is one readable campaign."""
    with path.open("rb") as stream:
        header = stream.read(100)
    if len(header) < 100 or not header.startswith(SQLITE_MAGIC):
        raise _reject("upload is not an SQLite database")
    if header[18] != 1 or header[19] != 1:
        raise _reject("database must use rollback journal mode (publish with `research publish`)")
    uri = path.resolve().as_uri() + "?mode=ro&immutable=1"
    try:
        with closing(sqlite3.connect(uri, uri=True)) as db:
            db.execute("PRAGMA trusted_schema=OFF")
            spec, selected = _check_structure(db, campaign_id)
            revision = campaign_revision(db, campaign_id)
    except sqlite3.DatabaseError as error:
        raise _reject(f"unreadable database ({error})") from error
    except (json.JSONDecodeError, TypeError) as error:
        raise _reject("campaign spec is not valid JSON") from error
    from research_swarm.swarm.report import capture

    try:
        snapshot = capture(path, campaign_id)
    except (KeyError, TypeError, ValueError, sqlite3.Error) as error:
        raise _reject(f"campaign is not readable ({error})") from error
    return PublishedUpload(
        revision=revision,
        spec=spec,
        selected_trial_id=selected,
        campaign_state=str(snapshot["campaign_state"]),
        trials=revision["trials"],
    )
