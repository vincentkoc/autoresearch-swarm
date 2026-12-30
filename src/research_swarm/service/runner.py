"""Isolated child coordinator process for one managed service campaign."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import signal
from pathlib import Path
from typing import Any

from pydantic import TypeAdapter

from research_swarm.swarm.command import run_spec_async
from research_swarm.swarm.interfaces import CampaignSpec
from research_swarm.swarm.private_files import write_private
from research_swarm.swarm.store_backend import StoreOptions


def _write_result(path: Path, payload: dict[str, Any]) -> None:
    write_private(path, json.dumps(payload, allow_nan=False, separators=(",", ":")).encode("utf-8"))


async def _execute_campaign(
    spec: CampaignSpec,
    database: Path,
    *,
    retry_exhausted: bool,
    store_options: StoreOptions | None,
) -> tuple[str, int, dict[str, Any] | None, str | None]:
    loop = asyncio.get_running_loop()
    task = asyncio.create_task(
        run_spec_async(
            spec,
            database,
            retry_exhausted=retry_exhausted,
            # Only the supervisor supplies this spec. Reconcile a staged increase
            # here so a crash after the registry commit cannot strand a queue.
            allow_budget_extension=True,
            store_options=store_options,
        )
    )
    cancelled_by_signal = False

    def _on_signal() -> None:
        nonlocal cancelled_by_signal
        cancelled_by_signal = True
        task.cancel()

    installed: list[signal.Signals] = []
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, _on_signal)
            installed.append(sig)
        except (NotImplementedError, RuntimeError):
            pass

    try:
        report, code = await task
        reason = str(report.get("reason") or "")
        if reason == "dispatch_unavailable":
            return "failed", code, report, "dispatch_unavailable"
        return "completed", code, report, None
    except asyncio.CancelledError:
        if cancelled_by_signal:
            return "interrupted", 0, None, None
        raise
    except Exception as exc:
        return "failed", 1, None, f"{type(exc).__name__}: {exc}"
    finally:
        for sig in installed:
            loop.remove_signal_handler(sig)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--request-file", type=Path, required=True)
    args = parser.parse_args(argv)

    request = json.loads(args.request_file.read_text(encoding="utf-8"))
    result_path = Path(request["result_path"])
    database = Path(request["database"])
    spec_data = dict(request["spec"])
    spec = TypeAdapter(CampaignSpec).validate_json(json.dumps(spec_data), strict=True)
    retry_exhausted = bool(request.get("retry_exhausted", False))
    store_opts = (
        StoreOptions.model_validate(request["store_options"])
        if request.get("store_options")
        else None
    )

    os.makedirs(database.parent, mode=0o700, exist_ok=True)
    status, code, report, error = asyncio.run(
        _execute_campaign(
            spec,
            database,
            retry_exhausted=retry_exhausted,
            store_options=store_opts,
        )
    )
    selected_trial_id: str | None = None
    reason: str | None = None
    summary: dict[str, Any] | None = None
    if isinstance(report, dict):
        reason = report.get("reason")
        selected = report.get("selected")
        if isinstance(selected, dict):
            result_obj = selected.get("result")
            if isinstance(result_obj, dict):
                attempt_obj = result_obj.get("attempt")
                if isinstance(attempt_obj, dict):
                    trial_obj = attempt_obj.get("trial")
                    if isinstance(trial_obj, dict):
                        selected_trial_id = trial_obj.get("trial_id")
        summary = {
            "campaign_id": report.get("campaign_id"),
            "evaluation_mode": report.get("evaluation_mode"),
            "reason": reason,
            "trials": report.get("trials"),
            "observations": report.get("observations"),
            "failed": report.get("failed"),
            "lost": report.get("lost"),
            "selected_trial_id": selected_trial_id,
            "selected_score": selected.get("score") if isinstance(selected, dict) else None,
            "confirmed_score": report.get("confirmed_score"),
            "proposer_usage": report.get("proposer_usage"),
            "proposer_models": report.get("proposer_models"),
        }
    _write_result(
        result_path,
        {
            "status": status,
            "exit_code": code,
            "reason": reason,
            "error": error,
            "selected_trial_id": selected_trial_id,
            "summary": summary,
        },
    )
    return 0 if status in ("completed", "interrupted") else 1


if __name__ == "__main__":
    raise SystemExit(main())
