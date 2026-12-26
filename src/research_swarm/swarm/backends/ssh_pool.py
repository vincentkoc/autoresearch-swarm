"""Dispatch to dedicated SSH hosts through OpenSSH.

Hosts require only SSH access and the workload checkout at task_dir.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import shlex
import sys
from dataclasses import dataclass
from typing import Any

from research_swarm.swarm.backends import remote
from research_swarm.swarm.backends.capacity import Slots
from research_swarm.swarm.interfaces import Attempt, CampaignSpec, FailureClass, Result


@dataclass(frozen=True, kw_only=True)
class PoolHost:
    target: str
    task_dir: str
    python: str = "python3"
    device: str = "cuda"


class SSHPoolBackend:
    def __init__(self, hosts: list[PoolHost], *, ssh: str = "ssh") -> None:
        if len({h.target for h in hosts}) != len(hosts):
            raise ValueError("pool hosts must be unique")
        if any(
            not h.target or h.target.startswith("-") or any(c.isspace() for c in h.target)
            for h in hosts
        ):
            raise ValueError("invalid SSH target")
        self._slots = Slots(len(hosts))
        self._available = list(hosts)
        self.ssh = ssh
        self._stopping = False

    def free_slots(self, spec: CampaignSpec) -> int:
        return 0 if self._stopping else self._slots.free(spec)

    async def execute(self, spec: CampaignSpec, attempt: Attempt) -> Result:
        async with self._slots.claim(spec):
            if self._stopping:
                return Result(
                    attempt=attempt,
                    status="lost",
                    error="pool is stopping",
                    failure_class="backend_setup",
                )
            host = self._available.pop(0)
            failure_class: FailureClass = "remote_dispatch"
            try:
                worker = shlex.join(
                    [host.python, "-m", "research_swarm.swarm.backends.ssh_pool", "run"]
                )
                payload = remote.request(spec, attempt, host.task_dir, host.device)
                payload["acknowledge_start"] = True
                output = await remote.command(
                    [
                        self.ssh,
                        "-o",
                        "BatchMode=yes",
                        "-o",
                        "ConnectTimeout=15",
                        "-o",
                        "ServerAliveInterval=15",
                        "-o",
                        "ServerAliveCountMax=3",
                        "--",
                        host.target,
                        worker,
                    ],
                    timeout=spec.trial_timeout_seconds + 1800,
                    payload=json.dumps(payload, allow_nan=False).encode(),
                    started_attempt=attempt.attempt_id,
                )
                failure_class = "invalid_output"
                return remote.read_result(output, attempt)
            except (OSError, ValueError, RuntimeError, TimeoutError) as error:
                return Result(
                    attempt=attempt,
                    status="lost",
                    error=str(error) or type(error).__name__,
                    failure_class=failure_class,
                )
            finally:
                self._available.append(host)

    async def stop(self) -> None:
        """Stop admitting new trials on this pool after active attempts drain."""
        self._stopping = True
        if self._slots.active:
            raise RuntimeError("pool is draining active attempts")


def from_spec(spec: CampaignSpec) -> SSHPoolBackend:
    """Build a dedicated pool from options.backend.hosts in campaign YAML."""
    options = dict(getattr(spec, "options", {}).get("backend", {}))
    hosts = [PoolHost(**dict(entry)) for entry in options.pop("hosts")]
    return SSHPoolBackend(hosts, **options)


async def run_on_host(payload: dict[str, Any]) -> None:
    await remote.run(payload)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["run"])
    parser.parse_args()
    asyncio.run(run_on_host(json.load(sys.stdin)))
