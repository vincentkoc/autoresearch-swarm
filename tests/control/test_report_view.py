"""Synthetic cockpit contracts: all captured paths, no elevated scientific claims."""

import base64
import hashlib
import json
import math
import re
from copy import deepcopy
from html import unescape
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

import pytest

from research_swarm.cli import main
from research_swarm.swarm.canonical import canonical_bytes
from research_swarm.swarm.report import overprint
from research_swarm.swarm.report.view import (
    _SCRIPT,
    _operator_inks,
    _operator_key,
    _operator_label,
    render_report_html,
)
from tests.control.test_report_plot import METRIC, snapshot


def evidence() -> dict[str, Any]:
    value = snapshot()
    value["research"].update(
        objective={
            "name": "Synthetic optimization",
            "primary_metric": METRIC.model_dump(mode="json"),
        },
        candidates={
            "total": 4,
            "complete": False,
            "items": [
                {"id": "candidate-0", "state": "evaluated", "parent_ids": []},
                {"id": "candidate-1", "state": "evaluated", "parent_ids": ["candidate-0"]},
                {
                    "id": "candidate-2",
                    "state": "rejected",
                    "parent_ids": ["candidate-0", "missing-parent"],
                    "parent_ids_complete": False,
                },
            ],
        },
        attempts={
            "total": 8,
            "complete": False,
            "items": [
                {"id": "attempt-a", "worker_id": "synthetic-worker"},
                {"id": "attempt-b", "worker_id": "synthetic-worker"},
            ],
        },
        trials={
            "total": 4,
            "complete": False,
            "items": [
                {
                    "id": "failed-trial",
                    "execution_outcome": "failed",
                    "evaluation_status": "pending",
                },
            ],
        },
        proposals={
            "total": 1,
            "complete": True,
            "items": [{"id": "proposal", "state": "responded"}],
        },
    )
    return value


def render(value: dict[str, Any]) -> str:
    return render_report_html([value], comparison_digest="synthetic-cohort", metric=METRIC)


@pytest.mark.parametrize("complete", [True, False])
def test_lineage_toolbar_has_truthful_browse_action(complete: bool) -> None:
    value = evidence()
    candidates = value["research"]["candidates"]
    candidates["complete"] = complete
    candidates["total"] = len(candidates["items"]) + (not complete)
    html = render(value)
    assert "class=wb-lineage-toolbar" in html
    assert "class=wb-lineage-filter" in html
    assert "Browse trials</button>" in html
    assert "Browse omitted candidates" not in html


class Tags(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.tags: list[tuple[str, dict[str, str | None]]] = []
        self.scripts: list[str] = []
        self.in_script = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.tags.append((tag, dict(attrs)))
        if tag == "script":
            self.in_script = True
            self.scripts.append("")

    def handle_endtag(self, tag: str) -> None:
        if tag == "script":
            self.in_script = False

    def handle_data(self, data: str) -> None:
        if self.in_script:
            self.scripts[-1] += data


def test_all_captured_branches_failure_and_workers_are_honest() -> None:
    value = evidence()
    original = deepcopy(value)
    html = render(value)
    assert value == original
    assert "All 3 captured candidates shown; 2 captured parent edges" in html
    assert "1 missing-parent references; 1 truncated parent lists" in html
    assert "3/4 captured; INCOMPLETE" in html
    assert "missing-parent" in html and "rejected" in html and "failed-trial" in html
    assert "Best observed path (ties retained); no confirmed winner" in html
    assert "1 distinct historical IDs; not live concurrency" in html
    assert "--paper: #fafaf8" in html or "--paper:#fafaf8" in html
    assert "data-tab=overview" in html and "data-tab=lineage" in html
    assert "data-tab=trials" in html and "data-tab=brain" in html
    assert "Cyclic captured lineage" not in html
    lineage = Tags()
    lineage.feed(html.split("data-panel=lineage", 1)[1].split("data-panel=brain", 1)[0])
    edge_colors = [
        attrs["stroke"] for tag, attrs in lineage.tags if tag == "path" and "stroke" in attrs
    ]
    assert edge_colors.count("#168273") == 1  # Actual root → best-observed child.
    assert edge_colors.count("#bbc1bd") == 1  # Rejected side branch remains visible.
    assert "data-panel=lineage" in html
    assert "<select data-run-selector" not in html
    # All observed candidates are present; order is score-driven within the leaderboard.
    table = html.split(">Leaderboard</h2>", 1)[1].split("data-panel=trials", 1)[0]
    assert table.index("candidate-1") < table.index("candidate-2") < table.index("candidate-0")


NODE = re.compile(
    r"<button type=button class='op-node chart-node' data-candidate='([^']+)'"
    r"[^>]*?data-unscored=(true|false) aria-pressed=(true|false)"
    r"[^>]*?style='left:calc\(100% \* (\d+) / (\d+)\);top:(\d+)px"
)


def lineage_nodes(html: str) -> dict[str, dict[str, Any]]:
    """Each lineage chip's generation column, row offset and state."""
    panel = html.split("data-panel=lineage", 1)[1].split("data-panel=brain", 1)[0]
    return {
        cid: {
            "unscored": unscored == "true",
            "pressed": pressed == "true",
            "generation": int(generation),
            "generations": int(total),
            "top": int(top),
        }
        for cid, unscored, pressed, generation, total, top in NODE.findall(panel)
    }


@pytest.mark.parametrize("direction", ["minimize", "maximize"])
def test_lineage_places_generations_on_x_and_never_infers_scores(direction: str) -> None:
    value = evidence()
    metric = METRIC.model_copy(update={"direction": direction})
    for observation in value["recent_evaluations"]:
        observation["primary_metric"]["direction"] = direction
    value["research"]["candidates"]["items"].append(
        {"id": "unscored", "state": "failed", "parent_ids": ["candidate-0"]}
    )
    html = render_report_html([value], comparison_digest="synthetic-cohort", metric=metric)
    nodes = lineage_nodes(html)
    assert set(nodes) == {"candidate-0", "candidate-1", "candidate-2", "unscored"}
    # X is generation depth: the root is one column left of all three of its children.
    assert nodes["candidate-0"]["generation"] == 0
    assert {nodes[cid]["generation"] for cid in ("candidate-1", "candidate-2", "unscored")} == {1}
    assert all(node["generations"] == 2 for node in nodes.values())
    # Y is branch index: siblings never share a row and the traced ancestry runs along the top.
    children = [nodes[cid]["top"] for cid in ("candidate-1", "candidate-2", "unscored")]
    assert len(set(children)) == 3
    # Fixture scores are 4, 2, 3 in captured candidate order.
    best = "candidate-1" if direction == "minimize" else "candidate-0"
    assert [cid for cid, node in nodes.items() if node["pressed"]] == [best]
    assert nodes[best]["top"] == nodes["candidate-0"]["top"] == min(children + [10**6])
    # An unscored candidate is a labelled chip in its real generation, never a point on an axis.
    assert [cid for cid, node in nodes.items() if node["unscored"]] == ["unscored"]
    lineage = html.split("data-panel=lineage", 1)[1].split("data-panel=brain", 1)[0]
    assert "<small>unscored</small>" in lineage
    assert "Unscored / failed · no score inferred" in html
    # No axis text, arrowheads or scaled SVG type remain in the lineage.
    assert "<text" not in lineage and "<marker" not in lineage and "marker-end" not in lineage
    # The ancestry rail lists each parent → child step of the traced candidate.
    rail = lineage.split("data-rail-list", 1)[1]
    steps = re.findall(r"data-select-candidate='([^']+)'", rail)
    assert steps == (["candidate-0", "candidate-1"] if direction == "minimize" else ["candidate-0"])
    assert "grid-template-columns: minmax(0, 1fr) 340px" in html


@pytest.mark.parametrize("direction", ["minimize", "maximize"])
@pytest.mark.parametrize("magnitude", [1e308, float.fromhex("0x1.fffffffffffffp+1023")])
def test_extreme_finite_scores_have_finite_ordered_geometry(
    direction: str, magnitude: float
) -> None:
    value = evidence()
    metric = METRIC.model_copy(update={"direction": direction})
    scores = {"candidate-0": magnitude, "candidate-1": -magnitude, "candidate-2": 0.0}
    for observation in value["recent_evaluations"]:
        observation["primary_metric"].update(
            direction=direction, value=scores[observation["data"]["candidate_id"]]
        )
    html = render_report_html([value], comparison_digest="synthetic-cohort", metric=metric)
    tags = Tags()
    tags.feed(html)
    # Chart dots keep the higher score at the top whatever the direction.
    dots = [attrs for tag, attrs in tags.tags if tag == "g" and "data-evaluation" in attrs]
    marks = [
        attrs["d"] or ""
        for tag, attrs in tags.tags
        if tag == "path" and attrs.get("data-dot") == "mark"
    ]
    assert len(dots) == len(marks) == 3
    ys = [float(mark.split()[2]) for mark in marks]
    assert all(math.isfinite(y) and 0 <= y <= 400 for y in ys)
    assert ys[0] < ys[2] < ys[1]
    for _, attrs in tags.tags:
        for coordinate in ("x1", "x2", "y1", "y2"):
            if coordinate in attrs:
                assert math.isfinite(float(attrs[coordinate] or ""))
        for text in (attrs.get("d"), attrs.get("style")):
            assert not re.search(r"nan|inf", text or "", re.IGNORECASE)
    # Leaderboard tracks stay inside the bar and the ranking follows the direction.
    board = html.split(">Leaderboard</h2>", 1)[1].split("</section>", 1)[0]
    widths = [float(width) for width in re.findall(r"width:([0-9.]+)%", board)]
    assert len(widths) == 3 and all(0 <= width <= 100 for width in widths)
    order = re.findall(r"data-select-candidate='([^']+)'", board)
    expected = ["candidate-1", "candidate-2", "candidate-0"]
    assert order == (expected if direction == "minimize" else expected[::-1])
    assert ">inf<" not in html and ">nan<" not in html and "NaN" not in html


def test_embedded_observation_keeps_its_id_and_normalizes_xml_title_lines() -> None:
    source = evidence()
    observation = source["recent_evaluations"][0]
    observation["id"] = "item\r\n<&>"
    observation["data"]["trial_id"] = "first\r\nsecond\rthird"
    tags = Tags()
    tags.feed(render_report_html([source], comparison_digest="synthetic-cohort", metric=METRIC))
    [dot] = [
        attrs
        for tag, attrs in tags.tags
        if tag == "g" and attrs.get("data-observation") == observation["id"]
    ]
    assert "Trial first\nsecond\nthird;" in (dot["aria-label"] or "")


def test_campaign_picker_scopes_both_views_and_all_panels() -> None:
    first, second = evidence(), evidence()
    second["campaign_id"] = "second-campaign"
    html = render_report_html(
        [first, second],
        comparison_digest="synthetic-cohort",
        metric=METRIC,
        labels=["First", "Second"],
    )
    tags = Tags()
    tags.feed(html)
    assert "data-tab=overview" in html and "data-tab=lineage" in html
    assert "data-panel=overview" in html
    assert "data-run-selector" in html
    for index in ("0", "1"):
        scopes = [attrs for _, attrs in tags.tags if attrs.get("data-run") == index]
        assert len(scopes) == 5  # Overview, trials, lineage, brain and audit.
        assert all(("hidden" in attrs) == (index == "1") for attrs in scopes)


@pytest.mark.parametrize("labels", [[], ["a", "b"], [" "]])
def test_time_embedding_retains_label_validation(labels: list[str]) -> None:
    with pytest.raises(ValueError, match="one nonempty label"):
        render_report_html(
            [evidence()], comparison_digest="synthetic-cohort", metric=METRIC, labels=labels
        )


def test_confirmed_branch_requires_current_qualified_matching_cohort() -> None:
    value = evidence()
    value["incumbent"] = {
        "candidate_id": "candidate-2",
        "evidence_level": "confirmed",
        "eligibility": "eligible",
    }
    cohort = {
        "comparison_digest": "synthetic-cohort",
        "history_complete": True,
        "status": "selected",
        "best_confirmed": {"candidate_id": "candidate-2", "is_current_incumbent": True},
    }
    value["research"]["confirmed_cohorts"] = [cohort]
    assert "Confirmed current selection" in render(value)
    for key, invalid in (
        ("comparison_digest", "other-hardware"),
        ("history_complete", False),
        ("status", "ambiguous"),
    ):
        changed = deepcopy(value)
        changed["research"]["confirmed_cohorts"][0][key] = invalid
        assert "Confirmed current selection" not in render(changed)
    for field, mismatch in (("name", "other"), ("unit", "other"), ("direction", "maximize")):
        different_metric = deepcopy(value)
        different_metric["research"]["objective"]["primary_metric"][field] = mismatch
        assert "Confirmed current selection" not in render(different_metric)
    missing_metric = deepcopy(value)
    del missing_metric["research"]["objective"]["primary_metric"]
    assert "Confirmed current selection" not in render(missing_metric)
    value["incumbent"]["eligibility"] = "suspended"
    assert "Confirmed current selection" not in render(value)


def test_html_escapes_source_fields_without_executable_json_or_external_assets() -> None:
    value = evidence()
    attack = '</script><img src=x onerror="alert(1)"><script>alert(2)</script>'
    value["research"]["objective"]["name"] = attack
    value["research"]["candidates"]["items"][0]["state"] = attack
    value["research"]["proposals"]["items"][0]["state"] = attack
    value["research"]["trials"]["items"][0]["execution_outcome"] = attack
    html = render_report_html(
        [value], comparison_digest="synthetic-cohort", metric=METRIC, title=attack, labels=[attack]
    )
    tags = Tags()
    tags.feed(html)
    assert sum(tag == "script" for tag, _ in tags.tags) == 1
    assert not any(tag in {"img", "iframe", "link", "object"} for tag, _ in tags.tags)
    assert not any(key.startswith("on") for _, attrs in tags.tags for key in attrs)
    assert "script-src 'sha256-" in html
    expected = base64.b64encode(hashlib.sha256(tags.scripts[0].encode()).digest()).decode()
    csp = next(
        attrs["content"]
        for tag, attrs in tags.tags
        if tag == "meta" and attrs.get("http-equiv") == "Content-Security-Policy"
    )
    assert csp is not None and f"script-src 'sha256-{expected}'" in csp
    assert "default-src 'none'" in csp
    assert "'unsafe-inline'" not in csp.split("script-src", 1)[1]
    assert "&lt;/script&gt;" in html
    assert "fetch(" not in html and "innerHTML" not in html


def test_empty_missing_details_and_cycles_do_not_claim_winners() -> None:
    value = snapshot()
    value["recent_evaluations"] = []
    value["evaluation_window"]["complete"] = False
    html = render(value)
    assert "No eligible timed observations; no winner claim" in html
    assert "No captured candidate lineage." in html
    assert "Captured workers: unavailable" in html
    value = evidence()
    value["research"]["candidates"]["items"][0]["parent_ids"] = ["candidate-1"]
    assert "Cyclic captured lineage; selection path unavailable" in render(value)


def test_offline_html_cli_shares_selection_and_output_integrity(tmp_path: Path) -> None:
    source, output = tmp_path / "snapshot.json", tmp_path / "view.html"
    source.write_bytes(canonical_bytes(evidence()))
    assert (
        main(
            [
                "report",
                "view",
                "--file",
                str(source),
                "--comparison-digest",
                "synthetic-cohort",
                "--metric",
                "loss",
                "--unit",
                "ratio",
                "--direction",
                "minimize",
                "--output",
                str(output),
                "--label",
                "Synthetic local run",
                "--project-repository",
                "https://github.com/example/research-project",
            ]
        )
        == 0
    )
    html = output.read_text(encoding="utf-8")
    assert html.startswith("<!doctype html>")
    assert "Synthetic local run" in html
    assert "https://github.com/example/research-project" in html


@pytest.mark.parametrize(
    "malformation",
    [
        "duplicate",
        "missing-id",
        "numeric-id",
        "empty-id",
        "many-parents",
        "string-parents",
        "numeric-parent",
        "complete-count",
        "included-count",
    ],
)
def test_malformed_lineage_is_rejected_not_collapsed(malformation: str) -> None:
    value = evidence()
    page = value["research"]["candidates"]
    row = page["items"][0]
    if malformation == "duplicate":
        page["items"][1]["id"] = row["id"]
    elif malformation == "missing-id":
        del row["id"]
    elif malformation == "numeric-id":
        row["id"] = 12
    elif malformation == "empty-id":
        row["id"] = " "
    elif malformation == "many-parents":
        row["parent_ids"] = [f"parent-{index}" for index in range(65)]
    elif malformation == "string-parents":
        row["parent_ids"] = "not-a-list"
    elif malformation == "numeric-parent":
        row["parent_ids"] = [12]
    elif malformation == "complete-count":
        page["complete"] = True
    elif malformation == "included-count":
        page["included"] = 52
    with pytest.raises(ValueError):
        render(value)


def test_project_link_is_optional_and_normalized_without_mutating_evidence() -> None:
    value = evidence()
    original = deepcopy(value)
    html = render_report_html(
        [value],
        comparison_digest="synthetic-cohort",
        metric=METRIC,
        project_repository="https://github.com/example/research-project.git",
    )
    assert value == original
    tags = Tags()
    tags.feed(html)
    links = [attrs for tag, attrs in tags.tags if tag == "a"]
    assert {attrs["href"] for attrs in links} == {
        "https://github.com/vincentkoc/autoresearch-swarm",
        "https://github.com/example/research-project",
    }
    assert all(attrs.get("rel") == "noopener noreferrer" for attrs in links)
    assert "Project repository on GitHub" not in render(value)


@pytest.mark.parametrize(
    "url",
    [
        "javascript:alert(1)",
        "https://github.com.evil.test/example/repo",
        "https://user:secret@github.com/example/repo",
        "https://github.com/example/repo?token=x",
        "https://github.com/example/..",
        "https://github.com/example/.git",
        "https://github.com/example/repo/pull/1",
    ],
)
def test_project_link_rejects_non_repository_urls(url: str) -> None:
    with pytest.raises(ValueError, match="repository"):
        render_report_html(
            [evidence()],
            comparison_digest="synthetic-cohort",
            metric=METRIC,
            project_repository=url,
        )


@pytest.mark.parametrize("direction", ["minimize", "maximize"])
def test_hill_climb_chronology_best_and_comparable_run_isolation(direction: str) -> None:
    first, second = evidence(), evidence()
    second["campaign_id"] = "second-run"
    # Second run has a different trend; no pooled best or cross-run connection.
    for observation in second["recent_evaluations"]:
        observation["primary_metric"]["value"] += 10
    for value in (first, second):
        for observation in value["recent_evaluations"]:
            observation["primary_metric"]["direction"] = direction
    html = render_report_html(
        [first, second],
        comparison_digest="synthetic-cohort",
        metric=METRIC.model_copy(update={"direction": direction}),
    )
    tags = Tags()
    tags.feed(html.split("data-panel=overview", 1)[1].split("data-panel=trials", 1)[0])
    dots = [attrs for tag, attrs in tags.tags if tag == "g" and "data-evaluation" in attrs]
    assert [dot["data-evaluation"] for dot in dots] == ["receipt-0", "receipt-1", "receipt-2"] * 2
    paths = [attrs["d"] for tag, attrs in tags.tags if attrs.get("data-series") == "best-observed"]
    assert len(paths) == 2
    for path in paths:
        assert path is not None
        coords = path.split()
        ys = [float(coords[i]) for i in (2, 6, 10)]
        assert ys[2] == ys[1]  # Third receipt does not improve either running best.
        if direction == "minimize":
            assert ys[1] > ys[0]
        else:
            assert ys[1] == ys[0]
    assert all(dot["role"] == "button" and dot["tabindex"] == "0" for dot in dots)
    assert "running best observed for this campaign only" in html


def test_graph_only_explicit_edges_decay_by_generation_not_order() -> None:
    value = evidence()
    # Shuffle source order and use an unscored chain to make generation != row index.
    page = value["research"]["candidates"]
    page["items"] = [
        {"id": "leaf", "parent_ids": ["middle", "middle"]},
        {"id": "candidate-0", "parent_ids": []},
        {"id": "middle", "parent_ids": ["candidate-0"]},
        {"id": "candidate-1", "parent_ids": ["candidate-0"]},
        {"id": "candidate-2", "parent_ids": ["candidate-0", "missing"]},
    ]
    page["total"] = 5
    tags = Tags()
    tags.feed(render(value))
    edges = [attrs for _, attrs in tags.tags if "data-parent" in attrs]
    assert {(edge["data-parent"], edge["data-child"]) for edge in edges} == {
        ("middle", "leaf"),
        ("candidate-0", "middle"),
        ("candidate-0", "candidate-1"),
        ("candidate-0", "candidate-2"),
    }
    assert len(edges) == 4  # Duplicate supplied parent reference is not a second edge.
    recent = next(edge for edge in edges if edge["data-child"] == "leaf")
    old = next(edge for edge in edges if edge["data-child"] == "middle")
    assert recent["data-generation-age"] == "0" and old["data-generation-age"] == "1"
    assert float(recent["stroke-opacity"] or "") > float(old["stroke-opacity"] or "")
    selected = next(edge for edge in edges if edge["data-child"] == "candidate-1")
    assert selected["stroke-opacity"] == "0.95"
    # Direction is the layout itself (parent left, child right): no detached arrowheads,
    # and every connector is an orthogonal elbow drawn at a constant stroke width.
    assert all("marker-end" not in edge for edge in edges)
    assert all(re.fullmatch(r"M [\d.]+ [\d.]+( [HV] [\d.]+)+", edge["d"] or "") for edge in edges)
    assert all(edge["vector-effect"] == "non-scaling-stroke" for edge in edges)
    assert selected["stroke-width"] == "2.5"


def test_hill_climb_discloses_untimed_nonmatching_and_empty_runs() -> None:
    value = evidence()
    value["recent_evaluations"][0]["commit_event"] = None
    value["recent_evaluations"][1]["comparison_digest"] = "different"
    html = render(value)
    assert (
        "1 plotted. Excluded: 0 ineligible, 1 other cohort/metric, 1 missing/invalid timing" in html
    )
    value["recent_evaluations"] = []
    value["evaluation_window"]["complete"] = False
    html = render(value)
    assert "No eligible timed observations in the selected cohort" in html
    assert "INCOMPLETE: 0/3 receipts captured" in html


def press_evidence() -> dict[str, Any]:
    """Evidence with operators, per-case results, latency, diffs and search memory."""
    value = evidence()
    value["campaign_state"] = "completed"
    cases = {
        "candidate-0": {"test_a": 1.0, "test_b": 0.0, "test_c": 0.0, "test_d": 1.0},
        "candidate-1": {"test_a": 1.0, "test_b": 1.0, "test_c": 1.0, "test_d": 1.0},
        "candidate-2": {"test_a": 1.0, "test_b": 1.0, "test_c": 0.0, "test_d": 1.0},
    }
    latency = {"candidate-0": 9.978, "candidate-1": 0.9827, "candidate-2": 4.8165}
    for observation in value["recent_evaluations"]:
        cid = observation["data"]["candidate_id"]
        passed = sum(cases[cid].values()) / len(cases[cid])
        observation["data"].update(
            status="ok",
            summary=f"Passed {int(passed * 4)}/4 correctness tests (median {latency[cid]} ms).",
            case_scores=cases[cid],
            median_ms=latency[cid],
            pass_rate=passed,
            failing_tests=[name for name, score in cases[cid].items() if not score],
            elapsed_seconds=0.15,
            metrics={
                "loss": observation["primary_metric"]["value"],
                "elapsed_ms": latency[cid],
                "pass_rate": passed,
            },
        )
    diff = "--- a/app.py\n+++ b/app.py\n@@ -1 +1 @@\n-x = 1\n+x = {}"
    items = value["research"]["candidates"]["items"]
    items[0].update(operator="seed")
    items[1].update(operator="llm-code-diff", diff_preview=diff.format(2))
    items[2].update(
        operator="llm-code-crossover", diff_preview=diff.format(3), diff_omitted_chars=1234
    )
    value["research"]["brain"] = {
        "scratchpad_rounds": 2,
        "result_count": 3,
        "scratchpad": {
            "confirmed_insights": [
                "Candidate candidate-1 is the current best and candidate-2 is statistically eq...",
                "Indexed lookup is 10x faster than the baseline scan.",
            ],
            "working_hypotheses": ["Tag normalization dominates the remaining time."],
            "next_directions": ["Start from candidate-1 and cache the index."],
            "dead_ends": ["Partial fixes cap the score."],
            "killed_hypotheses": [],
            "pivot_directives": [],
            "prior_kb_notes": [],
        },
        "program": {
            "active_version": 0,
            "best_version": 0,
            "best_hit_rate": 2 / 3,
            "history": [
                {"version": 0, "hit_rate": 2 / 3, "rationale": "initial", "content": "# v0"},
                {"version": 1, "hit_rate": 1 / 3, "rationale": "anchors", "content": "# v1"},
            ],
        },
        "operators": [{"name": "llm-code-diff", "hits": 1, "trials": 2}],
    }
    return value


def records(html: str) -> dict[str, dict[str, Any]]:
    """Candidate registry records, in the order the drawer steps through them."""
    found = re.findall(r"<i data-record='([^']*)' data-json='([^']*)'></i>", html)
    return {unescape(cid): json.loads(unescape(payload)) for cid, payload in found}


def panel(html: str, name: str) -> str:
    """One view's markup, without the following views, the registry or the script."""
    rest = html.split(f"data-panel={name}", 1)[1]
    return re.split(r"<section data-panel=|<div class='op-sr-only graph-selection'", rest)[0]


def test_press_composition_type_scale_and_colour_restraint() -> None:
    html = render(press_evidence())
    body = html.split("</style>", 1)[1]
    overview = panel(html, "overview")
    # A real display title, then an unboxed four-cell hero strip under an ink rule.
    assert "<div class=wb-page-title>" in overview and "<h1>synthetic-run</h1>" in overview
    hero = overview.split("<div class=wb-hero-grid>", 1)[1].split("<div class=wb-overview-grid>")[0]
    assert hero.count("<div class=wb-stat>") + hero.count("<div class='wb-stat wb-stat-pick'>") == 4
    assert [label for label in re.findall(r"<span class=wb-stat-label>([^<]+)</span>", hero)] == [
        "Best loss",
        "Trials",
        "Elapsed",
        "Best observed candidate",
    ]
    # Progress and run health are one cell: the trial fraction is printed exactly once.
    assert hero.count("3/3") == 1 and "3 of 3 candidates scored" in hero
    # One primary call to action in the whole report; everything else is quiet.
    assert body.count("data-tone=primary") == 1
    assert "data-tone=primary data-select-candidate='candidate-1'>Inspect diff →" in hero
    # Only the leaderboard is a raised surface in the page; drawers carry the other shadow.
    assert body.count("is-raised") == 1
    assert "<section class='wb-panel is-raised op-ranks wb-ranks'>" in overview
    css = overprint.WORKBENCH_STYLE
    # Four equal hero cells so best, trials, elapsed and selection share one rhythm.
    assert "grid-template-columns: repeat(4, minmax(0, 1fr));" in css
    assert "--wb-display: clamp(28px, 3vw, 40px);" in css
    assert "--wb-numeral: clamp(30px, 3vw, 44px);" in css
    assert "font: 500 var(--wb-display)/1.05 var(--op-sans);" in css
    assert "font: 510 var(--wb-numeral)/1 var(--op-sans);" in css
    assert "font: 580 16px/1.3 var(--op-sans);" in css
    assert "--wb-edge-print: color-mix(in srgb, var(--op-ink) 18%, transparent);" in css
    assert css.count("box-shadow: 4px 4px 0 var(--wb-edge-print);") == 1
    assert css.count("box-shadow: -7px 7px 0 var(--wb-edge-print);") == 1
    # Four type steps only: 12px mono meta, 13px body, 16px heads, and the two display sizes.
    sizes = {
        float(size)
        for declaration in re.findall(r"font(?:-size)?:\s*([^;{}]+)", css)
        for size in re.findall(r"(?<![\w.-])(\d+(?:\.\d+)?)px", declaration)
    }
    assert sizes == {12.0, 13.0, 16.0}
    assert not re.search(r"font-size=|<text\b", body)  # No scaled SVG type anywhere.
    # Scores print in ink; the accent is left for interaction, selection and key markers.
    leader = css.split(".leader-score {", 1)[1].split("}", 1)[0]
    assert "color: var(--op-ink);" in leader and "--op-action" not in leader
    numeral = css.split(".wb-stat-value {", 1)[1].split("}", 1)[0]
    assert "color: var(--op-ink);" in numeral


def test_progress_chart_is_native_plot_with_html_ticks_and_direct_labels() -> None:
    value = press_evidence()
    html = render(value)
    overview = panel(html, "overview")
    figure = overview.split("<figure class='op-chart wb-chart score time-plot'", 1)[1]
    # A plotted chart carries its playback timeline: direction and the right-edge elapsed time.
    assert figure.startswith(" data-playback data-direction=minimize data-xmax-seconds=")
    chart = figure.split(">", 1)[1].split("</figure>", 1)[0]
    assert "data-playback-play" in chart and "data-playback-range" in chart
    ats = [float(at) for at in re.findall(r'data-at="([0-9.]+)"', chart)]
    assert ats and ats == sorted(ats) and ats[-1] <= 1.0
    assert "<div class='op-plot wb-plot'>" in chart
    assert 'preserveAspectRatio="none"' in chart and 'viewBox="0 0 1000 400"' in chart
    assert "--plot-height: clamp(180px, 22vw, 280px);" in overprint.WORKBENCH_STYLE
    # Axis text is real HTML type positioned by percentage, never scaled SVG text.
    y_ticks = re.findall(r"<span style='top:([0-9.]+)%'>([^<]+)</span>", chart)
    assert [label for _, label in y_ticks] == ["1.5", "2", "2.5", "3", "3.5", "4", "4.5"]
    x_ticks = re.findall(r"<span style='left:([0-9.]+)%'[^>]*>([^<]+)</span>", chart)
    assert [label for _, label in x_ticks] == ["0:00", "2:00", "4:00", "6:00", "8:00"]
    assert [float(at) for at, _ in x_ticks] == [0, 25, 50, 75, 100]
    # Dots are zero-length round strokes, so they stay circular however the plot stretches.
    tags = Tags()
    tags.feed(chart)
    dots = [attrs for tag, attrs in tags.tags if tag == "g" and "data-observation" in attrs]
    assert [dot["data-detail-candidate"] for dot in dots] == [
        "candidate-0",
        "candidate-1",
        "candidate-2",
    ]
    assert [dot["data-ink"] for dot in dots] == ["yellow", "blue", "orange"]
    marks = [attrs for tag, attrs in tags.tags if tag == "path" and "data-dot" in attrs]
    assert [mark["data-dot"] for mark in marks] == ["hit", "halo", "mark"] * 3
    assert all(re.fullmatch(r"M [\d.]+ [\d.]+ h 0", mark["d"] or "") for mark in marks)
    strokes = [attrs for tag, attrs in tags.tags if tag in {"path", "line"}]
    assert all(stroke["vector-effect"] == "non-scaling-stroke" for stroke in strokes)
    assert "stroke-width: 24; pointer-events: stroke;" in overprint.WORKBENCH_STYLE
    # Direct labels and a key in the head replace a legend the reader has to decode.
    assert "data-label=best" in chart and ">best 2</span>" in chart
    assert "data-label=baseline" in chart and ">baseline 4</span>" in chart
    key = overview.split("<div class='chart-key wb-chart-key'>", 1)[1].split("</div>", 1)[0]
    assert "<span data-key=best>Best observed</span><span data-key=baseline>Baseline</span>" in key
    assert "data-key=selection" not in key


def selection(score: float | None, hour: int, sequence: int) -> dict[str, Any]:
    return {
        "comparison_digest": "synthetic-cohort",
        "trial_id": f"trial-{sequence}",
        "recorded_at": f"2026-01-01T0{hour}:30:00.000Z",
        "event_sequence": sequence,
        "score": score,
        "replicates": 1,
    }


def test_selection_trace_is_drawn_only_when_it_diverges_from_best_observed() -> None:
    value = press_evidence()
    # Selections that trail the receipts they select are the same evidence, drawn once.
    value["selection_history"] = [selection(4.0, 2, 10), selection(2.0, 3, 11)]
    html = render(value)
    assert 'data-series="recorded-selection"' not in html
    assert "<span data-key=selection>" not in html
    assert "no separate selection trace is drawn" in html
    # A selection that scored something the best-observed line never reached is a second series.
    value["selection_history"] = [selection(4.0, 2, 10), selection(3.0, 3, 11)]
    html = render(value)
    assert html.count('data-series="recorded-selection"') == 1
    assert "<span data-key=selection>Recorded selection</span>" in html
    assert "Dotted line: recorded selection score at each selection event." in html
    # So is a selection whose score was not recorded.
    value["selection_history"] = [selection(4.0, 2, 10), selection(None, 3, 11)]
    assert 'data-series="recorded-selection"' in render(value)


def test_leaderboard_is_ranked_with_zero_based_tracks_and_real_test_strips() -> None:
    html = render(press_evidence())
    board = html.split(">Leaderboard</h2>", 1)[1].split("</section>", 1)[0]
    rows = board.split("<li class='wb-rank-row")[1:]
    assert len(rows) == 3
    # Clean 1..n rank numerals in score order, with one badge on the leader.
    assert re.findall(r"<span class=wb-rank-num>([^<]+)</span>", board) == ["1", "2", "3"]
    assert re.findall(r"data-select-candidate='([^']+)'", board) == [
        "candidate-1",
        "candidate-2",
        "candidate-0",
    ]
    assert board.count("op-badge wb-winner") == 1 and "wb-winner'>best</span>" in rows[0]
    assert "★" not in html
    # Tracks start at zero, so bar length is the real score against the baseline tick.
    assert re.findall(r"<b style='margin-left:([0-9.]+)%;width:([0-9.]+)%'>", board) == [
        ("0.00", "50.00"),
        ("0.00", "75.00"),
        ("0.00", "100.00"),
    ]
    assert board.count("<i style='left:100.00%' title='baseline 4'></i>") == 3
    # One square per evaluator case, filled for a pass and hollow for a failure.
    strips = [re.findall(r"<i data-pass=(true|false)></i>", row) for row in rows]
    assert strips == [
        ["true", "true", "true", "true"],
        ["true", "true", "false", "true"],
        ["true", "false", "false", "true"],
    ]
    assert "3/4 tests passed; failing: test_c" in rows[1]
    # Median latency, the gap to the leader and the elapsed offset sit in one mono line.
    assert "<small>0.98 ms · best · t+2:00:00</small>" in rows[0]
    assert "<small>4.82 ms · +1 vs best · t+3:00:00</small>" in rows[1]
    assert "<small>9.98 ms · +2 vs best · t+1:00:00</small>" in rows[2]
    assert "<strong><span class='leader-score number'>2</span></strong>" in rows[0]
    # Operator spot inks are the same square in every view of the report.
    assert _operator_inks(["seed", "llm-code-diff", "llm-code-crossover"]) == {
        "llm-code-crossover": "orange",
        "llm-code-diff": "blue",
        "seed": "yellow",
    }
    assert _operator_inks(["zeta", "alpha"]) == _operator_inks(["alpha", "zeta"])
    assert len(set(_operator_inks([f"operator-{index}" for index in range(5)]).values())) == 5
    for cid, ink in (("candidate-1", "blue"), ("candidate-2", "orange"), ("candidate-0", "yellow")):
        row = next(row for row in rows if f"data-select-candidate='{cid}'" in row)
        assert f"<i class=wb-ink data-ink={ink} " in row
        lineage = panel(html, "lineage")
        node = lineage.split(f"data-candidate='{cid}'", 1)[1].split("</button>", 1)[0]
        assert f"<span class=wb-ink data-ink={ink}></span>" in node
        assert records(html)[cid]["ink"] == ink
    brain = panel(html, "brain")
    assert "<i class=wb-ink data-ink=blue></i><span class=wb-op-name>llm-code-diff</span>" in brain


def test_candidate_drawer_records_navigation_and_parent_links() -> None:
    html = render(press_evidence())
    registry = records(html)
    # Records are held in leaderboard order: that is the order J and K step through.
    assert list(registry) == ["candidate-1", "candidate-2", "candidate-0"]
    best = registry["candidate-1"]
    assert best["title"] == "candidate-1 · 2 · -2 vs parent"
    assert best["id"] == "candidate-1" and best["primary"] == "candidate-0"
    assert best["parents"] == [{"id": "candidate-0", "short": "candidate-0"}]
    assert registry["candidate-0"]["title"] == "candidate-0 · 4"
    assert "root" in registry["candidate-0"]["chips"]
    assert "parent not captured" not in registry["candidate-2"]["chips"]
    # Humanized labels, one number format, and a signed change against the parent.
    assert [(row["label"], row["text"], row["delta"], row["tone"]) for row in best["metrics"]] == [
        ("Loss", "2 ratio", "-2 vs parent", "good"),
        ("Median latency", "0.98 ms", "-90.2% vs parent", "good"),
        ("Pass rate", "100% (4/4)", "+50.0 pts vs parent", "good"),
    ]
    worse = registry["candidate-2"]["metrics"]
    assert worse[0]["delta"] == "-1 vs parent" and worse[1]["delta"] == "-51.7% vs parent"
    assert best["tests"] == {
        "passed": 4,
        "total": 4,
        "cases": [["test_a", True], ["test_b", True], ["test_c", True], ["test_d", True]],
    }
    assert best["diff"].startswith("--- a/app.py") and best["omitted"] == ""
    assert "1,234 more characters" in registry["candidate-2"]["omitted"]
    assert registry["candidate-0"]["nodiff"] == "No diff recorded: candidate-0 is a root candidate."
    # Each diff is embedded once, in the registry, not once per row, dot and node: the
    # registry record and the overview preview. Table rows and compare panes read the record.
    assert html.count("+x = 2") == 2
    drawer = html.split("id=candidate-drawer", 1)[1].split("</dialog>", 1)[0]
    for hook in (
        "data-drawer-title",
        "data-drawer-id",
        "data-copy-id",
        "data-drawer-prev",
        "data-drawer-next",
        "data-drawer-pos",
        "data-drawer-chips",
        "data-drawer-kvs",
        "data-drawer-tests",
        "class='wb-diff is-drawer' data-drawer-diff",
    ):
        assert hook in drawer
    css = overprint.WORKBENCH_STYLE
    assert "width: min(94vw, 36rem);" in css
    drawer_diff = css.split(".wb-drawer-body > .wb-diff.is-drawer {", 1)[1].split("}", 1)[0]
    assert "flex: 1 1 12rem;" in drawer_diff and "max-height: none;" in drawer_diff
    chip = css.split(".op .wb-chip {", 1)[1].split("}", 1)[0]
    assert "border: 1px solid var(--op-rule);" in chip and "currentColor" not in chip
    # J / K step through the registry, parent chips reopen the drawer on the parent.
    assert "if (key !== 'j' && key !== 'k') return;" in _SCRIPT
    assert "stepCandidate(key === 'j' ? 1 : -1);" in _SCRIPT
    assert "event.target.closest('input, select, textarea')" in _SCRIPT
    assert "chip.dataset.selectCandidate = parentRef.id;" in _SCRIPT


def test_trials_view_is_one_sortable_table_over_every_captured_candidate() -> None:
    value = press_evidence()
    value["research"]["candidates"]["items"].append(
        {"id": "pending", "state": "proposed", "parent_ids": ["candidate-1"]}
    )
    html = render(value)
    trials = panel(html, "trials")
    # One table replaces the browser, the compare section and the captured table.
    assert trials.count("data-trials-table") == 1
    for gone in ("Browse trials", "Side-by-side compare", "Captured candidates", "data-browse"):
        assert gone not in trials
    section = trials.split("<section class='wb-panel wb-trials wb-table-panel'", 1)[1]
    assert "data-direction=minimize data-metric='loss' data-reference='candidate-0'" in section
    heads = re.findall(r"<th scope=col class='[^']+'([^>]*)>(?:<button[^>]*>)?([^<]*)<", section)
    # A long metric name ends in an ellipsis; its button says the whole name.
    assert "title='Sort by Loss'>Loss</button>" in section
    assert [label for _, label in heads] == [
        "#",
        "Candidate",
        "Model",
        "Status",
        "Loss",
        "\u0394 parent",
        "\u0394 baseline",
        "Key metrics",
        "t+",
        "Gen \u00b7 parent",
    ]
    # Every column but key metrics sorts; rank is the opening order.
    assert re.findall(r"data-sort=(\w+) title='Sort by [^']+'>", section) == [
        "rank",
        "cand",
        "model",
        "status",
        "score",
        "dp",
        "db",
        "t",
        "gen",
    ]
    assert heads[0][0] == " data-sort-key=rank aria-sort=ascending"
    assert all("aria-sort=none" in attrs for attrs, _ in heads[1:] if attrs)
    assert "aria-sort" not in heads[7][0]
    # Search, status and model filters, an honest scope line, a pager and keyboard help.
    for hook in (
        "type=search data-table-q maxlength=200",
        "<select class=op-input data-table-status><option value=''>All</option></select>",
        "<select class=op-input data-table-model><option value=''>All</option></select>",
        "data-table-scope role=status>Offline capture · 4 captured candidates</p>",
        "data-table-prev",
        "data-table-next",
        "data-table-more hidden>Load more</button>",
        "Space or Shift-click compares",
    ):
        assert hook in section
    # Compare stays hidden until two rows are picked; its panes carry copy buttons.
    compare = section.split("<div class='wb-compare' data-compare-root hidden>", 1)[1]
    compare = compare.split("<div class=wb-table-scroll", 1)[0]
    assert "data-compare-strip" in compare and "data-compare-swap" in compare
    for side in ("a", "b"):
        assert f"data-compare-label-{side}" in compare and f"data-compare-diff-{side}" in compare
        assert f"data-copy-compare={side} hidden" in compare
    assert "<tbody data-table-body></tbody>" in section
    # Rows come from the registry, which carries every table column for every candidate.
    registry = records(html)
    assert list(registry) == ["candidate-1", "candidate-2", "candidate-0", "pending"]
    columns = {
        cid: (
            rec["rank"],
            rec["sv"],
            rec["dp"],
            rec["base"],
            rec["elapsed"],
            rec["badge"],
            rec["receipt"]["trial_id"],
        )
        for cid, rec in registry.items()
    }
    assert columns == {
        "candidate-1": (
            1,
            2.0,
            -2.0,
            {"text": "-2 (-50.0%)", "tone": "good", "v": -2.0},
            "t+2:00:00",
            "best",
            "trial-1",
        ),
        "candidate-2": (
            2,
            3.0,
            -1.0,
            {"text": "-1 (-25.0%)", "tone": "good", "v": -1.0},
            "t+3:00:00",
            "",
            "trial-2",
        ),
        "candidate-0": (
            3,
            4.0,
            None,
            {"text": "baseline", "tone": "neutral", "v": 0.0},
            "t+1:00:00",
            "",
            "trial-0",
        ),
        "pending": (
            None,
            None,
            None,
            {"text": "\u2014", "tone": "neutral", "v": None},
            "",
            "",
            None,
        ),
    }
    assert (
        registry["pending"]["state"] == "proposed" and registry["pending"]["status"] == "unscored"
    )
    # The table fills the view: its head and first two columns stick while the body scrolls.
    css = overprint.WORKBENCH_STYLE
    head = css.split(".op .wb-trials-table thead th {", 1)[1].split("}", 1)[0]
    assert "position: sticky;" in head and "top: 0;" in head
    assert ".op .wb-trials-table :is(th, td):nth-child(1) { position: sticky; left: 0;" in css
    second = css.split(".op .wb-trials-table :is(th, td):nth-child(2) {", 1)[1].split("}", 1)[0]
    assert "left: 64px;" in second and ".wb-col-rank { width: 64px; }" in css
    scroll = css.split(".wb-table-scroll {", 1)[1].split("}", 1)[0]
    assert "overflow: auto;" in scroll
    cell = css.split(".op .wb-trials-table :is(th, td) {", 1)[1].split("}", 1)[0]
    assert "height: 36px;" in cell and "table-layout: fixed;" in css
    assert "grid-template-columns: minmax(0, 1fr) minmax(0, 1fr);" in css
    # Client-side sort, filter and paging offline; the parent's trial pages live.
    for fragment in (
        "const PAGE_ROWS = 25;",
        "t.view = sortRows(t, filtered(t));",
        "parent.postMessage({type: 'swarm-trials-request', id: t.live.pending,",
        "'sort and filters apply to loaded rows'",
        "if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {",
        "if (event.shiftKey) {",
        "if (openCandidate(t.run, rec.id)) drawer.trial = r.live ? r.trial : '';",
    ):
        assert fragment in _SCRIPT
    assert "1 captured candidate has no eligible score and no rank." in html


def test_brain_view_is_ruled_readable_and_links_candidates() -> None:
    html = render(press_evidence())
    brain = panel(html, "brain")
    # The scratchpad leads on the left; program history, dead ends and operators sit beside it.
    assert brain.index("Research scratchpad") < brain.index("Evolved program.md")
    assert brain.index("Evolved program.md") < brain.index("Dead ends, kills &amp; pivots")
    assert brain.index("Dead ends, kills &amp; pivots") < brain.index("Operator hit rates")
    css = overprint.WORKBENCH_STYLE
    assert "grid-template-columns: 1.5fr minmax(320px, 1fr);" in css
    item = css.split(".wb-brain-item {", 1)[1].split("}", 1)[0]
    assert "grid-template-columns: 8px minmax(0, 68ch);" in item
    assert "border-top: var(--wb-hairline);" in item and "background: none;" in item
    kicker = css.split(".wb-section-kicker {", 1)[1].split("}", 1)[0]
    assert "font: 600 13px/1.4 var(--op-sans);" in kicker and "color: var(--op-ink);" in kicker
    # Candidate IDs in prose open the candidate drawer; ordinary words are left alone.
    assert (
        "Start from <button type=button class=wb-cid data-select-candidate='candidate-1' "
        "title='Open candidate candidate-1'>candidate-1</button> and cache the index." in brain
    )
    assert "data-select-candidate='baseline'" not in brain
    # A note clipped upstream ends on a whole word and says so, never mid-word.
    assert "statistically eq" not in brain and "..." not in brain
    assert "is statistically <span class=wb-clipped" in brain and "… clipped at capture" in brain
    assert "Indexed lookup is 10x faster than the baseline scan.</p>" in brain
    # The program tab opens on the version the search is running, with one hit-rate format.
    buttons = re.findall(r"data-prog-ver='(\d)' aria-pressed='(true|false)'[^>]*>([^<]+)<", brain)
    assert buttons == [("0", "true", "v0 · 67% · active · best"), ("1", "false", "v1 · 33%")]
    assert "active v0 · best v0 at 67% hit rate" in brain
    assert "<pre class=op-log data-prog-raw-view hidden># v0</pre>" in brain
    assert "<div class=wb-md data-prog-md-view><h1>v0</h1></div>" in brain
    assert "<span class=number>1/2</span><strong class=number>50%</strong>" in brain


def test_mobile_layout_header_menu_and_dock_rule() -> None:
    html = render(press_evidence())
    css = overprint.WORKBENCH_STYLE
    mobile = css.split("@media (max-width: 760px) {", 1)[1]
    # Secondary actions fold into one overflow menu so the header stays a single row.
    header = html.split("<header class='op-shell-bar wb-header'>", 1)[1].split("</header>", 1)[0]
    assert "<details class=wb-more open><summary class=op-button" in header
    assert header.index("<details class=wb-more") < header.index(overprint.THEME_CONTROL)
    assert header.index(overprint.THEME_CONTROL) < header.index("data-open-audit>Audit</button>")
    assert ".op .wb-more > summary { display: inline-flex; }" in mobile
    assert "const narrow = matchMedia('(max-width: 760px)');" in overprint.SCRIPT
    assert "menu.open = !narrow.matches;" in overprint.SCRIPT
    # Press 2x2 hero, then leaderboard, chart and diff in that order.
    assert ".wb-hero-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }" in mobile
    assert '.wb-overview-grid { grid-template-areas: "ranks" "chart" "diff"; }' in mobile
    assert 'grid-template-areas: "chart ranks" "diff ranks";' in css
    # The active dock tab is a crisp top rule, not a filled or outlined box.
    current = mobile.split(".op .wb-dock button[aria-current] {", 1)[1].split("}", 1)[0]
    assert "border-top: 2px solid var(--op-action);" in current
    assert "background: none;" in current and "border-color: transparent;" in current
    dock = html.split("<nav class='op-dock wb-dock'", 1)[1].split("</nav>", 1)[0]
    assert re.findall(r"data-dock-tab=(\w+)", dock) == ["overview", "trials", "lineage", "brain"]


def test_report_script_keeps_its_security_invariants() -> None:
    html = render(press_evidence())
    for forbidden in (
        "innerHTML",
        "outerHTML",
        "insertAdjacentHTML",
        "document.write",
        "eval(",
        "fetch(",
        "localStorage",
        "sessionStorage",
        "document.cookie",
        "XMLHttpRequest",
    ):
        assert forbidden not in html
    tags = Tags()
    tags.feed(html)
    scripts = [attrs for tag, attrs in tags.tags if tag == "script"]
    assert scripts == [{"type": "application/json", "data-program-history": None}, {}]
    assert json.loads(tags.scripts[0]) == [
        {"version": entry["version"], "rationale": entry["rationale"], "content": entry["content"]}
        for entry in press_evidence()["research"]["brain"]["program"]["history"]
    ]
    assert tags.scripts[1] == _SCRIPT
    expected = base64.b64encode(hashlib.sha256(_SCRIPT.encode()).digest()).decode()
    assert f"script-src 'sha256-{expected}'" in html
    # Captured text reaches the page only as escaped attributes and text nodes.
    attack = "</script><img src=x onerror=alert(1)>"
    value = press_evidence()
    value["research"]["candidates"]["items"][1]["diff_preview"] = attack
    value["research"]["candidates"]["items"][1]["operator"] = attack
    value["recent_evaluations"][1]["data"]["summary"] = attack
    value["research"]["brain"]["scratchpad"]["confirmed_insights"] = [attack]
    tags = Tags()
    hostile = render(value)
    tags.feed(hostile)
    assert [attrs for tag, attrs in tags.tags if tag == "script"] == scripts
    assert tags.scripts[1] == _SCRIPT
    assert not any(tag in {"img", "iframe", "link", "object"} for tag, _ in tags.tags)
    assert not any(key.startswith("on") for _, attrs in tags.tags for key in attrs)
    assert records(hostile)["candidate-1"]["diff"] == attack


@pytest.mark.parametrize("tab", ["overview", "trials", "lineage", "brain"])
def test_initial_tab_is_server_rendered_and_initializes_layout(tab: str) -> None:
    html = render_report_html(
        [evidence()],
        comparison_digest="synthetic-cohort",
        metric=METRIC,
        initial_tab=tab,
        embedded=True,
    )
    tags = Tags()
    tags.feed(html)
    for _, attrs in tags.tags:
        if "data-panel" in attrs:
            assert ("hidden" not in attrs) is (attrs["data-panel"] == tab)
        if "data-tab" in attrs:
            active = attrs["data-tab"] == tab
            assert attrs["aria-selected"] == str(active).lower()
            assert attrs["tabindex"] == ("0" if active else "-1")
        if "data-dock-tab" in attrs:
            assert ("aria-current" in attrs) is (attrs["data-dock-tab"] == tab)
    assert (
        "activateTab(document.querySelector('[role=tab][aria-selected=true]').dataset.tab)" in html
    )
    assert "data-full-evidence hidden>Full evidence</button>" in html
    assert "{type: 'swarm-evidence', candidate_id: drawer.cid}" in html
    # A live table row opens its own trial's attempts, feedback and logs.
    assert "{type: 'swarm-trial-evidence', trial_id: drawer.trial}" in html
    # Focusing lineage on a candidate lives in the drawer, not on every row.
    assert "data-focus-lineage hidden>Focus lineage</button>" in html
    assert "parent.postMessage({type: 'swarm-focus', id: drawer.cid}, '*')" in html


def test_initial_tab_rejects_invalid_names() -> None:
    with pytest.raises(ValueError, match="Initial tab"):
        render_report_html(
            [evidence()],
            comparison_digest="synthetic-cohort",
            metric=METRIC,
            initial_tab="<script>",
        )


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("direction", ["minimize", "maximize"])
def test_candidate_details_bind_one_best_receipt_in_selected_cohort(
    reverse: bool,
    direction: str,
) -> None:
    value = evidence()
    rows = []
    for index, (score, cohort, status, summary) in enumerate(
        [
            (2, "synthetic-cohort", "ok", "best receipt"),
            (3, "synthetic-cohort", "ok", "another seed"),
            (0, "other-cohort", "ok", "unrelated fidelity"),
            (2, "synthetic-cohort", "ok", "tied later seed"),
            (0, "synthetic-cohort", "failed", "later failure"),
        ]
    ):
        row = deepcopy(value["recent_evaluations"][0])
        row.update(id=f"measure-{index}", eligible=status == "ok", comparison_digest=cohort)
        row["primary_metric"].update(
            value=score if direction == "minimize" else -score,
            direction=direction,
        )
        row["commit_event"].update(
            sequence=index + 1,
            recorded_at=f"2026-01-01T0{index + 1}:00:00.000Z",
        )
        row["data"].update(
            candidate_id="candidate-0",
            trial_id=f"trial-{index}",
            observed_seed=index,
            status=status,
            summary=summary,
            median_ms=10 + index,
            elapsed_seconds=20 + index,
            metrics={"diagnostic": 100 + index},
            case_scores={"check": 1.0 if index == 0 else 0.0},
        )
        rows.append(row)
    value["evaluation_count"] = len(rows)
    value["recent_evaluations"] = list(reversed(rows)) if reverse else rows
    metric = METRIC.model_copy(update={"direction": direction})
    html = render_report_html([value], comparison_digest="synthetic-cohort", metric=metric)
    rec = records(html)["candidate-0"]
    assert rec["score"] == ("2" if direction == "minimize" else "-2")
    assert rec["status"] == "ok"
    assert rec["receipt"]["evaluation_id"] == "measure-0"
    assert rec["receipt"]["seed"] == 0
    assert "best receipt" in rec["summary"]
    assert "measure-4 · failed; not the measurement displayed above" in rec["summary"]
    assert "another seed" not in rec["summary"] and "unrelated fidelity" not in rec["summary"]
    assert "exec 20.00s" in rec["chips"] and "t+1:00:00" in rec["chips"]
    diagnostic = next(m for m in rec["metrics"] if m["label"] == "Diagnostic")
    assert diagnostic["text"] == "100"
    assert rec["tests"]["passed"] == 1
    assert rec["tests"]["cases"] == [["check", True]]


def test_failure_only_and_other_cohort_candidates_have_no_invented_score() -> None:
    value = evidence()
    first, second, third = value["recent_evaluations"]
    first.update(eligible=False)
    first["data"].update(status="failed", summary="failed here", metrics={"diagnostic": 9})
    second.update(comparison_digest="other-cohort")
    recs = records(render(value))
    failed = recs[first["data"]["candidate_id"]]
    assert not failed["score"]
    assert failed["status"] == "failed"
    assert failed["receipt"]["evaluation_id"] == first["id"]
    other = recs[second["data"]["candidate_id"]]
    assert not other["score"]
    assert other["receipt"]["evaluation_id"] is None
    assert other["status"] == "unscored"
    assert other["summary"] == "No captured observation in the selected cohort."


@pytest.mark.parametrize(
    "content",
    [
        "# Title\n\n**bold** and `inline`\n\n- one\n- two\n\n1. first\n2. second"
        "\n\n> quote\n\n```py\nx < 3\n```",
        "</ScRiPt><script>window.__programAttack = true</script><img src=x onerror=alert(1)>",
        "<!--<script>\n</script>\n<&>\u2028\u2029\n",
        "   \r\n# Unicode λ\r\nlast line\r\n",
    ],
)
def test_program_history_is_safe_exact_and_separate_from_buttons(content: str) -> None:
    value = press_evidence()
    history = value["research"]["brain"]["program"]["history"]
    history[0].update(content=content, rationale=content)
    brain = panel(render(value), "brain")
    parsed = Tags()
    parsed.feed(brain)
    assert len(parsed.scripts) == 1
    assert json.loads(parsed.scripts[0])[0]["content"] == content
    assert json.loads(parsed.scripts[0])[0]["rationale"] == content
    assert "<" not in parsed.scripts[0]  # Includes HTML's script double-escape corner case.
    assert not any(tag in {"img", "iframe"} for tag, _ in parsed.tags)
    assert not any(key.startswith("on") for _, attrs in parsed.tags for key in attrs)
    buttons = [attrs for tag, attrs in parsed.tags if tag == "button" and "data-prog-ver" in attrs]
    assert len(buttons) == 2
    assert all(
        "data-prog-content" not in attrs and "data-prog-rationale" not in attrs for attrs in buttons
    )
    assert "data-prog-content]" not in _SCRIPT
    if content.startswith("# Title"):
        for fragment in (
            "<h1>Title</h1>",
            "<strong>bold</strong>",
            "<code>inline</code>",
            "<ul><li>one</li><li>two</li></ul>",
            "<ol><li>first</li>",
            "<blockquote>quote</blockquote>",
            "<pre><code>x &lt; 3</code></pre>",
        ):
            assert fragment in brain


def test_copy_registry_keeps_large_diff_whitespace_and_all_parameters() -> None:
    value = press_evidence()
    diff = " \r\n--- a/file\r\n+++ b/file\r\n" + "+λ<&> \"'\n" * 40_000 + "\n "
    params = {f"parameter-{n}": {"value": [n, "λ<&>\n"]} for n in range(20)}
    value["research"]["candidates"]["items"][1].update(diff_preview=diff, params=params)
    html = render(value)
    rec = records(html)["candidate-1"]
    assert rec["diff"] == diff
    assert json.loads(rec["params"]) == params
    assert len(rec["diff"]) > 200_000
    for attr in (
        "data-copy-diff-cid",
        "data-copy-id",
        "data-copy-drawer-diff",
        "data-copy-drawer-params",
        "data-copy-program",
        "data-copy-compare",
    ):
        assert attr in html
    assert "Copy full unified diff" not in html


@pytest.mark.parametrize(
    "truncated,missing,omitted", [(False, False, 0), (True, False, 0), (True, True, 7)]
)
def test_lineage_summary_never_promises_complete_ancestry(
    truncated: bool, missing: bool, omitted: int
) -> None:
    value = evidence()
    candidates = value["research"]["candidates"]
    candidates.update(total=3 + omitted, complete=not omitted)
    candidates["items"][2].update(
        parent_ids=["missing-parent"] if missing else ["candidate-0"],
        parent_ids_complete=not truncated,
    )
    lineage = panel(render(value), "lineage")
    assert f"3 of {3 + omitted} candidates captured" in lineage
    assert "all parent links present" not in lineage
    assert "not a full ancestry claim" in lineage
    assert f"{int(truncated)} truncated parent lists" in lineage
    assert f"{int(missing)} uncaptured parent edges" in lineage
    parsed = Tags()
    parsed.feed(lineage)
    details = [
        attrs
        for tag, attrs in parsed.tags
        if tag == "details" and "wb-lineage-details" in (attrs.get("class") or "")
    ]
    assert len(details) == 1 and "open" not in details[0]


def test_live_refresh_bridge_accepts_only_the_parent_and_moves_ids_and_offsets() -> None:
    bridge = _SCRIPT.split("// Live refresh bridge.", 1)[1]
    assert "if (parent === window || event.source !== parent) return;" in bridge
    for message in ("swarm-state-request", "swarm-restore", "swarm-reveal"):
        assert f"data?.type === '{message}'" in bridge
    # The reader's place and the rendered ids cross the bridge; nothing reaches storage or HTTP.
    for forbidden in ("fetch(", "Storage", "innerHTML", "document.cookie"):
        assert forbidden not in bridge
    # The trials table's search, filters, sort, page, selection and scroll cross the swap.
    assert (
        "table: table ? {...tablePublic(table), page: table.page, top: table.scroll.scrollTop,"
        in bridge
    )
    assert "applyTable(table, state.table);" in bridge
    # Paged table rows are counted from the table's rows, not from what one page shows.
    assert "rows: ['tr[data-select-candidate]'" not in bridge
    assert "for (const r of t.captured) {" in bridge
    assert "if (!knownTrials.has(r.key)) { arrivedRows.add(r.key); count++; }" in bridge
    # Arrivals play once after reveal, and never for reduced-motion readers.
    assert "{once: true}" in _SCRIPT and "classList.remove('wb-arrive')" in _SCRIPT
    css = overprint.WORKBENCH_STYLE
    assert ".wb-arrive { animation: wb-arrive-row 600ms ease-out 1; }" in css
    reduced = css.split("@media (prefers-reduced-motion: reduce) {", 1)[1].split("}", 1)[0]
    assert "animation: none" in reduced
    assert ".wb-shell-frame[data-preload] { opacity: 0; pointer-events: none; }" in css


def test_operator_labels_collapse_to_one_ink_and_key_entry_per_model() -> None:
    diff = "llm-code-diff@openai:gpt-5.5"
    crossover = "llm-code-crossover@openai:gpt-5.5"
    tiered = "llm-code-diff@openai:gpt-5.5·high·priority"
    assert _operator_label(diff) == _operator_label(crossover) == "openai:gpt-5.5"
    assert _operator_label(tiered) == "openai:gpt-5.5·high·priority"
    assert _operator_label("seed") == "seed"
    assert _operator_label("llm-code-diff@") == "llm-code-diff@"
    inks = _operator_inks([diff, crossover, tiered, "seed"])
    assert inks[diff] == inks[crossover] != inks[tiered]
    assert inks["seed"] == "yellow"
    key = _operator_key([diff, crossover, "seed"], inks)
    assert key.count("<span title=") == 2
    assert f"<span title='{crossover}, {diff}'>" in key
    assert key.count(">openai:gpt-5.5</span>") == 1 and ">seed</span>" in key


def test_many_test_cases_use_a_compact_meter_that_never_crowds_the_name() -> None:
    from research_swarm.swarm.report.view import _TEST_SQUARES_MAX, _Cand, _tests_strip

    few = _Cand(cid="few", short="few", cases=[("a", True), ("b", False), ("c", True)])
    strip = _tests_strip(few)
    assert re.findall(r"<i data-pass=(true|false)></i>", strip) == ["true", "false", "true"]
    assert "is-compact" not in strip

    many_cases = [(f"case_{i}", i % 4 == 0) for i in range(32)]
    many = _Cand(cid="many", short="cordial-acacia-caravan", cases=many_cases)
    strip = _tests_strip(many)
    assert _TEST_SQUARES_MAX < 32
    assert "wb-tests is-compact" in strip and "data-pass" not in strip
    assert "<i style='width:25.0%'></i>" in strip and ">8/32</span>" in strip
    assert "8/32 tests passed; failing: case_1" in strip
    css = overprint.WORKBENCH_STYLE
    name_rule = css.split(".wb-rank-name {", 1)[1].split("}", 1)[0]
    assert "text-overflow: ellipsis;" in name_rule and "white-space: nowrap;" in name_rule
    assert "width: 64px;" in css.split(".wb-tests-meter {", 1)[1].split("}", 1)[0]
