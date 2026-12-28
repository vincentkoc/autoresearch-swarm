"""Generate a visibly synthetic hill-climb overlay, without opening a controller."""

import math
from datetime import UTC, datetime, timedelta
from pathlib import Path

from research_swarm.api.campaign_ui import campaign_shell, service_html
from research_swarm.swarm.records import JsonObject, MetricDefinition
from research_swarm.swarm.report.plot import render_hill_climb_svg
from research_swarm.swarm.report.view import render_report_html


def synthetic_run(name: str, scores: list[float], interval: float) -> JsonObject:
    origin = datetime(2026, 1, 1, tzinfo=UTC)
    observations = [
        {
            "id": f"{name}-receipt-{index}",
            "eligible": True,
            "comparison_digest": "synthetic-shared-contract",
            "primary_metric": {
                "name": "validation_loss",
                "value": score,
                "unit": "nats",
                "direction": "minimize",
            },
            "commit_event": {
                "id": f"{name}-event-{index}",
                "sequence": index + 1,
                "recorded_at": (origin + timedelta(hours=(index + 1) * interval)).isoformat(),
            },
            "data": {
                "candidate_id": f"{name}-candidate-{index}",
                "trial_id": f"{name}-trial-{index}",
                "observed_seed": index % 3,
            },
        }
        for index, score in enumerate(scores)
    ]
    snapshot: JsonObject = {
        "schema_version": "1.0",
        "campaign_id": name,
        "campaign_revision": 40,
        "evidence_through": 100,
        "campaign_created_at": origin.isoformat(),
        "captured_at": (origin + timedelta(hours=12)).isoformat(),
        "evaluation_count": len(observations),
        "evaluation_window": {"complete": True},
        "recent_evaluations": observations,
        "campaign_state": "active",
        "budget": [
            {"dimension": "trials", "consumed": str(len(scores)), "reserved": "0", "uncertain": "0"}
        ],
        "research": {
            "baseline": {"evaluation_id": observations[0]["id"]},
            "objective": {"name": "Synthetic loss optimization, not a running experiment"},
            "candidates": {
                "total": len(scores),
                "complete": True,
                "items": [
                    {
                        "id": f"{name}-candidate-{index}",
                        "state": "evaluated",
                        "parent_ids": [f"{name}-candidate-{max(0, index - 2)}"] if index else [],
                        "parent_ids_complete": True,
                    }
                    for index in range(len(scores))
                ],
            },
            "trials": {
                "total": len(scores),
                "complete": True,
                "items": [
                    {
                        "id": f"{name}-trial-{index}",
                        "candidate_id": f"{name}-candidate-{index}",
                        "execution_outcome": "succeeded",
                        "evaluation_status": "valid",
                    }
                    for index in range(len(scores))
                ],
            },
            "attempts": {
                "total": 2,
                "complete": True,
                "items": [
                    {"id": f"{name}-attempt-{index}", "worker_id": f"synthetic-worker-{index}"}
                    for index in range(2)
                ],
            },
            "proposals": {
                "total": 1,
                "complete": True,
                "items": [{"id": f"{name}-proposal", "state": "responded"}],
            },
            "confirmed_cohorts": [],
        },
    }
    for suffix, outcome, status, parent in (
        ("failed", "failed", "pending", 1),
        ("unscored", "pending", "pending", 3),
    ):
        snapshot["research"]["candidates"]["items"].append(
            {
                "id": f"{name}-candidate-{suffix}",
                "state": "rejected" if suffix == "failed" else "proposed",
                "parent_ids": [f"{name}-candidate-{parent}"],
                "parent_ids_complete": True,
            }
        )
        snapshot["research"]["trials"]["items"].append(
            {
                "id": f"{name}-trial-{suffix}",
                "candidate_id": f"{name}-candidate-{suffix}",
                "execution_outcome": outcome,
                "evaluation_status": status,
            }
        )
    for section in ("candidates", "trials"):
        snapshot["research"][section]["total"] = len(snapshot["research"][section]["items"])
    return snapshot


def cockpit_campaign(count: int = 48) -> JsonObject:
    """The cockpit demo campaign after its first `count` trials."""
    campaign = synthetic_run(
        "synthetic-run-A",
        [3.4 - 0.85 * (1 - math.exp(-i / 12)) + (0.15 if i % 4 == 2 else 0) for i in range(count)],
        0.2,
    )
    best = 0
    candidates = campaign["research"]["candidates"]["items"]
    observations = campaign["recent_evaluations"]
    for i in range(1, count):
        candidates[i]["parent_ids"] = [candidates[best]["id"]]
        if (
            observations[i]["primary_metric"]["value"]
            < observations[best]["primary_metric"]["value"]
        ):
            best = i
    # Adversarial, public-only UI fixture: exact copying is independent of clipped display.
    # Two-mark (family via host) and one-mark operators, so marks prove a fixed-width slot.
    for i, candidate in enumerate(candidates):
        candidate["operator"] = (
            "llm-code-diff@openai:gpt-5.4-mini"
            if i % 6 == 4
            else "llm-code-diff@openrouter:anthropic/claude-sonnet"
        )
    candidates[best]["diff_preview"] = (
        " \n--- a/example.py\n+++ b/example.py\n@@ -1 +1 @@\n"
        + ("+print('synthetic <&> λ')" + "x" * 750 + "\n") * 400
        + "\n "
    )
    candidates[best]["params"] = {f"parameter-{i}": [i, "λ<&>"] for i in range(20)}
    campaign["research"]["brain"] = {
        "program": {
            "active_version": 0,
            "best_version": 1,
            "best_hit_rate": 0.75,
            "history": [
                {
                    "version": 0,
                    "hit_rate": 0.5,
                    "rationale": "Synthetic active version",
                    "content": (
                        "\r\n# Synthetic strategy\r\n\r\n**Keep** `exact text`.\r\n"
                        "\r\n- Measure first\r\n- Keep evidence\r\n"
                    ),
                },
                {
                    "version": 1,
                    "hit_rate": 0.75,
                    "rationale": "Synthetic draft <&>",
                    "content": (
                        "# Draft\n\n<!--<script>\n</ScRiPt><img src=x onerror=alert(1)>"
                        "\n\n```py\nx < 3\n```\n"
                    ),
                },
            ],
        },
    }
    return campaign


def main() -> None:
    runs = [
        synthetic_run("synthetic-run-A", [3.3, 3.2, 3.4, 3.0, 3.1, 2.9, 2.7, 2.8, 2.6, 2.65], 0.7),
        synthetic_run(
            "synthetic-run-B", [3.3, 3.4, 3.15, 3.2, 3.05, 3.1, 2.95, 2.9, 3.0, 2.8], 1.0
        ),
    ]
    output = Path(__file__).with_name("synthetic-demo.svg")
    output.write_text(
        render_hill_climb_svg(
            runs,
            comparison_digest="synthetic-shared-contract",
            metric=MetricDefinition(name="validation_loss", unit="nats", direction="minimize"),
            title="SYNTHETIC DEMO · comparable research runs",
            labels=("Synthetic search A", "Synthetic search B"),
        ),
        encoding="utf-8",
    )
    print(output)
    html = output.with_suffix(".html")
    campaign = cockpit_campaign()
    html.write_text(
        render_report_html(
            [campaign],
            comparison_digest="synthetic-shared-contract",
            metric=MetricDefinition(name="validation_loss", unit="nats", direction="minimize"),
            title="SYNTHETIC DEMO · campaign cockpit",
            labels=("Synthetic loss optimization",),
            project_repository="https://github.com/vincentkoc/autoresearch-swarm",
        ),
        encoding="utf-8",
    )
    print(html)
    # The same campaign three trials earlier: the live shell proof swaps it for the full one.
    html.with_name("synthetic-demo-earlier.html").write_text(
        render_report_html(
            [cockpit_campaign(45)],
            comparison_digest="synthetic-shared-contract",
            metric=MetricDefinition(name="validation_loss", unit="nats", direction="minimize"),
            title="SYNTHETIC DEMO · campaign cockpit",
            labels=("Synthetic loss optimization",),
            project_repository="https://github.com/vincentkoc/autoresearch-swarm",
        ),
        encoding="utf-8",
    )
    html.with_name("synthetic-comparison.html").write_text(
        render_report_html(
            runs,
            comparison_digest="synthetic-shared-contract",
            metric=MetricDefinition(name="validation_loss", unit="nats", direction="minimize"),
            title="SYNTHETIC DEMO · campaign cockpit",
            labels=("Synthetic search A", "Synthetic search B"),
        ),
        encoding="utf-8",
    )
    html.with_name("synthetic-server-shell.html").write_text(campaign_shell(), encoding="utf-8")
    html.with_name("synthetic-service-shell.html").write_text(service_html(), encoding="utf-8")
    html.with_name("synthetic-service-open-shell.html").write_text(
        service_html(open_access=True), encoding="utf-8"
    )


if __name__ == "__main__":
    main()
