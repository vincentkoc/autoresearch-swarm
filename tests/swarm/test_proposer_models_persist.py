"""Tests for persisting per-model proposer usage across campaign restarts."""

from __future__ import annotations

from pathlib import Path

from research_swarm.swarm.spec import CampaignSpec
from research_swarm.swarm.store import TrialQueue


def _make_spec(campaign_id: str = "pm-persist") -> CampaignSpec:
    return CampaignSpec(
        campaign_id=campaign_id,
        command=["python3", "-c", "print('score=1')"],
        metric="score",
        direction="maximize",
        max_trials=10,
        max_workers=1,
    )


def test_proposer_models_persist_and_aggregate_across_reopens(tmp_path: Path) -> None:
    db = tmp_path / "swarm.sqlite"
    spec = _make_spec()

    q1 = TrialQueue(db)
    q1.register_campaign(spec)
    # Legacy event without models field must remain readable and safe.
    q1.record_proposer_usage(
        spec.campaign_id,
        requests=2,
        input_tokens=100,
        output_tokens=20,
        cost=0.01,
    )
    q1.record_proposer_usage(
        spec.campaign_id,
        requests=3,
        input_tokens=300,
        output_tokens=60,
        cost=0.05,
        models={
            "openai:gpt-5.5": {
                "provider": "openai",
                "model": "gpt-5.5",
                "reasoning": "high",
                "priority": "default",
                "requests": 2,
                "input_tokens": 200,
                "output_tokens": 40,
            },
            "mistral:deepseek-v4-1-flash-1017": {
                "provider": "mistral",
                "model": "deepseek-v4-1-flash-1017",
                "reasoning": None,
                "priority": "default",
                "requests": 1,
                "input_tokens": 100,
                "output_tokens": 20,
            },
        },
    )

    # Simulate a fresh process opening the same SQLite database.
    q2 = TrialQueue(db)
    q2.record_proposer_usage(
        spec.campaign_id,
        requests=4,
        input_tokens=500,
        output_tokens=90,
        cost=0.10,
        models={
            "openai:gpt-5.5": {
                "provider": "openai",
                "model": "gpt-5.5",
                "reasoning": "high",
                "priority": "default",
                "requests": 3,
                "input_tokens": 400,
                "output_tokens": 70,
            },
            "openai:gpt-6.3-astra": {
                "provider": "openai",
                "model": "gpt-6.3-astra",
                "reasoning": None,
                "priority": "fast",
                "requests": 1,
                "input_tokens": 100,
                "output_tokens": 20,
            },
        },
    )

    totals = q2.proposer_usage(spec.campaign_id)
    assert totals["requests"] == 9
    assert totals["input_tokens"] == 900
    assert totals["output_tokens"] == 170

    models = q2.proposer_models(spec.campaign_id)
    assert set(models) == {
        "openai:gpt-5.5",
        "mistral:deepseek-v4-1-flash-1017",
        "openai:gpt-6.3-astra",
    }
    assert models["openai:gpt-5.5"] == {
        "provider": "openai",
        "model": "gpt-5.5",
        "reasoning": "high",
        "priority": "default",
        "requests": 5,
        "input_tokens": 600,
        "output_tokens": 110,
    }
    assert models["mistral:deepseek-v4-1-flash-1017"]["requests"] == 1
    assert models["openai:gpt-6.3-astra"]["priority"] == "fast"
    assert models["openai:gpt-6.3-astra"]["requests"] == 1


def test_proposer_models_empty_when_absent(tmp_path: Path) -> None:
    db = tmp_path / "swarm.sqlite"
    spec = _make_spec("pm-empty")
    q = TrialQueue(db)
    q.register_campaign(spec)
    assert q.proposer_models(spec.campaign_id) == {}
