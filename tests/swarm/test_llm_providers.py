"""Tests for multi-provider LLM/agent backends, cumulative/multi-file CodeDiff, and config."""

from __future__ import annotations

import argparse
import asyncio
import json
import shlex
import subprocess
import sys
import threading
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpx
import pytest

from research_swarm.swarm import agents
from research_swarm.swarm.interfaces import CampaignSpec, Candidate
from research_swarm.swarm.operators import (
    Anthropic,
    CodeDiff,
    Ollama,
    OpenAICompatible,
    ProviderError,
    SubprocessAgent,
    TextRewrite,
    build_provider,
)
from research_swarm.swarm.operators.config import ModelConfig, SearchOptions, _parse_model_entry
from research_swarm.swarm.operators.llm import Ollama as LegacyOllama
from research_swarm.swarm.operators.providers import PROVIDER_NAMES
from research_swarm.swarm.verifier import VerifierConfig

SPEC = CampaignSpec(
    campaign_id="providers-test",
    metric="loss",
    direction="minimize",
    command=("train",),
    max_workers=2,
    max_trials=10,
)


def _start_server(
    handler_cls: type[BaseHTTPRequestHandler],
) -> tuple[ThreadingHTTPServer, threading.Thread, str]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread, f"http://127.0.0.1:{server.server_port}"


def test_ollama_url_resolution_and_legacy_reexport(monkeypatch: pytest.MonkeyPatch) -> None:
    assert LegacyOllama is Ollama
    monkeypatch.delenv("OLLAMA_HOST", raising=False)

    assert Ollama("llama3").url == "http://127.0.0.1:11434/api/generate"
    assert Ollama("llama3", port=11435).url == "http://127.0.0.1:11435/api/generate"
    assert Ollama("llama3", host="gpu-box", port=11435).url == "http://gpu-box:11435/api/generate"

    monkeypatch.setenv("OLLAMA_HOST", "remote-ollama:11436")
    assert Ollama("llama3").url == "http://remote-ollama:11436/api/generate"
    monkeypatch.setenv("OLLAMA_HOST", "https://ollama.example.com/")
    assert Ollama("llama3").url == "https://ollama.example.com/api/generate"

    # Explicit host and base_url take precedence over OLLAMA_HOST.
    assert Ollama("llama3", host="10.0.0.2", port=11434).url == "http://10.0.0.2:11434/api/generate"
    assert (
        Ollama("llama3", host="10.0.0.2", base_url="http://override:8080/").url
        == "http://override:8080/api/generate"
    )


async def test_ollama_posts_expected_payload() -> None:
    captured: dict[str, Any] = {}

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers["Content-Length"])
            captured["path"] = self.path
            captured["body"] = json.loads(self.rfile.read(length))
            payload = json.dumps({"response": '{"x": 1}'}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, format: str, *args: object) -> None:
            return

    server, thread, base_url = _start_server(Handler)
    try:
        provider = Ollama("qwen2.5", base_url=base_url, num_predict=1024, timeout=5.0)
        schema = {"type": "object", "properties": {"x": {"type": "integer"}}}
        result = await provider("hello", schema, 42)
        assert result == '{"x": 1}'
        assert captured["path"] == "/api/generate"
        assert captured["body"]["model"] == "qwen2.5"
        assert captured["body"]["format"] == schema
        assert captured["body"]["options"] == {"seed": 42, "num_predict": 1024}
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


@pytest.mark.parametrize("json_mode", ["json_schema", "json_object", "none"])
async def test_openai_compatible_modes_headers_and_fence_stripping(
    json_mode: str,
) -> None:
    captured: dict[str, Any] = {}

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers["Content-Length"])
            captured["path"] = self.path
            captured["auth"] = self.headers.get("Authorization")
            captured["custom"] = self.headers.get("X-Title")
            captured["body"] = json.loads(self.rfile.read(length))
            content = '```json\n{"content": "ok", "rationale": "clean"}\n```'
            payload = json.dumps(
                {"choices": [{"message": {"role": "assistant", "content": content}}]}
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, format: str, *args: object) -> None:
            return

    server, thread, base_url = _start_server(Handler)
    try:
        secret = "sk-super-secret-value-12345"
        provider = OpenAICompatible(
            "gpt-4o-mini",
            base_url=f"{base_url}/v1",
            api_key=secret,
            max_tokens=512,
            temperature=0.2,
            json_mode=json_mode,  # type: ignore[arg-type]
            extra_headers={"X-Title": "swarm-test"},
            timeout=5.0,
        )
        assert secret not in repr(provider)
        schema = {
            "type": "object",
            "properties": {"content": {"type": "string"}, "rationale": {"type": "string"}},
            "required": ["content", "rationale"],
            "additionalProperties": False,
        }
        out = await provider("rewrite", schema, 7)
        assert json.loads(out) == {"content": "ok", "rationale": "clean"}
        assert captured["path"] == "/v1/chat/completions"
        assert captured["auth"] == f"Bearer {secret}"
        assert captured["custom"] == "swarm-test"
        assert captured["body"]["temperature"] == 0.2
        assert captured["body"]["max_tokens"] == 512
        assert captured["body"]["seed"] == 7
        if json_mode == "json_schema":
            assert captured["body"]["response_format"] == {
                "type": "json_schema",
                "json_schema": {"name": "proposal", "strict": True, "schema": schema},
            }
        elif json_mode == "json_object":
            assert captured["body"]["response_format"] == {"type": "json_object"}
            assert captured["body"]["messages"][0]["role"] == "system"
        else:
            assert "response_format" not in captured["body"]
            assert captured["body"]["messages"][0]["role"] == "system"
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


async def test_openai_compatible_loopback_keyless_and_no_key_leakage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    captured_auth: list[str | None] = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            self.rfile.read(int(self.headers["Content-Length"]))
            captured_auth.append(self.headers.get("Authorization"))
            payload = json.dumps({"choices": [{"message": {"content": '{"ok": true}'}}]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, format: str, *args: object) -> None:
            return

    server, thread, base_url = _start_server(Handler)
    try:
        local = OpenAICompatible("local-model", base_url=f"{base_url}/v1")
        assert await local("hi", {"type": "object"}, 1) == '{"ok": true}'
        assert captured_auth == [None]
    finally:
        server.shutdown()
        server.server_close()
        thread.join()

    # Non-loopback without API key fails clearly without leaking anything.
    remote = OpenAICompatible("gpt-4o", base_url="https://api.openai.com/v1")
    with pytest.raises(ValueError, match="OPENAI_API_KEY"):
        await remote("hi", {"type": "object"}, 1)

    # HTTP errors must never leak the secret key even if embedded in an error string.
    secret = "sk-leak-check-98765"

    async def boom(*args: object, **kwargs: object) -> httpx.Response:
        raise httpx.RequestError(f"upstream failed for token {secret}")

    monkeypatch.setattr(httpx.AsyncClient, "post", boom)
    with pytest.raises(httpx.HTTPError) as exc_info:
        await OpenAICompatible("gpt-4o", api_key=secret)("hi", {"type": "object"}, 1)
    assert secret not in str(exc_info.value)
    assert "[REDACTED]" in str(exc_info.value)


async def test_anthropic_forced_tool_use_and_headers() -> None:
    captured: dict[str, Any] = {}

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers["Content-Length"])
            captured["path"] = self.path
            captured["version"] = self.headers.get("anthropic-version")
            captured["key"] = self.headers.get("x-api-key")
            captured["body"] = json.loads(self.rfile.read(length))
            payload = json.dumps(
                {
                    "content": [
                        {"type": "text", "text": "thinking"},
                        {
                            "type": "tool_use",
                            "id": "toolu_1",
                            "name": "emit_proposal",
                            "input": {"content": "better", "rationale": "shorter"},
                        },
                    ]
                }
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, format: str, *args: object) -> None:
            return

    server, thread, base_url = _start_server(Handler)
    try:
        secret = "sk-ant-secret-xyz"
        provider = Anthropic(
            "claude-sonnet-4-20250514",
            api_key=secret,
            base_url=base_url,
            max_tokens=2048,
            timeout=5.0,
        )
        assert secret not in repr(provider)
        schema = {
            "type": "object",
            "properties": {"content": {"type": "string"}, "rationale": {"type": "string"}},
            "required": ["content", "rationale"],
            "additionalProperties": False,
        }
        raw = await provider("improve", schema, 9)
        assert json.loads(raw) == {"content": "better", "rationale": "shorter"}
        assert captured["path"] == "/v1/messages"
        assert captured["version"] == "2023-06-01"
        assert captured["key"] == secret
        assert captured["body"]["tool_choice"] == {"type": "tool", "name": "emit_proposal"}
        assert captured["body"]["tools"][0]["name"] == "emit_proposal"
        assert captured["body"]["tools"][0]["input_schema"] == schema
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


async def test_subprocess_agent_executes_parses_fences_and_times_out(tmp_path: Path) -> None:
    script = (
        "import json, os, sys; "
        "req = json.load(sys.stdin); "
        "val = ':'.join([str(req['prompt']), str(req['seed']), str(os.environ.get('AGENT_TAG'))]); "
        "out = {'content': val, 'rationale': 'from-agent'}; "
        "print('Note:' + chr(10) + '```json' + chr(10) + json.dumps(out) + chr(10) + '```')"
    )
    agent = SubprocessAgent(
        [sys.executable, "-c", script],
        cwd=tmp_path,
        env={"AGENT_TAG": "v1"},
        timeout=5.0,
    )
    raw = await agent("hello", {"type": "object"}, 12)
    assert json.loads(raw) == {"content": "hello:12:v1", "rationale": "from-agent"}

    failing = SubprocessAgent(
        [sys.executable, "-c", "import sys; sys.stderr.write('boom'); sys.exit(2)"]
    )
    with pytest.raises(ProviderError, match="boom"):
        await failing("hello", {"type": "object"}, 1)

    hanging = SubprocessAgent(
        [sys.executable, "-c", "import time; time.sleep(10)"],
        timeout=0.2,
    )
    with pytest.raises(TimeoutError):
        await hanging("hello", {"type": "object"}, 1)


async def test_code_diff_cumulative_multi_generation_edits(tmp_path: Path) -> None:
    base_source = (
        "LEARNING_RATE = 0.08\n"
        "WEIGHT_DECAY = 0.01\n"
        "\n"
        "def train():\n"
        "    steps = 10\n"
        "    return LEARNING_RATE * steps\n"
        "\n"
        "BATCH_SIZE = 32\n"
    )
    (tmp_path / "train.py").write_text(base_source, encoding="utf-8")
    seen_current_files: list[str] = []

    async def fake(prompt: str, schema: dict[str, Any], seed: int) -> str:
        ctx = json.loads(prompt)
        seen_current_files.append(ctx["source"]["current_file"])
        if len(seen_current_files) == 1:
            return json.dumps(
                {
                    "before": "LEARNING_RATE = 0.08",
                    "after": "LEARNING_RATE = 0.04",
                    "rationale": "halve learning rate",
                }
            )
        return json.dumps(
            {
                "before": "BATCH_SIZE = 32",
                "after": "BATCH_SIZE = 64",
                "rationale": "double batch size on top of gen 1",
            }
        )

    op = CodeDiff(fake, "minimize loss", path="train.py", source=base_source, revision="rev0")
    root = Candidate(candidate_id="root")

    (gen1,) = await op.propose(SPEC, [root], 1)
    assert gen1.diff and "LEARNING_RATE = 0.04" in gen1.diff
    assert gen1.source_revision == "rev0"

    (gen2,) = await op.propose(SPEC, [gen1], 1)
    # Gen 2 must have seen Gen 1's edited file content, not the stale base file!
    assert "LEARNING_RATE = 0.04" in seen_current_files[1]
    assert "LEARNING_RATE = 0.08" not in seen_current_files[1]

    # Gen 2's cumulative diff against base contains BOTH hunk A and hunk B!
    assert gen2.diff is not None
    assert "LEARNING_RATE = 0.04" in gen2.diff
    assert "BATCH_SIZE = 64" in gen2.diff

    subprocess.run(["git", "apply", "-"], cwd=tmp_path, input=gen2.diff, text=True, check=True)
    applied = (tmp_path / "train.py").read_text(encoding="utf-8")
    assert "LEARNING_RATE = 0.04" in applied
    assert "BATCH_SIZE = 64" in applied
    assert "LEARNING_RATE = 0.08" not in applied
    assert "BATCH_SIZE = 32" not in applied


async def test_code_diff_cumulative_no_trailing_newline_roundtrip(tmp_path: Path) -> None:
    base_source = "a = 1\nb = 2"
    (tmp_path / "noeol.py").write_text(base_source, encoding="utf-8")

    async def fake(prompt: str, schema: dict[str, Any], seed: int) -> str:
        ctx = json.loads(prompt)
        if "b = 2" in ctx["source"]["current_file"]:
            return json.dumps({"before": "b = 2", "after": "b = 3", "rationale": "gen1"})
        return json.dumps({"before": "a = 1", "after": "a = 10", "rationale": "gen2"})

    op = CodeDiff(fake, "edit", path="noeol.py", source=base_source, revision="rev0")
    (gen1,) = await op.propose(SPEC, [Candidate(candidate_id="root")], 1)
    (gen2,) = await op.propose(SPEC, [gen1], 1)
    assert gen2.diff is not None
    subprocess.run(["git", "apply", "-"], cwd=tmp_path, input=gen2.diff, text=True, check=True)
    assert (tmp_path / "noeol.py").read_text(encoding="utf-8") == "a = 10\nb = 3"


async def test_code_diff_multifile_from_repo_dir_and_path_validation(tmp_path: Path) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "model.py").write_text("HIDDEN = 64\n", encoding="utf-8")
    (tmp_path / "src" / "train.py").write_text("EPOCHS = 5\n", encoding="utf-8")
    (tmp_path / "secret.py").write_text("SECRET = 1\n", encoding="utf-8")

    call_count = 0

    async def fake(prompt: str, schema: dict[str, Any], seed: int) -> str:
        nonlocal call_count
        call_count += 1
        ctx = json.loads(prompt)
        if call_count == 1:
            assert set(ctx["source"]["current_files"]) == {"src/model.py", "src/train.py"}
            return json.dumps(
                {
                    "edits": [
                        {"path": "src/model.py", "before": "HIDDEN = 64", "after": "HIDDEN = 128"}
                    ],
                    "rationale": "widen hidden layer",
                }
            )
        if call_count in (2, 3):
            # Unauthorized path must be rejected on both initial attempt and retry.
            if call_count == 3:
                assert "secret.py" in ctx["previous_error"]
            return json.dumps(
                {
                    "edits": [{"path": "secret.py", "before": "SECRET = 1", "after": "SECRET = 2"}],
                    "rationale": "bad path",
                }
            )
        assert ctx["source"]["current_files"]["src/model.py"] == "HIDDEN = 128\n"
        return json.dumps(
            {
                "edits": [{"path": "src/train.py", "before": "EPOCHS = 5", "after": "EPOCHS = 10"}],
                "rationale": "train longer",
            }
        )

    op = CodeDiff(
        fake,
        "improve accuracy",
        repo_dir=tmp_path,
        paths=["src/model.py", "src/train.py"],
    )
    assert len(op.revision) == 64  # defaulted to SHA-256 content digest

    (gen1,) = await op.propose(SPEC, [Candidate(candidate_id="root")], 1)
    assert await op.propose(SPEC, [gen1], 1) == []
    assert op.errors == 1

    (gen2,) = await op.propose(SPEC, [gen1], 1)
    assert gen2.diff is not None
    subprocess.run(["git", "apply", "-"], cwd=tmp_path, input=gen2.diff, text=True, check=True)
    assert (tmp_path / "src" / "model.py").read_text(encoding="utf-8") == "HIDDEN = 128\n"
    assert (tmp_path / "src" / "train.py").read_text(encoding="utf-8") == "EPOCHS = 10\n"
    assert (tmp_path / "secret.py").read_text(encoding="utf-8") == "SECRET = 1\n"

    # Unsafe paths are rejected at construction.
    with pytest.raises(ValueError):
        CodeDiff(fake, "bad", repo_dir=tmp_path, paths=["../escape.py"])

    # In a git repo root, omitted revision defaults to git HEAD.
    git_dir = tmp_path / "git-repo"
    git_dir.mkdir()
    (git_dir / "main.py").write_text("X = 1\n", encoding="utf-8")
    subprocess.run(["git", "init", "-q"], cwd=git_dir, check=True)
    subprocess.run(["git", "add", "main.py"], cwd=git_dir, check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            "commit",
            "-q",
            "-m",
            "init",
        ],
        cwd=git_dir,
        check=True,
    )
    head = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=git_dir, capture_output=True, text=True, check=True
    ).stdout.strip()
    git_op = CodeDiff(fake, "improve", repo_dir=git_dir, path="main.py")
    assert git_op.revision == head


def test_search_options_wires_providers_and_repo_dir_paths(tmp_path: Path) -> None:
    (tmp_path / "a.py").write_text("X = 1\n", encoding="utf-8")
    (tmp_path / "b.py").write_text("Y = 2\n", encoding="utf-8")

    # OpenAI provider + multi-file CodeDiff loaded from repo_dir without inline source.
    opts = SearchOptions.model_validate(
        {
            "operators": ["llm-code-diff"],
            "provider": "openai",
            "model": "gpt-4o",
            "base_url": "http://127.0.0.1:8000/v1",
            "api_key_env": "CUSTOM_OPENAI_KEY",
            "max_tokens": 2048,
            "json_mode": "json_object",
            "objective": "reduce loss",
            "repo_dir": str(tmp_path),
            "paths": ["a.py", "b.py"],
        }
    )
    portfolio = opts.build(SPEC)
    op = portfolio.operators["llm-code-diff"]
    assert isinstance(op, CodeDiff)
    assert isinstance(op.generate, OpenAICompatible)
    assert op.generate.api_key_env == "CUSTOM_OPENAI_KEY"
    assert op.generate.json_mode == "json_object"
    assert op.paths == ("a.py", "b.py")

    # Anthropic provider + TextRewrite.
    anth_opts = SearchOptions.model_validate(
        {
            "operators": ["llm-text-rewrite"],
            "provider": "anthropic",
            "model": "claude-sonnet-4-20250514",
            "objective": "shorten",
        }
    )
    anth_op = anth_opts.build(SPEC).operators["llm-text-rewrite"]
    assert isinstance(anth_op, TextRewrite)
    assert isinstance(anth_op.generate, Anthropic)

    # SubprocessAgent provider + single path loaded from spec.task_dir automatically.
    agent_opts = SearchOptions.model_validate(
        {
            "operators": ["llm-code-diff"],
            "provider": "agent",
            "agent_command": [sys.executable, "-c", "pass"],
            "objective": "optimize",
            "path": "a.py",
        }
    )
    spec_with_dir = replace(SPEC, task_dir=str(tmp_path))
    agent_op = agent_opts.build(spec_with_dir).operators["llm-code-diff"]
    assert isinstance(agent_op, CodeDiff)
    assert isinstance(agent_op.generate, SubprocessAgent)
    assert agent_op.source == "X = 1\n"

    # Factory validation.
    with pytest.raises(ValueError):
        build_provider("openai", model=None)
    with pytest.raises(ValueError):
        build_provider("agent", agent_command=None)


async def test_agents_supports_new_providers_and_reports_sanitized_errors(tmp_path: Path) -> None:
    parser = argparse.ArgumentParser()
    agents.add_arguments(parser)
    cmd_str = shlex.join([sys.executable, "-c", "pass"])
    parsed = parser.parse_args(
        [
            "reporter",
            "camp",
            "--provider",
            "agent",
            "--agent-command",
            cmd_str,
        ]
    )
    assert parsed.provider == "agent"
    assert shlex.split(parsed.agent_command) == [sys.executable, "-c", "pass"]

    agent_script = (
        "import json, sys; "
        "req = json.load(sys.stdin); "
        "print(json.dumps({'summary': 'agent-ok:' + str(req['seed'])}))"
    )
    ok_reply = await agents.ask_agent(
        "reporter",
        {"campaign": "c1", "purpose": "test"},
        model=None,
        provider="agent",
        agent_command=[sys.executable, "-c", agent_script],
        timeout=5,
        jobs=tmp_path,
        seed=3,
    )
    assert ok_reply == {"role": "reporter", "status": "ok", "advice": {"summary": "agent-ok:3"}}

    fail_script = "import sys; sys.stderr.write('custom failure detail\nline2'); sys.exit(1)"
    fail_reply = await agents.ask_agent(
        "reporter",
        {"campaign": "c1", "purpose": "test"},
        model=None,
        provider="agent",
        agent_command=[sys.executable, "-c", fail_script],
        timeout=5,
        jobs=tmp_path,
    )
    assert fail_reply["status"] == "failed"
    assert "Agent response failed: ProviderError:" in fail_reply["error"]
    assert "custom failure detail" in fail_reply["error"]


async def test_openai_compatible_retries_429_with_retry_after_and_tracks_usage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    attempts = 0
    sleeps: list[float] = []

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            nonlocal attempts
            attempts += 1
            self.rfile.read(int(self.headers["Content-Length"]))
            if attempts == 1:
                body = b'{"error": "rate limited"}'
                self.send_response(429)
                self.send_header("Retry-After", "2.5")
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if attempts == 2:
                body = b'{"error": "rate limited again"}'
                self.send_response(429)
                self.send_header("Retry-After", "120")
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            payload = json.dumps(
                {
                    "choices": [
                        {"message": {"content": '{"content": "ok", "rationale": "retry"}'}}
                    ],
                    "usage": {"prompt_tokens": 18, "completion_tokens": 6},
                }
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, format: str, *args: object) -> None:
            return

    server, thread, base_url = _start_server(Handler)
    try:
        provider = OpenAICompatible(
            "gpt-4o-mini",
            base_url=f"{base_url}/v1",
            api_key="sk-test",
            max_retries=3,
            retry_base_delay=0.25,
            timeout=5.0,
        )
        out = await provider("improve", {"type": "object"}, 1)
        assert json.loads(out) == {"content": "ok", "rationale": "retry"}
        assert attempts == 3
        # First Retry-After respected verbatim; second capped cleanly at 30.0s.
        assert sleeps == [pytest.approx(2.5), pytest.approx(30.0)]
        assert provider.usage.to_dict() == {"requests": 1, "input_tokens": 18, "output_tokens": 6}
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


async def test_providers_recover_from_503_and_transport_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sleeps: list[float] = []

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)

    # 1. Anthropic recovers from 503 with exponential backoff + jitter.
    anth_calls = 0

    class AnthHandler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            nonlocal anth_calls
            anth_calls += 1
            self.rfile.read(int(self.headers["Content-Length"]))
            if anth_calls == 1:
                self.send_response(503)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            payload = json.dumps(
                {
                    "content": [
                        {
                            "type": "tool_use",
                            "id": "tu_1",
                            "name": "emit_proposal",
                            "input": {"content": "recovered", "rationale": "503"},
                        }
                    ],
                    "usage": {"input_tokens": 40, "output_tokens": 10},
                }
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, format: str, *args: object) -> None:
            return

    server, thread, base_url = _start_server(AnthHandler)
    try:
        anth = Anthropic(
            "claude-sonnet-4-20250514",
            api_key="sk-ant",
            base_url=base_url,
            max_retries=2,
            retry_base_delay=0.5,
            timeout=5.0,
        )
        out = await anth("improve", {"type": "object"}, 1)
        assert json.loads(out) == {"content": "recovered", "rationale": "503"}
        assert anth_calls == 2
        assert len(sleeps) == 1 and 0.5 <= sleeps[0] <= 0.625
        assert anth.usage.to_dict() == {"requests": 1, "input_tokens": 40, "output_tokens": 10}
    finally:
        server.shutdown()
        server.server_close()
        thread.join()

    # 2. Ollama recovers from transient 503 + TransportError.
    ollama_calls = 0

    class OllamaHandler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            nonlocal ollama_calls
            ollama_calls += 1
            self.rfile.read(int(self.headers["Content-Length"]))
            if ollama_calls == 1:
                self.send_response(503)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            payload = json.dumps(
                {"response": '{"ok": true}', "prompt_eval_count": 15, "eval_count": 5}
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, format: str, *args: object) -> None:
            return

    server2, thread2, base_url2 = _start_server(OllamaHandler)
    try:
        sleeps.clear()
        orig_post = httpx.AsyncClient.post
        injected_transport_err = False

        async def flaky_post(self: httpx.AsyncClient, *args: Any, **kwargs: Any) -> httpx.Response:
            nonlocal injected_transport_err
            if not injected_transport_err:
                injected_transport_err = True
                raise httpx.ConnectError("transient connection reset")
            return await orig_post(self, *args, **kwargs)

        monkeypatch.setattr(httpx.AsyncClient, "post", flaky_post)
        ollama = Ollama(
            "qwen2.5",
            base_url=base_url2,
            max_retries=3,
            retry_base_delay=0.2,
            timeout=5.0,
        )
        assert await ollama("hello", {"type": "object"}, 1) == '{"ok": true}'
        assert ollama_calls == 2
        assert len(sleeps) == 2
        assert 0.2 <= sleeps[0] <= 0.25
        assert 0.4 <= sleeps[1] <= 0.5
        assert ollama.usage.to_dict() == {"requests": 1, "input_tokens": 15, "output_tokens": 5}
    finally:
        server2.shutdown()
        server2.server_close()
        thread2.join()


async def test_provider_max_retries_exhaustion_and_no_retry_on_400(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sleeps: list[float] = []

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)

    status_to_return = 429
    calls = 0

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            nonlocal calls
            calls += 1
            self.rfile.read(int(self.headers["Content-Length"]))
            body = b'{"error": "fail"}'
            self.send_response(status_to_return)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:
            return

    server, thread, base_url = _start_server(Handler)
    try:
        provider = OpenAICompatible(
            "gpt-4o-mini",
            base_url=f"{base_url}/v1",
            api_key="sk-test",
            max_retries=2,
            retry_base_delay=0.1,
            timeout=5.0,
        )
        with pytest.raises(httpx.HTTPStatusError) as exc_info:
            await provider("hi", {"type": "object"}, 1)
        assert exc_info.value.response.status_code == 429
        assert calls == 3
        assert len(sleeps) == 2
        assert provider.usage.requests == 0

        # Non-retryable 400 fails immediately without sleeping or retrying.
        status_to_return = 400
        calls = 0
        sleeps.clear()
        with pytest.raises(httpx.HTTPStatusError) as bad_req:
            await provider("hi", {"type": "object"}, 2)
        assert bad_req.value.response.status_code == 400
        assert calls == 1
        assert sleeps == []

        # Validation rejects negative max_retries / retry_base_delay.
        with pytest.raises(ValueError, match="max_retries"):
            OpenAICompatible("gpt-4o", max_retries=-1)
        with pytest.raises(ValueError, match="retry_base_delay"):
            Anthropic("claude", retry_base_delay=-0.5)
        with pytest.raises(ValueError, match="retry_base_delay"):
            Ollama("qwen2.5", retry_base_delay=float("nan"))
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


async def test_gemini_and_openrouter_presets_in_factory_config_and_agents() -> None:
    gemini = build_provider("gemini", model="gemini-2.5-flash")
    assert isinstance(gemini, OpenAICompatible)
    assert gemini.base_url == "https://generativelanguage.googleapis.com/v1beta/openai"
    assert gemini.url == "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions"
    assert gemini.api_key_env == "GEMINI_API_KEY"
    assert gemini.max_retries == 3
    assert gemini.retry_base_delay == pytest.approx(0.5)

    openrouter = build_provider(
        "openrouter",
        model="anthropic/claude-sonnet-4",
        max_retries=5,
        retry_base_delay=0.25,
    )
    assert isinstance(openrouter, OpenAICompatible)
    assert openrouter.base_url == "https://openrouter.ai/api/v1"
    assert openrouter.url == "https://openrouter.ai/api/v1/chat/completions"
    assert openrouter.api_key_env == "OPENROUTER_API_KEY"
    assert openrouter.max_retries == 5
    assert openrouter.retry_base_delay == pytest.approx(0.25)

    with pytest.raises(ValueError, match="gemini provider requires a model"):
        build_provider("gemini", model=None)
    with pytest.raises(ValueError, match="openrouter provider requires a model"):
        build_provider("openrouter", model=None)

    # SearchOptions wires both presets cleanly.
    gem_op = (
        SearchOptions.model_validate(
            {
                "operators": ["llm-text-rewrite"],
                "provider": "gemini",
                "model": "gemini-2.5-pro",
                "objective": "reduce loss",
                "max_retries": 4,
                "retry_base_delay": 0.2,
            }
        )
        .build(SPEC)
        .operators["llm-text-rewrite"]
    )
    assert isinstance(gem_op, TextRewrite)
    assert isinstance(gem_op.generate, OpenAICompatible)
    assert gem_op.generate.api_key_env == "GEMINI_API_KEY"
    assert gem_op.generate.base_url == "https://generativelanguage.googleapis.com/v1beta/openai"
    assert gem_op.generate.max_retries == 4
    assert gem_op.generate.retry_base_delay == pytest.approx(0.2)

    or_op = (
        SearchOptions.model_validate(
            {
                "operators": ["llm-text-rewrite"],
                "provider": "openrouter",
                "model": "openai/gpt-4o",
                "objective": "reduce loss",
            }
        )
        .build(SPEC)
        .operators["llm-text-rewrite"]
    )
    assert isinstance(or_op, TextRewrite)
    assert isinstance(or_op.generate, OpenAICompatible)
    assert or_op.generate.api_key_env == "OPENROUTER_API_KEY"
    assert or_op.generate.base_url == "https://openrouter.ai/api/v1"

    # agents CLI parser and ask_agent accept gemini and openrouter.
    parser = argparse.ArgumentParser()
    agents.add_arguments(parser)
    for preset in ("gemini", "openrouter"):
        parsed = parser.parse_args(
            ["reporter", "camp", "--provider", preset, "--model", "demo-model"]
        )
        assert parsed.provider == preset

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            self.rfile.read(int(self.headers["Content-Length"]))
            payload = json.dumps(
                {"choices": [{"message": {"content": json.dumps({"summary": "preset-ok"})}}]}
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, format: str, *args: object) -> None:
            return

    server, thread, base_url = _start_server(Handler)
    try:
        for preset in ("gemini", "openrouter"):
            reply = await agents.ask_agent(
                "reporter",
                {"campaign": "c1", "purpose": "test"},
                model="demo-model",
                provider=preset,
                base_url=f"{base_url}/v1",
                timeout=5,
            )
            assert reply == {"role": "reporter", "status": "ok", "advice": {"summary": "preset-ok"}}
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


async def test_mistral_deepseek_xai_presets_and_heterogeneous_model_specs() -> None:
    expected_presets = {
        "mistral": ("https://api.mistral.ai/v1", "MISTRAL_API_KEY", "deepseek-v4-1-flash-1017"),
        "deepseek": ("https://api.deepseek.com/v1", "DEEPSEEK_API_KEY", "deepseek-flash"),
        "xai": ("https://api.x.ai/v1", "XAI_API_KEY", "grok-3"),
    }
    for name in (
        "openai",
        "gemini",
        "openrouter",
        "anthropic",
        "ollama",
        "claude-cli",
        "codex-cli",
        "agent",
    ):
        assert name in PROVIDER_NAMES
    for name, (base_url, api_key_env, model) in expected_presets.items():
        assert name in PROVIDER_NAMES
        provider = build_provider(name, model=model)  # type: ignore[arg-type]
        assert isinstance(provider, OpenAICompatible)
        assert provider.base_url == base_url
        assert provider.url == f"{base_url}/chat/completions"
        assert provider.api_key_env == api_key_env
        assert provider.model == model
        with pytest.raises(ValueError, match=f"{name} provider requires a model"):
            build_provider(name, model=None)  # type: ignore[arg-type]
        cfg = VerifierConfig(audit_provider=name, audit_model=model)  # type: ignore[arg-type]
        assert cfg.audit_provider == name

    # Model spec parsing and heterogeneous search.models pool.
    parsed = _parse_model_entry("mistral:deepseek-v4-1-flash-1017")
    assert parsed == ModelConfig(provider="mistral", model="deepseek-v4-1-flash-1017")
    portfolio = SearchOptions.model_validate(
        {
            "objective": "reduce loss",
            "models": [
                "mistral:deepseek-v4-1-flash-1017",
                "deepseek:deepseek-flash",
                "openai:gpt-5.4-mini",
                "xai:grok-3",
            ],
        }
    ).build(SPEC)
    expected_arms = {
        "llm-text-rewrite@mistral:deepseek-v4-1-flash-1017": (
            "https://api.mistral.ai/v1",
            "MISTRAL_API_KEY",
            "deepseek-v4-1-flash-1017",
        ),
        "llm-text-rewrite@deepseek:deepseek-flash": (
            "https://api.deepseek.com/v1",
            "DEEPSEEK_API_KEY",
            "deepseek-flash",
        ),
        "llm-text-rewrite@openai:gpt-5.4-mini": (
            "https://api.openai.com/v1",
            "OPENAI_API_KEY",
            "gpt-5.4-mini",
        ),
        "llm-text-rewrite@xai:grok-3": (
            "https://api.x.ai/v1",
            "XAI_API_KEY",
            "grok-3",
        ),
    }
    assert set(portfolio.operators) == set(expected_arms)
    for arm_name, (base_url, api_key_env, model) in expected_arms.items():
        op = portfolio.operators[arm_name]
        assert isinstance(op, TextRewrite)
        assert isinstance(op.generate, OpenAICompatible)
        assert op.generate.base_url == base_url
        assert op.generate.api_key_env == api_key_env
        assert op.generate.model == model

    # agents CLI parser and ask_agent accept mistral, deepseek, and xai.
    parser = argparse.ArgumentParser()
    agents.add_arguments(parser)
    for preset in ("mistral", "deepseek", "xai"):
        cli_args = parser.parse_args(
            ["reporter", "camp", "--provider", preset, "--model", "demo-model"]
        )
        assert cli_args.provider == preset

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            self.rfile.read(int(self.headers["Content-Length"]))
            payload = json.dumps(
                {"choices": [{"message": {"content": json.dumps({"summary": "preset-ok"})}}]}
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, format: str, *args: object) -> None:
            return

    server, thread, base_url = _start_server(Handler)
    try:
        for preset in ("mistral", "deepseek", "xai"):
            reply = await agents.ask_agent(
                "reporter",
                {"campaign": "c1", "purpose": "test"},
                model="demo-model",
                provider=preset,
                base_url=f"{base_url}/v1",
                timeout=5,
            )
            assert reply == {"role": "reporter", "status": "ok", "advice": {"summary": "preset-ok"}}
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


@pytest.mark.parametrize(
    ("status_code", "error_payload"),
    [
        (
            400,
            {
                "error": {
                    "message": (
                        "Failed to deserialize: response_format: unknown variant 'json_schema', "
                        "expected 'text' or 'json_object'"
                    )
                }
            },
        ),
        (
            422,
            {
                "detail": [
                    {
                        "loc": ["body", "response_format", "type"],
                        "msg": "json_schema is not supported for deepseek-v4-1-flash-1017",
                    }
                ]
            },
        ),
    ],
)
async def test_openai_compatible_json_schema_falls_back_to_json_object_and_remembers(
    status_code: int,
    error_payload: dict[str, Any],
) -> None:
    seen_formats: list[dict[str, Any]] = []
    seen_messages: list[list[dict[str, Any]]] = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers["Content-Length"])
            req = json.loads(self.rfile.read(length).decode())
            rf = req.get("response_format") or {}
            seen_formats.append(rf)
            seen_messages.append(req.get("messages") or [])
            if rf.get("type") == "json_schema":
                body = json.dumps(error_payload).encode()
                self.send_response(status_code)
            else:
                body = json.dumps(
                    {
                        "choices": [{"message": {"content": json.dumps({"ok": True})}}],
                        "usage": {"prompt_tokens": 12, "completion_tokens": 4},
                    }
                ).encode()
                self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:
            return

    server, thread, base_url = _start_server(Handler)
    try:
        provider = OpenAICompatible(
            "deepseek-v4-1-flash-1017",
            base_url=f"{base_url}/v1",
            api_key="sk-secret-fallback-token",
            json_mode="json_schema",
            timeout=5.0,
        )
        schema = {"type": "object", "properties": {"ok": {"type": "boolean"}}}
        first = await provider("first prompt", schema, 1)
        assert first == '{"ok": true}'
        assert provider.json_mode == "json_object"
        assert [fmt.get("type") for fmt in seen_formats] == ["json_schema", "json_object"]
        assert seen_messages[1][0]["role"] == "system"
        assert json.dumps(schema) in seen_messages[1][0]["content"]
        assert provider.usage.to_dict() == {"requests": 1, "input_tokens": 12, "output_tokens": 4}

        # Subsequent calls reuse json_object directly without paying an extra 400/422.
        second = await provider("second prompt", schema, 2)
        assert second == '{"ok": true}'
        assert [fmt.get("type") for fmt in seen_formats] == [
            "json_schema",
            "json_object",
            "json_object",
        ]
        assert provider.usage.to_dict() == {"requests": 2, "input_tokens": 24, "output_tokens": 8}
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


async def test_openai_compatible_fallback_skips_unrelated_422_and_never_leaks_key() -> None:
    calls = 0
    secret = "sk-never-leak-me-999"
    mode = "unrelated_422"

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            nonlocal calls
            calls += 1
            length = int(self.headers["Content-Length"])
            req = json.loads(self.rfile.read(length).decode())
            rf_type = (req.get("response_format") or {}).get("type")
            if mode == "unrelated_422":
                body = json.dumps({"detail": "max_tokens exceeds model limit"}).encode()
                self.send_response(422)
            elif rf_type == "json_schema":
                body = json.dumps({"error": "response_format json_schema unsupported"}).encode()
                self.send_response(400)
            else:
                body = json.dumps({"error": "json_object also rejected"}).encode()
                self.send_response(400)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:
            return

    server, thread, base_url = _start_server(Handler)
    try:
        provider = OpenAICompatible(
            "deepseek-flash",
            base_url=f"{base_url}/v1",
            api_key=secret,
            timeout=5.0,
        )
        with pytest.raises(httpx.HTTPStatusError) as exc_info:
            await provider("hi", {"type": "object"}, 1)
        assert exc_info.value.response.status_code == 422
        assert calls == 1
        assert provider.json_mode == "json_schema"
        assert secret not in str(exc_info.value)

        # Fallback failure propagates cleanly without leaking the secret (even if in URL).
        mode = "both_fail"
        calls = 0
        provider_with_key_in_url = OpenAICompatible(
            "deepseek-flash",
            base_url=f"{base_url}/{secret}/v1",
            api_key=secret,
            timeout=5.0,
        )
        with pytest.raises(httpx.HTTPError) as fallback_exc:
            await provider_with_key_in_url("hi", {"type": "object"}, 2)
        assert secret not in str(fallback_exc.value)
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def test_mistral_preset_uses_random_seed_and_openai_falls_back_to_max_completion_tokens(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MISTRAL_API_KEY", "test-mistral-secret")
    monkeypatch.setenv("OPENAI_API_KEY", "test-openai-secret")

    mistral = build_provider("mistral", model="deepseek-v4-1-flash-1017", max_tokens=256)
    assert isinstance(mistral, OpenAICompatible)
    assert mistral.seed_param == "random_seed"
    body = mistral._build_body("hi", {"type": "object"}, 7)
    assert body["random_seed"] == 7
    assert "seed" not in body

    seen: list[dict[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content.decode("utf-8"))
        seen.append(payload)
        if "max_tokens" in payload:
            return httpx.Response(
                400,
                json={
                    "error": {
                        "message": (
                            "Unsupported parameter: 'max_tokens' is not supported. "
                            "Use 'max_completion_tokens' instead."
                        ),
                        "param": "max_tokens",
                    }
                },
                request=request,
            )
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": '{"ok": true}'}}],
                "usage": {"prompt_tokens": 5, "completion_tokens": 3},
            },
            request=request,
        )

    transport = httpx.MockTransport(handler)
    real_client = httpx.AsyncClient

    def patched_client(*args: object, **kwargs: object) -> httpx.AsyncClient:
        kwargs["transport"] = transport
        return real_client(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(httpx, "AsyncClient", patched_client)
    openai = build_provider("openai", model="gpt-5.4-mini", max_tokens=256)
    assert isinstance(openai, OpenAICompatible)
    out1 = asyncio.run(openai("hi", {"type": "object"}, 1))
    out2 = asyncio.run(openai("hi", {"type": "object"}, 2))
    assert out1 == '{"ok": true}'
    assert out2 == '{"ok": true}'
    assert openai.max_tokens_param == "max_completion_tokens"
    assert len(seen) == 3
    assert "max_tokens" in seen[0]
    assert "max_completion_tokens" in seen[1] and "max_tokens" not in seen[1]
    assert "max_completion_tokens" in seen[2] and "max_tokens" not in seen[2]
