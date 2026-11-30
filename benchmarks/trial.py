"""Evaluate a candidate from a research swarm worker's JSON trial envelope."""

import argparse
import json
import os
from collections.abc import Sequence
from pathlib import Path

from benchmarks.suite import Task, get_task


def configure_training_device(device: str) -> None:
    import torch

    torch.set_num_threads(1)
    if device == "cuda" and not torch.cuda.is_available():
        raise ValueError("CUDA is unavailable")
    if device == "mps" and not torch.backends.mps.is_available():
        raise ValueError("MPS is unavailable")


def parse_task(argv: Sequence[str] | None = None, *, worker_device: str | None = None) -> Task:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("task", choices=("program", "mlp", "nanogpt"))
    parser.add_argument("--device", choices=("cpu", "mps", "cuda"), default="cpu")
    parser.add_argument("--size", choices=("small", "full"), default="small")
    parser.add_argument("--protocol", choices=("v1", "v2"), default="v1")
    args = parser.parse_args(argv)
    if args.device == "cuda" and worker_device in {"cpu", "mps"}:
        raise ValueError(
            f"CUDA benchmark cannot run on a {worker_device}-bound worker; "
            "set resource: gpu and options.backend.device: cuda:0 for local CUDA"
        )
    if args.task != "program":
        configure_training_device(args.device)
    return get_task(args.task, device=args.device, size=args.size, protocol=args.protocol)


def main() -> None:
    task = parse_task(worker_device=os.environ.get("SWARM_DEVICE"))
    trial = json.loads(Path(os.environ["SWARM_TRIAL"]).read_text())
    metric = task.score(
        trial["candidate"]["params"], seed=trial["seed"], fidelity=trial["fidelity"]
    )
    Path(os.environ["SWARM_METRICS"]).write_text(json.dumps({task.metric: metric}, allow_nan=False))


if __name__ == "__main__":
    main()
