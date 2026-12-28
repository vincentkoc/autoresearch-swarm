"""Publish a locally run campaign database to a shared service over outbound HTTP.

The machine running the campaign keeps its own keys, hardware and database. This
module copies one campaign with SQLite's online backup API and uploads the copy
whenever its evidence changes. The campaign never waits on the service: upload
failures are retried with backoff and never touch the local database.
"""

from __future__ import annotations

import random
import re
import socket
import sqlite3
import tempfile
import threading
import time
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx

MEDIA_TYPE = "application/vnd.sqlite3"
REVISION_KEYS = ("events", "trials", "observations")
_RETRYABLE_STATUS = frozenset({408, 425, 429, 500, 502, 503, 504})
_LABEL_RE = re.compile(r"[^A-Za-z0-9._-]+")
_CAMPAIGN_TABLES = ("swarm_events", "swarm_candidates", "swarm_trials", "swarm_campaigns")
# A panel study may share the queue file. Its looks and campaign bindings are not
# campaign-scoped and no published read route uses them, so they never leave the machine.
_STUDY_TABLES = ("panel_looks", "panel_state")
_JITTER = random.Random()


class PublishError(RuntimeError):
    """The service permanently rejected an upload (auth, scope, conflict or validation)."""


def campaign_revision(db: sqlite3.Connection, campaign_id: str) -> dict[str, int]:
    """Return monotonic evidence counters for one campaign in an open database."""
    events = db.execute(
        "SELECT COALESCE(MAX(id), 0) FROM swarm_events WHERE campaign_id=?", (campaign_id,)
    ).fetchone()[0]
    trials = db.execute(
        "SELECT COUNT(*) FROM swarm_trials WHERE campaign_id=?", (campaign_id,)
    ).fetchone()[0]
    observations = db.execute(
        "SELECT COUNT(*) FROM swarm_attempts a JOIN swarm_trials t USING(trial_id) "
        "WHERE t.campaign_id=? AND a.observation IS NOT NULL",
        (campaign_id,),
    ).fetchone()[0]
    return {"events": int(events), "trials": int(trials), "observations": int(observations)}


def revision_regressed(new: dict[str, Any], old: dict[str, Any]) -> bool:
    """True when any evidence counter in ``new`` is below the stored one."""
    return any(int(new.get(key, 0)) < int(old.get(key, 0)) for key in REVISION_KEYS)


def default_host_label() -> str:
    label = _LABEL_RE.sub("-", socket.gethostname().split(".")[0]).strip("-.")
    return (label or "local")[:64]


def backup_campaign(database: Path, campaign_id: str, destination: Path) -> dict[str, int]:
    """Write a consistent single-campaign copy of ``database`` to ``destination``.

    Uses the online backup API against a read-only source connection, removes other
    campaigns and any shared panel-study tables from the copy, switches it to
    rollback-journal mode and vacuums it so deleted rows do not leave the machine.
    """
    source_uri = database.expanduser().resolve(strict=True).as_uri() + "?mode=ro"
    with (
        closing(sqlite3.connect(source_uri, uri=True, timeout=15.0)) as source,
        closing(sqlite3.connect(destination)) as copy,
    ):
        source.backup(copy)
    with closing(sqlite3.connect(destination, isolation_level=None)) as target:
        ids = [row[0] for row in target.execute("SELECT campaign_id FROM swarm_campaigns")]
        if campaign_id not in ids:
            raise ValueError(f"Unknown campaign {campaign_id!r} in {database.name}")
        study_tables = [
            row[0]
            for row in target.execute(
                "SELECT name FROM sqlite_schema WHERE type='table' AND name IN (?, ?)",
                _STUDY_TABLES,
            )
        ]
        scrub = len(ids) > 1 or bool(study_tables)
        if scrub:
            target.execute("BEGIN")
            if len(ids) > 1:
                target.execute(
                    "DELETE FROM swarm_attempts WHERE trial_id IN "
                    "(SELECT trial_id FROM swarm_trials WHERE campaign_id<>?)",
                    (campaign_id,),
                )
                for table in _CAMPAIGN_TABLES:
                    target.execute(f"DELETE FROM {table} WHERE campaign_id<>?", (campaign_id,))
                target.execute(
                    "DELETE FROM swarm_projects WHERE project_id NOT IN "
                    "(SELECT project_id FROM swarm_campaigns)"
                )
            for table in study_tables:
                target.execute(f"DROP TABLE {table}")
            target.execute("COMMIT")
        target.execute("PRAGMA journal_mode=DELETE")
        if scrub:
            target.execute("VACUUM")
        return campaign_revision(target, campaign_id)


def campaign_state(path: Path, campaign_id: str) -> str:
    from research_swarm.swarm.report import capture

    return str(capture(path, campaign_id)["campaign_state"])


@dataclass
class PublishOptions:
    database: Path
    campaign_id: str
    service: str
    project_id: str
    token: str | None = None
    host_label: str = field(default_factory=default_host_label)
    every: float | None = None
    idle_exit: float | None = 900.0
    retries: int = 5
    max_backoff: float = 300.0
    timeout: float = 120.0


@dataclass
class PublishResult:
    campaign_id: str
    uploads: int = 0
    failures: int = 0
    revision: dict[str, int] | None = None
    campaign_state: str | None = None
    exit_reason: str = ""
    service_view: dict[str, Any] | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "campaign_id": self.campaign_id,
            "uploads": self.uploads,
            "failures": self.failures,
            "revision": self.revision,
            "campaign_state": self.campaign_state,
            "exit_reason": self.exit_reason,
            "service_view": self.service_view,
        }


def publish_url(options: PublishOptions) -> str:
    return (
        f"{options.service.rstrip('/')}/v1/projects/{quote(options.project_id, safe='')}"
        f"/published/{quote(options.campaign_id, safe='')}"
    )


def upload_copy(client: httpx.Client, options: PublishOptions, path: Path) -> dict[str, Any]:
    """PUT one copy. Raises PublishError on permanent rejection, httpx errors otherwise."""
    headers = {"Content-Type": MEDIA_TYPE}
    if options.token:
        headers["Authorization"] = f"Bearer {options.token}"
    response = client.put(
        publish_url(options),
        content=path.read_bytes(),
        params={"host_label": options.host_label},
        headers=headers,
    )
    if response.status_code in _RETRYABLE_STATUS:
        response.raise_for_status()
    if response.status_code >= 400:
        try:
            detail = response.json().get("detail")
        except ValueError:
            detail = response.text[:200]
        raise PublishError(f"Service rejected upload with HTTP {response.status_code}: {detail}")
    body: dict[str, Any] = response.json()
    return body


def _backoff(options: PublishOptions, failures: int) -> float:
    base = options.every if options.every else 1.0
    ceiling = min(options.max_backoff, base * 2 ** min(failures, 16))
    return _JITTER.uniform(ceiling / 2, ceiling)


def publish_loop(
    options: PublishOptions,
    *,
    stop: threading.Event | None = None,
    log: Callable[[str], None] = lambda _message: None,
    client: httpx.Client | None = None,
    final_attempts: int = 3,
) -> PublishResult:
    """Upload the campaign once, or every ``options.every`` seconds until it completes.

    With a caller-owned ``stop`` event the loop runs until it is set, then makes one
    last bounded attempt so the caller can flush the final state after its run ends.
    """
    caller_stops = stop is not None
    stopping = stop or threading.Event()
    result = PublishResult(options.campaign_id)
    uploaded: dict[str, int] | None = None
    changed_at = time.monotonic()
    failures = 0
    stop_tries = 0
    owned = client is None
    http = client or httpx.Client(timeout=options.timeout)
    try:
        with tempfile.TemporaryDirectory(prefix="research-publish-") as scratch:
            copy = Path(scratch) / "campaign.sqlite"
            while True:
                final = stopping.is_set()
                copy.unlink(missing_ok=True)
                revision = backup_campaign(options.database, options.campaign_id, copy)
                if revision != result.revision:
                    result.revision = revision
                    result.campaign_state = campaign_state(copy, options.campaign_id)
                    changed_at = time.monotonic()
                if revision != uploaded:
                    try:
                        result.service_view = upload_copy(http, options, copy)
                    except httpx.HTTPError as error:
                        failures += 1
                        result.failures += 1
                        log(f"publish failed ({type(error).__name__}); retrying")
                        if final:
                            stop_tries += 1
                            if stop_tries >= final_attempts:
                                result.exit_reason = "stopped_unpublished"
                                return result
                            time.sleep(min(_backoff(options, failures), 2.0))
                            continue
                        if options.every is None and failures > options.retries:
                            result.exit_reason = "unreachable"
                            return result
                        stopping.wait(_backoff(options, failures))
                        continue
                    uploaded = revision
                    failures = 0
                    result.uploads += 1
                    log(
                        f"published {options.campaign_id} events={revision['events']} "
                        f"trials={revision['trials']} state={result.campaign_state}"
                    )
                if final:
                    result.exit_reason = "stopped"
                    return result
                if options.every is None:
                    result.exit_reason = "published"
                    return result
                if caller_stops:
                    stopping.wait(options.every)
                    continue
                if result.campaign_state == "completed":
                    result.exit_reason = "completed"
                    return result
                idle = time.monotonic() - changed_at
                if (
                    options.idle_exit is not None
                    and result.campaign_state != "running"
                    and idle >= options.idle_exit
                ):
                    result.exit_reason = "idle"
                    return result
                stopping.wait(options.every)
    finally:
        if owned:
            http.close()


class BackgroundPublisher:
    """Run publish_loop in a daemon thread next to a local campaign run."""

    def __init__(self, options: PublishOptions, log: Callable[[str], None]) -> None:
        self._stop = threading.Event()
        self._log = log
        self._options = options
        self.result: PublishResult | None = None
        self.error: BaseException | None = None
        self._thread = threading.Thread(target=self._run, name="research-publish", daemon=True)

    def _run(self) -> None:
        # Retry until the run has created its campaign; always try once more after stop.
        while True:
            final = self._stop.is_set()
            try:
                self.result = publish_loop(self._options, stop=self._stop, log=self._log)
                return
            except PublishError as error:
                self.error = error
                self._log(f"publishing stopped: {error}")
                self.result = PublishResult(self._options.campaign_id, exit_reason="rejected")
                return
            except (ValueError, OSError, sqlite3.Error) as error:
                if final:
                    self.error = error
                    self.result = PublishResult(
                        self._options.campaign_id, exit_reason="local_unavailable"
                    )
                    return
                self._stop.wait(self._options.every or 5.0)

    def start(self) -> None:
        self._thread.start()

    def finish(self, timeout: float = 60.0) -> PublishResult | None:
        self._stop.set()
        self._thread.join(timeout)
        return self.result
