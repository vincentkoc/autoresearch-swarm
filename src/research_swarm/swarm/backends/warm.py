"""Run trials in a pool of persistent warm child processes over JSONL stdin/stdout."""

from __future__ import annotations

import asyncio
import json
import math
import os
import signal
import weakref
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from copy import copy
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from research_swarm.swarm.backends.capacity import Slots
from research_swarm.swarm.backends.gpu_time import GPU_UUID, GPUTimeStore, sample_allocation
from research_swarm.swarm.backends.local import _device_env
from research_swarm.swarm.data_stage import Stage, local_stage, verify_local_stage
from research_swarm.swarm.interfaces import Attempt, CampaignSpec, FailureClass, Result
from research_swarm.swarm.resources import workload_started

_STDERR_TAIL_BYTES = 16384
_MAX_RESPONSE_BYTES = 1024 * 1024

_WorkerKey = tuple[tuple[str, ...], str, tuple[tuple[str, str], ...]]


@dataclass(eq=False)
class _WarmWorker:
    key: _WorkerKey
    process: asyncio.subprocess.Process
    stderr_buf: bytearray = field(default_factory=bytearray)
    stderr_task: asyncio.Task[None] | None = None

    def consume_stderr(self) -> str | None:
        if not self.stderr_buf:
            return None
        text = bytes(self.stderr_buf).decode(errors="replace")
        self.stderr_buf.clear()
        return text


@dataclass
class _PoolState:
    idle: list[_WarmWorker] = field(default_factory=list)
    live: set[_WarmWorker] = field(default_factory=set)
    closed: bool = False


def _kill_live_workers_sync(
    live: set[_WarmWorker],
    killpg: Any = os.killpg,
    sigkill: int = signal.SIGKILL,
) -> None:
    for worker in list(live):
        process = worker.process
        if process.returncode is None:
            with suppress(ProcessLookupError, PermissionError, OSError):
                killpg(process.pid, sigkill)
    live.clear()


async def _drain_stderr(stream: asyncio.StreamReader, buffer: bytearray) -> None:
    while chunk := await stream.read(_STDERR_TAIL_BYTES):
        buffer.extend(chunk)
        if len(buffer) > _STDERR_TAIL_BYTES:
            del buffer[:-_STDERR_TAIL_BYTES]


def _validate_numbers(values: Any, label: str) -> dict[str, float]:
    if not isinstance(values, dict) or any(
        not isinstance(key, str) or type(value) not in (int, float) or not math.isfinite(value)
        for key, value in values.items()
    ):
        raise ValueError(f"{label} must be a JSON object of finite numbers")
    return {key: float(value) for key, value in values.items()}


def _parse_usage(payload: dict[str, Any]) -> dict[str, float]:
    counters: dict[str, float] = {}
    raw_usage = payload.get("usage")
    if raw_usage is not None:
        counters = _validate_numbers(raw_usage, "usage")
    for field_name in ("input_tokens", "output_tokens", "peak_vram_mib"):
        if field_name in payload and payload[field_name] is not None:
            value = payload[field_name]
            if type(value) not in (int, float) or not math.isfinite(value):
                raise ValueError(f"{field_name} must be a finite number")
            counters[field_name] = float(value)
    for field_name in ("input_tokens", "output_tokens"):
        value = counters.get(field_name, 0.0)
        if value < 0 or not value.is_integer():
            raise ValueError(f"{field_name} must be a nonnegative integer")
    if counters.get("peak_vram_mib", 0.0) < 0:
        raise ValueError("peak_vram_mib must be nonnegative")
    return counters


def _parse_response(
    raw_line: bytes,
    spec: CampaignSpec,
    attempt: Attempt,
    stderr_text: str | None,
) -> tuple[Result, bool]:
    base_logs = (stderr_text,) if stderr_text else ()
    try:
        decoded = raw_line.decode("utf-8")
        payload = json.loads(decoded)
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        return (
            Result(
                attempt=attempt,
                status="failed",
                error=f"invalid warm worker JSON: {error}",
                logs=base_logs,
                failure_class="invalid_output",
            ),
            False,
        )
    if not isinstance(payload, dict):
        return (
            Result(
                attempt=attempt,
                status="failed",
                error="warm worker response must be a JSON object",
                logs=base_logs,
                failure_class="invalid_output",
            ),
            False,
        )
    response_attempt = payload.get("attempt_id")
    if not isinstance(response_attempt, str) or response_attempt != attempt.attempt_id:
        return (
            Result(
                attempt=attempt,
                status="failed",
                error=(
                    f"mismatched warm worker attempt_id: expected {attempt.attempt_id!r}, "
                    f"got {response_attempt!r}"
                ),
                logs=base_logs,
                failure_class="invalid_output",
            ),
            False,
        )

    log_items: list[str] = []
    raw_logs = payload.get("logs")
    if raw_logs is not None:
        if isinstance(raw_logs, str):
            if raw_logs:
                log_items.append(raw_logs)
        elif isinstance(raw_logs, list) and all(isinstance(item, str) for item in raw_logs):
            log_items.extend(item for item in raw_logs if item)
        else:
            return (
                Result(
                    attempt=attempt,
                    status="failed",
                    error="warm worker logs must be a string or list of strings",
                    logs=base_logs,
                    failure_class="invalid_output",
                ),
                False,
            )
    if stderr_text:
        log_items.append(stderr_text)
    logs = tuple(log_items)

    try:
        counters = _parse_usage(payload)
    except (ValueError, OverflowError) as error:
        return (
            Result(
                attempt=attempt,
                status="failed",
                error=str(error),
                logs=logs,
                failure_class="invalid_output",
            ),
            True,
        )

    input_tokens = int(counters.get("input_tokens", 0))
    output_tokens = int(counters.get("output_tokens", 0))
    peak_vram_mib = counters.get("peak_vram_mib")

    raw_error = payload.get("error")
    if raw_error is not None and not isinstance(raw_error, str):
        return (
            Result(
                attempt=attempt,
                status="failed",
                error="warm worker error field must be a string or null",
                logs=logs,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                peak_vram_mib=peak_vram_mib,
                failure_class="invalid_output",
            ),
            True,
        )

    raw_status = payload.get("status")
    if raw_status is None:
        status = "failed" if raw_error else "ok"
    elif raw_status in ("ok", "failed"):
        status = raw_status
    else:
        return (
            Result(
                attempt=attempt,
                status="failed",
                error=f"invalid warm worker status: {raw_status!r}",
                logs=logs,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                peak_vram_mib=peak_vram_mib,
                failure_class="invalid_output",
            ),
            True,
        )

    if status == "ok" and raw_error:
        return (
            Result(
                attempt=attempt,
                status="failed",
                error="warm worker returned status 'ok' with a non-empty error",
                logs=logs,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                peak_vram_mib=peak_vram_mib,
                failure_class="invalid_output",
            ),
            True,
        )

    if status == "failed":
        return (
            Result(
                attempt=attempt,
                status="failed",
                error=raw_error or "warm worker reported trial failure",
                logs=logs,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                peak_vram_mib=peak_vram_mib,
                failure_class="command_exit",
            ),
            True,
        )

    try:
        measurements = _validate_numbers(payload.get("metrics"), "metrics")
        if spec.metric not in measurements:
            raise ValueError(f"missing objective metric: {spec.metric}")
    except (ValueError, OverflowError) as error:
        return (
            Result(
                attempt=attempt,
                status="failed",
                error=str(error),
                logs=logs,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                peak_vram_mib=peak_vram_mib,
                failure_class="invalid_output",
            ),
            True,
        )

    return (
        Result(
            attempt=attempt,
            status="ok",
            metrics=measurements,
            logs=logs,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            peak_vram_mib=peak_vram_mib,
        ),
        True,
    )


class WarmBackend:
    """Keep up to slots persistent child processes warm across sequential trials."""

    def __init__(
        self,
        slots: int,
        *,
        device: str = "cpu",
        data_dir: Path | None = None,
        sample_gpu_time: bool = False,
        shutdown_timeout_seconds: float = 0.5,
    ) -> None:
        if not math.isfinite(shutdown_timeout_seconds) or shutdown_timeout_seconds < 0:
            raise ValueError("shutdown_timeout_seconds must be finite and nonnegative")
        self._slots = Slots(slots)
        self._env = {**_device_env(device), "SWARM_WARM_WORKER": "1"}
        if type(sample_gpu_time) is not bool or (
            sample_gpu_time and not GPU_UUID.fullmatch(device)
        ):
            raise ValueError(
                "sample_gpu_time requires a dedicated local CUDA device by full GPU UUID"
            )
        self._sample_gpu_time = sample_gpu_time
        self._shutdown_timeout = shutdown_timeout_seconds
        self._stage: Stage | None = None
        if data_dir is not None:
            data = data_dir.resolve(strict=True)
            self._env["SWARM_DATA"] = str(data)
            self._stage = local_stage(data)
        self._state = _PoolState()
        self._finalizer = weakref.finalize(self._state, _kill_live_workers_sync, self._state.live)

    @contextmanager
    def monitor_gpu_allocation(
        self, spec: CampaignSpec, store: GPUTimeStore, worker: object
    ) -> Iterator[None]:
        if not self._sample_gpu_time:
            yield
            return
        device = self._env["CUDA_VISIBLE_DEVICES"]
        devices = tuple(spec.options.get("resources", {}).get("devices_mib", {})) or (device,)
        worker_id = getattr(worker, "worker_id", None)
        if (
            spec.resource != "gpu"
            or device not in devices
            or not all(GPU_UUID.fullmatch(name) for name in devices)
            or not isinstance(worker_id, str)
            or not worker_id
        ):
            raise ValueError(
                "GPU sampling requires a local GPU worker and dedicated devices by full UUID"
            )
        with sample_allocation(store, spec.campaign_id, worker_id, devices):
            yield

    def for_device(self, device: str) -> WarmBackend:
        backend = copy(self)
        backend._env = {**self._env, **_device_env(device), "SWARM_WARM_WORKER": "1"}
        if device == "cuda":
            backend._env.pop("CUDA_VISIBLE_DEVICES", None)
        return backend

    def free_slots(self, spec: CampaignSpec) -> int:
        if self._state.closed:
            return 0
        return self._slots.free(spec)

    async def __aenter__(self) -> WarmBackend:
        return self

    async def __aexit__(self, *args: object) -> None:
        await self.close()

    async def close(self) -> None:
        """Stop all idle warm workers and prevent future dispatches."""
        self._state.closed = True
        idle = list(self._state.idle)
        self._state.idle.clear()
        for worker in idle:
            await self._terminate_worker(worker, polite_eof=True)

    def _worker_key(self, spec: CampaignSpec) -> _WorkerKey:
        return (
            tuple(spec.command),
            str(Path(spec.task_dir).resolve()),
            tuple(sorted(self._env.items())),
        )

    async def _spawn_worker(self, spec: CampaignSpec, key: _WorkerKey) -> _WarmWorker:
        env = {**os.environ, **self._env}
        process = await asyncio.create_subprocess_exec(
            *spec.command,
            cwd=spec.task_dir,
            env=env,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
            limit=_MAX_RESPONSE_BYTES,
        )
        assert process.stderr is not None
        worker = _WarmWorker(key=key, process=process)
        worker.stderr_task = asyncio.create_task(_drain_stderr(process.stderr, worker.stderr_buf))
        self._state.live.add(worker)
        return worker

    async def _terminate_worker(
        self, worker: _WarmWorker, *, polite_eof: bool = False
    ) -> int | None:
        process = worker.process
        self._state.live.discard(worker)
        if process.stdin is not None and not process.stdin.is_closing():
            with suppress(OSError):
                process.stdin.close()
        try:
            if process.returncode is None and polite_eof:
                try:
                    async with asyncio.timeout(min(0.2, self._shutdown_timeout)):
                        await process.wait()
                except TimeoutError:
                    pass
            if process.returncode is None:
                with suppress(ProcessLookupError, PermissionError, OSError):
                    os.killpg(process.pid, signal.SIGTERM)
                try:
                    async with asyncio.timeout(self._shutdown_timeout):
                        await process.wait()
                except TimeoutError:
                    if process.returncode is None:
                        with suppress(ProcessLookupError, PermissionError, OSError):
                            os.killpg(process.pid, signal.SIGKILL)
                        await process.wait()
            else:
                await process.wait()
        except BaseException:
            if process.returncode is None:
                with suppress(ProcessLookupError, PermissionError, OSError):
                    os.killpg(process.pid, signal.SIGKILL)
            with suppress(BaseException):
                await process.wait()
            raise
        finally:
            if worker.stderr_task is not None:
                if not worker.stderr_task.done():
                    try:
                        async with asyncio.timeout(0.2):
                            await worker.stderr_task
                    except (TimeoutError, asyncio.CancelledError, Exception):
                        worker.stderr_task.cancel()
                        with suppress(asyncio.CancelledError, Exception):
                            await worker.stderr_task
                else:
                    with suppress(asyncio.CancelledError, Exception):
                        await worker.stderr_task
        return process.returncode

    async def _acquire_worker(self, spec: CampaignSpec) -> _WarmWorker:
        key = self._worker_key(spec)
        dead: list[_WarmWorker] = []
        matched: _WarmWorker | None = None
        remaining: list[_WarmWorker] = []
        for worker in self._state.idle:
            if worker.process.returncode is not None:
                dead.append(worker)
            elif matched is None and worker.key == key:
                matched = worker
            else:
                remaining.append(worker)
        self._state.idle[:] = remaining
        for worker in dead:
            await self._terminate_worker(worker)
        if matched is not None:
            return matched

        while len(self._state.live) >= self._slots.limit and self._state.idle:
            evicted = self._state.idle.pop(0)
            await self._terminate_worker(evicted, polite_eof=True)

        return await self._spawn_worker(spec, key)

    async def execute(self, spec: CampaignSpec, attempt: Attempt) -> Result:
        async with self._slots.claim(spec):
            if self._state.closed:
                return Result(
                    attempt=attempt,
                    status="failed",
                    error="warm backend is closed",
                    failure_class="backend_setup",
                )
            try:
                if self._stage is not None:
                    await asyncio.to_thread(
                        verify_local_stage, Path(self._env["SWARM_DATA"]), self._stage
                    )
                worker = await self._acquire_worker(spec)
            except (OSError, ValueError, OverflowError) as error:
                return Result(
                    attempt=attempt,
                    status="failed",
                    error=str(error),
                    failure_class="backend_setup",
                )

            return await self._run_trial(worker, spec, attempt)

    async def _run_trial(self, worker: _WarmWorker, spec: CampaignSpec, attempt: Attempt) -> Result:
        process = worker.process
        assert process.stdin is not None and process.stdout is not None
        worker.stderr_buf.clear()

        payload_line = (
            json.dumps(
                {"attempt_id": attempt.attempt_id, "trial": asdict(attempt.trial)},
                allow_nan=False,
            )
            + "\n"
        ).encode("utf-8")

        keep_worker = False
        try:
            async with asyncio.timeout(spec.trial_timeout_seconds):
                workload_started(attempt.attempt_id)
                process.stdin.write(payload_line)
                await process.stdin.drain()
                raw_line = await process.stdout.readline()
        except TimeoutError:
            await self._terminate_worker(worker)
            stderr_text = worker.consume_stderr()
            return Result(
                attempt=attempt,
                status="failed",
                error=f"command timed out after {spec.trial_timeout_seconds:g} seconds",
                logs=(stderr_text,) if stderr_text else (),
                failure_class="timeout",
            )
        except (BrokenPipeError, ConnectionResetError, OSError) as error:
            returncode = await self._terminate_worker(worker)
            stderr_text = worker.consume_stderr()
            message = (
                f"command exited with status {returncode}"
                if returncode
                else f"warm worker I/O error: {error}"
            )
            return Result(
                attempt=attempt,
                status="failed",
                error=message,
                logs=(stderr_text,) if stderr_text else (),
                failure_class="command_exit",
            )
        except ValueError as error:
            await self._terminate_worker(worker)
            stderr_text = worker.consume_stderr()
            return Result(
                attempt=attempt,
                status="failed",
                error=f"warm worker response exceeded limit: {error}",
                logs=(stderr_text,) if stderr_text else (),
                failure_class="invalid_output",
            )
        except BaseException:
            await self._terminate_worker(worker)
            raise

        if not raw_line:
            returncode = await self._terminate_worker(worker)
            stderr_text = worker.consume_stderr()
            failure_class: FailureClass = "command_exit"
            message = (
                f"command exited with status {returncode}"
                if returncode
                else "warm worker exited without a response"
            )
            return Result(
                attempt=attempt,
                status="failed",
                error=message,
                logs=(stderr_text,) if stderr_text else (),
                failure_class=failure_class,
            )

        # Yield briefly so any stderr flushed right before stdout is collected.
        await asyncio.sleep(0)
        result, keep_worker = _parse_response(raw_line, spec, attempt, worker.consume_stderr())

        if keep_worker and not self._state.closed and process.returncode is None:
            self._state.idle.append(worker)
        else:
            await self._terminate_worker(worker)

        return result


def from_spec(spec: CampaignSpec) -> WarmBackend:
    """Bind a warm persistent worker pool from campaign options.backend."""
    options = dict(getattr(spec, "options", {}).get("backend", {}))
    options.pop("warm", None)
    data = options.pop("data_dir", None)
    if spec.resource == "gpu" and options.get("device", "cpu") == "cpu":
        raise ValueError("set options.backend.device to mps or cuda for GPU trials")
    return WarmBackend(
        options.pop("slots", spec.max_workers),
        data_dir=Path(data) if data else None,
        **options,
    )
