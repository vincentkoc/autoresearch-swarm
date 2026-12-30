"""Tests for host CPU-slot admission control in the shared service."""

from __future__ import annotations

from pathlib import Path

import pytest

from research_swarm.service.config import ProjectProfile, RunnerProfile, ServiceConfig
from research_swarm.service.registry import ServiceRegistry


def _create_campaign(reg: ServiceRegistry, tmp_path: Path, pid: str, cid: str, rid: str) -> None:
    db = tmp_path / f"{pid}-{cid}.sqlite"
    reg.create(
        project_id=pid,
        campaign_id=cid,
        idempotency_key=None,
        request_digest=f"{pid}-{cid}",
        runner_id=rid,
        start=True,
        campaign_db=db,
        staged_dir=tmp_path,
        workspace_dir=tmp_path,
        provenance={"resolved_revision": "0" * 40},
        spec_dict={},
        requested={},
    )


def test_claim_next_respects_cpu_slot_budget_and_allows_remote_bypass(tmp_path: Path) -> None:
    reg = ServiceRegistry(tmp_path / "service.sqlite")
    _create_campaign(reg, tmp_path, "heavy-a", "c1", "gpu-8")
    _create_campaign(reg, tmp_path, "heavy-b", "c2", "gpu-8")
    _create_campaign(reg, tmp_path, "light", "c3", "cpu-2")
    _create_campaign(reg, tmp_path, "mac", "c4", "mac-remote")

    slot_map = {"gpu-8": 8, "cpu-2": 2, "mac-remote": 0}
    limits = {"heavy-a": 1, "heavy-b": 1, "light": 1, "mac": 1}

    c1 = reg.claim_next(
        "sup-1",
        global_max=4,
        project_limits=limits,
        lease_seconds=60.0,
        max_cpu_slots=12,
        runner_cpu_slots=slot_map,
    )
    assert c1 is not None and c1[0]["campaign_id"] == "c1"

    # c2 (8 slots) cannot fit alongside c1 (8 + 8 > 12), so scheduler picks light c3 (2 slots).
    c3 = reg.claim_next(
        "sup-1",
        global_max=4,
        project_limits=limits,
        lease_seconds=60.0,
        max_cpu_slots=12,
        runner_cpu_slots=slot_map,
    )
    assert c3 is not None and c3[0]["campaign_id"] == "c3"

    # Remote runner uses 0 host slots and is still claimed even though 10/12 local slots are used.
    c4 = reg.claim_next(
        "sup-1",
        global_max=4,
        project_limits=limits,
        lease_seconds=60.0,
        max_cpu_slots=12,
        runner_cpu_slots=slot_map,
    )
    assert c4 is not None and c4[0]["campaign_id"] == "c4"

    # Only c2 remains (8 slots); 10 + 8 > 12 so claim_next returns None.
    assert (
        reg.claim_next(
            "sup-1",
            global_max=4,
            project_limits=limits,
            lease_seconds=60.0,
            max_cpu_slots=12,
            runner_cpu_slots=slot_map,
        )
        is None
    )

    # Once c1 completes, 8 slots are freed and c2 is claimed cleanly.
    reg.complete_run(
        "heavy-a",
        "c1",
        "sup-1",
        c1[1],
        status="completed",
        exit_code=0,
        reason="trial_limit",
        error=None,
        selected_trial_id=None,
        summary=None,
    )
    c2 = reg.claim_next(
        "sup-1",
        global_max=4,
        project_limits=limits,
        lease_seconds=60.0,
        max_cpu_slots=12,
        runner_cpu_slots=slot_map,
    )
    assert c2 is not None and c2[0]["campaign_id"] == "c2"


def test_service_config_rejects_local_runner_exceeding_max_cpu_slots(tmp_path: Path) -> None:
    token = tmp_path / "tok"
    token.write_text("x")
    with pytest.raises(ValueError, match="cpu_slots"):
        ServiceConfig(
            state_dir=tmp_path / "state",
            max_cpu_slots=4,
            runners={
                "huge": RunnerProfile(
                    runner_id="huge",
                    command=("python3", "eval.py"),
                    cpu_slots=8,
                )
            },
            projects={
                "p1": ProjectProfile(
                    project_id="p1",
                    workspace=tmp_path,
                    token_file=token,
                    allowed_runners=("huge",),
                )
            },
        )
