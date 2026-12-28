"""Unabridged, read-only trial evidence for authenticated review."""

from __future__ import annotations

import base64
import binascii
import json
from pathlib import Path
from typing import Any

from research_swarm.swarm.report import _read


def _decode_cursor(cursor: str, scope: list[str]) -> tuple[int, int]:
    try:
        if len(cursor) > 2048:
            raise ValueError
        decoded = json.loads(base64.b64decode(cursor, altchars=b"-_", validate=True))
        if decoded["v"] != 1 or decoded["scope"] != scope:
            raise ValueError
        after, high = decoded["after"], decoded["high"]
        if type(after) is not int or type(high) is not int or not 0 <= after <= high <= 2**63 - 1:
            raise ValueError
        return after, high
    except (ValueError, TypeError, KeyError, UnicodeError, binascii.Error) as error:
        raise ValueError("Invalid or mismatched evidence cursor") from error


def trial_evidence(
    database: Path,
    campaign_id: str,
    trial_id: str,
    *,
    limit: int = 25,
    cursor: str | None = None,
) -> dict[str, Any]:
    """Read one coherent page; freeze membership, not live observations, across pages.

    Attempt numbers are unique and increasing within a trial. A cursor pins the
    highest number visible on the first page, so retries appended later cannot
    shift or extend that traversal. Each request opens a fresh read transaction.
    """
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError("Page size must be between 1 and 100")
    with _read(database) as db:
        campaign = db.execute(
            "SELECT project_id FROM swarm_campaigns WHERE campaign_id=?", (campaign_id,)
        ).fetchone()
        if campaign is None:
            raise ValueError(f"Unknown campaign {campaign_id!r}")
        trial = db.execute(
            "SELECT * FROM swarm_trials WHERE campaign_id=? AND trial_id=?",
            (campaign_id, trial_id),
        ).fetchone()
        if trial is None:
            raise ValueError(f"Unknown trial {trial_id!r}")
        candidate = db.execute(
            "SELECT payload FROM swarm_candidates WHERE campaign_id=? AND candidate_id=?",
            (campaign_id, trial["candidate_id"]),
        ).fetchone()
        assert candidate is not None
        scope = [campaign["project_id"], campaign_id, trial_id]
        if cursor is not None:
            after, high = _decode_cursor(cursor, scope)
        else:
            after = 0
            high = db.execute(
                "SELECT COALESCE(MAX(number),0) FROM swarm_attempts WHERE trial_id=?",
                (trial_id,),
            ).fetchone()[0]
        total = db.execute(
            "SELECT COUNT(*) FROM swarm_attempts WHERE trial_id=? AND number<=?",
            (trial_id, high),
        ).fetchone()[0]
        rows = db.execute(
            "SELECT * FROM swarm_attempts WHERE trial_id=? AND number>? AND number<=? "
            "ORDER BY number LIMIT ?",
            (trial_id, after, high, limit + 1),
        ).fetchall()
        attempts = []
        for row in rows[:limit]:
            item = dict(row)
            if item["observation"] is not None:
                item["observation"] = json.loads(item["observation"])
            attempts.append(item)
        next_cursor = None
        if len(rows) > limit:
            next_cursor = base64.urlsafe_b64encode(
                json.dumps(
                    {"v": 1, "scope": scope, "after": rows[limit - 1]["number"], "high": high}
                ).encode()
            ).decode()
        return {
            "campaign_id": campaign_id,
            "trial_id": trial_id,
            "candidate": json.loads(candidate["payload"]),
            "trial": dict(trial),
            "attempts": attempts,
            "total": total,
            "next_cursor": next_cursor,
        }
