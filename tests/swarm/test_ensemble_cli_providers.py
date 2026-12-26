"""Tests for native CLI providers, heterogeneous model ensembles, and bundled skills."""

from __future__ import annotations

import argparse
import json
import shlex
import sys
from pathlib import Path

import pytest

from research_swarm.swarm import agents
from research_swarm.swarm.interfaces import CampaignSpec
from research_swarm.swarm.operators import (
    ClaudeCLI,
    CodeDiff,
    CodexCLI,
    ProviderError,
    TextRewrite,
    build_provider,
)
from research_swarm.swarm.operators.config import SearchOptions
from research_swarm.swarm.operators.llm import ClaudeCLI as LlmClaudeCLI
from research_swarm.swarm.operators.llm import CodexCLI as LlmCodexCLI
from research_swarm.swarm.operators.providers import PROVIDER_NAMES

SPEC = CampaignSpec(
    campaign_id="cli-ensemble-test",
    metric="score",
    direction="maximize",
    command=("eval",),
    max_workers=2,
    max_trials=10,
)

TEXT_SCHEMA = {
    "type": "object",
    "properties": {
        "content": {"type": "string"},
        "rationale": {"type": "string"},
    },
    "required": ["content", "rationale"],
    "additionalProperties": False,
}


def _make_python_stub(tmp_path: Path, name: str, script: str) -> Path:
    py_file = tmp_path / f"{name}.py"
    py_file.write_text(script, encoding="utf-8")
    wrapper = tmp_path / name
    wrapper.write_text(
        f'#!/bin/sh\nexec {shlex.quote(sys.executable)} {shlex.quote(str(py_file))} "$@"\n',
        encoding="utf-8",
    )
    wrapper.chmod(0o755)
    return wrapper


async def test_claude_cli_envelope_fences_usage_and_argv(tmp_path: Path) -> None:
    assert LlmClaudeCLI is ClaudeCLI
    assert "claude-cli" in PROVIDER_NAMES

    stub = _make_python_stub(
        tmp_path,
        "fake_claude",
        r"""import json, os, sys
argv = sys.argv[1:]
assert argv[:3] == ["-p", "--output-format", "json"], argv
assert "--model" in argv and "claude-sonnet-4-6" in argv, argv
assert "--max-turns" in argv and "1" in argv, argv
assert os.environ.get("CLAUDE_TAG") == "ok"
prompt = argv[-1]
assert "improve this" in prompt
assert '"content"' in prompt
inner = {"content": "improved", "rationale": "cleaner"}
fence = chr(96) * 3
fenced = "Here is your JSON:\n" + fence + "json\n" + json.dumps(inner) + "\n" + fence
envelope = {
    "type": "result",
    "is_error": False,
    "result": fenced,
    "usage": {"input_tokens": 320, "output_tokens": 85},
}
print(json.dumps(envelope))
""",
    )

    provider = ClaudeCLI(
        "claude-sonnet-4-6",
        binary=str(stub),
        extra_args=("--max-turns", "1"),
        cwd=tmp_path,
        env={"CLAUDE_TAG": "ok"},
        timeout=5.0,
    )
    raw = await provider("improve this", TEXT_SCHEMA, 7)
    assert json.loads(raw) == {"content": "improved", "rationale": "cleaner"}
    assert provider.usage.to_dict() == {"requests": 1, "input_tokens": 320, "output_tokens": 85}


async def test_claude_cli_plain_json_fallback_and_errors(tmp_path: Path) -> None:
    plain_stub = _make_python_stub(
        tmp_path,
        "plain_claude",
        """import json, sys
argv = sys.argv[1:]
assert "--model" not in argv, argv
out = {
    "content": "direct",
    "rationale": "plain",
    "usage": {"input_tokens": 40, "output_tokens": 12},
}
print(json.dumps(out))
""",
    )
    provider = ClaudeCLI(binary=str(plain_stub), timeout=5.0)
    raw = await provider("hello", TEXT_SCHEMA, 1)
    assert json.loads(raw) == {"content": "direct", "rationale": "plain"}
    assert provider.usage.to_dict() == {"requests": 1, "input_tokens": 40, "output_tokens": 12}

    failing_stub = _make_python_stub(
        tmp_path,
        "fail_claude",
        "import sys; sys.stderr.write('claude auth failed'); sys.exit(3)\n",
    )
    with pytest.raises(ProviderError, match="claude auth failed"):
        await ClaudeCLI(binary=str(failing_stub), timeout=5.0)("hi", TEXT_SCHEMA, 1)

    err_env_stub = _make_python_stub(
        tmp_path,
        "err_envelope_claude",
        'import json; print(json.dumps({"is_error": True, "result": "rate limited"}))\n',
    )
    with pytest.raises(ProviderError, match="rate limited"):
        await ClaudeCLI(binary=str(err_env_stub), timeout=5.0)("hi", TEXT_SCHEMA, 1)

    hanging_stub = _make_python_stub(
        tmp_path,
        "hang_claude",
        "import time; time.sleep(10)\n",
    )
    with pytest.raises(TimeoutError):
        await ClaudeCLI(binary=str(hanging_stub), timeout=0.2)("hi", TEXT_SCHEMA, 1)


async def test_codex_cli_jsonl_fences_usage_and_errors(tmp_path: Path) -> None:
    assert LlmCodexCLI is CodexCLI
    assert "codex-cli" in PROVIDER_NAMES

    stub = _make_python_stub(
        tmp_path,
        "fake_codex",
        r"""import json, os, sys
argv = sys.argv[1:]
assert argv[:2] == ["exec", "--json"], argv
assert "-m" in argv and "gpt-5.3-codex" in argv, argv
assert "--sandbox" in argv and "read-only" in argv, argv
assert os.environ.get("CODEX_TAG") == "yes"
prompt = argv[-1]
assert "optimize loop" in prompt
assert '"content"' in prompt
fence = chr(96) * 3
body = json.dumps({"content": "fast", "rationale": "vectorized"})
events = [
    {"type": "thread.started", "thread_id": "t1"},
    {
        "type": "item.completed",
        "item": {"id": "i1", "type": "agent_message", "text": "thinking..."},
    },
    {
        "type": "item.completed",
        "item": {
            "id": "i2",
            "type": "agent_message",
            "text": fence + "json\n" + body + "\n" + fence,
        },
    },
    {"type": "turn.completed", "usage": {"input_tokens": 500, "output_tokens": 110}},
]
for ev in events:
    print(json.dumps(ev))
""",
    )

    provider = CodexCLI(
        "gpt-5.3-codex",
        binary=str(stub),
        extra_args=("--sandbox", "read-only"),
        cwd=tmp_path,
        env={"CODEX_TAG": "yes"},
        timeout=5.0,
    )
    raw = await provider("optimize loop", TEXT_SCHEMA, 42)
    assert json.loads(raw) == {"content": "fast", "rationale": "vectorized"}
    assert provider.usage.to_dict() == {"requests": 1, "input_tokens": 500, "output_tokens": 110}

    no_model_stub = _make_python_stub(
        tmp_path,
        "codex_default_model",
        """import json, sys
argv = sys.argv[1:]
assert "-m" not in argv, argv
payload = json.dumps({"content": "ok", "rationale": "default"})
event = {
    "type": "message",
    "role": "assistant",
    "content": [{"type": "output_text", "text": payload}],
}
print(json.dumps(event))
""",
    )
    default_provider = CodexCLI(binary=str(no_model_stub), timeout=5.0)
    raw_default = await default_provider("hi", TEXT_SCHEMA, 1)
    assert json.loads(raw_default) == {"content": "ok", "rationale": "default"}
    assert default_provider.usage.to_dict() == {
        "requests": 1,
        "input_tokens": 0,
        "output_tokens": 0,
    }

    failing_stub = _make_python_stub(
        tmp_path,
        "fail_codex",
        "import sys; sys.stderr.write('codex crashed'); sys.exit(2)\n",
    )
    with pytest.raises(ProviderError, match="codex crashed"):
        await CodexCLI(binary=str(failing_stub), timeout=5.0)("hi", TEXT_SCHEMA, 1)

    hanging_stub = _make_python_stub(
        tmp_path,
        "hang_codex",
        "import time; time.sleep(10)\n",
    )
    with pytest.raises(TimeoutError):
        await CodexCLI(binary=str(hanging_stub), timeout=0.2)("hi", TEXT_SCHEMA, 1)


async def test_build_provider_search_options_and_agents_cli_providers(tmp_path: Path) -> None:
    # build_provider allows omitted model for claude-cli and codex-cli.
    c_default = build_provider("claude-cli")
    assert isinstance(c_default, ClaudeCLI)
    assert c_default.model is None
    assert c_default.binary == "claude"

    c_named = build_provider("claude-cli", model="claude-opus-4-6", binary="/usr/local/bin/claude")
    assert isinstance(c_named, ClaudeCLI)
    assert c_named.model == "claude-opus-4-6"
    assert c_named.binary == "/usr/local/bin/claude"

    x_default = build_provider("codex-cli")
    assert isinstance(x_default, CodexCLI)
    assert x_default.model is None
    assert x_default.binary == "codex"

    x_named = build_provider("codex-cli", model="gpt-5.3-codex", extra_args=("--full-auto",))
    assert isinstance(x_named, CodexCLI)
    assert x_named.model == "gpt-5.3-codex"
    assert x_named.extra_args == ("--full-auto",)

    # SearchOptions wires claude-cli and codex-cli without requiring model.
    (tmp_path / "app.py").write_text("X = 1\n", encoding="utf-8")
    claude_opts = SearchOptions.model_validate(
        {
            "provider": "claude-cli",
            "path": "app.py",
            "repo_dir": str(tmp_path),
            "objective": "improve app",
        }
    )
    assert claude_opts.operators == ["llm-code-diff", "llm-code-crossover"]
    claude_portfolio = claude_opts.build(SPEC)
    diff_op = claude_portfolio.operators["llm-code-diff"]
    assert isinstance(diff_op, CodeDiff)
    assert isinstance(diff_op.generate, ClaudeCLI)
    assert diff_op.generate.model is None

    codex_opts = SearchOptions.model_validate(
        {
            "provider": "codex-cli",
            "objective": "improve text",
        }
    )
    assert codex_opts.operators == ["llm-text-rewrite"]
    codex_op = codex_opts.build(SPEC).operators["llm-text-rewrite"]
    assert isinstance(codex_op, TextRewrite)
    assert isinstance(codex_op.generate, CodexCLI)
    assert codex_op.generate.model is None

    # agents.py CLI parser and ask_agent accept claude-cli and codex-cli without --model.
    parser = argparse.ArgumentParser()
    agents.add_arguments(parser)
    for cli_prov in ("claude-cli", "codex-cli"):
        parsed = parser.parse_args(["reporter", "camp", "--provider", cli_prov])
        assert parsed.provider == cli_prov
        assert parsed.model is None

    claude_report_stub = _make_python_stub(
        tmp_path,
        "claude_report",
        'import json; print(json.dumps({"result": json.dumps({"summary": "claude-ok"})}))\n',
    )
    reply = await agents.ask_agent(
        "reporter",
        {"campaign": "c1", "purpose": "test"},
        model=None,
        provider="claude-cli",
        binary=str(claude_report_stub),
        timeout=5.0,
    )
    assert reply == {"role": "reporter", "status": "ok", "advice": {"summary": "claude-ok"}}

    codex_report_stub = _make_python_stub(
        tmp_path,
        "codex_report",
        """import json
txt = json.dumps({"summary": "codex-ok"})
ev = {"type": "item.completed", "item": {"type": "agent_message", "text": txt}}
print(json.dumps(ev))
""",
    )
    reply_codex = await agents.ask_agent(
        "reporter",
        {"campaign": "c1", "purpose": "test"},
        model=None,
        provider="codex-cli",
        binary=str(codex_report_stub),
        timeout=5.0,
    )
    assert reply_codex == {"role": "reporter", "status": "ok", "advice": {"summary": "codex-ok"}}
