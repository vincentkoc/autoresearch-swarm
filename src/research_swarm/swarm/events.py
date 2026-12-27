"""Read kind-tagged event payloads without migrating older campaign databases."""

from __future__ import annotations

import json
import sqlite3
from typing import Any


def event_payloads(
    db: sqlite3.Connection, campaign_id: str, kind: str, *, latest: bool = False
) -> list[dict[str, Any]]:
    columns = {row["name"] for row in db.execute("PRAGMA table_info(swarm_events)")}
    if "payload" not in columns:
        return []
    suffix = "ORDER BY id DESC LIMIT 1" if latest else "ORDER BY id"
    rows = db.execute(
        "SELECT payload FROM swarm_events WHERE campaign_id=? AND kind=? "
        f"AND payload IS NOT NULL {suffix}",
        (campaign_id, kind),
    )
    return [json.loads(row["payload"]) for row in rows]


def search_checkpoint(db: sqlite3.Connection, campaign_id: str) -> dict[str, Any] | None:
    rows = event_payloads(db, campaign_id, "search_checkpoint", latest=True)
    return rows[0] if rows else None


def rejection_counts(db: sqlite3.Connection, campaign_id: str) -> dict[str, int]:
    counts = {"static": 0, "audit": 0, "total": 0}
    for row in db.execute(
        "SELECT kind, COUNT(*) AS n FROM swarm_events WHERE campaign_id=? "
        "AND kind IN ('verifier_static_rejected', 'verifier_audit_rejected') GROUP BY kind",
        (campaign_id,),
    ):
        stage = "static" if row["kind"] == "verifier_static_rejected" else "audit"
        counts[stage] = int(row["n"])
        counts["total"] += int(row["n"])
    return counts
