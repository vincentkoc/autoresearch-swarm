"""Subprocess and native CLI providers: SubprocessAgent, ClaudeCLI, and CodexCLI."""

from __future__ import annotations

import json
import os
import subprocess
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from research_swarm.swarm.operators.providers.base import (
    ProviderError,
    UsageTotals,
    _extract_json_object,
    _non_negative_int,
    _strip_code_fences,
    _validate_timeout,
)
from research_swarm.swarm.operators.providers.settings import (
    RequestSettings,
    codex_config_args,
)
from research_swarm.swarm.process import run_async


def _format_cli_prompt(prompt: str, schema: dict[str, Any], seed: int) -> str:
    return (
        f"{prompt}\n\n"
        f"Seed: {seed}\n\n"
        "Respond ONLY with a single valid JSON object conforming to this JSON Schema "
        "(no prose, no markdown fences):\n" + json.dumps(schema, sort_keys=True)
    )


def _extract_usage_counts(
    usage: Mapping[str, Any], *, include_cache: bool = True
) -> tuple[int, int]:
    in_raw = usage.get("input_tokens")
    if in_raw is None:
        in_raw = usage.get("prompt_tokens")
    input_tokens = _non_negative_int(in_raw)
    if include_cache:
        input_tokens += _non_negative_int(
            usage.get("cache_creation_input_tokens")
        ) + _non_negative_int(usage.get("cache_read_input_tokens"))
    out_raw = usage.get("output_tokens")
    if out_raw is None:
        out_raw = usage.get("completion_tokens")
    output_tokens = _non_negative_int(out_raw)
    return input_tokens, output_tokens


def _strip_unrequested_usage(parsed: dict[str, Any], schema: Mapping[str, Any]) -> dict[str, Any]:
    schema_props = schema.get("properties")
    if isinstance(schema_props, Mapping) and "usage" in schema_props:
        return parsed
    return {k: v for k, v in parsed.items() if k != "usage"}


async def _run_cli_subprocess(
    argv: Sequence[str],
    *,
    label: str,
    timeout: float,
    cwd: Path | None,
    env: Mapping[str, str] | None,
    stdin_bytes: bytes | None = None,
    wrap_os_error: bool = False,
    fallback_stdout_on_error: bool = False,
) -> str:
    merged_env = {**os.environ, **env} if env is not None else None
    try:
        completed = await run_async(
            argv,
            timeout=timeout,
            input=stdin_bytes,
            cwd=cwd,
            env=merged_env,
        )
    except subprocess.TimeoutExpired as exc:
        raise TimeoutError(f"{label} timed out after {timeout}s") from exc
    except OSError as exc:
        if wrap_os_error:
            raise ProviderError(f"{label} failed to start: {exc}") from exc
        raise

    if completed.returncode != 0:
        stderr = (completed.stderr or b"").decode("utf-8", errors="replace").strip()
        if fallback_stdout_on_error and not stderr:
            stderr = (completed.stdout or b"").decode("utf-8", errors="replace").strip()
        detail = f": {stderr[:512]}" if stderr else ""
        raise ProviderError(f"{label} exited with status {completed.returncode}{detail}")

    return (completed.stdout or b"").decode("utf-8", errors="replace")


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
        _validate_timeout(timeout, allow_none=False)
        self.command = tuple(command)
        self.cwd = cwd
        self.env = dict(env) if env is not None else None
        self.timeout = timeout
        self.usage = UsageTotals()

    def __repr__(self) -> str:
        return f"SubprocessAgent(command={self.command!r}, cwd={self.cwd!r})"

    async def __call__(self, prompt: str, schema: dict[str, Any], seed: int) -> str:
        payload = json.dumps({"prompt": prompt, "schema": schema, "seed": seed}).encode("utf-8")
        raw = await _run_cli_subprocess(
            self.command,
            label="Agent command",
            timeout=self.timeout,
            cwd=self.cwd,
            env=self.env,
            stdin_bytes=payload,
        )
        parsed = _extract_json_object(
            raw,
            invalid_json_error="Agent command stdout did not contain valid JSON",
            non_object_error="Agent command stdout must be a JSON object",
        )
        usage = parsed.get("usage")
        if isinstance(usage, Mapping):
            in_tokens, out_tokens = _extract_usage_counts(usage, include_cache=False)
            self.usage.record(requests=1, input_tokens=in_tokens, output_tokens=out_tokens)
            parsed = _strip_unrequested_usage(parsed, schema)
        else:
            self.usage.record(requests=1)
        return json.dumps(parsed)


class _CLIProvider:
    """Shared initialization and subprocess execution for native coding-agent CLIs."""

    def __init__(
        self,
        model: str | None,
        *,
        binary: str,
        extra_args: Sequence[str] = (),
        cwd: Path | None = None,
        env: Mapping[str, str] | None = None,
        timeout: float = 300.0,
        settings: RequestSettings | None = None,
    ) -> None:
        cls_name = type(self).__name__
        if not binary or not binary.strip():
            raise ValueError(f"{cls_name} binary must be non-empty")
        if model is not None and not model.strip():
            raise ValueError(f"{cls_name} model must be non-empty when provided")
        if any(not isinstance(arg, str) or not arg for arg in extra_args):
            raise ValueError("extra_args entries must be non-empty strings")
        _validate_timeout(timeout, allow_none=False)
        self.model = model.strip() if model is not None else None
        self.binary = binary.strip()
        self.extra_args = tuple(extra_args)
        self.cwd = cwd
        self.env = dict(env) if env is not None else None
        self.timeout = timeout
        self.settings = settings if settings is not None else RequestSettings()
        self.usage = UsageTotals()

    def __repr__(self) -> str:
        return (
            f"{type(self).__name__}(model={self.model!r}, binary={self.binary!r}, cwd={self.cwd!r})"
        )

    async def _invoke(self, argv: Sequence[str], *, label: str) -> str:
        return await _run_cli_subprocess(
            argv,
            label=label,
            timeout=self.timeout,
            cwd=self.cwd,
            env=self.env,
            wrap_os_error=True,
            fallback_stdout_on_error=True,
        )


_CLAUDE_SYSTEM_PROMPT = (
    "You are a precise code and research proposal generator. "
    "Return only a single valid JSON object matching the requested schema."
)


class ClaudeCLI(_CLIProvider):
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
        lightweight: bool = True,
        effort: str | None = None,
        settings: RequestSettings | None = None,
    ) -> None:
        resolved = settings if settings is not None else RequestSettings(provider="claude-cli")
        super().__init__(
            model,
            binary=binary,
            extra_args=extra_args,
            cwd=cwd,
            env=env,
            timeout=timeout,
            settings=resolved,
        )
        self.lightweight = lightweight
        if effort is not None and effort.strip():
            self.effort: str | None = effort.strip()
        else:
            self.effort = resolved.reasoning

    def _build_argv(self, prompt_with_schema: str) -> list[str]:
        argv: list[str] = [self.binary, "-p", "--output-format", "json"]
        if self.lightweight:
            argv.extend(
                [
                    "--tools",
                    "",
                    "--no-session-persistence",
                    "--disable-slash-commands",
                    "--strict-mcp-config",
                    "--system-prompt",
                    _CLAUDE_SYSTEM_PROMPT,
                ]
            )
        if self.model is not None:
            argv.extend(["--model", self.model])
        if self.effort is not None:
            argv.extend(["--effort", self.effort])
        argv.extend(self.extra_args)
        argv.append(prompt_with_schema)
        return argv

    def _parse_response(self, raw: str, schema: dict[str, Any]) -> str:
        parsed = _extract_json_object(
            raw,
            invalid_json_error="Claude CLI stdout did not contain valid JSON",
            non_object_error="Claude CLI stdout must be a JSON object",
        )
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
                inner_parsed = _extract_json_object(
                    result_val,
                    empty_error="Claude CLI envelope contained an empty result",
                    invalid_json_error="Claude CLI result did not contain valid JSON",
                    non_object_error="Claude CLI result must be a JSON object",
                )
                return json.dumps(inner_parsed)
            raise ProviderError("Claude CLI envelope contained an unsupported result type")

        return json.dumps(_strip_unrequested_usage(parsed, schema))

    async def __call__(self, prompt: str, schema: dict[str, Any], seed: int) -> str:
        argv = self._build_argv(_format_cli_prompt(prompt, schema, seed))
        raw = await self._invoke(argv, label="Claude CLI")
        return self._parse_response(raw, schema)


class CodexCLI(_CLIProvider):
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
        settings: RequestSettings | None = None,
    ) -> None:
        super().__init__(
            model,
            binary=binary,
            extra_args=extra_args,
            cwd=cwd,
            env=env,
            timeout=timeout,
            settings=settings if settings is not None else RequestSettings(provider="codex-cli"),
        )

    def _build_argv(self, prompt_with_schema: str) -> list[str]:
        argv: list[str] = [self.binary, "exec", "--json"]
        if self.model is not None:
            argv.extend(["-m", self.model])
        argv.extend(codex_config_args(self.settings))
        argv.extend(self.extra_args)
        argv.append(prompt_with_schema)
        return argv

    def _parse_events(self, events: list[dict[str, Any]], schema: dict[str, Any]) -> str:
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
            parsed_msg = _extract_json_object(
                last_text,
                empty_error="Codex CLI final message was empty",
                invalid_json_error="Codex CLI final message did not contain valid JSON",
                non_object_error="Codex CLI final message must be a JSON object",
            )
            self.usage.record(requests=1, input_tokens=total_in, output_tokens=total_out)
            return json.dumps(parsed_msg)

        if last_error is not None:
            raise ProviderError(f"Codex CLI reported an error: {last_error[:512]}")

        if len(events) == 1 and "type" not in events[0]:
            self.usage.record(requests=1, input_tokens=total_in, output_tokens=total_out)
            return json.dumps(_strip_unrequested_usage(events[0], schema))

        raise ProviderError("Codex CLI output did not contain an agent message")

    async def __call__(self, prompt: str, schema: dict[str, Any], seed: int) -> str:
        argv = self._build_argv(_format_cli_prompt(prompt, schema, seed))
        raw = await self._invoke(argv, label="Codex CLI")
        return self._parse_events(_parse_codex_events(raw), schema)
