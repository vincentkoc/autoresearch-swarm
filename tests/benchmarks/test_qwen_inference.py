import json
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer
from threading import Thread

import pytest

from benchmarks.qwen_inference import case, request, summary


@contextmanager
def completion(events: list[dict], requests: list[dict]) -> Iterator[int]:
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            requests.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            self.send_response(200)
            self.end_headers()
            if self.path == "/apply-template":
                self.wfile.write(b'{"prompt":"formatted"}')
                return
            for event in events:
                self.wfile.write(b"data: " + json.dumps(event).encode() + b"\n\n")

    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        try:
            yield server.server_port
        finally:
            server.shutdown()
            thread.join()


def test_stream_counts_only_complete_uncached_answers():
    question, answer = case("confirmation", 0)
    timings = {"cache_n": 0, "prompt_n": 20, "prompt_ms": 10, "predicted_n": 10, "predicted_ms": 50}
    events = [{"content": answer}, {"stop": True, "timings": timings}]
    requests: list[dict] = []
    with completion(events, requests) as port:
        row = request(port, "confirmation", 0, True)
    assert requests[0]["messages"][0]["content"] == question
    assert requests[1]["cache_prompt"] is False
    assert "\nword ::=" in requests[1]["grammar"]
    assert answer not in requests[1]["grammar"]
    assert row["ttft_ms"] <= row["elapsed_ms"]
    assert summary([row])["correct"] == 1
    assert summary([row])["prefill_tok_s"] == 2000
    assert summary([row])["decode_tok_s"] == 200


@pytest.mark.parametrize("tail", [[], [{"stop": True, "timings": {"cache_n": 1}}]])
def test_incomplete_or_cached_stream_fails(tail):
    with completion([{"content": "prefix"}, *tail], []) as port, pytest.raises(RuntimeError):
        request(port, "tuning", 0, False)
