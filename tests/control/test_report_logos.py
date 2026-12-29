"""Tests for inline Overprint LLM provider logos across static HTML and live JS."""

from __future__ import annotations

import base64
import hashlib
import json
import re
import shutil
import subprocess
from copy import deepcopy
from html import unescape
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from research_swarm.api.campaign import campaign_app
from research_swarm.api.campaign_ui import campaign_shell
from research_swarm.swarm.interfaces import Candidate, Result, Trial
from research_swarm.swarm.report import CampaignReader, overprint
from research_swarm.swarm.report.logos import (
    BRAND_LABELS,
    BRAND_SHAPES,
    NON_LLM_OPERATORS,
    js_logo_helpers,
    render_llm_marks_html,
    resolve_llm_brands,
)
from research_swarm.swarm.report.view import _SCRIPT
from research_swarm.swarm.store import SQLiteStore
from tests.control.test_report_view import Tags, panel, press_evidence, records, render
from tests.swarm.test_store import spec

BRAND_CASES: list[tuple[str, tuple[str, ...], str]] = [
    ("llm-code-diff@openai:gpt-5.4-mini", ("openai",), "OpenAI"),
    ("llm-code-diff@codex-cli", ("openai",), "OpenAI"),
    ("llm-code-diff@codex-cli:o4-mini", ("openai",), "OpenAI"),
    ("llm-code-diff@gpt-5.4-mini", ("openai",), "OpenAI"),
    ("llm-code-diff@o1-mini", ("openai",), "OpenAI"),
    ("llm-code-diff@o3", ("openai",), "OpenAI"),
    ("llm-code-diff@mistral:mistral-large-latest", ("mistral",), "Mistral"),
    ("llm-code-diff@mistral:codestral-latest", ("mistral",), "Mistral"),
    ("llm-code-diff@mistral:devstral-small", ("mistral",), "Mistral"),
    ("llm-code-diff@mistral:ministral-8b", ("mistral",), "Mistral"),
    ("llm-code-diff@mistral:mixtral-8x22b", ("mistral",), "Mistral"),
    ("llm-code-diff@deepseek:deepseek-flash", ("deepseek",), "DeepSeek"),
    ("llm-code-diff@anthropic:claude-sonnet-4-6", ("anthropic",), "Anthropic"),
    ("llm-code-diff@claude-cli", ("anthropic",), "Anthropic"),
    ("llm-code-diff@claude-cli:sonnet", ("anthropic",), "Anthropic"),
    ("llm-code-diff@gemini:gemini-2.5-pro", ("gemini",), "Gemini"),
    ("llm-code-diff@google:gemini-2.5-flash", ("gemini",), "Gemini"),
    ("llm-code-diff@xai:grok-3", ("xai",), "xAI"),
    ("llm-code-diff@grok-3-mini", ("xai",), "xAI"),
    ("llm-code-diff@ollama:qwen2.5-coder:7b", ("ollama",), "Ollama"),
    ("llm-code-diff@openrouter:meta-llama/llama-3.3-70b", ("openrouter",), "OpenRouter"),
    # Hosted cross-brand models: model family + host API.
    (
        "llm-code-diff@mistral:deepseek-v4-1-flash-1017",
        ("deepseek", "mistral"),
        "DeepSeek via Mistral",
    ),
    (
        "llm-code-diff@mistral:deepseek-v4-1-flash-1017#2",
        ("deepseek", "mistral"),
        "DeepSeek via Mistral",
    ),
    (
        "llm-code-crossover@openrouter:anthropic/claude-sonnet-4-6",
        ("anthropic", "openrouter"),
        "Anthropic via OpenRouter",
    ),
    (
        "llm-text-rewrite@openrouter:openai/gpt-5.4-mini",
        ("openai", "openrouter"),
        "OpenAI via OpenRouter",
    ),
    (
        "llm-text-rewrite@openrouter:google/gemini-2.5-pro",
        ("gemini", "openrouter"),
        "Gemini via OpenRouter",
    ),
    (
        "llm-text-rewrite@openrouter:x-ai/grok-3",
        ("xai", "openrouter"),
        "xAI via OpenRouter",
    ),
    (
        "llm-text-rewrite@ollama:deepseek-r1:14b",
        ("deepseek", "ollama"),
        "DeepSeek via Ollama",
    ),
    # Non-LLM operators and bare/unbranded names emit no LLM logo.
    ("seed", (), ""),
    ("param-mutate", (), ""),
    ("param-random-mutate", (), ""),
    ("crossover", (), ""),
    ("optuna", (), ""),
    ("finite-factorial", (), ""),
    ("new-seed", (), ""),
    ("ensemble-add", (), ""),
    ("seed@openai:gpt-5.4-mini", (), ""),
    ("llm-code-diff", (), ""),
    ("", (), ""),
]


@pytest.mark.parametrize(("operator", "expected_brands", "expected_label"), BRAND_CASES)
def test_resolve_llm_brands_single_hosted_and_non_llm(
    operator: str, expected_brands: tuple[str, ...], expected_label: str
) -> None:
    assert resolve_llm_brands(operator) == (expected_brands, expected_label)
    markup = render_llm_marks_html(operator)
    if not expected_brands:
        assert markup == ""
    else:
        brands_csv = ",".join(expected_brands)
        assert f"data-llm='{brands_csv}'" in markup
        assert f"aria-label='{expected_label}'" in markup
        assert f"title='{expected_label}'" in markup
        assert markup.count("<svg ") == len(expected_brands)
        assert "<text" not in markup and "http" not in markup


def test_all_brand_shapes_are_monochrome_and_text_free() -> None:
    assert set(BRAND_LABELS) == set(BRAND_SHAPES)
    assert {
        "openai",
        "mistral",
        "deepseek",
        "anthropic",
        "gemini",
        "xai",
        "ollama",
        "openrouter",
    } == set(BRAND_SHAPES)
    for brand, shapes in BRAND_SHAPES.items():
        assert shapes
        for attrs in shapes:
            assert "d" in attrs
            assert attrs.get("fill") == "currentColor" or attrs.get("stroke") == "currentColor"
            assert "#168273" not in str(attrs) and "#bbc1bd" not in str(attrs)
        assert brand in render_llm_marks_html(f"llm-code-diff@{brand}:demo")
    for non_llm in (
        "seed",
        "param-mutate",
        "crossover",
        "optuna",
        "finite-factorial",
        "new-seed",
        "ensemble-add",
    ):
        assert non_llm in NON_LLM_OPERATORS


def _heterogeneous_evidence() -> dict[str, Any]:
    value = deepcopy(press_evidence())
    items = value["research"]["candidates"]["items"]
    items[0]["operator"] = "seed"
    items[1]["operator"] = "llm-code-diff@mistral:deepseek-v4-1-flash-1017"
    items[2]["operator"] = "llm-code-diff@openai:gpt-5.4-mini"
    items.append(
        {
            "id": "candidate-3",
            "state": "evaluated",
            "parent_ids": ["candidate-1"],
            "operator": "llm-code-crossover@openrouter:anthropic/claude-sonnet-4-6",
        }
    )
    items.append(
        {
            "id": "candidate-4",
            "state": "evaluated",
            "parent_ids": ["candidate-0"],
            "operator": "optuna",
        }
    )
    value["research"]["candidates"]["total"] = 5
    evals = value["recent_evaluations"]
    extra_3 = deepcopy(evals[2])
    extra_3["id"] = "receipt-3"
    extra_3["data"]["candidate_id"] = "candidate-3"
    extra_3["data"]["trial_id"] = "trial-3"
    extra_3["primary_metric"]["value"] = 2.5
    extra_3["commit_event"]["sequence"] = 4
    extra_3["commit_event"]["at"] = "2026-01-01T04:00:00Z"
    extra_4 = deepcopy(evals[0])
    extra_4["id"] = "receipt-4"
    extra_4["data"]["candidate_id"] = "candidate-4"
    extra_4["data"]["trial_id"] = "trial-4"
    extra_4["primary_metric"]["value"] = 3.5
    extra_4["commit_event"]["sequence"] = 5
    extra_4["commit_event"]["at"] = "2026-01-01T05:00:00Z"
    evals.extend([extra_3, extra_4])
    value["evaluation_count"] = len(evals)
    value["research"]["brain"]["operators"] = [
        {"name": "llm-code-diff@mistral:deepseek-v4-1-flash-1017", "hits": 3, "trials": 4},
        {"name": "llm-code-diff@openai:gpt-5.4-mini", "hits": 2, "trials": 3},
        {
            "name": "llm-code-crossover@openrouter:anthropic/claude-sonnet-4-6",
            "hits": 1,
            "trials": 2,
        },
        {"name": "optuna", "hits": 0, "trials": 2},
    ]
    return value


def test_inline_svg_logos_across_all_overprint_views_and_csp_safety() -> None:
    html = render(_heterogeneous_evidence())

    # Overview: winner hero, ranked leaderboard, and scatter legend.
    overview = panel(html, "overview")
    hero = overview.split("<div class=wb-hero-grid>", 1)[1].split("<div class=wb-overview-grid>")[0]
    assert "data-llm='deepseek,mistral'" in hero
    assert "aria-label='DeepSeek via Mistral'" in hero

    board = overview.split(">Leaderboard</h2>", 1)[1].split("</section>", 1)[0]
    rank_rows = board.split("<li class='wb-rank-row")[1:]
    by_cid = {
        re.search(r"data-select-candidate='([^']+)'", row).group(1): row  # type: ignore[union-attr]
        for row in rank_rows
    }
    assert "data-llm='deepseek,mistral'" in by_cid["candidate-1"]
    assert "data-llm='openai'" in by_cid["candidate-2"]
    assert "data-llm='anthropic,openrouter'" in by_cid["candidate-3"]
    assert "wb-llm-marks" not in by_cid["candidate-0"]
    assert "wb-llm-marks" not in by_cid["candidate-4"]
    # One fixed-width slot per row: one mark, two marks or none, the name starts at one x.
    for row in rank_rows:
        assert row.count("<span class=wb-mark-slot>") == 1
    assert (
        "<span class=wb-mark-slot><span class=wb-llm-marks data-llm='openai'"
        in by_cid["candidate-2"]
    )
    assert (
        "<span class=wb-mark-slot></span><span class=wb-rank-name title='candidate-4'>"
        in by_cid["candidate-4"]
    )
    css = overprint.WORKBENCH_STYLE
    slot = css.split(".wb-mark-slot {", 1)[1].split("}", 1)[0]
    assert "width: 40px;" in slot and "flex: none;" in slot
    lineage_slot = css.split(".op .wb-lineage .op-node .wb-mark-slot {", 1)[1].split("}", 1)[0]
    assert "width: 40px;" in lineage_slot and "display: inline-flex;" in lineage_slot

    scatter_key = overview.split("<div class='chart-key wb-chart-key'>", 1)[1].split("</div>", 1)[0]
    assert "data-llm='deepseek,mistral'" in scatter_key
    assert "data-llm='openai'" in scatter_key
    assert "data-llm='anthropic,openrouter'" in scatter_key
    # Built-in operators keep their fixed ink; model operators show provider:model only.
    assert "data-ink=yellow></i>seed</span>" in scatter_key
    assert "data-ink=green></i>optuna</span>" in scatter_key
    # Legend marks sit in the same slot; a non-LLM entry prints no empty slot.
    assert "</svg></span></span>openai:gpt-5.4-mini</span>" in scatter_key
    assert "<span class=wb-mark-slot><span class=wb-llm-marks" in scatter_key
    assert "title='llm-code-diff@openai:gpt-5.4-mini'" in scatter_key
    assert ">llm-code-diff@" not in scatter_key

    # Trials: one table the script fills from the registry or from live trial pages. Its
    # model cells use the same fixed slot, reserved whenever any loaded row has marks, and
    # live operators outside the capture still get their ink.
    trials = panel(html, "trials")
    assert (
        "<button type=button class=wb-sort data-sort=model title='Sort by Model'>Model</button>"
        in trials
    )
    inks = json.loads(
        unescape(re.search(r"data-trials-table data-inks='([^']*)'", trials)[1])  # type: ignore[index]
    )
    assert inks["llm-code-diff@openai:gpt-5.4-mini"] != inks["seed"]
    assert "t.reserve = t.rows.some(r => r.op && resolveLlmBrands(r.op));" in _SCRIPT
    assert "const slot = llmMarkSlot(r.op, t.reserve);" in _SCRIPT
    assert "op.append(make('span', 'wb-op-label', r.label || '—'));" in _SCRIPT
    reg = records(html)
    assert reg["candidate-3"]["operator"].startswith("llm-code-crossover@openrouter:")

    # Lineage: generation cards, ancestry rail, and legend.
    lineage = panel(html, "lineage")
    for cid, expected in (
        ("candidate-1", "data-llm='deepseek,mistral'"),
        ("candidate-2", "data-llm='openai'"),
        ("candidate-3", "data-llm='anthropic,openrouter'"),
    ):
        node = lineage.split(f"data-candidate='{cid}'", 1)[1].split("</button>", 1)[0]
        assert expected in node
    for non_llm_cid in ("candidate-0", "candidate-4"):
        node = lineage.split(f"data-candidate='{non_llm_cid}'", 1)[1].split("</button>", 1)[0]
        assert "wb-llm-marks" not in node
        # Node names in a column line up: a non-LLM node keeps the empty slot.
        assert "<b><span class=wb-mark-slot></span><span class=wb-node-name>" in node
    lineage_key = lineage.split("<div class='chart-key wb-chart-key'>", 1)[1].split("</div>", 1)[0]
    assert "data-llm='deepseek,mistral'" in lineage_key
    assert "data-llm='anthropic,openrouter'" in lineage_key
    rail = lineage.split("data-rail-list>", 1)[1].split("</ol>", 1)[0]
    assert "data-llm='deepseek,mistral'" in rail

    # Candidate Drawer header & chip hooks + registry operator data.
    drawer = html.split("id=candidate-drawer", 1)[1].split("</dialog>", 1)[0]
    assert "data-drawer-llm" in drawer
    assert "data-drawer-chips" in drawer
    reg = records(html)
    assert reg["candidate-1"]["operator"] == "llm-code-diff@mistral:deepseek-v4-1-flash-1017"
    assert "const headMarks = llmMarks(rec.operator);" in _SCRIPT
    assert "const chipMarks = llmMarks(rec.operator);" in _SCRIPT

    # Brain: operator hit rates table & active models summary.
    brain = panel(html, "brain")
    assert "data-brain-models" in brain
    models_strip = brain.split("data-brain-models>", 1)[1].split("</div>", 1)[0]
    assert "data-llm='deepseek,mistral'" in models_strip
    assert "DeepSeek via Mistral" in models_strip
    assert "data-llm='openai'" in models_strip and "OpenAI" in models_strip
    assert "data-llm='anthropic,openrouter'" in models_strip
    op_rows = brain.split("<div class=wb-op-row>")[1:]
    assert len(op_rows) == 4
    assert "data-llm='deepseek,mistral'" in op_rows[0]
    assert "data-llm='openai'" in op_rows[1]
    assert "data-llm='anthropic,openrouter'" in op_rows[2]
    assert "wb-llm-marks" not in op_rows[3]

    # Strict CSP, zero external image URLs, zero SVG <text>, zero innerHTML.
    body = html.split("</style>", 1)[1]
    assert not re.search(r"font-size=|<text\b", body)
    assert "innerHTML" not in html and "outerHTML" not in html
    tags = Tags()
    tags.feed(html)
    assert not any(tag in {"img", "iframe", "link", "object"} for tag, _ in tags.tags)
    expected_hash = base64.b64encode(hashlib.sha256(_SCRIPT.encode()).digest()).decode()
    assert f"script-src 'sha256-{expected_hash}'" in html


def test_js_logo_resolver_matches_python_and_builds_svg_dom() -> None:
    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")
    cases_json = json.dumps([op for op, _, _ in BRAND_CASES])
    driver = (
        "function make(tag, cls, txt) {\n"
        "  return {tag, className: cls || '', textContent: txt || '', dataset: {}, attrs: {},\n"
        "    children: [], setAttribute(k, v) { this.attrs[k] = String(v); },\n"
        "    append(...nodes) { this.children.push(...nodes); }};\n"
        "}\n"
        "const document = {\n"
        "  createElementNS(ns, tag) {\n"
        "    return {ns, tag, attrs: {}, children: [],\n"
        "      setAttribute(k, v) { this.attrs[k] = String(v); },\n"
        "      append(...nodes) { this.children.push(...nodes); }};\n"
        "  },\n"
        "};\n"
        + js_logo_helpers()
        + f"const cases = {cases_json};\n"
        + "const out = cases.map(op => {\n"
        "  const res = resolveLlmBrands(op);\n"
        "  const dom = llmMarks(op);\n"
        "  const svgs = dom ? dom.children.filter(c => c.tag === 'svg').map(s => s.attrs) : [];\n"
        "  const slot = llmMarkSlot(op, false);\n"
        "  const kept = llmMarkSlot(op, true);\n"
        "  return {op, res, svgs, slot: slot && {cls: slot.className, n: slot.children.length},\n"
        "    kept: {cls: kept.className, n: kept.children.length}};\n"
        "});\n"
        "console.log(JSON.stringify(out));\n"
    )
    proc = subprocess.run(
        [node, "-e", driver], capture_output=True, text=True, check=True, timeout=15
    )
    parsed = json.loads(proc.stdout)
    assert len(parsed) == len(BRAND_CASES)
    for item, (op, expected_brands, expected_label) in zip(parsed, BRAND_CASES, strict=True):
        assert item["op"] == op
        # The slot always holds the marks; only a reserved column keeps an empty one.
        assert item["kept"] == {"cls": "wb-mark-slot", "n": 1 if expected_brands else 0}
        assert item["slot"] == ({"cls": "wb-mark-slot", "n": 1} if expected_brands else None)
        if not expected_brands:
            assert item["res"] is None
            assert item["svgs"] == []
        else:
            assert item["res"] == {"brands": list(expected_brands), "label": expected_label}
            assert [s["data-brand"] for s in item["svgs"]] == list(expected_brands)
            assert all(s["viewBox"] == "0 0 16 16" for s in item["svgs"])


def test_live_campaign_api_and_embedded_view_render_llm_logos(tmp_path: Path) -> None:
    db_path = tmp_path / "live-logos.sqlite"
    store = SQLiteStore(db_path)
    campaign_id = "hetero-live"
    store.create_campaign(spec(campaign_id=campaign_id, max_trials=10))
    candidates = [
        Candidate(candidate_id="cand-seed", params={"x": 0}, operator="seed"),
        Candidate(
            candidate_id="cand-hosted",
            params={"x": 1},
            parents=("cand-seed",),
            operator="llm-code-diff@mistral:deepseek-v4-1-flash-1017",
        ),
        Candidate(
            candidate_id="cand-openai",
            params={"x": 2},
            parents=("cand-seed",),
            operator="llm-code-diff@openai:gpt-5.4-mini",
        ),
    ]
    for idx, cand in enumerate(candidates):
        trial = Trial(
            trial_id=f"trial-{idx}",
            campaign_id=campaign_id,
            candidate=cand,
            seed=idx,
            fidelity=1.0,
        )
        store.submit(trial)
        claim = store.claim(campaign_id, "worker-1")
        assert claim is not None
        assert store.report(
            Result(attempt=claim, status="ok", metrics={"loss": 3.0 - idx}),
        )
    reader = CampaignReader(db_path)
    with TestClient(campaign_app(reader, "live-token")) as http:
        shell = http.get("/")
        assert shell.status_code == 200
        assert shell.text == campaign_shell()
        http.headers["Authorization"] = "Bearer live-token"
        page = http.get(f"/v1/campaigns/{campaign_id}/trials?limit=25").json()
        ops = [row["candidate"]["operator"] for row in page["trials"]]
        assert ops == [
            "seed",
            "llm-code-diff@mistral:deepseek-v4-1-flash-1017",
            "llm-code-diff@openai:gpt-5.4-mini",
        ]
        view = http.get(f"/v1/campaigns/{campaign_id}/view?embed=true")
        assert view.status_code == 200
        assert "data-llm='deepseek,mistral'" in view.text
        assert "data-llm='openai'" in view.text
        assert "aria-label='DeepSeek via Mistral'" in view.text
        assert "data-trials-table" in view.text
        assert "data-sort=model title='Sort by Model'>Model</button>" in view.text
