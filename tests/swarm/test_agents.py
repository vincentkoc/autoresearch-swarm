from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from pydantic import ValidationError

from research_swarm.cli import main
from research_swarm.swarm import agents
from research_swarm.swarm.interfaces import Result
from research_swarm.swarm.store import SQLiteStore
from tests.swarm.test_store import spec, trial


async def test_advise_preserves_batch_order_and_seeds(tmp_path: Path) -> None:
    database = tmp_path / "queue.sqlite"
    SQLiteStore(database).create_campaign(spec(search_space={"x": [1, 2]}))
    parser = argparse.ArgumentParser()
    agents.add_arguments(parser)
    args = parser.parse_args(["proposer", "test", "--fake", "--count", "2", "--seed", "9"])
    replies = [{"status": "ok"}, {"status": "failed"}]
    provider = AsyncMock(side_effect=replies)
    with patch.object(agents, "ask_agent", provider):
        result = await agents.advise(database, args)
    assert result == {"role": "proposer", "status": "incomplete", "replies": replies}
    assert [call.kwargs["seed"] for call in provider.await_args_list] == [9, 10]


def test_all_three_roles_read_campaign_without_dispatch(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    path = tmp_path / "queue.sqlite"
    queue = SQLiteStore(path)
    queue.create_campaign(spec(search_space={"x": [1, 2]}, max_attempts=1))
    queue.submit(trial(1))
    attempt = queue.claim("test", "local")
    assert attempt
    queue.report(Result(attempt=attempt, status="failed", error="bad recipe"))
    before = path.read_bytes()
    for role, field in [("proposer", "rationale"), ("diagnoser", "cause"), ("reporter", "summary")]:
        argv = ["swarm", "advise", role, "test", "--db", str(path), "--fake"]
        if role == "diagnoser":
            argv += ["--attempt", attempt.attempt_id]
        assert main(argv) == 0
        reply = json.loads(capsys.readouterr().out)
        assert reply["role"] == role and reply["status"] == "ok" and field in reply["advice"]
    assert (
        main(
            [
                "swarm",
                "advise",
                "diagnoser",
                "test",
                "--db",
                str(path),
                "--fake",
                "--attempt",
                "unknown",
            ]
        )
        == 2
    )
    assert (
        main(["swarm", "advise", "proposer", "test", "--db", str(path), "--fake", "--count", "2"])
        == 0
    )
    replies = json.loads(capsys.readouterr().out)["replies"]
    assert [r["advice"]["params"] for r in replies] == [{"x": 1}, {"x": 2}]
    assert path.read_bytes() == before


@pytest.mark.parametrize(
    "answer,error",
    [
        ({"params": {"x": False}, "rationale": "different JSON type"}, ValueError),
        ({"params": {"x": 9}, "rationale": "unknown choice"}, ValueError),
        ({"params": {"x": 0}, "rationale": "valid", "dispatch": True}, ValidationError),
    ],
)
async def test_provider_replies_are_advisory_and_in_space(
    monkeypatch: pytest.MonkeyPatch,
    answer: dict,
    error: type[Exception],
) -> None:
    monkeypatch.setattr(agents, "_fake", lambda *args: json.dumps(answer))
    with pytest.raises(error):
        await agents._generate(
            "proposer",
            {"search_space": {"x": [0]}},
            seed=0,
            model=None,
            provider="ollama",
            base_url=None,
            api_key_env=None,
            agent_command=None,
        )


@pytest.mark.parametrize("cancel", [False, True])
async def test_slow_provider_times_out_or_cancels_cleanly(
    monkeypatch: pytest.MonkeyPatch,
    cancel: bool,
) -> None:
    entered = asyncio.Event()

    async def stall(prompt: str, schema: dict, seed: int) -> str:
        entered.set()
        await asyncio.sleep(60)
        return json.dumps({"summary": "late"})

    monkeypatch.setattr(agents, "build_provider", lambda *args, **kwargs: stall)
    task = asyncio.create_task(
        agents.ask_agent(
            "reporter",
            {"campaign": "c", "purpose": "test"},
            model="stalled",
            timeout=10 if cancel else 0.05,
        )
    )
    await asyncio.wait_for(entered.wait(), 3)
    if cancel:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        result = await asyncio.wait_for(task, 3)
        assert result == {"role": "reporter", "status": "timed_out", "timeout_seconds": 0.05}
