"""Measure serial Qwen GGUF requests on one local llama.cpp CUDA server."""

from __future__ import annotations

import argparse
import hashlib
import http.client
import json
import math
import random
import re
import socket
import statistics
import subprocess
import tempfile
import time
from contextlib import ExitStack, closing
from pathlib import Path
from typing import Any

QWEN_SHA256 = "85e4a5b7b8ef0e48af0e8658f5aaab9c2324c76c1641493f4d1e25fce54b18b9"
PANEL_SEEDS = {"warmup": 7, "tuning": 11, "confirmation": 47}
WORDS = [
    "amber",
    "ash",
    "birch",
    "blue",
    "cedar",
    "clay",
    "fern",
    "lime",
    "mint",
    "oak",
    "pearl",
    "pine",
    "plum",
    "red",
    "rust",
    "sage",
]


def case(panel: str, index: int) -> tuple[str, str]:
    """Look up one exact phrase in a fixed, synthetic table."""
    rng = random.Random(f"{PANEL_SEEDS[panel]}/{index}")
    keys = rng.sample(range(1000, 9999), 64)
    values = [" ".join(rng.choices(WORDS, k=10)) for _ in keys]
    target = rng.randrange(len(keys))
    table = "\n".join(f"{key}: {value}" for key, value in zip(keys, values, strict=True))
    return f"{table}\nCopy only the ten words for key {keys[target]}.", values[target]


def request(port: int, panel: str, index: int, constrained: bool) -> dict[str, Any]:
    question, expected = case(panel, index)
    messages = [{"role": "user", "content": question}]
    with closing(http.client.HTTPConnection("127.0.0.1", port, timeout=60)) as conn:
        headers = {"Content-Type": "application/json"}
        conn.request("POST", "/apply-template", json.dumps({"messages": messages}), headers)
        template = conn.getresponse()
        if template.status != 200:
            raise RuntimeError(f"/apply-template returned {template.status}")
        prompt = json.loads(template.read())["prompt"]
        settings: dict[str, Any] = {
            "prompt": prompt,
            "temperature": 0,
            "seed": 11,
            "n_predict": 48,
            "stream": True,
            "cache_prompt": False,
        }
        if constrained:
            vocabulary = " | ".join(json.dumps(word) for word in WORDS)
            settings["grammar"] = 'root ::= word (" " word){9}\nword ::= ' + vocabulary
        payload = json.dumps(settings)
        start = time.perf_counter()
        conn.request("POST", "/completion", payload, headers)
        reply = conn.getresponse()
        if reply.status != 200:
            raise RuntimeError(f"/completion returned {reply.status}: {reply.read(512)!r}")
        parts: list[str] = []
        ttft_ms = None
        timings = None
        for line in reply:
            if not line.startswith(b"data: "):
                continue
            event = json.loads(line[6:])
            if "error" in event:
                raise RuntimeError(str(event["error"]))
            if content := event.get("content"):
                if ttft_ms is None:
                    ttft_ms = (time.perf_counter() - start) * 1000
                parts.append(content)
            if event.get("stop"):
                if event.get("truncated"):
                    raise RuntimeError("prompt exceeded the context window")
                timings = event["timings"]
                break
        elapsed_ms = (time.perf_counter() - start) * 1000
    if ttft_ms is None or not timings or timings.get("cache_n", 0) != 0:
        raise RuntimeError(f"incomplete or cached generation: {timings}")
    text = "".join(parts).strip()
    return {
        "index": index,
        "correct": text == expected,
        "output": text,
        "ttft_ms": ttft_ms,
        "elapsed_ms": elapsed_ms,
        "timings": timings,
    }


def summary(rows: list[dict[str, Any]]) -> dict[str, Any]:
    def rate(tokens: str, elapsed: str) -> float:
        samples = [r["timings"] for r in rows]
        return float(1000 * sum(s[tokens] for s in samples) / sum(s[elapsed] for s in samples))

    def p95(field: str) -> float:
        return float(sorted(r[field] for r in rows)[math.ceil(0.95 * len(rows)) - 1])

    return {
        "correct": sum(r["correct"] for r in rows),
        "count": len(rows),
        "ttft_median_ms": statistics.median(r["ttft_ms"] for r in rows),
        "ttft_p95_ms": p95("ttft_ms"),
        "latency_p95_ms": p95("elapsed_ms"),
        "prefill_tok_s": rate("prompt_n", "prompt_ms"),
        "decode_tok_s": rate("predicted_n", "predicted_ms"),
    }


def stop(proc: subprocess.Popen[bytes]) -> None:
    proc.terminate()
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--server", type=Path, required=True)
    parser.add_argument("--model", type=Path, required=True)
    parser.add_argument("--ubatch", type=int, choices=[128, 256, 512, 1024], default=512)
    parser.add_argument("--panel", choices=["tuning", "confirmation"], required=True)
    parser.add_argument("--constrained", action="store_true", help="use the ten-word output schema")
    parser.add_argument("--port", type=int, default=0)
    args = parser.parse_args()
    with args.model.open("rb") as model:
        if hashlib.file_digest(model, "sha256").hexdigest() != QWEN_SHA256:
            parser.error("Qwen GGUF checksum mismatch")
    server = str(args.server.resolve(strict=True))
    with socket.socket() as check_port:
        check_port.bind(("127.0.0.1", args.port))
        port = check_port.getsockname()[1]
    flags = [
        "-lv",
        "4",
        "--device",
        "CUDA0",
        "-ngl",
        "all",
        "-c",
        "4096",
        "-np",
        "1",
        "-b",
        "2048",
        "-ub",
        str(args.ubatch),
        "--host",
        "127.0.0.1",
        "--port",
        str(port),
    ]
    smi = [
        "nvidia-smi",
        "-i",
        "0",
        "--query-gpu=memory.used,utilization.gpu",
        "--format=csv,noheader,nounits",
    ]
    with tempfile.TemporaryDirectory() as temp, ExitStack() as stack:
        log_path = Path(temp) / "server.log"
        log = stack.enter_context(log_path.open("wb"))
        sample_path = Path(temp) / "device.csv"
        samples = stack.enter_context(sample_path.open("wb"))
        idle = subprocess.check_output(smi, text=True).strip()
        version = subprocess.check_output([server, "--version"], stderr=subprocess.STDOUT)
        monitor = subprocess.Popen([*smi, "-lms", "250"], stdout=samples)
        stack.callback(stop, monitor)
        ready = False
        start = time.perf_counter()
        proc = subprocess.Popen([server, "-m", str(args.model), *flags], stdout=log, stderr=log)
        stack.callback(stop, proc)
        while time.perf_counter() - start < 120 and proc.poll() is None:
            try:
                with closing(http.client.HTTPConnection("127.0.0.1", port, timeout=2)) as conn:
                    conn.request("GET", "/health")
                    if conn.getresponse().status == 200:
                        ready = True
                        break
            except OSError:
                pass
            time.sleep(0.1)
        startup_s = time.perf_counter() - start
        server_log = log_path.read_text(errors="replace")
        match = re.search(r"offloaded (\d+)/(\d+) layers to GPU", server_log)
        if (
            not ready
            or not match
            or match[1] != match[2]
            or not int(match[1])
            or proc.poll() is not None
        ):
            raise RuntimeError(f"full CUDA offload missing\n{server_log[-3500:]}")
        first = request(port, "warmup", 0, args.constrained)
        rows = [request(port, args.panel, i, args.constrained) for i in range(20)]
        gpu = [line.split(",") for line in sample_path.read_text().splitlines() if "," in line]
        report = {
            "model_sha256": QWEN_SHA256,
            "server_version": version.decode().strip(),
            "flags": flags,
            "constrained": args.constrained,
            "panel": args.panel,
            "offload": match[0],
            "server_start_s": startup_s,
            "first_request": first,
            "rows": rows,
            "warm": summary(rows),
            "idle_mib_util": idle,
            "sampled_peak_mib": max(int(row[0]) for row in gpu),
            "sampled_peak_util_pct": max(int(row[1]) for row in gpu),
        }
    print(json.dumps(report, allow_nan=False))


if __name__ == "__main__":
    main()
