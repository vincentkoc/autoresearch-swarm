"""Remote runner profiles: enrolled pull workers propose and evaluate with their own keys."""

from __future__ import annotations

import asyncio
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpx
import pytest
import uvicorn

from research_swarm.client import ResearchClient
from research_swarm.service.app import service_app
from research_swarm.service.config import (
    ProjectProfile,
    RunnerProfile,
    ServiceConfig,
    WorkerEnrollment,
)
from research_swarm.service.proposals import (
    ProposalRejected,
    ProposedCandidate,
    archive_excerpt,
    materialize,
)
from research_swarm.service.remote_worker import (
    RemoteClaim,
    WorkerSettings,
    prepare_workspace,
    run_service_worker,
    trial_environment,
)
from research_swarm.service.supervisor import CampaignSupervisor
from research_swarm.swarm.interfaces import CampaignSpec, Candidate, Result, Trial
from research_swarm.swarm.operators.providers import UsageTotals
from research_swarm.swarm.remote_proposals import (
    ProposalTicketArm,
    is_proposal_ticket,
    proposal_ticket,
)
from research_swarm.swarm.store import SQLiteStore
from tests.service.test_shared_service import (
    SRC_ROOT,
    _free_port,
    _git,
    _wait_for_state,
    _write_token,
)

SECRET = "sk-ant-worker-only-0123456789abcdef"
PROJECT_TOKEN = "tok-lab-project-synthetic-1234"
WORKER_TOKEN = "tok-lab-worker-synthetic-5678"
CODE_ARM = "llm-code-diff@anthropic:claude-test"

_EVAL_SCRIPT = r"""import json, os, pathlib, sys, time
trial = json.loads(pathlib.Path(os.environ["SWARM_TRIAL"]).read_text())
gate = trial["candidate"]["params"].get("gate_dir")
if gate:
    try:
        os.close(os.open(pathlib.Path(gate) / "first", os.O_CREAT | os.O_EXCL | os.O_WRONLY))
    except FileExistsError:
        pass
    else:
        time.sleep(60)
sys.path.insert(0, os.getcwd())
import solution
keys = [os.environ.get(name) for name in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY")]
print("trial sees provider keys:", keys)
metrics = {"score": float(solution.X), "key_seen": float(any(keys))}
pathlib.Path(os.environ["SWARM_METRICS"]).write_text(json.dumps(metrics))
"""


def _repo(path: Path) -> str:
    path.mkdir(parents=True)
    (path / "eval.py").write_text(_EVAL_SCRIPT, encoding="utf-8")
    (path / "solution.py").write_text("X = 1\n", encoding="utf-8")
    (path / "program.md").write_text("Raise X one step at a time.\n", encoding="utf-8")
    _git(path, "init")
    _git(path, "add", ".")
    _git(path, "commit", "-m", "initial")
    return _git(path, "rev-parse", "HEAD")


def _config(
    tmp_path: Path, repo: Path, *, require_auth: bool = True, blind: bool = False
) -> ServiceConfig:
    search = {
        "objective": "Raise X in solution.py",
        "path": "solution.py",
        "operators": ["llm-code-diff"],
        "models": [{"provider": "anthropic", "model": "claude-test"}],
        "program_file": "program.md",
        "replicate": False,
        "context": {"blind": blind},
    }
    common: dict[str, Any] = {
        "command": (sys.executable, "eval.py"),
        "execution": "remote",
        "worker_labels": ("test-lab",),
        "evaluation_mode": "direct",
        "apply_diff": True,
        "max_workers": 2,
        "max_trials": 10,
        "max_attempts": 2,
        "trial_timeout_seconds": 30.0,
        "proposal_timeout_seconds": 20.0,
    }
    return ServiceConfig(
        state_dir=tmp_path / "service_state",
        poll_interval_seconds=0.1,
        shutdown_grace_seconds=3.0,
        worker_lease_seconds=3.0,
        require_auth=require_auth,
        runners={
            "remote-llm": RunnerProfile(runner_id="remote-llm", search=search, **common),
            "remote-eval": RunnerProfile(runner_id="remote-eval", **common),
        },
        projects={
            "lab": ProjectProfile(
                project_id="lab",
                workspace=repo,
                token_file=_write_token(tmp_path / "tokens" / "lab.tok", PROJECT_TOKEN),
                allowed_runners=("remote-llm", "remote-eval"),
                default_runner="remote-llm",
                max_trials_limit=10,
                max_workers_limit=2,
                max_hours_limit=1.0,
                allowed_metrics=("score",),
                default_metric="score",
                default_direction="maximize",
                require_pinned_revision=True,
                require_git=True,
                workers=(
                    WorkerEnrollment(
                        worker_id="*",
                        token_file=_write_token(tmp_path / "tokens" / "worker.tok", WORKER_TOKEN),
                        labels=("test-lab", "linux-x86_64", "linux-arm64", "macos-arm64"),
                    ),
                ),
            )
        },
    )


@contextmanager
def _serve_recording(config: ServiceConfig) -> Iterator[tuple[str, list[bytes]]]:
    """Serve the app and record every header, path and body byte it receives."""
    received: list[bytes] = []
    app = service_app(config, supervisor=CampaignSupervisor(config), manage_supervisor=True)

    async def recording(scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] == "http":
            received.append(scope["path"].encode() + b"?" + scope.get("query_string", b""))
            received.extend(name + b": " + value for name, value in scope["headers"])

            async def capture() -> Any:
                message = await receive()
                if message["type"] == "http.request":
                    received.append(message.get("body", b""))
                return message

            await app(scope, capture, send)
            return
        await app(scope, receive, send)

    port = _free_port()
    server = uvicorn.Server(
        uvicorn.Config(recording, host="127.0.0.1", port=port, log_level="warning")
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{port}"
    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline:
        try:
            if httpx.get(f"{url}/healthz", timeout=0.5).status_code == 200:
                break
        except httpx.HTTPError:
            time.sleep(0.05)
    else:
        raise RuntimeError("Service HTTP server failed to start")
    try:
        yield url, received
    finally:
        server.should_exit = True
        thread.join(timeout=10)


class _RecordingTransport(httpx.BaseTransport):
    def __init__(self) -> None:
        self.inner = httpx.HTTPTransport()
        self.sent: list[bytes] = []

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        self.sent.append(str(request.url).encode())
        self.sent.extend(f"{k}: {v}".encode() for k, v in request.headers.items())
        self.sent.append(request.read())
        return self.inner.handle_request(request)

    def close(self) -> None:
        self.inner.close()


def _fake_provider(calls: list[dict[str, Any]]) -> Any:
    """A model stand-in that needs the worker's own key and raises X by one."""

    def factory(**settings: Any) -> Any:
        assert settings["provider"] == "anthropic" and settings["model"] == "claude-test"
        # The claim cannot choose an endpoint or the env var that holds the key.
        assert settings["base_url"] is None and settings["api_key_env"] is None
        usage = UsageTotals()

        async def generate(prompt: str, schema: dict[str, Any], seed: int) -> str:
            assert os.environ["ANTHROPIC_API_KEY"] == SECRET
            context = json.loads(prompt)
            calls.append(context)
            match = re.search(r"X = (\d+)", context["source"]["current_file"])
            assert match is not None
            value = int(match[1])
            usage.record(input_tokens=100, output_tokens=7)
            return json.dumps(
                {"before": f"X = {value}", "after": f"X = {value + 1}", "rationale": "step"}
            )

        generate.usage = usage  # type: ignore[attr-defined]
        return generate

    return factory


def _run_workers(settings: list[WorkerSettings], until: Any) -> None:
    async def main() -> None:
        stop = asyncio.Event()
        tasks = [asyncio.create_task(run_service_worker(item, stop=stop)) for item in settings]
        try:
            await asyncio.to_thread(until)
        finally:
            stop.set()
            await asyncio.gather(*tasks)

    asyncio.run(main())


@pytest.mark.parametrize("blind", [False, True])
def test_workers_propose_with_their_own_keys_and_never_send_them(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, blind: bool
) -> None:
    repo = tmp_path / "repo"
    revision = _repo(repo)
    config = _config(tmp_path, repo, blind=blind)
    monkeypatch.setenv("ANTHROPIC_API_KEY", SECRET)
    monkeypatch.setenv("OPENAI_API_KEY", SECRET + "-openai")
    calls: list[dict[str, Any]] = []
    transports = [_RecordingTransport(), _RecordingTransport()]
    with (
        _serve_recording(config) as (url, received),
        ResearchClient.connect(url, PROJECT_TOKEN) as client,
    ):
        client.create_campaign(
            "lab",
            {
                "campaign_id": "climb",
                "runner_id": "remote-llm",
                "revision": revision,
                "max_trials": 4,
                "max_workers": 2,
                "max_attempts": 2,
                "max_hours": 1.0,
                "candidates": [{"candidate_id": "base", "params": {}}],
                "start": True,
            },
        )
        workers = [
            WorkerSettings(
                service=url,
                project_id="lab",
                runner_id="remote-llm",
                worker_id=f"mac-{name}",
                repo=repo,
                cache_dir=tmp_path / "cache",
                token=WORKER_TOKEN,
                labels=("test-lab",),
                poll_seconds=0.1,
                provider_factory=_fake_provider(calls),
                transport=transport,
            )
            for name, transport in zip(("a", "b"), transports, strict=True)
        ]
        _run_workers(
            workers,
            lambda: _wait_for_state(client, "lab", "climb", {"completed"}, timeout=60.0),
        )

    store = SQLiteStore(config.state_dir / "campaigns" / "lab" / "climb" / "swarm.sqlite")
    trials = store.trials("climb")
    results = store.results("climb")
    assert len(trials) == 4
    assert all(result.status == "ok" for result in results), [
        (r.status, r.error, r.logs[-1:]) for r in results
    ]
    assert len({r.attempt.trial.trial_id for r in results}) == len(results) == 4
    proposed = [t.candidate for t in trials if t.candidate.candidate_id != "base"]
    assert len(proposed) == 3 and calls
    for candidate in proposed:
        assert not is_proposal_ticket(candidate)
        assert candidate.operator == CODE_ARM
        assert candidate.source_revision == revision
        assert candidate.diff and "+++ b/solution.py" in candidate.diff
        assert "eval.py" not in candidate.diff
        assert set(candidate.parents) <= {t.candidate.candidate_id for t in trials}
    assert max(r.metrics["score"] for r in results) > 1.0
    assert all(r.metrics["key_seen"] == 0.0 for r in results)
    # The service shipped the program and parent context the operator saw.
    if blind:
        # Blind arms see only their retrieved lineage, never shared program or history.
        assert not any("research_program" in call or "recent_results" in call for call in calls)
    else:
        assert all(call["research_program"].startswith("Raise X") for call in calls)
        rows = [row for call in calls for row in call["recent_results"]]
        assert any(row["metrics"].get("score") for row in rows)
    usage = store.proposer_usage("climb")
    assert usage["requests"] >= 3 and usage["input_tokens"] >= 300

    # Keys are used by the worker, never sent to the service or written into evidence.
    sent = [blob for transport in transports for blob in transport.sent]
    assert sent and received
    for blob in (*sent, *received):
        assert SECRET.encode() not in blob
    assert any(b"/report" in blob for blob in received)
    assert any(b'"diff"' in blob and b"solution.py" in blob for blob in received)
    for result in results:
        assert all(SECRET not in line for line in result.logs)


def _openai_stub(bodies: list[dict[str, Any]]) -> type[BaseHTTPRequestHandler]:
    """An OpenAI-compatible endpoint that records requests and raises X by one."""

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0"))))
            bodies.append(body)
            match = re.search(r"X = (\d+)", body["messages"][-1]["content"])
            assert match is not None
            value = int(match[1])
            content = {"before": f"X = {value}", "after": f"X = {value + 1}", "rationale": "s"}
            reply = {
                "choices": [{"message": {"content": json.dumps(content)}}],
                "usage": {"prompt_tokens": 100, "completion_tokens": 10},
            }
            payload = json.dumps(reply).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, format: str, *args: Any) -> None:
            pass

    return Handler


def test_remote_worker_sends_model_settings_and_service_prices_its_tokens(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    revision = _repo(repo)
    base = _config(tmp_path, repo)
    runner = base.runners["remote-llm"]
    model = {
        "provider": "openai",
        "model": "gpt-test",
        "reasoning": "high",
        "priority": "flex",
        "price_per_million_input_tokens": 1000.0,
        "price_per_million_output_tokens": 2000.0,
    }
    search = {**runner.search, "models": [model]}
    config = ServiceConfig.model_validate(
        {
            **base.model_dump(),
            "runners": {
                **{name: item.model_dump() for name, item in base.runners.items()},
                "remote-llm": {**runner.model_dump(), "search": search},
            },
        }
    )
    monkeypatch.setenv("OPENAI_API_KEY", SECRET)
    bodies: list[dict[str, Any]] = []
    server = ThreadingHTTPServer(("127.0.0.1", 0), _openai_stub(bodies))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        with (
            _serve_recording(config) as (url, _),
            ResearchClient.connect(url, PROJECT_TOKEN) as client,
        ):
            client.create_campaign(
                "lab",
                {
                    "campaign_id": "tiers",
                    "runner_id": "remote-llm",
                    "revision": revision,
                    "max_trials": 2,
                    "max_workers": 1,
                    "max_attempts": 2,
                    "max_hours": 1.0,
                    "candidates": [{"candidate_id": "base", "params": {}}],
                    "start": True,
                },
            )
            worker = WorkerSettings(
                service=url,
                project_id="lab",
                runner_id="remote-llm",
                worker_id="mac-tiers",
                repo=repo,
                cache_dir=tmp_path / "cache",
                token=WORKER_TOKEN,
                labels=("test-lab",),
                poll_seconds=0.1,
                provider_base_urls={"openai": f"http://127.0.0.1:{server.server_port}/v1"},
            )
            _run_workers(
                [worker],
                lambda: _wait_for_state(client, "lab", "tiers", {"completed"}, timeout=60.0),
            )
    finally:
        server.shutdown()

    assert bodies
    for body in bodies:
        assert body["model"] == "gpt-test"
        assert (body["reasoning_effort"], body["service_tier"]) == ("high", "flex")
    store = SQLiteStore(config.state_dir / "campaigns" / "lab" / "tiers" / "swarm.sqlite")
    proposed = [t.candidate for t in store.trials("tiers") if t.candidate.candidate_id != "base"]
    assert [c.operator for c in proposed] == ["llm-code-diff@openai:gpt-test·high·flex"]
    usage = store.proposer_usage("tiers")
    requests = len(bodies)
    assert usage["requests"] == requests and usage["input_tokens"] == 100 * requests
    # Model rates, not the campaign's: 100 x $1000/M + 10 x $2000/M per request.
    assert usage["cost"] == pytest.approx(0.12 * requests)


def test_killed_worker_requeues_and_a_second_worker_finishes_once(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    revision = _repo(repo)
    config = _config(tmp_path, repo)
    gate = tmp_path / "gate"
    gate.mkdir()
    worker_token = tmp_path / "tokens" / "worker.tok"

    def worker(name: str) -> subprocess.Popen[bytes]:
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": str(tmp_path / "home"),
            "PYTHONPATH": SRC_ROOT,
            "ANTHROPIC_API_KEY": SECRET,
        }
        return subprocess.Popen(
            [
                sys.executable,
                "-m",
                "research_swarm",
                "--token-file",
                str(worker_token),
                "swarm",
                "worker",
                "--service",
                url,
                "--project",
                "lab",
                "--runner",
                "remote-eval",
                "--repo",
                str(repo),
                "--worker-id",
                name,
                "--labels",
                "test-lab",
                "--cache-dir",
                str(tmp_path / "cache"),
                "--poll-seconds",
                "0.1",
            ],
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )

    with (
        _serve_recording(config) as (url, received),
        ResearchClient.connect(url, PROJECT_TOKEN) as client,
    ):
        client.create_campaign(
            "lab",
            {
                "campaign_id": "survive",
                "runner_id": "remote-eval",
                "revision": revision,
                "max_trials": 1,
                "max_workers": 1,
                "max_attempts": 2,
                "max_hours": 1.0,
                "candidates": [{"candidate_id": "slow", "params": {"gate_dir": str(gate)}}],
                "start": True,
            },
        )
        first = worker("mac-a")
        second = None
        try:
            deadline = time.monotonic() + 30.0
            while not (gate / "first").exists():
                assert time.monotonic() < deadline, "first worker never started its trial"
                assert first.poll() is None, "first worker exited early"
                time.sleep(0.05)
            os.killpg(first.pid, signal.SIGKILL)
            first.wait(timeout=10)
            second = worker("mac-b")
            status = _wait_for_state(client, "lab", "survive", {"completed"}, timeout=60.0)
            assert status["runtime_state"] == "completed"
        finally:
            for proc in (first, second):
                if proc is not None and proc.poll() is None:
                    os.killpg(proc.pid, signal.SIGTERM)
                    proc.wait(timeout=10)

    store = SQLiteStore(config.state_dir / "campaigns" / "lab" / "survive" / "swarm.sqlite")
    results = store.results("survive")
    assert [(r.attempt.worker_id, r.status) for r in results] == [
        ("mac-a", "lost"),
        ("mac-b", "ok"),
    ]
    assert results[0].failure_class == "heartbeat_expired"
    assert len({r.attempt.trial.trial_id for r in results}) == 1
    assert [r for r in results if r.status == "ok"][0].metrics["score"] == 1.0
    assert all(SECRET.encode() not in blob for blob in received)


def test_attempt_tokens_are_required_without_service_auth(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    revision = _repo(repo)
    config = _config(tmp_path, repo, require_auth=False)
    with _serve_recording(config) as (url, _), httpx.Client(base_url=url) as http:
        created = http.post(
            "/v1/projects/lab/campaigns",
            json={
                "campaign_id": "open",
                "runner_id": "remote-eval",
                "revision": revision,
                "max_trials": 1,
                "max_workers": 1,
                "max_hours": 1.0,
                "candidates": [{"candidate_id": "base", "params": {}}],
                "start": True,
            },
        )
        assert created.status_code in (200, 201), created.text
        claim = None
        deadline = time.monotonic() + 20.0
        while claim is None and time.monotonic() < deadline:
            response = http.post(
                "/v1/projects/lab/workers/claim",
                json={"worker_id": "mac-a", "runner_id": "remote-eval", "labels": ["test-lab"]},
            )
            assert response.status_code == 200, response.text
            claim = response.json()
            time.sleep(0.1)
        assert claim is not None and claim["kind"] == "evaluate"
        assert claim["workspace"]["revision"] == revision
        attempt = claim["attempt"]["attempt_id"]
        route = f"/v1/projects/lab/campaigns/open/attempts/{attempt}/heartbeat"
        assert http.post(route).status_code == 401
        assert http.post(route, headers={"Authorization": "Bearer wrong"}).status_code == 401
        ok = http.post(route, headers={"Authorization": "Bearer " + claim["token"]})
        assert ok.status_code == 200 and ok.json() is True
        missing = http.post(
            "/v1/projects/lab/workers/claim",
            json={"worker_id": "mac-a", "runner_id": "remote-eval", "labels": []},
        )
        assert missing.status_code == 403


# --- unit tests ---------------------------------------------------------------------------


def _spec(**changes: Any) -> CampaignSpec:
    base = CampaignSpec(
        campaign_id="unit",
        metric="score",
        direction="maximize",
        command=("true",),
        max_trials=10,
        max_workers=2,
        search={"objective": "o", "path": "solution.py", "models": ["anthropic:claude-test"]},
    )
    return replace(base, **changes)


def test_ticket_arm_issues_unique_tickets_without_a_model() -> None:
    seed = Candidate(candidate_id="seed", family="f", source_revision="abc")
    other = Candidate(candidate_id="other", family="g")
    arm = ProposalTicketArm(CODE_ARM)
    tickets = asyncio.run(arm.propose(_spec(), [seed, other, seed], 3))
    assert len({t.candidate_id for t in tickets}) == 3
    assert all(is_proposal_ticket(t) and t.operator == CODE_ARM for t in tickets)
    assert [t.parents for t in tickets] == [
        ("seed", "other"),
        ("other", "seed"),
        ("seed", "other"),
    ]
    assert asyncio.run(ProposalTicketArm("x", pairs=True).propose(_spec(), [seed], 1)) == []
    assert not is_proposal_ticket(seed)
    assert not is_proposal_ticket(replace(tickets[0], diff="d"))


def _store_with_ticket(tmp_path: Path) -> tuple[SQLiteStore, Candidate, Any]:
    store = SQLiteStore(tmp_path / "swarm.sqlite")
    spec = _spec()
    store.create_campaign(spec)
    seed = Candidate(candidate_id="seed", source_revision="r" * 40)
    ticket = proposal_ticket(CODE_ARM, [seed])
    for candidate in (seed, ticket):
        store.submit(
            Trial(
                trial_id=candidate.candidate_id,
                campaign_id="unit",
                candidate=candidate,
                seed=0,
                fidelity=1.0,
            )
        )
    attempt = store.claim("unit", "w")
    while attempt is not None and attempt.trial.candidate != ticket:
        attempt = store.claim("unit", "w")
    assert attempt is not None
    return store, ticket, attempt


def test_store_materializes_a_ticket_once_with_its_usage(tmp_path: Path) -> None:
    store, ticket, attempt = _store_with_ticket(tmp_path)
    produced = replace(ticket, diff="--- a/solution.py\n", source_revision="r" * 40)
    result = Result(attempt=attempt, status="ok", metrics={"score": 2.0})
    with pytest.raises(ValueError, match="no open proposal"):
        store.report_remote(result, candidate=replace(produced, candidate_id="other"))
    stored = store.report_remote(result, candidate=produced, proposer_usage=(1, 10, 2, 0.0))
    assert stored is not None and stored.attempt.trial.candidate == produced
    assert store.report_remote(result, candidate=produced) is None
    assert store.candidates("unit", [ticket.candidate_id])[ticket.candidate_id] == produced
    assert store.proposer_usage("unit")["input_tokens"] == 10
    finished = [r for r in store.results("unit") if r.attempt.attempt_id == attempt.attempt_id]
    assert finished[0].attempt.trial.candidate == produced


def test_proposal_validation_pins_paths_parents_and_revision(tmp_path: Path) -> None:
    store, ticket, _ = _store_with_ticket(tmp_path)
    snapshot = tmp_path / "snapshot"
    (snapshot / "files").mkdir(parents=True)
    (snapshot / "files" / "solution.py").write_text("X = 1\n", encoding="utf-8")
    (snapshot / "files" / "eval.py").write_text("print(1)\n", encoding="utf-8")
    revision = "r" * 40
    spec = _spec(search={**_spec().search, "revision": revision})
    good = "--- a/solution.py\n+++ b/solution.py\n@@ -1 +1 @@\n-X = 1\n+X = 2\n"

    def proposed(**changes: Any) -> ProposedCandidate:
        data: dict[str, Any] = {
            "parents": ["seed"],
            "family": "default",
            "diff": good,
            "source_revision": revision,
        }
        return ProposedCandidate.model_validate({**data, **changes})

    made = materialize(spec, store, ticket, proposed(), snapshot, revision)
    assert made.candidate_id == ticket.candidate_id and made.operator == CODE_ARM
    evil = "--- a/eval.py\n+++ b/eval.py\n@@ -1 +1 @@\n-print(1)\n+print(2)\n"
    cases = [
        (proposed(diff=evil), "editable path"),
        (proposed(parents=["ghost"]), "claimed ticket"),
        (proposed(source_revision="0" * 40), "campaign revision"),
        (proposed(diff=good.replace("-X = 1", "-X = 9")), "does not apply"),
        (proposed(diff=None, text="X = 2"), "carry a diff"),
    ]
    for body, message in cases:
        with pytest.raises(ProposalRejected, match=message):
            materialize(spec, store, ticket, body, snapshot, revision)
    seed = store.candidates("unit", ["seed"])["seed"]
    with pytest.raises(ProposalRejected, match="takes no proposal"):
        materialize(spec, store, seed, proposed(), snapshot, revision)


def test_archive_excerpt_keeps_best_and_recent_and_hides_other_metrics() -> None:
    spec = _spec()
    results = []
    for index in range(40):
        trial = Trial(
            trial_id=str(index),
            campaign_id="unit",
            candidate=Candidate(candidate_id=f"c{index}"),
            seed=0,
            fidelity=1.0,
        )
        attempt = replace(_attempt(trial), attempt_id=str(index))
        score = 100.0 if index == 3 else float(index % 5)
        results.append(
            Result(attempt=attempt, status="ok", metrics={"score": score, "held_out": 9.0})
        )
    excerpt = archive_excerpt(spec, results)
    ids = [entry["candidate"]["candidate_id"] for entry in excerpt]
    assert "c3" in ids and ids[-1] == "c39" and len(ids) <= 32
    assert all(set(entry["metrics"]) == {"score"} for entry in excerpt)


def _attempt(trial: Trial) -> Any:
    from research_swarm.swarm.interfaces import Attempt

    return Attempt(attempt_id="a", trial=trial, worker_id="w", number=1, started_at=0.0)


def test_trial_environment_never_forwards_credentials(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in ("ANTHROPIC_API_KEY", "OP_SERVICE_ACCOUNT_TOKEN", "HF_HOME", "AWS_PROFILE"):
        monkeypatch.setenv(name, "value")
    env = trial_environment(
        tmp_path, ["ANTHROPIC_API_KEY", "OP_SERVICE_ACCOUNT_TOKEN", "HF_HOME", "AWS_PROFILE"]
    )
    assert env["HF_HOME"] == "value"
    assert not {"ANTHROPIC_API_KEY", "OP_SERVICE_ACCOUNT_TOKEN", "AWS_PROFILE"} & set(env)
    assert env["HOME"] == str(tmp_path / "home")


def _claim(revision: str, tree: str, digest: str) -> RemoteClaim:
    trial = Trial(
        trial_id="t", campaign_id="c", candidate=Candidate(candidate_id="x"), seed=0, fidelity=1.0
    )
    return RemoteClaim(
        project_id="lab",
        campaign_id="c",
        kind="evaluate",
        attempt=_attempt(trial),
        token="t",
        lease_seconds=5.0,
        execution={},
        revision=revision,
        tree=tree,
        manifest_digest=digest,
        file_count=10,
        total_bytes=10_000,
        proposal=None,
    )


def test_worker_exports_the_pinned_commit_and_refuses_mismatches(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    revision = _repo(repo)
    tree = _git(repo, "rev-parse", f"{revision}^{{tree}}")
    settings = WorkerSettings(
        service="http://127.0.0.1:1",
        project_id="lab",
        runner_id="remote-eval",
        worker_id="mac-a",
        repo=repo,
        cache_dir=tmp_path / "cache",
    )
    with pytest.raises(ValueError, match="does not match the campaign snapshot"):
        prepare_workspace(settings, _claim(revision, tree, "0" * 64))
    with pytest.raises(ValueError, match="refusing to run"):
        prepare_workspace(settings, _claim(revision, "f" * 40, "0" * 64))
    with pytest.raises(ValueError, match="fetch it"):
        prepare_workspace(settings, _claim("e" * 40, tree, "0" * 64))
    # A dirty working tree never reaches the trial: the commit is exported, not the checkout.
    (repo / "solution.py").write_text("X = 999\n", encoding="utf-8")
    from research_swarm.service.staging import export_git_revision

    digest = export_git_revision(repo, tmp_path / "probe", revision, max_files=10, max_bytes=10**6)
    workspace = prepare_workspace(settings, _claim(revision, tree, digest))
    assert (workspace / "solution.py").read_text(encoding="utf-8") == "X = 1\n"
    assert prepare_workspace(settings, _claim(revision, tree, digest)) == workspace


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"search": {"objective": "o", "base_url": "https://evil.example"}}, "base_url"),
        (
            {"search": {"objective": "o", "models": [{"provider": "openai", "api_key_env": "K"}]}},
            "api_key_env",
        ),
        ({"search": {"objective": "o", "provider": "agent"}}, "agent provider"),
        ({"search": {"objective": "o", "scratchpad_interval": 3}}, "scratchpad"),
        ({"proposer": "pkg.module:factory"}, "proposer hook"),
        ({"verify": {"audit_provider": "anthropic"}}, "audit"),
        ({"backend": "pkg:backend"}, "remove backend"),
    ],
)
def test_remote_runner_rejects_service_side_models_and_endpoints(
    changes: dict[str, Any], message: str
) -> None:
    with pytest.raises(ValueError, match=message):
        RunnerProfile(runner_id="r", command=("true",), execution="remote", **changes)


def test_remote_runner_requires_a_pinned_git_project(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _repo(repo)
    config = _config(tmp_path, repo)
    project = config.projects["lab"].model_copy(update={"require_git": False})
    with pytest.raises(ValueError, match="require_git"):
        ServiceConfig.model_validate(
            {**config.model_dump(), "projects": {"lab": project.model_dump()}}
        )


def test_rejected_proposal_fails_the_attempt_instead_of_expiring(tmp_path: Path) -> None:
    from research_swarm.service.remote_worker import (
        ClaimedAttemptQueue,
        ClaimOutcome,
        ServiceSession,
    )

    bodies: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        if len(bodies) == 1:
            return httpx.Response(422, json={"detail": "Proposal diff may only change x"})
        return httpx.Response(200, json=True)

    settings = WorkerSettings(
        service="http://127.0.0.1:1",
        project_id="lab",
        runner_id="remote-llm",
        worker_id="mac-a",
        repo=tmp_path,
        cache_dir=tmp_path / "cache",
    )
    claim = _claim("a" * 40, "b" * 40, "c" * 64)
    outcome = ClaimOutcome(candidate=Candidate(candidate_id="x", diff="d", parents=("p",)))
    with httpx.Client(base_url="http://service", transport=httpx.MockTransport(handler)) as http:
        queue = ClaimedAttemptQueue(ServiceSession(http, settings), claim, outcome)
        ok = Result(attempt=claim.attempt, status="ok", metrics={"score": 1.0})
        assert queue.report(ok) is True
    assert bodies[0]["candidate"]["diff"] == "d"
    assert bodies[1]["candidate"] is None
    assert bodies[1]["observation"]["status"] == "failed"
    assert "rejected the worker's proposal" in bodies[1]["observation"]["error"]
