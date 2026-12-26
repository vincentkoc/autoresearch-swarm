"""Run a trial in an isolated POSIX process group using its configured argv."""

from __future__ import annotations

import asyncio
import json
import math
import os
import re
import shutil
import subprocess
import tempfile
from collections.abc import Sequence
from copy import copy
from dataclasses import asdict
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any

from research_swarm.swarm.backends.capacity import Slots
from research_swarm.swarm.interfaces import Attempt, CampaignSpec, FailureClass, Result
from research_swarm.swarm.process import run_async
from research_swarm.swarm.resources import workload_started

if TYPE_CHECKING:
    from research_swarm.swarm.backends.warm import WarmBackend


async def _tail(stream: asyncio.StreamReader) -> bytes:
    tail = bytearray()
    while chunk := await stream.read(16384):
        tail.extend(chunk)
        del tail[:-16384]
    return bytes(tail)


MAX_FEEDBACK_BYTES = 64 * 1024
_MAX_FEEDBACK_DEPTH = 32


def _reject_non_finite_constant(token: str) -> Any:
    raise ValueError(f"non-finite JSON constant in feedback: {token}")


def _validate_feedback_value(value: Any, *, depth: int = 0) -> None:
    if depth > _MAX_FEEDBACK_DEPTH:
        raise ValueError("feedback nesting depth exceeded")
    if value is None or isinstance(value, (bool, int, str)):
        return
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("feedback numbers must be finite")
        return
    if isinstance(value, list):
        for item in value:
            _validate_feedback_value(item, depth=depth + 1)
        return
    if isinstance(value, dict):
        for key, item in value.items():
            if not isinstance(key, str):
                raise ValueError("feedback object keys must be strings")
            _validate_feedback_value(item, depth=depth + 1)
        return
    raise ValueError(f"unsupported feedback value type: {type(value).__name__}")


def _validate_feedback_dict(raw: Any, *, max_bytes: int = MAX_FEEDBACK_BYTES) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError("feedback must be a JSON object")
    _validate_feedback_value(raw)
    encoded = json.dumps(raw, allow_nan=False, separators=(",", ":")).encode("utf-8")
    if len(encoded) > max_bytes:
        raise ValueError(f"feedback exceeds {max_bytes} bytes")
    return raw


def _read_feedback(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        with path.open("rb") as reader:
            data = reader.read(MAX_FEEDBACK_BYTES + 1)
        if len(data) > MAX_FEEDBACK_BYTES:
            return {"_feedback_error": f"{path.name} exceeds {MAX_FEEDBACK_BYTES} bytes"}
        parsed = json.loads(data.decode("utf-8"), parse_constant=_reject_non_finite_constant)
        return _validate_feedback_dict(parsed, max_bytes=MAX_FEEDBACK_BYTES)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError, RecursionError) as exc:
        return {"_feedback_error": str(exc)[:256]}


def _numbers(path: Path) -> dict[str, float]:
    with path.open("rb") as reader:
        data = reader.read(1024 * 1024 + 1)
    if len(data) > 1024 * 1024:
        raise ValueError(f"{path.name} exceeds one MiB")
    values = json.loads(data)
    if not isinstance(values, dict) or any(
        type(value) not in (int, float) or not math.isfinite(value) for value in values.values()
    ):
        raise ValueError(f"{path.name} must contain a JSON object of finite numbers")
    return {key: float(value) for key, value in values.items()}


_WORKSPACE_IGNORED_NAMES = frozenset(
    {".git", ".venv", "node_modules", ".research", "__pycache__", ".openclaw"}
)
_HUNK_HEADER = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


def _parse_metric_regex(pattern: str, metric_name: str, logs: Sequence[str]) -> dict[str, float]:
    compiled = re.compile(pattern, re.MULTILINE)
    combined = "\n".join(logs)
    matches = list(compiled.finditer(combined))
    if not matches:
        raise ValueError(
            f"metric_regex {pattern!r} did not match command output for metric {metric_name!r}"
        )
    last = matches[-1]
    if compiled.groups >= 1:
        raw = last.group(1)
        if raw is None:
            raw = next((group for group in last.groups() if group is not None), last.group(0))
    else:
        raw = last.group(0)
    try:
        value = float(raw.strip())
    except ValueError as exc:
        raise ValueError(
            f"metric_regex matched {raw!r}, which is not a valid float for metric {metric_name!r}"
        ) from exc
    if not math.isfinite(value):
        raise ValueError(
            f"metric_regex matched non-finite value {raw!r} for metric {metric_name!r}"
        )
    return {metric_name: value}


def _extract_diff_paths(diff_text: str) -> list[str]:
    """Collect relative file paths referenced by unified diff headers outside hunks."""
    from research_swarm.swarm.operators.llm import _parse_diff_header_path

    lines = diff_text.splitlines(keepends=True)
    idx = 0
    paths: list[str] = []
    seen: set[str] = set()
    while idx < len(lines):
        if lines[idx].startswith(("diff --git ", "index ", "old mode ", "new mode ")):
            idx += 1
            continue
        if not lines[idx].startswith("--- ") or idx + 1 >= len(lines):
            break
        if not lines[idx + 1].startswith("+++ "):
            break
        from_path = _parse_diff_header_path(lines[idx], "--- ", "a/")
        to_path = _parse_diff_header_path(lines[idx + 1], "+++ ", "b/")
        idx += 2
        if from_path == to_path and from_path not in seen:
            seen.add(from_path)
            paths.append(from_path)
        while idx < len(lines) and lines[idx].startswith("@@ "):
            match = _HUNK_HEADER.match(lines[idx])
            if match is None:
                return paths
            old_count = int(match.group(2)) if match.group(2) is not None else 1
            new_count = int(match.group(4)) if match.group(4) is not None else 1
            idx += 1
            seen_old = 0
            seen_new = 0
            while seen_old < old_count or seen_new < new_count:
                if idx >= len(lines):
                    return paths
                raw_line = lines[idx]
                idx += 1
                if raw_line.startswith("\\ No newline at end of file"):
                    continue
                if not raw_line or raw_line[0] not in (" ", "-", "+"):
                    return paths
                if raw_line[0] in (" ", "-"):
                    seen_old += 1
                if raw_line[0] in (" ", "+"):
                    seen_new += 1
            if idx < len(lines) and lines[idx].startswith("\\ No newline at end of file"):
                idx += 1
    return paths


def _build_symlink_overlay(
    source_dir: Path,
    dest_dir: Path,
    *,
    rel_prefix: tuple[str, ...],
    ancestor_dirs: set[tuple[str, ...]],
    target_files: set[tuple[str, ...]],
    temp_parent: Path,
    temp_name: str,
) -> None:
    """Recursively symlink untouched entries and materialize ancestor dirs and target files."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    is_temp_parent = source_dir.resolve() == temp_parent
    with os.scandir(source_dir) as entries:
        for entry in entries:
            name = entry.name
            if name in _WORKSPACE_IGNORED_NAMES:
                continue
            if is_temp_parent and name == temp_name:
                continue
            rel_parts = (*rel_prefix, name)
            dst_path = dest_dir / name
            if rel_parts in ancestor_dirs:
                _build_symlink_overlay(
                    Path(entry.path),
                    dst_path,
                    rel_prefix=rel_parts,
                    ancestor_dirs=ancestor_dirs,
                    target_files=target_files,
                    temp_parent=temp_parent,
                    temp_name=temp_name,
                )
            elif rel_parts in target_files:
                shutil.copy2(entry.path, dst_path, follow_symlinks=True)
            else:
                os.symlink(entry.path, dst_path)


def _prepare_workspace(
    task_dir: Path,
    workspace: Path,
    diff_text: str | None,
    copy_all: bool = False,
) -> Path:
    """Prepare an isolated symlink-overlay (or full-copy) workspace and apply candidate.diff."""
    source_root = task_dir.resolve(strict=True)
    temp_parent = workspace.parent.parent.resolve()
    temp_name = workspace.parent.name
    source_is_temp_parent = source_root == temp_parent

    base_files: dict[str, str] = {}
    patched: dict[str, str] = {}
    target_files: set[tuple[str, ...]] = set()
    ancestor_dirs: set[tuple[str, ...]] = set()

    if diff_text:
        from research_swarm.swarm.operators.llm import (
            _apply_unified_diff,
            _validate_relative_path,
        )

        for raw_path in _extract_diff_paths(diff_text):
            rel_path = _validate_relative_path(raw_path)
            parts = PurePosixPath(rel_path).parts
            if any(part in _WORKSPACE_IGNORED_NAMES for part in parts) or (
                source_is_temp_parent and parts[0] == temp_name
            ):
                raise ValueError(f"diff target {rel_path!r} does not exist in workspace")
            cur = source_root
            resolved_cur = source_root
            for part in parts:
                cur = cur / part
                resolved_cur = cur.resolve()
                if not resolved_cur.is_relative_to(source_root):
                    raise ValueError(f"diff target {rel_path!r} escapes workspace")
            if not resolved_cur.is_file():
                raise ValueError(f"diff target {rel_path!r} does not exist in workspace")
            base_files[rel_path] = resolved_cur.read_text(encoding="utf-8")
            target_files.add(parts)
            for depth in range(1, len(parts)):
                ancestor_dirs.add(parts[:depth])

        patched = _apply_unified_diff(base_files, diff_text)

    if copy_all:

        def _ignore(directory: str, names: list[str]) -> set[str]:
            ignored = {name for name in names if name in _WORKSPACE_IGNORED_NAMES}
            if Path(directory).resolve() == temp_parent and temp_name in names:
                ignored.add(temp_name)
            return ignored

        shutil.copytree(source_root, workspace, ignore=_ignore, symlinks=True)
    else:
        _build_symlink_overlay(
            source_root,
            workspace,
            rel_prefix=(),
            ancestor_dirs=ancestor_dirs,
            target_files=target_files,
            temp_parent=temp_parent,
            temp_name=temp_name,
        )

    if diff_text:
        workspace_root = workspace.resolve()
        for rel_path, new_content in patched.items():
            if new_content != base_files.get(rel_path):
                target = workspace_root / PurePosixPath(rel_path)
                if target.is_symlink():
                    target.unlink()
                target.write_text(new_content, encoding="utf-8")
    return workspace


GPU_UUID = re.compile(r"GPU-[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")


def _device_env(device: str) -> dict[str, str]:
    if GPU_UUID.fullmatch(device):
        return {"CUDA_VISIBLE_DEVICES": device, "SWARM_DEVICE": "cuda:0"}
    if device == "cuda":
        return {"SWARM_DEVICE": device}
    if re.fullmatch(r"cuda:[0-9]+", device):
        return {"CUDA_VISIBLE_DEVICES": device.split(":")[1], "SWARM_DEVICE": "cuda:0"}
    if device in {"mps", "cpu"}:
        return {"CUDA_VISIBLE_DEVICES": "", "SWARM_DEVICE": device}
    raise ValueError("device must be cpu, mps, cuda, cuda:N or a full GPU UUID")


class LocalBackend:
    def __init__(
        self,
        slots: int,
        *,
        device: str = "cpu",
        data_dir: Path | None = None,
        apply_diff: bool = False,
    ) -> None:
        if type(apply_diff) is not bool:
            raise ValueError("apply_diff must be a boolean")
        self._slots = Slots(slots)
        self._apply_diff = apply_diff
        self._env = _device_env(device)
        if data_dir is not None:
            data = data_dir.resolve(strict=True)
            self._env["SWARM_DATA"] = str(data)

    def for_device(self, device: str) -> LocalBackend:
        backend = copy(self)
        backend._env = {**self._env, **_device_env(device)}
        if device == "cuda":
            backend._env.pop("CUDA_VISIBLE_DEVICES", None)
        return backend

    def free_slots(self, spec: CampaignSpec) -> int:
        return self._slots.free(spec)

    async def execute(self, spec: CampaignSpec, attempt: Attempt) -> Result:
        async with self._slots.claim(spec):
            try:
                with tempfile.TemporaryDirectory(prefix="swarm-trial-") as temp:
                    return await self._run(spec, attempt, Path(temp))
            except (OSError, ValueError, OverflowError) as error:
                return Result(
                    attempt=attempt,
                    status="failed",
                    error=str(error),
                    failure_class="backend_setup",
                )

    async def _run(self, spec: CampaignSpec, attempt: Attempt, directory: Path) -> Result:
        trial, metrics, usage, feedback_path = (
            directory / name
            for name in ("trial.json", "metrics.json", "usage.json", "feedback.json")
        )
        trial.write_text(json.dumps(asdict(attempt.trial), allow_nan=False), encoding="utf-8")
        env = {
            **os.environ,
            **self._env,
            "SWARM_TRIAL": str(trial),
            "SWARM_ATTEMPT_ID": attempt.attempt_id,
            "SWARM_METRICS": str(metrics),
            "SWARM_USAGE": str(usage),
            "SWARM_FEEDBACK": str(feedback_path),
        }
        backend_opts = getattr(spec, "options", {}).get("backend", {})
        opt_apply_diff = (
            backend_opts.get("apply_diff", False) if isinstance(backend_opts, dict) else False
        )
        if type(opt_apply_diff) is not bool:
            raise ValueError("options.backend.apply_diff must be a boolean")
        use_isolated = bool(spec.apply_diff or self._apply_diff or opt_apply_diff)
        run_cwd: str | Path = spec.task_dir
        if use_isolated:
            workspace = directory / "workspace"
            candidate_diff = attempt.trial.candidate.diff
            try:
                await asyncio.to_thread(
                    _prepare_workspace, Path(spec.task_dir), workspace, candidate_diff
                )
            except (OSError, ValueError, UnicodeDecodeError) as error:
                prefix = (
                    "failed to apply candidate diff"
                    if candidate_diff
                    else "failed to prepare isolated workspace"
                )
                return Result(
                    attempt=attempt,
                    status="failed",
                    error=f"{prefix}: {error}",
                    failure_class="backend_setup",
                )
            run_cwd = workspace
            workspace_resolved = workspace.resolve()
            env["SWARM_WORKDIR"] = str(workspace)
            extra_paths: list[str] = [str(workspace_resolved)]
            for arg in spec.command[1:]:
                if arg in ("-c", "-m"):
                    break
                if arg.startswith("-"):
                    continue
                if arg.endswith(".py"):
                    script_path = Path(arg) if Path(arg).is_absolute() else workspace_resolved / arg
                    parent = str(script_path.parent)
                    if parent not in extra_paths and script_path.exists():
                        extra_paths.append(parent)
                break
            existing_pp = env.get("PYTHONPATH")
            if existing_pp:
                extra_paths.append(existing_pp)
            env["PYTHONPATH"] = os.pathsep.join(extra_paths)
            env.setdefault("PYTHONSAFEPATH", "1")
        error_message = None
        failure_class: FailureClass | None = None
        try:
            result = await run_async(
                spec.command,
                cwd=run_cwd,
                env=env,
                timeout=spec.trial_timeout_seconds,
                started=lambda: workload_started(attempt.attempt_id),
                stdout=_tail,
                stderr=_tail,
            )
            output = (result.stdout, result.stderr)
            if result.returncode:
                error_message = f"command exited with status {result.returncode}"
                failure_class = "command_exit"
        except subprocess.TimeoutExpired as exc:
            output = (exc.output or b"", exc.stderr or b"")
            error_message = f"command timed out after {spec.trial_timeout_seconds:g} seconds"
            failure_class = "timeout"
        logs = tuple(item.decode(errors="replace") for item in output if item)
        feedback = _read_feedback(feedback_path)

        counters: dict[str, float] = {}
        measurements: dict[str, float] = {}
        try:
            if usage.exists():
                counters = _numbers(usage)
                for field in ("input_tokens", "output_tokens"):
                    value = counters.get(field, 0.0)
                    if value < 0 or not value.is_integer():
                        raise ValueError(f"{field} must be a nonnegative integer")
                if counters.get("peak_vram_mib", 0.0) < 0:
                    raise ValueError("peak_vram_mib must be nonnegative")
        except (ValueError, OSError, OverflowError) as error:
            return Result(
                attempt=attempt,
                status="failed",
                error=str(error),
                logs=logs,
                failure_class="invalid_output",
                feedback=feedback,
            )
        if error_message is None:
            try:
                if metrics.exists() or spec.metric_regex is None:
                    measurements = _numbers(metrics)
                    if spec.metric not in measurements:
                        raise ValueError(f"missing objective metric: {spec.metric}")
                else:
                    measurements = _parse_metric_regex(spec.metric_regex, spec.metric, logs)
            except (ValueError, OSError, OverflowError) as error:
                error_message = str(error)
                failure_class = "invalid_output"
                measurements = {}
        return Result(
            attempt=attempt,
            status="failed" if error_message else "ok",
            error=error_message,
            failure_class=failure_class,
            metrics=measurements,
            logs=logs,
            input_tokens=int(counters.get("input_tokens", 0)),
            output_tokens=int(counters.get("output_tokens", 0)),
            peak_vram_mib=counters.get("peak_vram_mib"),
            feedback=feedback,
        )


def from_spec(spec: CampaignSpec) -> LocalBackend | WarmBackend:
    """Bind a local device and data directory from campaign options.backend.

    Setting warm=True returns a WarmBackend keeping persistent worker processes
    alive across trials.
    """
    options = dict(getattr(spec, "options", {}).get("backend", {}))
    warm = options.pop("warm", False)
    if type(warm) is not bool:
        raise ValueError("options.backend.warm must be a boolean")
    if warm:
        from research_swarm.swarm.backends.warm import from_spec as warm_from_spec

        return warm_from_spec(spec)
    data = options.pop("data_dir", None)
    if spec.resource == "gpu" and options.get("device", "cpu") == "cpu":
        raise ValueError("set options.backend.device to mps or cuda for GPU trials")
    return LocalBackend(
        options.pop("slots", spec.max_workers), data_dir=Path(data) if data else None, **options
    )
