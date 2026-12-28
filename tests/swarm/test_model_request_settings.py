"""Per-model reasoning effort and service priority: validation, payloads, errors and pricing."""

from __future__ import annotations

import json
import threading
from collections.abc import Sequence
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import ValidationError

from research_swarm.service.config import RunnerProfile
from research_swarm.swarm.interfaces import CampaignSpec, Candidate, Result
from research_swarm.swarm.loop import SwarmLoop
from research_swarm.swarm.operators import TextRewrite, build_provider
from research_swarm.swarm.operators.config import SearchOptions, model_entry_labels
from research_swarm.swarm.operators.providers import (
    Anthropic,
    ClaudeCLI,
    CodexCLI,
    Ollama,
    OpenAICompatible,
    ProviderError,
    RequestSettings,
    UsageTotals,
    resolve_request_settings,
)
from research_swarm.swarm.spec import load_spec
from research_swarm.swarm.store import SQLiteStore
from research_swarm.swarm.worker import WorkerLoop

SPEC = CampaignSpec(
    campaign_id="settings",
    metric="score",
    direction="maximize",
    command=("python", "-c", "print(1)"),
    max_trials=4,
    max_workers=1,
)
SCHEMA: dict[str, Any] = {"type": "object"}


def _start_server(
    handler_cls: type[BaseHTTPRequestHandler],
) -> tuple[ThreadingHTTPServer, str]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{server.server_port}"


def _recording_handler(
    status: int, reply: dict[str, Any], bodies: list[dict[str, Any]]
) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            bodies.append(json.loads(self.rfile.read(length)))
            payload = json.dumps(reply).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, format: str, *args: object) -> None:
            return

    return Handler


def _search(models: list[Any], **extra: Any) -> SearchOptions:
    return SearchOptions.model_validate(
        {"models": models, "objective": "improve", "operators": ["llm-text-rewrite"], **extra}
    )


# --- validation ------------------------------------------------------------------------


def test_resolve_settings_accepts_documented_levels_and_fills_ultrafast_floor() -> None:
    assert resolve_request_settings("openai", "xhigh", "fast") == RequestSettings(
        provider="openai", reasoning="xhigh", priority="fast"
    )
    assert resolve_request_settings("openai", None, "ultrafast").reasoning == "none"
    assert resolve_request_settings("openai", "minimal", "ultrafast").reasoning == "minimal"
    assert resolve_request_settings("anthropic", None, "ultrafast").reasoning == "low"
    assert resolve_request_settings("codex-cli", None, "ultrafast").reasoning == "low"
    assert resolve_request_settings("openai", None, "flex").priority == "flex"
    assert not resolve_request_settings("mistral").active
    assert resolve_request_settings("mistral", "high").label_suffix() == "·high"
    assert resolve_request_settings("openai", "high", "fast").label_suffix() == "·high·fast"
    assert resolve_request_settings("openai", None, "flex").label_suffix() == "·flex"


@pytest.mark.parametrize(
    ("provider", "reasoning", "priority", "message"),
    [
        ("gemini", "xhigh", "default", "does not support reasoning 'xhigh'"),
        ("anthropic", "none", "default", "does not support reasoning 'none'"),
        ("mistral", "minimal", "default", "supported: none, low, medium, high"),
        ("xai", "minimal", "default", "does not support reasoning 'minimal'"),
        ("ollama", "xhigh", "default", "does not support reasoning"),
        ("agent", "high", "default", "does not support a reasoning setting"),
        ("mistral", None, "fast", "only 'default' is available"),
        ("gemini", None, "ultrafast", "only 'default' is available"),
        ("deepseek", None, "flex", "only 'default' is available"),
        ("openrouter", None, "flex", "supported: default, fast, ultrafast"),
        ("anthropic", None, "flex", "does not support priority 'flex'"),
        ("claude-cli", None, "fast", "only 'default' is available"),
        ("openai", "high", "ultrafast", "conflicts with it"),
    ],
)
def test_resolve_settings_rejects_unsupported_combinations(
    provider: Any, reasoning: Any, priority: Any, message: str
) -> None:
    with pytest.raises(ValueError, match=message):
        resolve_request_settings(provider, reasoning, priority)


def test_search_models_accept_plain_strings_and_mappings_with_effective_labels() -> None:
    models: list[Any] = [
        "openai:gpt-5.5",
        {"provider": "openai", "model": "gpt-5.5", "reasoning": "high", "priority": "fast"},
        {"provider": "openai", "model": "gpt-5.5", "priority": "ultrafast"},
        {"provider": "openai", "model": "gpt-5.5", "reasoning": "high", "priority": "fast"},
        {
            "name": "flash",
            "provider": "mistral",
            "model": "mistral-small-2603",
            "reasoning": "none",
        },
    ]
    assert model_entry_labels(models) == [
        "openai:gpt-5.5",
        "openai:gpt-5.5·high·fast",
        "openai:gpt-5.5·none·ultrafast",
        "openai:gpt-5.5·high·fast#2",
        "flash·none",
    ]
    portfolio = _search(models).build(SPEC)
    assert "llm-text-rewrite@openai:gpt-5.5·high·fast" in portfolio.operators
    assert "llm-text-rewrite@flash·none" in portfolio.operators


def test_search_models_reject_unsupported_settings_at_validation() -> None:
    with pytest.raises(ValidationError, match="does not support priority 'fast'"):
        _search([{"provider": "mistral", "model": "mistral-medium-3-5", "priority": "fast"}])
    with pytest.raises(ValidationError, match="reasoning"):
        _search([{"provider": "openai", "model": "gpt-5.5", "reasoning": "max"}])
    with pytest.raises(ValidationError, match="priority"):
        _search([{"provider": "openai", "model": "gpt-5.5", "priority": "turbo"}])
    with pytest.raises(ValidationError, match="Extra inputs"):
        SearchOptions.model_validate({"provider": "openai", "model": "x", "reasoning": "high"})
    with pytest.raises(ValidationError, match="price_per_million_input_tokens"):
        _search([{"provider": "openai", "model": "x", "price_per_million_input_tokens": -1}])


def test_service_runner_and_campaign_spec_validate_model_settings(tmp_path: Path) -> None:
    good = {"models": [{"provider": "openai", "model": "gpt-5.5", "priority": "fast"}]}
    assert RunnerProfile(runner_id="r", command=("python",), search=good).search == good
    with pytest.raises(ValidationError, match="does not support reasoning 'xhigh'"):
        RunnerProfile(
            runner_id="r",
            command=("python",),
            search={"models": [{"provider": "gemini", "model": "g", "reasoning": "xhigh"}]},
        )
    with pytest.raises(ValidationError, match="non-empty list"):
        RunnerProfile(runner_id="r", command=("python",), search={"models": []})

    spec_path = tmp_path / "campaign.yaml"
    base = (
        "campaign_id: c\nmetric: score\ndirection: maximize\ncommand: [python, x.py]\n"
        "max_trials: 2\nmax_workers: 1\n"
        "search:\n  objective: improve\n  operators: [llm-text-rewrite]\n  models:\n"
    )
    spec_path.write_text(
        base + "    - {provider: anthropic, model: claude, reasoning: high, priority: fast}\n",
        encoding="utf-8",
    )
    assert load_spec(spec_path).search["models"][0]["priority"] == "fast"
    spec_path.write_text(
        base + "    - {provider: anthropic, model: claude, priority: flex}\n", encoding="utf-8"
    )
    with pytest.raises(ValueError, match="does not support priority 'flex'"):
        load_spec(spec_path)


# --- request payloads ------------------------------------------------------------------


def _openai_body(provider: Any, **settings: Any) -> dict[str, Any]:
    llm = build_provider(provider, model="m", **settings)
    assert isinstance(llm, OpenAICompatible)
    return llm._build_body("p", SCHEMA, 1)


def test_openai_compatible_payloads_per_provider() -> None:
    plain = _openai_body("openai")
    assert not {"reasoning_effort", "service_tier", "reasoning", "provider", "thinking"} & set(
        plain
    )
    fast = _openai_body("openai", reasoning="high", priority="fast")
    assert (fast["reasoning_effort"], fast["service_tier"]) == ("high", "priority")
    ultra = _openai_body("openai", priority="ultrafast")
    assert (ultra["reasoning_effort"], ultra["service_tier"]) == ("none", "priority")
    assert _openai_body("openai", priority="flex")["service_tier"] == "flex"

    routed = _openai_body("openrouter", reasoning="xhigh", priority="fast")
    assert routed["reasoning"] == {"effort": "xhigh"}
    assert routed["provider"] == {"sort": "throughput"}
    assert "reasoning_effort" not in routed and "service_tier" not in routed

    assert _openai_body("deepseek", reasoning="none")["thinking"] == {"type": "disabled"}
    deep = _openai_body("deepseek", reasoning="high")
    assert (deep["thinking"], deep["reasoning_effort"]) == ({"type": "enabled"}, "high")

    for provider in ("gemini", "mistral", "xai"):
        body = _openai_body(provider, reasoning="low")
        assert body["reasoning_effort"] == "low"
        assert "service_tier" not in body


def test_anthropic_and_cli_payloads() -> None:
    anth = build_provider("anthropic", model="claude", reasoning="high", priority="fast")
    assert isinstance(anth, Anthropic)
    body = anth._build_body("p", SCHEMA)
    assert body["output_config"] == {"effort": "high"}
    assert body["speed"] == "fast"
    plain = build_provider("anthropic", model="claude")
    assert isinstance(plain, Anthropic)
    assert not {"output_config", "speed"} & set(plain._build_body("p", SCHEMA))
    ultra = build_provider("anthropic", model="claude", priority="ultrafast")
    assert isinstance(ultra, Anthropic)
    assert ultra._build_body("p", SCHEMA)["output_config"] == {"effort": "low"}

    codex = build_provider("codex-cli", model="gpt-5.5", reasoning="xhigh", priority="fast")
    assert isinstance(codex, CodexCLI)
    argv = codex._build_argv("prompt")
    assert argv[:5] == ["codex", "exec", "--json", "-m", "gpt-5.5"]
    assert argv[5:9] == ["-c", 'model_reasoning_effort="xhigh"', "-c", 'service_tier="fast"']
    flex = build_provider("codex-cli", priority="flex")
    assert isinstance(flex, CodexCLI)
    assert flex._build_argv("p")[3:5] == ["-c", 'service_tier="flex"']

    claude = build_provider("claude-cli", reasoning="medium")
    assert isinstance(claude, ClaudeCLI)
    argv = claude._build_argv("p")
    assert argv[argv.index("--effort") + 1] == "medium"


async def test_ollama_think_payload() -> None:
    bodies: list[dict[str, Any]] = []
    server, base_url = _start_server(_recording_handler(200, {"response": "{}"}, bodies))
    try:
        for reasoning, expected in (("none", False), ("high", "high")):
            llm = build_provider("ollama", model="gpt-oss", base_url=base_url, reasoning=reasoning)
            assert isinstance(llm, Ollama)
            assert await llm("p", SCHEMA, 1) == "{}"
            assert bodies[-1]["think"] == expected
        await build_provider("ollama", model="gpt-oss", base_url=base_url)("p", SCHEMA, 1)
        assert "think" not in bodies[-1]
    finally:
        server.shutdown()


# --- provider errors -------------------------------------------------------------------


async def test_unavailable_tier_is_a_provider_error_with_provider_message() -> None:
    bodies: list[dict[str, Any]] = []
    reply = {"error": {"message": "Priority processing is not available for this model."}}
    server, base_url = _start_server(_recording_handler(400, reply, bodies))
    try:
        llm = build_provider(
            "openai", model="gpt-5.5", base_url=f"{base_url}/v1", priority="fast", max_retries=0
        )
        with pytest.raises(ProviderError) as exc_info:
            await llm("p", SCHEMA, 1)
        message = str(exc_info.value)
        assert "Priority processing is not available" in message
        assert "priority=fast" in message and "HTTP 400" in message
        assert bodies[-1]["service_tier"] == "priority"

        # Only the setting the provider names is blamed.
        both = build_provider(
            "openai",
            model="gpt-5.5",
            base_url=f"{base_url}/v1",
            reasoning="high",
            priority="fast",
            max_retries=0,
        )
        with pytest.raises(ProviderError) as both_info:
            await both("p", SCHEMA, 1)
        assert "priority=fast" in str(both_info.value)
        assert "reasoning" not in str(both_info.value).split("(HTTP")[0]
    finally:
        server.shutdown()

    reply = {"error": {"message": "output_config.effort xhigh is not supported"}}
    server, base_url = _start_server(_recording_handler(400, reply, bodies))
    try:
        anth = build_provider(
            "anthropic", model="claude", base_url=base_url, reasoning="xhigh", max_retries=0
        )
        with pytest.raises(ProviderError, match="reasoning=xhigh"):
            await anth("p", SCHEMA, 1)
    finally:
        server.shutdown()

    # A client error unrelated to reasoning or priority keeps its HTTP error.
    reply = {"error": {"message": "max_tokens is too large for this model"}}
    server, base_url = _start_server(_recording_handler(400, reply, bodies))
    try:
        unrelated = build_provider(
            "openai", model="gpt-5.5", base_url=f"{base_url}/v1", reasoning="high", max_retries=0
        )
        with pytest.raises(httpx.HTTPStatusError):
            await unrelated("p", SCHEMA, 1)

        # Without reasoning/priority settings the original HTTP error contract is unchanged.
        plain = build_provider("openai", model="gpt-5.5", base_url=f"{base_url}/v1", max_retries=0)
        with pytest.raises(httpx.HTTPStatusError):
            await plain("p", SCHEMA, 1)
    finally:
        server.shutdown()


async def test_operator_counts_settings_rejection_as_proposer_error() -> None:
    reply = {"error": {"message": "reasoning_effort 'xhigh' is not supported"}}
    server, base_url = _start_server(_recording_handler(400, reply, []))
    try:
        llm = build_provider(
            "openai", model="gpt-5.5", base_url=f"{base_url}/v1", reasoning="xhigh", max_retries=0
        )
        op = TextRewrite(llm, "improve")
        parent = Candidate(candidate_id="p", operator="seed", params={"prompt": "hi"})
        assert await op.propose(SPEC, [parent], 1) == []
        assert op.errors == 1
    finally:
        server.shutdown()


# --- usage and pricing -----------------------------------------------------------------


def test_usage_totals_model_pricing() -> None:
    usage = UsageTotals()
    usage.record(input_tokens=10, output_tokens=5)
    assert usage.to_dict() == {"requests": 1, "input_tokens": 10, "output_tokens": 5}
    usage.set_prices(2.0, 8.0)
    assert usage.priced
    usage.record(input_tokens=1_000_000, output_tokens=500_000)
    data = usage.to_dict()
    assert data["priced_input_tokens"] == 1_000_000
    assert data["priced_output_tokens"] == 500_000
    assert data["cost"] == pytest.approx(6.0)
    total = UsageTotals()
    total.add(usage)
    assert total.to_dict() == data
    with pytest.raises(ValueError, match="finite and nonnegative"):
        usage.set_prices(float("nan"), None)


def test_portfolio_reports_usage_and_settings_per_model() -> None:
    portfolio = _search(
        [
            "openai:gpt-5.5",
            {
                "provider": "openai",
                "model": "gpt-5.5",
                "reasoning": "high",
                "priority": "fast",
                "price_per_million_input_tokens": 2.5,
                "price_per_million_output_tokens": 20.0,
            },
        ]
    ).build(SPEC)
    assert portfolio.proposer_priced()
    fast_op = portfolio.operators["llm-text-rewrite@openai:gpt-5.5·high·fast"]
    fast_llm = fast_op.generate
    fast_llm.usage.record(input_tokens=400_000, output_tokens=100_000)
    by_model = portfolio.proposer_usage_by_model()
    assert by_model["openai:gpt-5.5"] == {
        "provider": "openai",
        "model": "gpt-5.5",
        "reasoning": None,
        "priority": "default",
        "requests": 0,
        "input_tokens": 0,
        "output_tokens": 0,
    }
    fast = by_model["openai:gpt-5.5·high·fast"]
    assert (fast["reasoning"], fast["priority"]) == ("high", "fast")
    assert fast["cost"] == pytest.approx(3.0)
    assert portfolio.proposer_usage()["cost"] == pytest.approx(3.0)


class _PricedProposer:
    """Scripted proposer whose provider prices its own tokens like a priority tier."""

    def __init__(self, script: Sequence[tuple[Candidate, int, int]]) -> None:
        self._script = list(script)
        self.usage = UsageTotals()
        self.usage.set_prices(10.0, 40.0)

    def proposer_usage(self) -> dict[str, int | float]:
        return self.usage.to_dict()

    def proposer_priced(self) -> bool:
        return self.usage.priced

    def proposer_usage_by_model(self) -> dict[str, dict[str, Any]]:
        return {"openai:gpt-5.5·fast": {"priority": "fast", **self.usage.to_dict()}}

    async def ask(
        self, spec: CampaignSpec, archive: Sequence[Result], k: int
    ) -> Sequence[Candidate]:
        if not self._script:
            return ()
        candidate, in_tok, out_tok = self._script.pop(0)
        self.usage.record(input_tokens=in_tok, output_tokens=out_tok)
        return [candidate][:k]

    def tell(self, result: Result) -> None:
        return


class _OkBackend:
    def free_slots(self, spec: CampaignSpec) -> int:
        return spec.max_workers

    async def execute(self, spec: CampaignSpec, attempt: Any) -> Result:
        return Result(attempt=attempt, status="ok", metrics={spec.metric: 1.0})


async def test_loop_charges_model_priced_tokens_at_model_rates(tmp_path: Path) -> None:
    spec = CampaignSpec(
        campaign_id="tier-cost",
        metric="loss",
        direction="minimize",
        evaluation_mode="smoke",
        command=("echo", "ok"),
        max_trials=1,
        max_workers=1,
        max_attempts=1,
        price_per_million_input_tokens=1.0,
        price_per_million_output_tokens=2.0,
    )
    store = SQLiteStore(tmp_path / "s.sqlite")
    backend = _OkBackend()
    proposer = _PricedProposer([(Candidate(candidate_id="c1", operator="x"), 100_000, 50_000)])
    summary = await SwarmLoop(
        spec, store, backend, WorkerLoop(store, backend, "w"), proposer=proposer
    ).run()
    # Model rates replace campaign rates: 10 * 0.1 + 40 * 0.05 = 3.0 (not 0.2).
    assert store.proposer_usage("tier-cost")["cost"] == pytest.approx(3.0)
    assert summary.proposer_models is not None
    assert summary.proposer_models["openai:gpt-5.5·fast"]["priority"] == "fast"
