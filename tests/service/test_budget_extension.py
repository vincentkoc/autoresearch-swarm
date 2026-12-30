"""Independent service connections must not shrink or restart a saved search."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

import pytest

from research_swarm.service.registry import RegistryConflict, ServiceRegistry, public_campaign_view


def test_concurrent_extensions_and_terminal_guards(tmp_path: Path) -> None:
    path = tmp_path / "service.sqlite"
    registry = ServiceRegistry(path)
    registry.create(
        project_id="demo",
        campaign_id="search",
        idempotency_key=None,
        request_digest="fixed",
        runner_id="local",
        start=True,
        campaign_db=tmp_path / "queue.sqlite",
        staged_dir=tmp_path,
        workspace_dir=tmp_path,
        provenance={"resolved_revision": "original"},
        spec_dict={"max_trials": 1, "max_hours": 1.0},
        requested={},
    )
    barrier = Barrier(2)

    def increase(count: int, *, race: bool = False) -> None:
        conn = ServiceRegistry(path)
        if race:
            barrier.wait(timeout=5)
        try:
            conn.request_extension(
                "demo",
                "search",
                changes={"max_trials": count},
                max_trials_limit=10,
                max_hours_limit=10.0,
            )
        except RegistryConflict as exc:
            if not (race and count == 2 and "reduce" in str(exc)):
                raise

    with pytest.raises(RegistryConflict):
        increase(2)
    registry.request_pause("demo", "search")
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(increase, count, race=True) for count in (2, 3)]
        for future in futures:
            future.result(timeout=10)
    view = public_campaign_view(registry.get("demo", "search"))
    assert view["budget"] == {"max_trials": 3, "max_hours": 1.0}
    assert view["desired_state"] == "paused"
    assert registry.events("demo", "search")["items"][-1]["kind"] == "extended"
    registry.request_cancel("demo", "search")
    with pytest.raises(RegistryConflict):
        increase(4)
