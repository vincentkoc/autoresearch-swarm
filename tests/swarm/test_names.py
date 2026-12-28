"""Tests for three-word candidate IDs, legacy hex aliases, operators, and report display."""

from __future__ import annotations

import asyncio
import hashlib
import json
import random
import re
from html import unescape
from itertools import count
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID

import pytest
from fastapi.testclient import TestClient

from research_swarm.api.campaign import campaign_app
from research_swarm.swarm.cli_patch import candidate_diff
from research_swarm.swarm.cli_status import campaign_status, render_status
from research_swarm.swarm.interfaces import CampaignSpec, Candidate, Result
from research_swarm.swarm.loop import SeedProposer, _trial
from research_swarm.swarm.names import (
    ADJECTIVES,
    MATERIALS_OR_NATURE,
    NOUNS,
    AmbiguousCandidateAlias,
    candidate_aliases,
    display_candidate_id,
    generate_candidate_id,
    hex_to_three_words,
    is_three_word_id,
    legacy_hex_prefix,
    resolve_candidate_id,
)
from research_swarm.swarm.operators.factorial import FiniteMutation
from research_swarm.swarm.operators.optuna import OptunaSampler
from research_swarm.swarm.operators.params import ParamMutation, Range, child
from research_swarm.swarm.report import CampaignReader, _read
from research_swarm.swarm.report.view import _Cand, _candidate_links, _prose, render_report_html
from research_swarm.swarm.store import SQLiteStore
from tests.control.test_report_plot import METRIC, snapshot
from tests.swarm.test_cli_ux import _cli


def test_wordlists_are_256_each_disjoint_and_clean_ascii() -> None:
    assert len(ADJECTIVES) == 256
    assert len(MATERIALS_OR_NATURE) == 256
    assert len(NOUNS) == 256

    combined = [*ADJECTIVES, *MATERIALS_OR_NATURE, *NOUNS]
    assert len(set(combined)) == 768

    for word in combined:
        assert re.fullmatch(r"[a-z]{4,8}", word), f"unexpected word format: {word!r}"
        assert word.isascii()


def test_generate_candidate_id_uniqueness_and_vocab_membership(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    adj_set = set(ADJECTIVES)
    mat_set = set(MATERIALS_OR_NATURE)
    noun_set = set(NOUNS)

    # Exercise every index deterministically instead of making a flaky birthday assertion.
    draws = iter(index for index in range(256) for _ in range(3))
    bounds: list[int] = []

    def draw(bound: int) -> int:
        bounds.append(bound)
        return next(draws)

    monkeypatch.setattr("research_swarm.swarm.names.secrets.randbelow", draw)
    generated = [generate_candidate_id() for _ in range(256)]
    assert len(set(generated)) == 256
    assert bounds == [256] * (256 * 3)
    for slug in generated:
        assert is_three_word_id(slug)
        first, second, third = slug.split("-")
        assert first in adj_set
        assert second in mat_set
        assert third in noun_set


def test_generate_candidate_id_avoid_retries_and_numeric_suffix_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    base = f"{ADJECTIVES[0]}-{MATERIALS_OR_NATURE[0]}-{NOUNS[0]}"
    second_choice = f"{ADJECTIVES[1]}-{MATERIALS_OR_NATURE[1]}-{NOUNS[1]}"

    # First draw collides; retry succeeds cleanly without a suffix.
    draws = iter([0, 0, 0, 1, 1, 1])
    monkeypatch.setattr("research_swarm.swarm.names.secrets.randbelow", lambda _: next(draws))
    assert generate_candidate_id(avoid={base}) == second_choice

    # When all 32 retries still collide, appends the first unused numeric suffix (-2, -3, ...).
    calls = 0

    def stuck(_: int) -> int:
        nonlocal calls
        calls += 1
        return 0

    monkeypatch.setattr("research_swarm.swarm.names.secrets.randbelow", stuck)
    result = generate_candidate_id(avoid=[base, f"{base}-2"])
    assert result == f"{base}-3"
    assert is_three_word_id(result)
    assert calls == (1 + 32) * 3

    occupied = {base, *(f"{base}-{i}" for i in range(2, 10))}
    before = occupied.copy()
    assert generate_candidate_id(avoid=occupied) == f"{base}-10"
    assert occupied == before
    assert is_three_word_id(f"{base}-10")
    assert is_three_word_id(f"{base}-100")
    assert not is_three_word_id(f"{base}-1")


def test_hex_to_three_words_is_deterministic_and_uniform() -> None:
    hex_id = "5156f93686b04c25b7ef873e5fe69bbd"
    first = hex_to_three_words(hex_id)
    assert first == "brushed-magma-parrot"  # Stable vocabulary order and SHA-256 byte selection.
    assert first == hex_to_three_words(hex_id)
    assert first == hex_to_three_words(hex_id.upper())
    assert is_three_word_id(first)

    # 24-char and 64-char hex IDs are both supported.
    assert is_three_word_id(hex_to_three_words("a" * 24))
    assert is_three_word_id(hex_to_three_words("0123456789abcdef" * 4))

    # Rejects short or non-hex strings.
    with pytest.raises(ValueError):
        hex_to_three_words("838cc498")
    with pytest.raises(ValueError):
        hex_to_three_words("z" * 32)

    # Across 2048 distinct hashes, all three slots should spread widely across 256 words.
    slot_sets: tuple[set[str], set[str], set[str]] = (set(), set(), set())
    slugs: set[str] = set()
    for index in range(2048):
        digest = hashlib.sha256(f"cand-{index}".encode()).hexdigest()[:32]
        slug = hex_to_three_words(digest)
        slugs.add(slug)
        w1, w2, w3 = slug.split("-")
        slot_sets[0].add(w1)
        slot_sets[1].add(w2)
        slot_sets[2].add(w3)
    assert len(slugs) >= 2040
    assert all(len(slot) >= 240 for slot in slot_sets)


def test_display_candidate_id_preserves_named_ids_and_maps_raw_hex() -> None:
    for explicit in (
        "baseline",
        "candidate-1",
        "47",
        "manual-1",
        "grid-0",
        "amber-cedar-falcon",
        "cobalt-pine-wren-2",
    ):
        assert display_candidate_id(explicit) == explicit
        assert legacy_hex_prefix(explicit) is None

    assert display_candidate_id("synthetic-run-A-candidate-0") == "0"
    assert display_candidate_id("demo-candidate-amber-cedar-falcon") == "amber-cedar-falcon"

    raw_hex = "5156f93686b04c25b7ef873e5fe69bbd"
    expected = hex_to_three_words(raw_hex)
    assert display_candidate_id(raw_hex) == expected
    assert display_candidate_id(f"run-1-candidate-{raw_hex}") == expected
    assert legacy_hex_prefix(raw_hex) == "5156f936"
    assert legacy_hex_prefix(f"run-1-candidate-{raw_hex}") == "5156f936"


def test_operators_keep_uuid_identity_while_preserving_explicit_seeds() -> None:
    spec = CampaignSpec(
        campaign_id="names-test",
        task_dir=".",
        command=("true",),
        metric="score",
        direction="maximize",
        max_trials=8,
        max_workers=1,
        seed=7,
        candidates=(Candidate(candidate_id="baseline", params={"x": 1}),),
        search_space={"x": [1, 2]},
    )

    # SeedProposer keeps explicit baseline and grid-i IDs untouched.
    proposer = SeedProposer(spec, previous=())
    seeded = asyncio.run(proposer.ask(spec, archive=(), k=4))
    assert [cand.candidate_id for cand in seeded] == ["baseline", "grid-0", "grid-1"]

    # Durable IDs retain UUID entropy; human labels are derived separately.
    parent = Candidate(candidate_id="baseline", params={"x": 1})
    derived = child(parent, "mutate", params={"x": 2})
    assert re.fullmatch(r"[0-9a-f]{32}", derived.candidate_id)
    assert is_three_word_id(display_candidate_id(derived.candidate_id))
    assert derived.parents == ("baseline",)

    # ParamMutation preserves UUID IDs both with no parents and existing parents.
    mutator = ParamMutation(
        {"lr": Range(0.001, 0.1, log=True), "opt": ("adam", "sgd")}, random.Random(0)
    )
    roots = asyncio.run(mutator.propose(spec, parents=(), k=3))
    assert len(roots) == 3
    assert len({c.candidate_id for c in roots}) == 3
    assert all(re.fullmatch(r"[0-9a-f]{32}", c.candidate_id) for c in roots)

    children = asyncio.run(mutator.propose(spec, parents=roots, k=3))
    assert len(children) == 3
    assert all(re.fullmatch(r"[0-9a-f]{32}", c.candidate_id) for c in children)

    # FiniteMutation likewise keeps durable UUID IDs.
    factorial = FiniteMutation(spec, {"a": ("x", "y"), "b": ("m", "n")})
    f_roots = asyncio.run(factorial.propose(spec, parents=(), k=2))
    assert len(f_roots) == 2
    assert len({c.candidate_id for c in f_roots}) == 2
    assert all(re.fullmatch(r"[0-9a-f]{32}", c.candidate_id) for c in f_roots)

    f_children = asyncio.run(factorial.propose(spec, parents=f_roots, k=2))
    assert len(f_children) == 2
    assert all(re.fullmatch(r"[0-9a-f]{32}", c.candidate_id) for c in f_children)


def test_report_view_displays_three_word_aliases_and_preserves_exact_ids_and_brain_links() -> None:
    hex_a = "838cc49810d648ea8d9e01abd23771aa"
    hex_b = "5156f93686b04c25b7ef873e5fe69bbd"
    native = "amber-cedar-falcon"
    alias_a = hex_to_three_words(hex_a)
    alias_b = hex_to_three_words(hex_b)

    value = snapshot()
    value["recent_evaluations"][0]["data"]["candidate_id"] = "baseline"
    value["recent_evaluations"][1]["data"]["candidate_id"] = hex_a
    value["recent_evaluations"][2]["data"]["candidate_id"] = hex_b
    extra_eval = dict(value["recent_evaluations"][2])
    extra_eval["id"] = "eval-3"
    extra_eval["data"] = {**value["recent_evaluations"][2]["data"], "candidate_id": native}
    extra_eval["commit_event"] = {**value["recent_evaluations"][2]["commit_event"], "sequence": 4}
    value["recent_evaluations"].append(extra_eval)
    value["evaluation_count"] = len(value["recent_evaluations"])

    value["research"]["candidates"] = {
        "total": 4,
        "complete": True,
        "items": [
            {"id": "baseline", "state": "evaluated", "parent_ids": [], "operator": "seed"},
            {"id": hex_a, "state": "evaluated", "parent_ids": ["baseline"], "operator": "llm-diff"},
            {"id": hex_b, "state": "evaluated", "parent_ids": [hex_a], "operator": "llm-diff"},
            {"id": native, "state": "evaluated", "parent_ids": [hex_b], "operator": "llm-diff"},
        ],
    }
    value["research"]["brain"] = {
        "scratchpad_rounds": 1,
        "result_count": 4,
        "scratchpad": {
            "confirmed_insights": [
                f"Candidate 838cc498 beat baseline and spawned {native}.",
                f"Full hex {hex_b} stays linked cleanly.",
            ],
            "working_hypotheses": [],
            "next_directions": [],
            "pivot_directives": [],
            "killed_hypotheses": [],
            "dead_ends": [],
            "prior_kb_notes": [],
        },
    }

    html = render_report_html([value], comparison_digest="synthetic-cohort", metric=METRIC)

    # Drawer registry keeps exact stored candidate IDs while displaying 3-word short labels.
    records = {
        cid: json.loads(unescape(payload))
        for cid, payload in re.findall(r"data-record='([^']+)' data-json='([^']+)'", html)
    }
    assert records[hex_a]["id"] == hex_a
    assert records[hex_a]["short"] == alias_a
    assert records[hex_b]["id"] == hex_b
    assert records[hex_b]["short"] == alias_b
    assert records[hex_b]["parents"] == [{"id": hex_a, "short": alias_a}]
    assert records[native]["id"] == native
    assert records[native]["short"] == native
    assert records["baseline"]["short"] == "baseline"

    # Lineage chips keep exact data-candidate while displaying 3-word names.
    lineage = html.split("data-panel=lineage", 1)[1].split("data-panel=brain", 1)[0]
    assert f"data-candidate='{hex_a}'" in lineage
    assert f"<span class=wb-node-name>{alias_a}</span>" in lineage
    assert f"data-candidate='{hex_b}'" in lineage
    assert f"<span class=wb-node-name>{alias_b}</span>" in lineage
    assert f"data-candidate='{native}'" in lineage
    assert f"<span class=wb-node-name>{native}</span>" in lineage

    # Brain prose links legacy 8-char hex prefix, full hex, and native 3-word slug,
    # displaying the clean 3-word alias while leaving ordinary word 'baseline' unlinked.
    brain = html.split("data-panel=brain", 1)[1].split("class='op-sr-only", 1)[0]
    assert (
        f"<button type=button class=wb-cid data-select-candidate='{hex_a}' "
        f"title='Open candidate {hex_a}'>{alias_a}</button>" in brain
    )
    assert (
        f"<button type=button class=wb-cid data-select-candidate='{hex_b}' "
        f"title='Open candidate {hex_b}'>{alias_b}</button>" in brain
    )
    assert (
        f"<button type=button class=wb-cid data-select-candidate='{native}' "
        f"title='Open candidate {native}'>{native}</button>" in brain
    )
    assert "data-select-candidate='baseline'" not in brain


@pytest.mark.parametrize("reverse", [False, True])
def test_ambiguous_brain_aliases_never_pick_a_candidate(reverse: bool) -> None:
    first, second = "abcdefab" + "0" * 24, "abcdefab" + "1" * 24
    alias = "amber-cedar-falcon"
    # Force both the short-prefix and display-alias collision, including a native ID
    # that equals that alias. Stored IDs remain distinct regardless of display labels.
    candidates = [
        _Cand(cid=first, short=alias),
        _Cand(cid=second, short=alias),
        _Cand(cid=alias, short=alias),
    ]
    if reverse:
        candidates.reverse()
    links = _candidate_links({cand.cid: cand for cand in candidates})
    assert "abcdefab" not in links
    assert links[alias] == (alias, alias)  # Exact user-supplied IDs win.
    assert links[first] == (first, alias)
    assert links[second] == (second, alias)
    assert _prose("Compare abcdefab.", links) == "Compare abcdefab."
    assert f"data-select-candidate='{first}'" in _prose(first, links)


def test_brain_links_letter_only_hex_prefix_and_suffixed_slug() -> None:
    full = "abcdefab" + "2" * 24
    alias = hex_to_three_words(full)
    native = "amber-cedar-falcon-10"
    candidates = {full: _Cand(cid=full, short=alias), native: _Cand(cid=native, short=native)}
    links = _candidate_links(candidates)
    assert links["abcdefab"] == (full, alias)
    assert links[native] == (native, native)
    prose = _prose(f"(abcdefab), {native}. <script>", links)
    assert f"data-select-candidate='{full}'" in prose
    assert f">{alias}</button>), " in prose
    assert f">{native}</button>. &lt;script&gt;" in prose


async def test_optuna_keeps_uuid_ids_with_a_stubbed_optional_backend(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Proves the naming boundary without claiming the optional optimizer is installed.
    pending = iter(SimpleNamespace(params={"x": x}, number=x) for x in range(3))
    study = SimpleNamespace(ask=lambda **kwargs: next(pending))
    backend = SimpleNamespace(
        distributions=SimpleNamespace(CategoricalDistribution=tuple),
        samplers=SimpleNamespace(TPESampler=lambda **kwargs: None),
        create_study=lambda **kwargs: study,
    )
    monkeypatch.setattr("research_swarm.swarm.operators.optuna.import_module", lambda _: backend)
    monkeypatch.setattr("research_swarm.swarm.names.secrets.randbelow", lambda _: 0)
    spec = CampaignSpec(
        campaign_id="names",
        metric="score",
        direction="maximize",
        command=("true",),
        max_trials=3,
        max_workers=1,
    )
    sampler = OptunaSampler({"x": (0, 1, 2)})
    first, second = await sampler.propose(spec, (), 2)
    assert first.candidate_id != second.candidate_id
    sampler._pending.pop(first.candidate_id)
    sampler._closed.add(first.candidate_id)
    [third] = await sampler.propose(spec, (), 1)
    assert len({first.candidate_id, second.candidate_id, third.candidate_id}) == 3
    assert all(re.fullmatch(r"[0-9a-f]{32}", c.candidate_id) for c in (first, second, third))


def test_campaign_alias_resolution_is_exact_first_and_collision_aware(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    base = "amber-cedar-falcon"
    monkeypatch.setattr("research_swarm.swarm.names.hex_to_three_words", lambda _: base)
    ids = ["a" * 32, "b" * 32, base, f"{base}-2", "baseline"]
    aliases = candidate_aliases(ids)
    assert aliases == candidate_aliases(list(reversed(ids)))
    assert len(set(aliases.values())) == len(ids)
    assert aliases[base] == base and aliases[f"{base}-2"] == f"{base}-2"
    assert aliases["a" * 32] == f"{base}-3"
    assert aliases["b" * 32] == f"{base}-4"
    for cid, alias in aliases.items():
        assert resolve_candidate_id(cid, aliases) == cid
        assert resolve_candidate_id(alias, aliases) == cid
    # Without an exact named candidate, the shared base must list explicit choices.
    derived = candidate_aliases(ids[:2])
    with pytest.raises(AmbiguousCandidateAlias) as error:
        resolve_candidate_id(base, derived)
    assert error.value.choices == [
        {"candidate_id": cid, "candidate_alias": derived[cid]} for cid in ids[:2]
    ]
    with pytest.raises(ValueError, match="Unknown candidate"):
        resolve_candidate_id("absent", aliases)


def _alias_spec(campaign: str = "alias-test", budget: int = 8) -> CampaignSpec:
    return CampaignSpec(
        campaign_id=campaign,
        metric="score",
        direction="maximize",
        command=("true",),
        max_workers=1,
        max_trials=budget,
    )


async def test_alias_collisions_do_not_merge_proposals_workers_or_resumed_trials(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    base = "amber-cedar-falcon"
    monkeypatch.setattr("research_swarm.swarm.names.hex_to_three_words", lambda _: base)
    numbers = count(1)
    monkeypatch.setattr(
        "research_swarm.swarm.operators.params.uuid4", lambda: UUID(int=next(numbers))
    )
    monkeypatch.setattr(
        "research_swarm.swarm.operators.factorial.uuid4", lambda: UUID(int=next(numbers))
    )
    spec = _alias_spec()
    database = tmp_path / "identities.sqlite"
    store = SQLiteStore(database)
    store.create_campaign(spec)
    operator = ParamMutation({"x": [1, 2, 3]}, random.Random(0))
    [first] = await operator.propose(spec, (), 1)
    [second] = await operator.propose(spec, (), 1)
    other_worker = ParamMutation({"x": [1, 2, 3]}, random.Random(1))
    [third] = await other_worker.propose(spec, (), 1)
    derived = child(first, "mutate", params={"x": 4})
    finite = FiniteMutation(spec, {"x": ["a", "b"]})
    [fifth] = await finite.propose(spec, (), 1)
    [sixth] = await finite.propose(spec, (), 1)
    candidates = [first, second, third, derived, fifth, sixth]
    for candidate in candidates:
        assert store.submit(_trial(spec, candidate))
    resumed_store = SQLiteStore(database)
    resumed_operator = ParamMutation({"x": [1, 2, 3]}, random.Random(0))
    [seventh] = await resumed_operator.propose(spec, (), 1)
    assert resumed_store.submit(_trial(spec, seventh))
    candidates.append(seventh)
    saved = resumed_store.trials(spec.campaign_id)
    assert len(saved) == 7
    assert {t.candidate.candidate_id for t in saved} == {c.candidate_id for c in candidates}
    assert len({t.trial_id for t in saved}) == 7
    assert len({display_candidate_id(c.candidate_id) for c in candidates}) == 1
    aliases = candidate_aliases([c.candidate_id for c in candidates])
    assert len(set(aliases.values())) == 7
    reader = CampaignReader(database)
    for candidate in candidates:
        cid = candidate.candidate_id
        assert reader.candidate(spec.campaign_id, aliases[cid])["candidate_id"] == cid
        assert not resumed_store.submit(_trial(spec, candidate))  # Original idempotency.


def test_cli_api_alias_export_and_audit_identity_are_reversible(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    base = "amber-cedar-falcon"
    monkeypatch.setattr("research_swarm.swarm.names.hex_to_three_words", lambda _: base)
    database = tmp_path / "lookup.sqlite"
    spec = _alias_spec()
    store = SQLiteStore(database)
    store.create_campaign(spec)
    diffs = {}
    ids = ["a" * 32, "b" * 32]
    for index, cid in enumerate(ids):
        patch = f"--- a/code.py\n+++ b/code.py\n@@ -1 +1 @@\n-old\n+new{index}\n"
        diffs[cid] = patch
        assert store.submit(_trial(spec, Candidate(candidate_id=cid, diff=patch)))
        attempt = store.claim(spec.campaign_id, "worker")
        assert attempt is not None
        store.report(Result(attempt=attempt, status="ok", metrics={"score": index + 1}))
    aliases = candidate_aliases(ids)
    with _read(database) as db:
        before = [tuple(row) for row in db.execute("SELECT * FROM swarm_candidates")]
    reader = CampaignReader(database)
    for cid, alias in aliases.items():
        assert candidate_diff(database, spec.campaign_id, alias) == (
            spec.campaign_id,
            cid,
            diffs[cid],
        )
        code, exported, error = _cli(
            [
                "diff",
                spec.campaign_id,
                "--db",
                str(database),
                "--candidate",
                alias,
            ]
        )
        assert code == 0, error
        assert exported.strip() == diffs[cid].strip()
    target = tmp_path / "project"
    target.mkdir()
    (target / "code.py").write_text("old\n")
    code, output, error = _cli(
        [
            "apply",
            spec.campaign_id,
            "--db",
            str(database),
            "--candidate",
            aliases[ids[0]],
            "--dir",
            str(target),
            "--dry-run",
        ]
    )
    assert code == 0, error
    assert json.loads(output)["candidate_id"] == ids[0]
    assert (target / "code.py").read_text() == "old\n"
    code, exported, error = _cli(
        [
            "diff",
            spec.campaign_id,
            "--db",
            str(database),
            "--candidate",
            base,
        ]
    )
    assert code == 2 and not exported
    assert "Ambiguous candidate alias" in error
    assert all(alias in error and cid in error for cid, alias in aliases.items())
    status = campaign_status(database, spec.campaign_id)
    assert {row["candidate_id"] for row in status["leaderboard"]} == set(ids)
    assert all(alias in render_status(status) for alias in aliases.values())
    snap = reader.snapshot(spec.campaign_id)
    assert {
        row["id"]: row["candidate_alias"] for row in snap["research"]["candidates"]["items"]
    } == aliases
    for trial in reader.trials(spec.campaign_id)["trials"]:
        cid = trial["candidate_id"]
        assert trial["candidate_alias"] == aliases[cid]
        assert trial["candidate"]["candidate_id"] == cid
    with TestClient(campaign_app(reader, "test-token")) as client:
        route = f"/v1/campaigns/{spec.campaign_id}/candidate"
        assert client.get(route, params={"identifier": base}).status_code == 401
        client.headers["Authorization"] = "Bearer test-token"
        response = client.get(route, params={"identifier": base})
        assert response.status_code == 409
        assert response.json()["choices"] == [
            {"candidate_id": cid, "candidate_alias": aliases[cid]} for cid in ids
        ]
        for cid, alias in aliases.items():
            response = client.get(route, params={"identifier": alias})
            assert response.status_code == 200
            assert response.json()["candidate_id"] == cid
            assert response.json()["candidate"]["diff"] == diffs[cid]
            assert client.get(route, params={"identifier": cid}).json() == response.json()
        assert client.get(route, params={"identifier": "absent"}).status_code == 404
    with _read(database) as db:
        assert [tuple(row) for row in db.execute("SELECT * FROM swarm_candidates")] == before


def test_aliases_cover_full_campaign_not_only_bounded_snapshot(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "research_swarm.swarm.names.hex_to_three_words", lambda _: "amber-cedar-falcon"
    )
    spec = _alias_spec(budget=52)
    database = tmp_path / "full-campaign.sqlite"
    store = SQLiteStore(database)
    store.create_campaign(spec)
    ids = [f"{i:032x}" for i in range(52)]
    for cid in ids:
        store.submit(_trial(spec, Candidate(candidate_id=cid)))
    reader = CampaignReader(database)
    snap = reader.snapshot(spec.campaign_id)
    aliases = candidate_aliases(ids)
    page = snap["research"]["candidates"]
    assert len(page["items"]) == 50 and not page["complete"]
    for row in page["items"]:
        assert row["candidate_alias"] == aliases[row["id"]]
        assert (
            reader.candidate(spec.campaign_id, row["candidate_alias"])["candidate_id"] == row["id"]
        )
    hidden = next(cid for cid in ids if cid not in {row["id"] for row in page["items"]})
    assert reader.candidate(spec.campaign_id, aliases[hidden])["candidate_id"] == hidden
    metric = METRIC.model_copy(
        update={"name": "score", "unit": "unspecified", "direction": "maximize"}
    )
    html = render_report_html([snap], comparison_digest=snap["comparison_digest"], metric=metric)
    for row in page["items"]:
        assert f"<span class=wb-node-name>{aliases[row['id']]}</span>" in html


def test_exact_named_slug_precedes_alias_in_cli_and_api(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    name = "amber-cedar-falcon"
    monkeypatch.setattr("research_swarm.swarm.names.hex_to_three_words", lambda _: name)
    path = tmp_path / "explicit.sqlite"
    store = SQLiteStore(path)
    spec = _alias_spec()
    store.create_campaign(spec)
    for cid in ["a" * 32, "b" * 32, name, f"{name}-2"]:
        store.submit(_trial(spec, Candidate(candidate_id=cid, diff=f"patch for {cid}")))
    assert candidate_diff(path, spec.campaign_id, name) == (
        spec.campaign_id,
        name,
        f"patch for {name}",
    )
    reader = CampaignReader(path)
    with TestClient(campaign_app(reader, "test-token")) as client:
        client.headers["Authorization"] = "Bearer test-token"
        route = f"/v1/campaigns/{spec.campaign_id}/candidate"
        for exact in (name, f"{name}-2"):
            response = client.get(route, params={"identifier": exact})
            assert response.status_code == 200
            assert response.json()["candidate_id"] == exact
            assert response.json()["candidate_alias"] == exact


def test_incomplete_brain_capture_uses_only_exact_ids_or_scoped_aliases() -> None:
    full = "a" * 32
    alias = "amber-cedar-falcon-3"
    cand = _Cand(cid=full, short=alias, alias_scoped=True)
    links = _candidate_links({full: cand}, complete=False)
    assert links[full] == (full, alias)
    assert links[alias] == (full, alias)
    assert "aaaaaaaa" not in links  # A hidden candidate could share the prefix.
    cand.alias_scoped = False
    assert alias not in _candidate_links({full: cand}, complete=False)
