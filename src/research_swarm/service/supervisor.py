"""Restart-safe supervisor managing one guarded coordinator child per campaign."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import select
import socket
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from uuid import uuid4

from research_swarm.service.config import RunnerProfile, ServiceConfig
from research_swarm.service.registry import ServiceRegistry
from research_swarm.swarm.private_files import write_private
from research_swarm.swarm.process import start_group, stop_group

_LOGGER = logging.getLogger(__name__)


def _build_runner_env(runner: RunnerProfile, campaign_root: Path) -> dict[str, str]:
    """Build a minimal sanitized environment; strip host secrets except explicit allowlist."""
    env: dict[str, str] = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(campaign_root),
        "TMPDIR": str(campaign_root / "tmp"),
        "LC_ALL": os.environ.get("LC_ALL", "C.UTF-8"),
        "LANG": os.environ.get("LANG", "C.UTF-8"),
    }
    if "PYTHONPATH" in os.environ:
        env["PYTHONPATH"] = os.environ["PYTHONPATH"]
    if "VIRTUAL_ENV" in os.environ:
        env["VIRTUAL_ENV"] = os.environ["VIRTUAL_ENV"]
    for key in runner.env_allowlist:
        if key in os.environ:
            env[key] = os.environ[key]
    return env


def _read_owner_line(owner: socket.socket, buffer: bytearray, timeout: float = 0.0) -> bytes | None:
    if b"\n" in buffer:
        line, _, rest = bytes(buffer).partition(b"\n")
        buffer[:] = rest
        return line
    if timeout > 0:
        ready, _, _ = select.select([owner], [], [], timeout)
        if not ready:
            return None
    while True:
        ready, _, _ = select.select([owner], [], [], 0)
        if not ready:
            break
        chunk = owner.recv(256)
        if not chunk:
            return b""
        buffer.extend(chunk)
        if b"\n" in buffer:
            line, _, rest = bytes(buffer).partition(b"\n")
            buffer[:] = rest
            return line
    return None


@dataclass
class _ActiveRunner:
    project_id: str
    campaign_id: str
    generation: int
    child: subprocess.Popen[bytes]
    owner: socket.socket
    request_path: Path
    result_path: Path
    log_path: Path
    owner_buffer: bytearray = field(default_factory=bytearray)
    last_renewed: float = field(default_factory=time.monotonic)
    stopping: bool = False
    stop_started: float | None = None
    for_shutdown: bool = False
    exit_code: int | None = None


class CampaignSupervisor:
    """Supervises campaign runner subprocesses using process.py owner-socket guards."""

    def __init__(self, config: ServiceConfig, registry: ServiceRegistry | None = None) -> None:
        self.config = config
        self.registry = registry if registry is not None else ServiceRegistry(config.registry_db)
        self.owner_id = f"sup-{uuid4().hex}"
        self._active: dict[tuple[str, str], _ActiveRunner] = {}
        self._task: asyncio.Task[None] | None = None
        self._stop_event = asyncio.Event()
        self._wakeup = asyncio.Event()
        self._shutting_down = False
        self._runner_cpu_slots = {
            rid: (0 if runner.execution == "remote" else runner.cpu_slots)
            for rid, runner in config.runners.items()
        }
        self._project_limits = {
            pid: project.max_active_campaigns for pid, project in config.projects.items()
        }

    def start(self) -> None:
        if self._task is not None:
            return
        self._stop_event.clear()
        self._shutting_down = False
        self._task = asyncio.create_task(self._run_loop(), name="swarm-service-supervisor")

    def notify(self) -> None:
        self._wakeup.set()

    @property
    def active_count(self) -> int:
        return len(self._active)

    def active_keys(self) -> frozenset[tuple[str, str]]:
        return frozenset(self._active)

    async def stop(self) -> None:
        """Gracefully stop all owned runners, flush checkpoints and release leases."""
        self._shutting_down = True
        self._stop_event.set()
        self._wakeup.set()
        if self._task is not None:
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None
        await self._shutdown_all_runners()

    async def wait_stopped(
        self, project_id: str, campaign_id: str, *, timeout: float | None = None
    ) -> None:
        """Wait until an active runner for (project_id, campaign_id) finishes unwinding."""
        deadline = time.monotonic() + (
            self.config.shutdown_grace_seconds + 2.0 if timeout is None else timeout
        )
        key = (project_id, campaign_id)
        self._wakeup.set()
        while time.monotonic() < deadline:
            if key not in self._active:
                try:
                    record = self.registry.get(project_id, campaign_id)
                except Exception:
                    return
                if record["runtime_state"] != "stopping" or record["owner_id"] != self.owner_id:
                    return
            await asyncio.sleep(0.05)

    async def _run_loop(self) -> None:
        while not self._stop_event.is_set():
            self._wakeup.clear()
            try:
                await self._reconcile_once()
            except Exception:
                _LOGGER.exception("Supervisor reconciliation tick failed")
            if self._stop_event.is_set():
                break
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(
                    self._wakeup.wait(), timeout=self.config.poll_interval_seconds
                )

    async def _reconcile_once(self) -> None:
        await self._check_active()
        if self._shutting_down:
            return
        while len(self._active) < self.config.max_active_campaigns:
            claimed = self.registry.claim_next(
                self.owner_id,
                global_max=self.config.max_active_campaigns,
                project_limits=self._project_limits,
                lease_seconds=self.config.lease_seconds,
                max_cpu_slots=self.config.max_cpu_slots,
                runner_cpu_slots=self._runner_cpu_slots,
            )
            if claimed is None:
                break
            record, generation = claimed
            await self._launch(record, generation)

    async def _launch(self, record: dict[str, Any], generation: int) -> None:
        project_id = str(record["project_id"])
        campaign_id = str(record["campaign_id"])
        runner_id = str(record["runner_id"])
        campaign_db = Path(record["campaign_db"])
        campaign_root = campaign_db.parent
        runtime_dir = campaign_root / "runtime"
        runtime_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        (campaign_root / "tmp").mkdir(mode=0o700, parents=True, exist_ok=True)
        request_path = runtime_dir / f"gen-{generation}.request.json"
        result_path = runtime_dir / f"gen-{generation}.result.json"
        log_path = runtime_dir / f"gen-{generation}.log"
        result_path.unlink(missing_ok=True)

        spec_dict = json.loads(record["spec_json"])
        request_payload = {
            "spec": spec_dict,
            "database": str(campaign_db),
            "result_path": str(result_path),
            "retry_exhausted": False,
        }
        write_private(
            request_path,
            json.dumps(request_payload, allow_nan=False, separators=(",", ":")).encode("utf-8"),
        )

        runner = self.config.runners[runner_id]
        env = _build_runner_env(runner, campaign_root)
        argv = [
            sys.executable,
            "-m",
            "research_swarm.service.runner",
            "--request-file",
            str(request_path),
        ]

        log_fd = os.open(log_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            child, owner = start_group(
                argv,
                cwd=campaign_root,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=log_fd,
                stderr=log_fd,
                observe_closure=True,
            )
        except Exception as exc:
            os.close(log_fd)
            self.registry.complete_run(
                project_id,
                campaign_id,
                self.owner_id,
                generation,
                status="failed",
                exit_code=None,
                reason="launch_error",
                error=f"{type(exc).__name__}: {exc}",
                selected_trial_id=None,
                summary=None,
            )
            return
        os.close(log_fd)

        owner_buffer = bytearray()
        try:
            owner.sendall(b"1")
            launch_line = await asyncio.to_thread(_read_owner_line, owner, owner_buffer, 10.0)
            if launch_line is None or launch_line == b"" or int(launch_line) != 0:
                code = int(launch_line) if launch_line and launch_line.isdigit() else -1
                raise OSError(code, "Process guard failed to launch campaign runner")
        except Exception as exc:
            with contextlib.suppress(OSError):
                stop_group(child, force=True)
            with contextlib.suppress(OSError):
                owner.close()
            await asyncio.to_thread(child.wait)
            self.registry.complete_run(
                project_id,
                campaign_id,
                self.owner_id,
                generation,
                status="failed",
                exit_code=child.returncode,
                reason="launch_error",
                error=f"{type(exc).__name__}: {exc}",
                selected_trial_id=None,
                summary=None,
            )
            return

        if not self.registry.mark_running(
            project_id,
            campaign_id,
            self.owner_id,
            generation,
            child.pid,
            self.config.lease_seconds,
        ):
            # Desired state changed (paused/cancelled) while starting; stop immediately.
            entry = _ActiveRunner(
                project_id=project_id,
                campaign_id=campaign_id,
                generation=generation,
                child=child,
                owner=owner,
                request_path=request_path,
                result_path=result_path,
                log_path=log_path,
                owner_buffer=owner_buffer,
            )
            await self._begin_stop(entry, for_shutdown=False)
            await self._finish_stop(entry, force_after=True)
            return

        self._active[(project_id, campaign_id)] = _ActiveRunner(
            project_id=project_id,
            campaign_id=campaign_id,
            generation=generation,
            child=child,
            owner=owner,
            request_path=request_path,
            result_path=result_path,
            log_path=log_path,
            owner_buffer=owner_buffer,
        )

    async def _begin_stop(self, entry: _ActiveRunner, *, for_shutdown: bool) -> None:
        if entry.stopping:
            entry.for_shutdown = entry.for_shutdown or for_shutdown
            return
        entry.stopping = True
        entry.for_shutdown = for_shutdown
        entry.stop_started = time.monotonic()
        # With observe_closure=True, SIGTERM reaches the runner while the guard stays alive.
        if entry.child.returncode is None:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                stop_group(entry.child, force=False)

    def _poll_exit_code(self, entry: _ActiveRunner) -> int | None:
        if entry.exit_code is not None:
            return entry.exit_code
        try:
            line = _read_owner_line(entry.owner, entry.owner_buffer, 0.0)
        except OSError:
            line = b""
        if line is not None:
            if line:
                with contextlib.suppress(ValueError):
                    entry.exit_code = int(line)
                    return entry.exit_code
            entry.exit_code = entry.child.poll()
            return entry.exit_code if entry.exit_code is not None else -1
        polled = entry.child.poll()
        if polled is not None:
            entry.exit_code = polled
            return polled
        return None

    async def _finish_stop(self, entry: _ActiveRunner, *, force_after: bool = False) -> None:
        exit_code = self._poll_exit_code(entry)
        if exit_code is None and force_after:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                stop_group(entry.child, force=True)
        # Closing the owner socket wakes _process_guard to kill any leftover group member.
        with contextlib.suppress(OSError):
            entry.owner.close()
        await asyncio.to_thread(entry.child.wait)
        if exit_code is None:
            exit_code = entry.child.returncode
        self.registry.release_after_stop(
            entry.project_id,
            entry.campaign_id,
            self.owner_id,
            generation=entry.generation,
            for_shutdown=entry.for_shutdown,
            exit_code=exit_code,
        )

    async def _finalize_exited(self, entry: _ActiveRunner, exit_code: int) -> None:
        with contextlib.suppress(OSError):
            entry.owner.close()
        await asyncio.to_thread(entry.child.wait)

        if entry.stopping:
            self.registry.release_after_stop(
                entry.project_id,
                entry.campaign_id,
                self.owner_id,
                generation=entry.generation,
                for_shutdown=entry.for_shutdown,
                exit_code=exit_code,
            )
            return

        result: dict[str, Any] = {}
        if entry.result_path.is_file():
            with contextlib.suppress(OSError, json.JSONDecodeError):
                result = json.loads(entry.result_path.read_text(encoding="utf-8"))

        status_raw = result.get("status")
        if status_raw == "completed":
            status: str = "completed"
        elif status_raw == "interrupted":
            status = "interrupted"
        else:
            status = "failed"
        applied = self.registry.complete_run(
            entry.project_id,
            entry.campaign_id,
            self.owner_id,
            entry.generation,
            status=status,  # type: ignore[arg-type]
            exit_code=result.get("exit_code", exit_code),
            reason=result.get("reason") or ("runner_exit" if status == "failed" else None),
            error=result.get("error")
            or (f"Runner exited with code {exit_code}" if status == "failed" else None),
            selected_trial_id=result.get("selected_trial_id"),
            summary=result.get("summary"),
        )
        if not applied:
            # Stale generation or concurrent pause/cancel won the transition.
            self.registry.release_after_stop(
                entry.project_id,
                entry.campaign_id,
                self.owner_id,
                generation=entry.generation,
                for_shutdown=False,
                exit_code=exit_code,
            )

    async def _check_active(self) -> None:
        now = time.monotonic()
        renew_interval = max(0.5, self.config.lease_seconds / 3.0)
        for key in list(self._active):
            entry = self._active[key]
            exit_code = self._poll_exit_code(entry)
            if exit_code is not None:
                try:
                    await self._finalize_exited(entry, exit_code)
                finally:
                    self._active.pop(key, None)
                continue
            if entry.stopping:
                if (
                    entry.stop_started is not None
                    and now - entry.stop_started >= self.config.shutdown_grace_seconds
                ):
                    try:
                        await self._finish_stop(entry, force_after=True)
                    finally:
                        self._active.pop(key, None)
                continue
            if now - entry.last_renewed >= renew_interval:
                renewed = self.registry.renew_lease(
                    entry.project_id,
                    entry.campaign_id,
                    self.owner_id,
                    entry.generation,
                    self.config.lease_seconds,
                )
                entry.last_renewed = now
                if not renewed:
                    await self._begin_stop(entry, for_shutdown=False)
                continue
            try:
                record = self.registry.get(entry.project_id, entry.campaign_id)
            except Exception:
                await self._begin_stop(entry, for_shutdown=False)
                continue
            if (
                record["desired_state"] != "running"
                or record["owner_id"] != self.owner_id
                or int(record["generation"]) != entry.generation
            ):
                await self._begin_stop(entry, for_shutdown=False)

    async def _shutdown_all_runners(self) -> None:
        entries = list(self._active.values())
        self._active.clear()
        if not entries:
            return
        for entry in entries:
            await self._begin_stop(entry, for_shutdown=True)
        deadline = time.monotonic() + self.config.shutdown_grace_seconds
        pending = list(entries)
        while pending and time.monotonic() < deadline:
            still_running: list[_ActiveRunner] = []
            for entry in pending:
                exit_code = self._poll_exit_code(entry)
                if exit_code is not None:
                    await self._finish_stop(entry, force_after=False)
                else:
                    still_running.append(entry)
            pending = still_running
            if pending:
                await asyncio.sleep(0.05)
        for entry in pending:
            await self._finish_stop(entry, force_after=True)
