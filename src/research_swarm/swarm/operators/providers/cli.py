"""Subprocess and native CLI providers: SubprocessAgent, ClaudeCLI, and CodexCLI."""

from __future__ import annotations

import json
import math
import os
import subprocess
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from research_swarm.swarm.operators.providers.base import (
    ProviderError,
    UsageTotals,
    _non_negative_int,
    _strip_code_fences,
)
from research_swarm.swarm.process import run_async


class SubprocessAgent:
    def __init__(
        self,
        command: Sequence[str],
        *,
        cwd: Path | None = None,
        env: Mapping[str, str] | None = None,
        timeout: float = 300.0,
    ) -> None:
        if not command or any(not part for part in command):
            raise ValueError("SubprocessAgent command must be a non-empty sequence of strings")
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("timeout must be finite and positive")
        self.command = tuple(command)
        self.cwd = cwd
        self.env = dict(env) if env is not None else None
        self.timeout = timeout
        self.usage = UsageTotals()

    def __repr__(self) -> str:
        return f"SubprocessAgent(command={self.command!r}, cwd={self.cwd!r})"

    async def __call__(self, prompt: str, schema: dict[str, Any], seed: int) -> str:
        payload = json.dumps({"prompt": prompt, "schema": schema, "seed": seed}).encode("utf-8")
        merged_env = {**os.environ, **self.env} if self.env is not None else None
        try:
            completed = await run_async(
                self.command,
                timeout=self.timeout,
                input=payload,
                cwd=self.cwd,
                env=merged_env,
            )
        except subprocess.TimeoutExpired as exc:
            raise TimeoutError(f"Agent command timed out after {self.timeout}s") from exc

        if completed.returncode != 0:
            stderr = (completed.stderr or b"").decode("utf-8", errors="replace").strip()[:512]
            detail = f": {stderr}" if stderr else ""
            raise ProviderError(f"Agent command exited with status {completed.returncode}{detail}")

        raw = (completed.stdout or b"").decode("utf-8", errors="replace")
        cleaned = _strip_code_fences(raw)
        try:
            parsed = json.loads(cleaned)
        except json.JSONDecodeError as exc:
            raise ProviderError("Agent command stdout did not contain valid JSON") from exc
        if not isinstance(parsed, dict):
            raise ProviderError("Agent command stdout must be a JSON object")
        usage = parsed.get("usage")
        if isinstance(usage, Mapping):
            in_tokens = usage.get("input_tokens")
            if in_tokens is None:
                in_tokens = usage.get("prompt_tokens")
            out_tokens = usage.get("output_tokens")
            if out_tokens is None:
                out_tokens = usage.get("completion_tokens")
            self.usage.record(
                requests=1,
                input_tokens=_non_negative_int(in_tokens),
                output_tokens=_non_negative_int(out_tokens),
            )
            schema_props = schema.get("properties")
            if not (isinstance(schema_props, Mapping) and "usage" in schema_props):
                parsed = {k: v for k, v in parsed.items() if k != "usage"}
        else:
            self.usage.record(requests=1)
        return json.dumps(parsed)


def _format_cli_prompt(prompt: str, schema: dict[str, Any], seed: int) -> str:
    return (
        f"{prompt}\n\n"
        f"Seed: {seed}\n\n"
        "Respond ONLY with a single valid JSON object conforming to this JSON Schema "
        "(no prose, no markdown fences):\n" + json.dumps(schema, sort_keys=True)
    )


def _extract_usage_counts(usage: Mapping[str, Any]) -> tuple[int, int]:
    in_raw = usage.get("input_tokens")
    if in_raw is None:
        in_raw = usage.get("prompt_tokens")
    input_tokens = (
        _non_negative_int(in_raw)
        + _non_negative_int(usage.get("cache_creation_input_tokens"))
        + _non_negative_int(usage.get("cache_read_input_tokens"))
    )
    out_raw = usage.get("output_tokens")
    if out_raw is None:
        out_raw = usage.get("completion_tokens")
    output_tokens = _non_negative_int(out_raw)
    return input_tokens, output_tokens


def _extract_text_value(value: Any) -> str | None:
    if isinstance(value, str):
        return value if value.strip() else None
    if isinstance(value, list):
        parts = [
            part["text"]
            for part in value
            if isinstance(part, Mapping) and isinstance(part.get("text"), str)
        ]
        joined = "".join(parts)
        return joined if joined.strip() else None
    return None


def _extract_codex_message(event: Mapping[str, Any]) -> str | None:
    item = event.get("item")
    if isinstance(item, Mapping):
        item_type = item.get("type")
        if item_type in ("agent_message", "assistant_message") or (
            item_type == "message" and item.get("role", "assistant") == "assistant"
        ):
            for key in ("text", "content", "message"):
                extracted = _extract_text_value(item.get(key))
                if extracted is not None:
                    return extracted

    event_type = event.get("type")
    if event_type in ("agent_message", "assistant_message", "response.output_text.done", "result"):
        for key in ("text", "message", "result", "content"):
            extracted = _extract_text_value(event.get(key))
            if extracted is not None:
                return extracted
    elif event_type == "message" and event.get("role") == "assistant":
        for key in ("text", "content"):
            extracted = _extract_text_value(event.get(key))
            if extracted is not None:
                return extracted

    msg = event.get("msg")
    if isinstance(msg, Mapping) and msg.get("type") == "agent_message":
        for key in ("message", "text", "content"):
            extracted = _extract_text_value(msg.get(key))
            if extracted is not None:
                return extracted
    return None


def _extract_codex_error(event: Mapping[str, Any]) -> str | None:
    if event.get("type") not in ("error", "turn.failed"):
        return None
    err = event.get("error")
    if isinstance(err, Mapping):
        err_msg = err.get("message")
        if isinstance(err_msg, str) and err_msg.strip():
            return err_msg.strip()
    if isinstance(err, str) and err.strip():
        return err.strip()
    msg = event.get("message")
    if isinstance(msg, str) and msg.strip():
        return msg.strip()
    return "unknown error"


def _parse_codex_events(raw: str) -> list[dict[str, Any]]:
    lines = [line.strip() for line in raw.splitlines() if line.strip()]
    if not lines:
        raise ProviderError("Codex CLI stdout was empty")

    line_events: list[dict[str, Any]] = []
    all_lines_valid = True
    for line in lines:
        try:
            item = json.loads(line)
        except json.JSONDecodeError:
            all_lines_valid = False
            continue
        if isinstance(item, dict):
            line_events.append(item)
        else:
            all_lines_valid = False

    if all_lines_valid and line_events:
        return line_events

    cleaned = _strip_code_fences(raw)
    try:
        single = json.loads(cleaned)
    except json.JSONDecodeError:
        single = None
    if isinstance(single, dict):
        return [single]
    if line_events:
        return line_events
    raise ProviderError("Codex CLI stdout did not contain valid JSON")


class ClaudeCLI:
    """Native provider invoking Claude Code CLI directly via claude -p --output-format json."""

    def __init__(
        self,
        model: str | None = None,
        *,
        binary: str = "claude",
        extra_args: Sequence[str] = (),
        cwd: Path | None = None,
        env: Mapping[str, str] | None = None,
        timeout: float = 300.0,
    ) -> None:
        if not binary or not binary.strip():
            raise ValueError("ClaudeCLI binary must be non-empty")
        if model is not None and not model.strip():
            raise ValueError("ClaudeCLI model must be non-empty when provided")
        if any(not isinstance(arg, str) or not arg for arg in extra_args):
            raise ValueError("extra_args entries must be non-empty strings")
        if isinstance(timeout, bool) or not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("timeout must be finite and positive")
        self.model = model.strip() if model is not None else None
        self.binary = binary.strip()
        self.extra_args = tuple(extra_args)
        self.cwd = cwd
        self.env = dict(env) if env is not None else None
        self.timeout = timeout
        self.usage = UsageTotals()

    def __repr__(self) -> str:
        return f"ClaudeCLI(model={self.model!r}, binary={self.binary!r}, cwd={self.cwd!r})"

    async def __call__(self, prompt: str, schema: dict[str, Any], seed: int) -> str:
        prompt_with_schema = _format_cli_prompt(prompt, schema, seed)
        argv: list[str] = [self.binary, "-p", "--output-format", "json"]
        if self.model is not None:
            argv.extend(["--model", self.model])
        argv.extend(self.extra_args)
        argv.append(prompt_with_schema)
        merged_env = {**os.environ, **self.env} if self.env is not None else None
        try:
            completed = await run_async(
                argv,
                timeout=self.timeout,
                cwd=self.cwd,
                env=merged_env,
            )
        except subprocess.TimeoutExpired as exc:
            raise TimeoutError(f"Claude CLI timed out after {self.timeout}s") from exc
        except OSError as exc:
            raise ProviderError(f"Claude CLI failed to start: {exc}") from exc

        if completed.returncode != 0:
            stderr = (completed.stderr or b"").decode("utf-8", errors="replace").strip()
            if not stderr:
                stderr = (completed.stdout or b"").decode("utf-8", errors="replace").strip()
            detail = f": {stderr[:512]}" if stderr else ""
            raise ProviderError(f"Claude CLI exited with status {completed.returncode}{detail}")

        raw = (completed.stdout or b"").decode("utf-8", errors="replace")
        cleaned = _strip_code_fences(raw)
        try:
            parsed = json.loads(cleaned)
        except json.JSONDecodeError as exc:
            raise ProviderError("Claude CLI stdout did not contain valid JSON") from exc
        if not isinstance(parsed, dict):
            raise ProviderError("Claude CLI stdout must be a JSON object")

        if parsed.get("is_error") is True:
            err_detail = str(parsed.get("result") or parsed.get("error") or "unknown error")[:512]
            raise ProviderError(f"Claude CLI reported an error: {err_detail}")

        usage = parsed.get("usage")
        if isinstance(usage, Mapping):
            in_tokens, out_tokens = _extract_usage_counts(usage)
            self.usage.record(requests=1, input_tokens=in_tokens, output_tokens=out_tokens)
        else:
            self.usage.record(requests=1)

        schema_props = schema.get("properties")
        result_is_schema_field = isinstance(schema_props, Mapping) and "result" in schema_props
        if "result" in parsed and not result_is_schema_field:
            result_val = parsed["result"]
            if isinstance(result_val, Mapping):
                return json.dumps(result_val)
            if isinstance(result_val, str):
                inner = _strip_code_fences(result_val)
                if not inner:
                    raise ProviderError("Claude CLI envelope contained an empty result")
                try:
                    inner_parsed = json.loads(inner)
                except json.JSONDecodeError as exc:
                    raise ProviderError("Claude CLI result did not contain valid JSON") from exc
                if not isinstance(inner_parsed, dict):
                    raise ProviderError("Claude CLI result must be a JSON object")
                return json.dumps(inner_parsed)
            raise ProviderError("Claude CLI envelope contained an unsupported result type")

        if not (isinstance(schema_props, Mapping) and "usage" in schema_props):
            parsed = {k: v for k, v in parsed.items() if k != "usage"}
        return json.dumps(parsed)


class CodexCLI:
    """Native provider invoking OpenAI Codex CLI directly via codex exec --json."""

    def __init__(
        self,
        model: str | None = None,
        *,
        binary: str = "codex",
        extra_args: Sequence[str] = (),
        cwd: Path | None = None,
        env: Mapping[str, str] | None = None,
        timeout: float = 300.0,
    ) -> None:
        if not binary or not binary.strip():
            raise ValueError("CodexCLI binary must be non-empty")
        if model is not None and not model.strip():
            raise ValueError("CodexCLI model must be non-empty when provided")
        if any(not isinstance(arg, str) or not arg for arg in extra_args):
            raise ValueError("extra_args entries must be non-empty strings")
        if isinstance(timeout, bool) or not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("timeout must be finite and positive")
        self.model = model.strip() if model is not None else None
        self.binary = binary.strip()
        self.extra_args = tuple(extra_args)
        self.cwd = cwd
        self.env = dict(env) if env is not None else None
        self.timeout = timeout
        self.usage = UsageTotals()

    def __repr__(self) -> str:
        return f"CodexCLI(model={self.model!r}, binary={self.binary!r}, cwd={self.cwd!r})"

    async def __call__(self, prompt: str, schema: dict[str, Any], seed: int) -> str:
        prompt_with_schema = _format_cli_prompt(prompt, schema, seed)
        argv: list[str] = [self.binary, "exec", "--json"]
        if self.model is not None:
            argv.extend(["-m", self.model])
        argv.extend(self.extra_args)
        argv.append(prompt_with_schema)
        merged_env = {**os.environ, **self.env} if self.env is not None else None
        try:
            completed = await run_async(
                argv,
                timeout=self.timeout,
                cwd=self.cwd,
                env=merged_env,
            )
        except subprocess.TimeoutExpired as exc:
            raise TimeoutError(f"Codex CLI timed out after {self.timeout}s") from exc
        except OSError as exc:
            raise ProviderError(f"Codex CLI failed to start: {exc}") from exc

        if completed.returncode != 0:
            stderr = (completed.stderr or b"").decode("utf-8", errors="replace").strip()
            if not stderr:
                stderr = (completed.stdout or b"").decode("utf-8", errors="replace").strip()
            detail = f": {stderr[:512]}" if stderr else ""
            raise ProviderError(f"Codex CLI exited with status {completed.returncode}{detail}")

        raw = (completed.stdout or b"").decode("utf-8", errors="replace")
        events = _parse_codex_events(raw)

        total_in = 0
        total_out = 0
        last_text: str | None = None
        last_error: str | None = None
        for event in events:
            usage = event.get("usage")
            if isinstance(usage, Mapping):
                in_tok, out_tok = _extract_usage_counts(usage)
                total_in += in_tok
                total_out += out_tok
            msg_text = _extract_codex_message(event)
            if msg_text is not None:
                last_text = msg_text
            err_text = _extract_codex_error(event)
            if err_text is not None:
                last_error = err_text

        if last_text is not None:
            cleaned = _strip_code_fences(last_text)
            if not cleaned:
                raise ProviderError("Codex CLI final message was empty")
            try:
                parsed_msg = json.loads(cleaned)
            except json.JSONDecodeError as exc:
                raise ProviderError("Codex CLI final message did not contain valid JSON") from exc
            if not isinstance(parsed_msg, dict):
                raise ProviderError("Codex CLI final message must be a JSON object")
            self.usage.record(requests=1, input_tokens=total_in, output_tokens=total_out)
            return json.dumps(parsed_msg)

        if last_error is not None:
            raise ProviderError(f"Codex CLI reported an error: {last_error[:512]}")

        if len(events) == 1 and "type" not in events[0]:
            single = events[0]
            self.usage.record(requests=1, input_tokens=total_in, output_tokens=total_out)
            schema_props = schema.get("properties")
            if not (isinstance(schema_props, Mapping) and "usage" in schema_props):
                single = {k: v for k, v in single.items() if k != "usage"}
            return json.dumps(single)

        raise ProviderError("Codex CLI output did not contain an agent message")
