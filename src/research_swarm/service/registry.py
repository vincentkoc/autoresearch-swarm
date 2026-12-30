"""Durable SQLite registry for multi-project shared campaign lifecycle and leases."""

from __future__ import annotations

import base64
import json
import math
import sqlite3
import time
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Any, Literal

from research_swarm.publish import revision_regressed
from research_swarm.swarm.canonical import canonical_bytes
from research_swarm.swarm.db import BUSY_TIMEOUT_MS, retry_busy

REGISTRY_SCHEMA_VERSION = 1

DesiredState = Literal[
    "created", "running", "paused", "cancelled", "completed", "failed", "published"
]
RuntimeState = Literal[
    "idle",
    "starting",
    "running",
    "stopping",
    "paused",
    "cancelled",
    "completed",
    "failed",
    "published",
]
PUBLISHED: Literal["published"] = "published"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS service_campaigns (
    project_id TEXT NOT NULL,
    campaign_id TEXT NOT NULL,
    idempotency_key TEXT,
    request_digest TEXT NOT NULL,
    runner_id TEXT NOT NULL,
    desired_state TEXT NOT NULL,
    runtime_state TEXT NOT NULL,
    generation INTEGER NOT NULL DEFAULT 0,
    owner_id TEXT,
    lease_expires_at REAL,
    campaign_db TEXT NOT NULL,
    staged_dir TEXT NOT NULL,
    workspace_dir TEXT NOT NULL,
    provenance_json TEXT NOT NULL,
    spec_json TEXT NOT NULL,
    requested_json TEXT NOT NULL,
    runner_pid INTEGER,
    exit_code INTEGER,
    reason TEXT,
    error TEXT,
    selected_trial_id TEXT,
    summary_json TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    started_at REAL,
    finished_at REAL,
    PRIMARY KEY (project_id, campaign_id)
);
CREATE UNIQUE INDEX IF NOT EXISTS service_campaign_idempotency
    ON service_campaigns(project_id, idempotency_key)
    WHERE idempotency_key IS NOT NULL;
CREATE INDEX IF NOT EXISTS service_campaign_dispatch
    ON service_campaigns(desired_state, runtime_state, updated_at);
CREATE TABLE IF NOT EXISTS service_events (
    id INTEGER PRIMARY KEY,
    project_id TEXT NOT NULL,
    campaign_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    generation INTEGER NOT NULL,
    at REAL NOT NULL,
    detail_json TEXT,
    FOREIGN KEY (project_id, campaign_id) REFERENCES service_campaigns(project_id, campaign_id)
);
CREATE INDEX IF NOT EXISTS service_event_campaign
    ON service_events(project_id, campaign_id, id);
"""


class RegistryConflict(ValueError):
    """Raised on conflicting campaign definitions, idempotency keys or illegal transitions."""


class RegistryNotFound(ValueError):
    """Raised when a requested project-scoped campaign does not exist."""


def _require_managed(row: sqlite3.Row) -> None:
    if row["desired_state"] == PUBLISHED:
        raise RegistryConflict("Published campaigns are read-only; manage them where they run")


def _json(value: Any) -> str:
    return canonical_bytes(value).decode("utf-8")


def _spec_json(value: Any) -> str:
    """Preserve exact JSON float/int spelling to match SQLiteStore.register_panel_campaign."""
    return json.dumps(value, sort_keys=True, allow_nan=False, separators=(",", ":"))


@contextmanager
def _connect(path: Path, *, write: bool = False) -> Iterator[sqlite3.Connection]:
    with closing(sqlite3.connect(path, timeout=BUSY_TIMEOUT_MS / 1000)) as db, db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        db.execute(f"PRAGMA busy_timeout={BUSY_TIMEOUT_MS}")
        retry_busy(
            lambda: db.execute("PRAGMA journal_mode=WAL"),
            attempts=5,
        )
        db.execute("PRAGMA synchronous=NORMAL")
        retry_busy(lambda: db.execute("BEGIN IMMEDIATE" if write else "BEGIN"), attempts=5)
        yield db


def _event(
    db: sqlite3.Connection,
    project_id: str,
    campaign_id: str,
    kind: str,
    generation: int,
    detail: dict[str, Any] | None = None,
) -> None:
    db.execute(
        "INSERT INTO service_events(project_id, campaign_id, kind, generation, at, detail_json) "
        "VALUES(?, ?, ?, ?, ?, ?)",
        (
            project_id,
            campaign_id,
            kind,
            generation,
            time.time(),
            _json(detail) if detail is not None else None,
        ),
    )


def public_campaign_view(row: dict[str, Any]) -> dict[str, Any]:
    """Return safe public metadata without host filesystem paths or internal ownership IDs."""
    summary = json.loads(row["summary_json"]) if row.get("summary_json") else None
    provenance = json.loads(row["provenance_json"])
    requested = json.loads(row["requested_json"])
    spec = json.loads(row["spec_json"])
    return {
        "project_id": row["project_id"],
        "campaign_id": row["campaign_id"],
        "runner_id": row["runner_id"],
        "desired_state": row["desired_state"],
        "runtime_state": row["runtime_state"],
        "generation": row["generation"],
        "reason": row.get("reason"),
        "error": row.get("error"),
        "selected_trial_id": row.get("selected_trial_id"),
        "exit_code": row.get("exit_code"),
        "summary": summary,
        "provenance": provenance,
        "request": requested,
        "budget": {key: spec.get(key) for key in ("max_trials", "max_hours")},
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "started_at": row.get("started_at"),
        "finished_at": row.get("finished_at"),
    }


class ServiceRegistry:
    """Durable, fenced SQLite registry separate from per-campaign swarm.sqlite databases."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with _connect(self.path, write=True) as db:
            version = int(db.execute("PRAGMA user_version").fetchone()[0])
            if version > REGISTRY_SCHEMA_VERSION:
                raise ValueError(f"Unsupported service registry schema version {version}")
            # Reject a swarm.sqlite accidentally pointed at as service.sqlite.
            if db.execute(
                "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='swarm_campaigns'"
            ).fetchone():
                raise ValueError(
                    "Selected database is a campaign queue, not a service registry database"
                )
            statement = ""
            for line in _SCHEMA.splitlines(keepends=True):
                statement += line
                if sqlite3.complete_statement(statement):
                    db.execute(statement)
                    statement = ""
            db.execute(f"PRAGMA user_version={REGISTRY_SCHEMA_VERSION}")

    def lookup_existing(
        self,
        project_id: str,
        campaign_id: str,
        *,
        idempotency_key: str | None,
        request_digest: str,
    ) -> dict[str, Any] | None:
        """Check idempotency before staging workspace bytes; raise on conflicts."""
        with _connect(self.path) as db:
            if idempotency_key is not None:
                by_key = db.execute(
                    "SELECT * FROM service_campaigns WHERE project_id=? AND idempotency_key=?",
                    (project_id, idempotency_key),
                ).fetchone()
                if by_key is not None:
                    if (
                        by_key["campaign_id"] != campaign_id
                        or by_key["request_digest"] != request_digest
                    ):
                        raise RegistryConflict(
                            "Idempotency-Key already used for a different campaign definition"
                        )
                    return dict(by_key)
            existing = db.execute(
                "SELECT * FROM service_campaigns WHERE project_id=? AND campaign_id=?",
                (project_id, campaign_id),
            ).fetchone()
            if existing is not None:
                if existing["request_digest"] != request_digest:
                    raise RegistryConflict(f"Conflicting campaign definition for {campaign_id!r}")
                if idempotency_key is not None and existing["idempotency_key"] not in (
                    None,
                    idempotency_key,
                ):
                    raise RegistryConflict(
                        "Campaign already exists with a different Idempotency-Key"
                    )
                return dict(existing)
        return None

    def create(
        self,
        *,
        project_id: str,
        campaign_id: str,
        idempotency_key: str | None,
        request_digest: str,
        runner_id: str,
        start: bool,
        campaign_db: Path,
        staged_dir: Path,
        workspace_dir: Path,
        provenance: dict[str, Any],
        spec_dict: dict[str, Any],
        requested: dict[str, Any],
    ) -> tuple[dict[str, Any], bool]:
        """Insert a campaign record or return an identical idempotent replay."""
        now = time.time()
        desired: DesiredState = "running" if start else "created"
        with _connect(self.path, write=True) as db:
            if idempotency_key is not None:
                by_key = db.execute(
                    "SELECT * FROM service_campaigns WHERE project_id=? AND idempotency_key=?",
                    (project_id, idempotency_key),
                ).fetchone()
                if by_key is not None:
                    if (
                        by_key["campaign_id"] != campaign_id
                        or by_key["request_digest"] != request_digest
                    ):
                        raise RegistryConflict(
                            "Idempotency-Key already used for a different campaign definition"
                        )
                    return dict(by_key), False
            existing = db.execute(
                "SELECT * FROM service_campaigns WHERE project_id=? AND campaign_id=?",
                (project_id, campaign_id),
            ).fetchone()
            if existing is not None:
                if existing["request_digest"] != request_digest:
                    raise RegistryConflict(f"Conflicting campaign definition for {campaign_id!r}")
                if idempotency_key is not None and existing["idempotency_key"] not in (
                    None,
                    idempotency_key,
                ):
                    raise RegistryConflict(
                        "Campaign already exists with a different Idempotency-Key"
                    )
                return dict(existing), False
            db.execute(
                """
                INSERT INTO service_campaigns(
                    project_id, campaign_id, idempotency_key, request_digest, runner_id,
                    desired_state, runtime_state, generation,
                    campaign_db, staged_dir, workspace_dir,
                    provenance_json, spec_json, requested_json,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, 'idle', 0, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    project_id,
                    campaign_id,
                    idempotency_key,
                    request_digest,
                    runner_id,
                    desired,
                    str(campaign_db),
                    str(staged_dir),
                    str(workspace_dir),
                    _json(provenance),
                    _spec_json(spec_dict),
                    _json(requested),
                    now,
                    now,
                ),
            )
            _event(
                db,
                project_id,
                campaign_id,
                "created",
                0,
                {
                    "runner_id": runner_id,
                    "start": start,
                    "revision": provenance["resolved_revision"],
                },
            )
            row = db.execute(
                "SELECT * FROM service_campaigns WHERE project_id=? AND campaign_id=?",
                (project_id, campaign_id),
            ).fetchone()
            assert row is not None
            return dict(row), True

    def get(self, project_id: str, campaign_id: str) -> dict[str, Any]:
        with _connect(self.path) as db:
            row = db.execute(
                "SELECT * FROM service_campaigns WHERE project_id=? AND campaign_id=?",
                (project_id, campaign_id),
            ).fetchone()
        if row is None:
            raise RegistryNotFound(f"Unknown campaign {campaign_id!r}")
        return dict(row)

    def dispatchable(self, project_id: str, runner_id: str) -> list[dict[str, Any]]:
        """Running campaigns of one project and runner, oldest start first."""
        with _connect(self.path) as db:
            rows = db.execute(
                "SELECT * FROM service_campaigns WHERE project_id=? AND runner_id=? "
                "AND desired_state='running' AND runtime_state='running' "
                "ORDER BY started_at, campaign_id",
                (project_id, runner_id),
            ).fetchall()
        return [dict(row) for row in rows]

    def list_project(
        self,
        project_id: str,
        *,
        cursor: str | None = None,
        limit: int = 100,
        order: Literal["id", "newest"] = "id",
    ) -> dict[str, Any]:
        if not 1 <= limit <= 100:
            raise ValueError("limit must be between 1 and 100")
        if order not in {"id", "newest"}:
            raise ValueError("Unknown campaign order")
        params: list[Any] = [project_id]
        where = "project_id=?"
        if order == "id":
            if cursor and cursor.startswith("newest:"):
                raise ValueError("Cursor order mismatch")
            where += " AND campaign_id > ?"
            params.append(cursor or "")
            ordering = "campaign_id"
        else:
            ordering = "created_at DESC, campaign_id DESC"
            if cursor:
                try:
                    if len(cursor) > 2048 or not cursor.startswith("newest:"):
                        raise ValueError("Invalid campaign cursor")
                    data = json.loads(base64.urlsafe_b64decode(cursor[7:]))
                    if (
                        not isinstance(data, dict)
                        or data.get("project") != project_id
                        or data.get("order") != "newest"
                        or type(data.get("at")) not in (int, float)
                        or not isinstance(data.get("id"), str)
                    ):
                        raise ValueError("Invalid campaign cursor scope")
                    timestamp = float(data["at"])
                    if not math.isfinite(timestamp) or not 0 <= timestamp <= 2**63 - 1:
                        raise ValueError("Invalid campaign cursor timestamp")
                    where += " AND (created_at < ? OR (created_at = ? AND campaign_id < ?))"
                    params.extend([timestamp, timestamp, data["id"]])
                except (ValueError, TypeError, KeyError, OverflowError) as exc:
                    raise ValueError("Invalid campaign cursor") from exc
        params.append(limit + 1)
        with _connect(self.path) as db:
            rows = db.execute(
                f"SELECT * FROM service_campaigns WHERE {where} ORDER BY {ordering} LIMIT ?",
                params,
            ).fetchall()
        page = rows[:limit]
        next_cursor = None
        if len(rows) > limit:
            last = page[-1]
            if order == "id":
                next_cursor = last["campaign_id"]
            else:
                data = {
                    "project": project_id,
                    "order": "newest",
                    "at": last["created_at"],
                    "id": last["campaign_id"],
                }
                next_cursor = (
                    "newest:"
                    + base64.urlsafe_b64encode(
                        json.dumps(data, separators=(",", ":")).encode()
                    ).decode()
                )
        return {
            "project_id": project_id,
            "items": [public_campaign_view(dict(row)) for row in page],
            "next_cursor": next_cursor,
        }

    def events(
        self, project_id: str, campaign_id: str, *, after: int = 0, limit: int = 100
    ) -> dict[str, Any]:
        if after < 0:
            raise ValueError("after must be non-negative")
        if not 1 <= limit <= 100:
            raise ValueError("limit must be between 1 and 100")
        with _connect(self.path) as db:
            exists = db.execute(
                "SELECT 1 FROM service_campaigns WHERE project_id=? AND campaign_id=?",
                (project_id, campaign_id),
            ).fetchone()
            if exists is None:
                raise RegistryNotFound(f"Unknown campaign {campaign_id!r}")
            rows = db.execute(
                "SELECT id, project_id, campaign_id, kind, generation, at, detail_json "
                "FROM service_events WHERE project_id=? AND campaign_id=? AND id > ? "
                "ORDER BY id LIMIT ?",
                (project_id, campaign_id, after, limit + 1),
            ).fetchall()
        page = rows[:limit]
        items = [
            {
                "id": row["id"],
                "project_id": row["project_id"],
                "campaign_id": row["campaign_id"],
                "kind": row["kind"],
                "generation": row["generation"],
                "at": row["at"],
                "detail": json.loads(row["detail_json"]) if row["detail_json"] else None,
            }
            for row in page
        ]
        return {
            "project_id": project_id,
            "campaign_id": campaign_id,
            "items": items,
            "next_cursor": page[-1]["id"] if len(rows) > limit else None,
        }

    def request_start(self, project_id: str, campaign_id: str) -> dict[str, Any]:
        with _connect(self.path, write=True) as db:
            row = db.execute(
                "SELECT * FROM service_campaigns WHERE project_id=? AND campaign_id=?",
                (project_id, campaign_id),
            ).fetchone()
            if row is None:
                raise RegistryNotFound(f"Unknown campaign {campaign_id!r}")
            _require_managed(row)
            state = row["desired_state"]
            if state == "running":
                return dict(row)
            if state != "created":
                raise RegistryConflict(f"Cannot start campaign in state {state!r}")
            now = time.time()
            gen = int(row["generation"]) + 1
            db.execute(
                "UPDATE service_campaigns SET desired_state='running', generation=?, "
                "reason=NULL, error=NULL, updated_at=? WHERE project_id=? AND campaign_id=?",
                (gen, now, project_id, campaign_id),
            )
            _event(db, project_id, campaign_id, "started", gen)
            return dict(
                db.execute(
                    "SELECT * FROM service_campaigns WHERE project_id=? AND campaign_id=?",
                    (project_id, campaign_id),
                ).fetchone()
            )

    def request_extension(
        self,
        project_id: str,
        campaign_id: str,
        *,
        changes: dict[str, int | float | None],
        max_trials_limit: int | None,
        max_hours_limit: float | None,
    ) -> dict[str, Any]:
        """Stage a larger budget for the next runner, never start one here.

        The registry owns the intended spec. The runner reconciles the queue
        on registration, including after a service restart.
        """
        limits = {"max_trials": max_trials_limit, "max_hours": max_hours_limit}
        if not changes or changes.keys() - limits.keys():
            raise ValueError("Specify a trial or hour budget to extend")
        with _connect(self.path, write=True) as db:
            row = db.execute(
                "SELECT * FROM service_campaigns WHERE project_id=? AND campaign_id=?",
                (project_id, campaign_id),
            ).fetchone()
            if row is None:
                raise RegistryNotFound(f"Unknown campaign {campaign_id!r}")
            _require_managed(row)
            state = row["desired_state"]
            stopped_by = {"trial_limit": "max_trials", "time_limit": "max_hours"}.get(row["reason"])
            if (
                row["owner_id"] is not None
                or row["runtime_state"] != state
                or not (state == "paused" or (state == "completed" and stopped_by))
            ):
                raise RegistryConflict("Pause and stop the runner or extend a budget-limited run")
            spec = json.loads(row["spec_json"])
            before = {key: spec.get(key) for key in limits}
            after = {**before, **changes}
            for key, limit in limits.items():
                old, new = before[key], after[key]
                if new is not None and (
                    type(new) not in (int, float)
                    or (key == "max_trials" and type(new) is not int)
                    or new <= 0
                    or not math.isfinite(new)
                ):
                    raise ValueError(f"Invalid {key}")
                if limit is not None and (new is None or new > limit):
                    raise ValueError(f"{key} exceeds project limit {limit}")
                if new is not None and (old is None or new < old):
                    raise RegistryConflict(f"Cannot reduce {key} on extension")
            if state == "completed" and stopped_by and after[stopped_by] == before[stopped_by]:
                raise RegistryConflict(f"Increase {stopped_by} to reopen this campaign")
            if after == before:
                return dict(row)  # replay of a successful absolute extension
            gen = int(row["generation"]) + 1
            spec.update(after)
            db.execute(
                "UPDATE service_campaigns SET desired_state='paused', runtime_state='paused', "
                "spec_json=?, generation=?, reason='paused', finished_at=NULL, updated_at=? "
                "WHERE project_id=? AND campaign_id=?",
                (_spec_json(spec), gen, time.time(), project_id, campaign_id),
            )
            _event(db, project_id, campaign_id, "extended", gen, {"before": before, "after": after})
            return dict(
                db.execute(
                    "SELECT * FROM service_campaigns WHERE project_id=? AND campaign_id=?",
                    (project_id, campaign_id),
                ).fetchone()
            )

    def request_resume(self, project_id: str, campaign_id: str) -> dict[str, Any]:
        with _connect(self.path, write=True) as db:
            row = db.execute(
                "SELECT * FROM service_campaigns WHERE project_id=? AND campaign_id=?",
                (project_id, campaign_id),
            ).fetchone()
            if row is None:
                raise RegistryNotFound(f"Unknown campaign {campaign_id!r}")
            _require_managed(row)
            state = row["desired_state"]
            if state == "running":
                return dict(row)
            if state not in ("paused", "failed"):
                raise RegistryConflict(f"Cannot resume campaign in state {state!r}")
            now = time.time()
            lease_exp = row["lease_expires_at"]
            if row["owner_id"] is not None and (lease_exp is None or float(lease_exp) > now):
                raise RegistryConflict(
                    "Campaign is still stopping; wait for the active runner to stop before resuming"
                )
            gen = int(row["generation"]) + 1
            db.execute(
                "UPDATE service_campaigns SET desired_state='running', runtime_state='idle', "
                "generation=?, owner_id=NULL, lease_expires_at=NULL, runner_pid=NULL, "
                "reason=NULL, error=NULL, finished_at=NULL, updated_at=? "
                "WHERE project_id=? AND campaign_id=?",
                (gen, now, project_id, campaign_id),
            )
            _event(db, project_id, campaign_id, "resumed", gen, {"from": state})
            return dict(
                db.execute(
                    "SELECT * FROM service_campaigns WHERE project_id=? AND campaign_id=?",
                    (project_id, campaign_id),
                ).fetchone()
            )

    def request_pause(self, project_id: str, campaign_id: str) -> dict[str, Any]:
        with _connect(self.path, write=True) as db:
            row = db.execute(
                "SELECT * FROM service_campaigns WHERE project_id=? AND campaign_id=?",
                (project_id, campaign_id),
            ).fetchone()
            if row is None:
                raise RegistryNotFound(f"Unknown campaign {campaign_id!r}")
            _require_managed(row)
            state = row["desired_state"]
            if state == "paused":
                return dict(row)
            if state not in ("created", "running"):
                raise RegistryConflict(f"Cannot pause campaign in state {state!r}")
            now = time.time()
            gen = int(row["generation"]) + 1
            next_runtime: RuntimeState = "stopping" if row["owner_id"] else "paused"
            db.execute(
                "UPDATE service_campaigns SET desired_state='paused', runtime_state=?, "
                "generation=?, reason='paused', updated_at=? "
                "WHERE project_id=? AND campaign_id=?",
                (next_runtime, gen, now, project_id, campaign_id),
            )
            _event(db, project_id, campaign_id, "paused", gen)
            return dict(
                db.execute(
                    "SELECT * FROM service_campaigns WHERE project_id=? AND campaign_id=?",
                    (project_id, campaign_id),
                ).fetchone()
            )

    def request_cancel(self, project_id: str, campaign_id: str) -> dict[str, Any]:
        with _connect(self.path, write=True) as db:
            row = db.execute(
                "SELECT * FROM service_campaigns WHERE project_id=? AND campaign_id=?",
                (project_id, campaign_id),
            ).fetchone()
            if row is None:
                raise RegistryNotFound(f"Unknown campaign {campaign_id!r}")
            _require_managed(row)
            state = row["desired_state"]
            if state == "cancelled":
                return dict(row)
            if state == "completed":
                raise RegistryConflict("Cannot cancel an already completed campaign")
            now = time.time()
            gen = int(row["generation"]) + 1
            next_runtime: RuntimeState = "stopping" if row["owner_id"] else "cancelled"
            finished_at = None if row["owner_id"] else now
            db.execute(
                "UPDATE service_campaigns SET desired_state='cancelled', runtime_state=?, "
                "generation=?, reason='cancelled', finished_at=?, updated_at=? "
                "WHERE project_id=? AND campaign_id=?",
                (next_runtime, gen, finished_at, now, project_id, campaign_id),
            )
            _event(db, project_id, campaign_id, "cancelled", gen)
            return dict(
                db.execute(
                    "SELECT * FROM service_campaigns WHERE project_id=? AND campaign_id=?",
                    (project_id, campaign_id),
                ).fetchone()
            )

    def publish(
        self,
        *,
        project_id: str,
        campaign_id: str,
        campaign_db: Path,
        provenance: dict[str, Any],
        spec_dict: dict[str, Any],
        summary: dict[str, Any],
        selected_trial_id: str | None,
        install: Callable[[], None],
    ) -> tuple[dict[str, Any], bool]:
        """Register or advance a read-only published campaign; ``install`` swaps the file.

        The revision check, file swap and record update share one write transaction,
        so an older upload can never replace newer stored evidence.
        """
        now = time.time()
        # Serialize before the swap so a bad value cannot leave a swapped, unrecorded file.
        provenance_json = _json(provenance)
        spec_json = _spec_json(spec_dict)
        summary_json = _json(summary)
        with _connect(self.path, write=True) as db:
            row = db.execute(
                "SELECT * FROM service_campaigns WHERE project_id=? AND campaign_id=?",
                (project_id, campaign_id),
            ).fetchone()
            if row is not None:
                if row["desired_state"] != PUBLISHED:
                    raise RegistryConflict(
                        f"Campaign {campaign_id!r} is managed by this service and cannot be "
                        "replaced by a published upload"
                    )
                stored = json.loads(row["provenance_json"]).get("revision") or {}
                if revision_regressed(provenance["revision"], stored):
                    raise RegistryConflict(
                        "Published upload is older than the stored campaign evidence"
                    )
            install()
            detail = {"host_label": provenance["host_label"], "revision": provenance["revision"]}
            if row is None:
                db.execute(
                    """
                    INSERT INTO service_campaigns(
                        project_id, campaign_id, request_digest, runner_id,
                        desired_state, runtime_state, generation,
                        campaign_db, staged_dir, workspace_dir,
                        provenance_json, spec_json, requested_json, summary_json,
                        selected_trial_id, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?, ?, '{}', ?, ?, ?, ?)
                    """,
                    (
                        project_id,
                        campaign_id,
                        PUBLISHED,
                        PUBLISHED,
                        PUBLISHED,
                        PUBLISHED,
                        str(campaign_db),
                        str(campaign_db.parent),
                        str(campaign_db.parent),
                        provenance_json,
                        spec_json,
                        summary_json,
                        selected_trial_id,
                        now,
                        now,
                    ),
                )
                generation = 1
            else:
                generation = int(row["generation"]) + 1
                db.execute(
                    "UPDATE service_campaigns SET generation=?, provenance_json=?, spec_json=?, "
                    "summary_json=?, selected_trial_id=?, updated_at=? "
                    "WHERE project_id=? AND campaign_id=?",
                    (
                        generation,
                        provenance_json,
                        spec_json,
                        summary_json,
                        selected_trial_id,
                        now,
                        project_id,
                        campaign_id,
                    ),
                )
            _event(db, project_id, campaign_id, PUBLISHED, generation, detail)
            record = db.execute(
                "SELECT * FROM service_campaigns WHERE project_id=? AND campaign_id=?",
                (project_id, campaign_id),
            ).fetchone()
            assert record is not None
            return dict(record), row is None

    def claim_next(
        self,
        owner_id: str,
        *,
        global_max: int,
        project_limits: dict[str, int],
        lease_seconds: float,
        max_cpu_slots: int | None = None,
        runner_cpu_slots: dict[str, int] | None = None,
    ) -> tuple[dict[str, Any], int] | None:
        """Atomically claim one eligible running campaign respecting global/project caps."""
        now = time.time()
        with _connect(self.path, write=True) as db:
            active_rows = db.execute(
                "SELECT project_id, runner_id, owner_id FROM service_campaigns "
                "WHERE owner_id IS NOT NULL AND lease_expires_at > ? "
                "AND runtime_state IN ('starting', 'running', 'stopping')",
                (now,),
            ).fetchall()
            if len(active_rows) >= global_max:
                return None
            slot_map = runner_cpu_slots or {}
            per_project: dict[str, int] = {}
            used_slots = 0
            for active in active_rows:
                pid = str(active["project_id"])
                per_project[pid] = per_project.get(pid, 0) + 1
                used_slots += slot_map.get(str(active["runner_id"]), 1)

            candidates = db.execute(
                "SELECT * FROM service_campaigns WHERE desired_state='running' "
                "AND (owner_id IS NULL OR lease_expires_at <= ?) "
                "ORDER BY updated_at, project_id, campaign_id",
                (now,),
            ).fetchall()
            for candidate in candidates:
                pid = str(candidate["project_id"])
                cap = project_limits.get(pid, 0)
                if cap <= 0 or per_project.get(pid, 0) >= cap:
                    continue
                if max_cpu_slots is not None:
                    need = slot_map.get(str(candidate["runner_id"]), 1)
                    if need > 0 and used_slots + need > max_cpu_slots:
                        continue
                cid = str(candidate["campaign_id"])
                was_recovered = candidate["owner_id"] is not None
                gen = int(candidate["generation"]) + 1
                started_at = candidate["started_at"] if candidate["started_at"] is not None else now
                db.execute(
                    "UPDATE service_campaigns SET runtime_state='starting', generation=?, "
                    "owner_id=?, lease_expires_at=?, runner_pid=NULL, started_at=?, updated_at=? "
                    "WHERE project_id=? AND campaign_id=?",
                    (gen, owner_id, now + lease_seconds, started_at, now, pid, cid),
                )
                _event(
                    db,
                    pid,
                    cid,
                    "recovered" if was_recovered else "lease_claimed",
                    gen,
                    {"previous_owner": candidate["owner_id"]} if was_recovered else None,
                )
                row = db.execute(
                    "SELECT * FROM service_campaigns WHERE project_id=? AND campaign_id=?",
                    (pid, cid),
                ).fetchone()
                assert row is not None
                return dict(row), gen
        return None

    def mark_running(
        self,
        project_id: str,
        campaign_id: str,
        owner_id: str,
        generation: int,
        runner_pid: int,
        lease_seconds: float,
    ) -> bool:
        now = time.time()
        with _connect(self.path, write=True) as db:
            cur = db.execute(
                "UPDATE service_campaigns SET runtime_state='running', runner_pid=?, "
                "lease_expires_at=?, updated_at=? "
                "WHERE project_id=? AND campaign_id=? AND owner_id=? AND generation=? "
                "AND desired_state='running'",
                (
                    runner_pid,
                    now + lease_seconds,
                    now,
                    project_id,
                    campaign_id,
                    owner_id,
                    generation,
                ),
            )
            return bool(cur.rowcount)

    def renew_lease(
        self,
        project_id: str,
        campaign_id: str,
        owner_id: str,
        generation: int,
        lease_seconds: float,
    ) -> bool:
        """Renew lease only while this supervisor/generation still owns a running campaign."""
        now = time.time()
        with _connect(self.path, write=True) as db:
            cur = db.execute(
                "UPDATE service_campaigns SET lease_expires_at=?, updated_at=? "
                "WHERE project_id=? AND campaign_id=? AND owner_id=? AND generation=? "
                "AND desired_state='running'",
                (now + lease_seconds, now, project_id, campaign_id, owner_id, generation),
            )
            return bool(cur.rowcount)

    def release_after_stop(
        self,
        project_id: str,
        campaign_id: str,
        owner_id: str,
        *,
        generation: int,
        for_shutdown: bool,
        exit_code: int | None = None,
    ) -> None:
        """Release lease after child exited. Never resets paused/cancelled/completed states."""
        now = time.time()
        with _connect(self.path, write=True) as db:
            row = db.execute(
                "SELECT * FROM service_campaigns WHERE project_id=? AND campaign_id=?",
                (project_id, campaign_id),
            ).fetchone()
            if row is None or row["owner_id"] != owner_id:
                return
            desired = str(row["desired_state"])
            current_gen = int(row["generation"])
            if desired == "running" and current_gen != generation:
                return
            if for_shutdown and desired == "running" and current_gen == generation:
                db.execute(
                    "UPDATE service_campaigns SET runtime_state='idle', owner_id=NULL, "
                    "lease_expires_at=NULL, runner_pid=NULL, exit_code=?, updated_at=? "
                    "WHERE project_id=? AND campaign_id=? AND owner_id=?",
                    (exit_code, now, project_id, campaign_id, owner_id),
                )
                _event(
                    db, project_id, campaign_id, "lease_released", current_gen, {"shutdown": True}
                )
                return
            if desired == "paused":
                runtime: RuntimeState = "paused"
                finished_at = None
            elif desired == "cancelled":
                runtime = "cancelled"
                finished_at = now
            else:
                runtime = "idle"
                finished_at = None
            db.execute(
                "UPDATE service_campaigns SET runtime_state=?, owner_id=NULL, "
                "lease_expires_at=NULL, runner_pid=NULL, exit_code=?, finished_at=?, updated_at=? "
                "WHERE project_id=? AND campaign_id=? AND owner_id=?",
                (runtime, exit_code, finished_at, now, project_id, campaign_id, owner_id),
            )
            _event(
                db,
                project_id,
                campaign_id,
                "lease_released",
                current_gen,
                {"desired_state": desired, "exit_code": exit_code},
            )

    def complete_run(
        self,
        project_id: str,
        campaign_id: str,
        owner_id: str,
        generation: int,
        *,
        status: Literal["completed", "failed", "interrupted"],
        exit_code: int | None,
        reason: str | None,
        error: str | None,
        selected_trial_id: str | None,
        summary: dict[str, Any] | None,
    ) -> bool:
        """Fenced completion write: only applies if owner, generation and running intent match."""
        now = time.time()
        with _connect(self.path, write=True) as db:
            row = db.execute(
                "SELECT * FROM service_campaigns WHERE project_id=? AND campaign_id=?",
                (project_id, campaign_id),
            ).fetchone()
            if row is None or row["owner_id"] != owner_id or int(row["generation"]) != generation:
                return False
            if row["desired_state"] != "running":
                return False
            if status == "interrupted":
                db.execute(
                    "UPDATE service_campaigns SET runtime_state='idle', owner_id=NULL, "
                    "lease_expires_at=NULL, runner_pid=NULL, exit_code=?, updated_at=? "
                    "WHERE project_id=? AND campaign_id=? AND owner_id=? AND generation=?",
                    (exit_code, now, project_id, campaign_id, owner_id, generation),
                )
                _event(
                    db, project_id, campaign_id, "runner_exited", generation, {"interrupted": True}
                )
                return True
            final_state: DesiredState = "completed" if status == "completed" else "failed"
            db.execute(
                "UPDATE service_campaigns SET desired_state=?, runtime_state=?, "
                "owner_id=NULL, lease_expires_at=NULL, runner_pid=NULL, "
                "exit_code=?, reason=?, error=?, selected_trial_id=?, summary_json=?, "
                "finished_at=?, updated_at=? "
                "WHERE project_id=? AND campaign_id=? AND owner_id=? AND generation=?",
                (
                    final_state,
                    final_state,
                    exit_code,
                    reason,
                    error,
                    selected_trial_id,
                    _json(summary) if summary is not None else None,
                    now,
                    now,
                    project_id,
                    campaign_id,
                    owner_id,
                    generation,
                ),
            )
            _event(
                db,
                project_id,
                campaign_id,
                final_state,
                generation,
                {"exit_code": exit_code, "reason": reason, "error": error},
            )
            return True
