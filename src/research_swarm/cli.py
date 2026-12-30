"""JSON-first local, remote, and agent entry points."""

from __future__ import annotations

import argparse
import asyncio
import math
import re
import sqlite3
import sys
from pathlib import Path
from typing import Any, TextIO

import httpx

from research_swarm.client import ResearchClient
from research_swarm.publish import PublishError
from research_swarm.swarm.canonical import canonical_bytes, record_digest, strict_json_loads
from research_swarm.swarm.errors import ErrorCode, ResearchError
from research_swarm.swarm.private_files import read_private
from research_swarm.swarm.report import CampaignReader
from research_swarm.swarm.store import LegacyDatabaseError


def _emit_json(value: Any, *, stream: TextIO | None = None) -> None:
    """Emit canonical UTF-8 JSON regardless of the terminal or pipe's text encoding."""
    target = stream if stream is not None else sys.stdout
    payload = canonical_bytes(value) + b"\n"
    buffer = getattr(target, "buffer", None)
    if buffer is None:
        target.write(payload.decode("utf-8"))
    else:
        target.flush()
        buffer.write(payload)
        buffer.flush()
    target.flush()


def _emit_text(value: str, *, stream: TextIO | None = None) -> None:
    """Emit UTF-8 text regardless of the terminal or pipe's text encoding."""
    target = stream if stream is not None else sys.stdout
    buffer = getattr(target, "buffer", None)
    if buffer is None:
        target.write(value)
    else:
        target.flush()
        buffer.write(value.encode("utf-8"))
        buffer.flush()
    target.flush()


def _service_budget_arguments(command: argparse.ArgumentParser) -> None:
    trials = command.add_mutually_exclusive_group()
    trials.add_argument("--max-trials", type=int, help="Total trial ceiling, not extra trials")
    trials.add_argument("--unlimited-trials", action="store_true", help="Remove the trial ceiling")
    hours = command.add_mutually_exclusive_group()
    hours.add_argument(
        "--max-hours", type=float, help="Total hours since original start, including pauses"
    )
    hours.add_argument("--unlimited-hours", action="store_true", help="Remove the time ceiling")


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(prog="research", description=__doc__)
    root.add_argument("--state-dir", type=Path)
    root.add_argument("--controller", help="Use an HTTP research controller")
    root.add_argument("--token-file", type=Path, help="Private credential file, never a raw token")
    commands = root.add_subparsers(dest="action", required=True)
    new_cmd = commands.add_parser("new", help="Scaffold a runnable campaign YAML file")
    new_cmd.add_argument("path", type=Path, help="Output YAML path")
    new_cmd.add_argument(
        "--template",
        choices=("code", "script", "params"),
        default="code",
        help="Campaign template (default: code)",
    )
    new_cmd.add_argument("--id", dest="campaign_id", help="Campaign ID (defaults to filename stem)")
    new_cmd.add_argument("--target", help="Target source file or script path")
    new_cmd.add_argument("--command", help="Evaluation command string")
    new_cmd.add_argument("--metric", help="Primary metric name (default: score)")
    new_cmd.add_argument(
        "--direction",
        choices=("maximize", "minimize"),
        default="maximize",
        help="Optimization direction (default: maximize)",
    )
    new_cmd.add_argument("--provider", default="openai", help="Search provider (default: openai)")
    new_cmd.add_argument("--model", help="Search model name")
    new_cmd.add_argument(
        "--metric-regex", dest="metric_regex", help="Regex capturing the primary metric"
    )
    new_cmd.add_argument("--force", action="store_true", help="Overwrite an existing output file")
    run_cmd = commands.add_parser("run", help="Run or resume a YAML campaign")
    run_cmd.add_argument("spec", type=Path, help="Campaign YAML file")
    run_cmd.add_argument(
        "--extend", action="store_true", help="Raise saved trial/time ceilings on resume"
    )
    run_cmd.add_argument(
        "--retry-exhausted", action="store_true", help="Ask the proposer again after exhaustion"
    )
    run_cmd.add_argument("--db", type=Path, help="SQLite queue (default: swarm.sqlite beside spec)")
    run_cmd.add_argument("--workers", type=int, help="Override max_workers for this run")
    run_cmd.add_argument("--trials", type=int, help="Override max_trials for this run")
    run_cmd.add_argument("--provider", help="Override options.search.provider for this run")
    run_cmd.add_argument("--model", help="Override options.search.model for this run")
    run_cmd.add_argument(
        "--warm", action="store_true", help="Enable persistent WarmBackend workers for this run"
    )
    run_cmd.add_argument(
        "--quiet", action="store_true", help="Suppress live progress lines on stderr"
    )
    run_cmd.add_argument(
        "--publish", metavar="URL", help="Also publish progress to a shared service URL"
    )
    run_cmd.add_argument("--project", help="Service project ID used with --publish")
    run_cmd.add_argument(
        "--publish-token-file", type=Path, help="Private project bearer file for --publish"
    )
    run_cmd.add_argument(
        "--publish-every",
        type=float,
        default=30.0,
        help="Seconds between publish checks (default: 30)",
    )
    run_cmd.add_argument("--host-label", help="Label recorded with published results")
    publish_cmd = commands.add_parser(
        "publish", help="Publish a local campaign database to a shared service"
    )
    publish_cmd.add_argument("--db", type=Path, required=True, help="Local swarm campaign database")
    publish_cmd.add_argument("--campaign", required=True, help="Campaign ID to publish")
    publish_cmd.add_argument("--service", required=True, help="Shared service base URL")
    publish_cmd.add_argument("--project", required=True, help="Service project ID")
    publish_cmd.add_argument(
        "--token-file",
        type=Path,
        dest="publish_token_file",
        help="Private project bearer file (omit for open-access services)",
    )
    publish_cmd.add_argument(
        "--every",
        type=float,
        help="Keep publishing changed revisions every SECONDS until the campaign completes",
    )
    publish_cmd.add_argument(
        "--idle-exit",
        type=float,
        default=900.0,
        help="With --every, exit after SECONDS without progress or active trials (default: 900)",
    )
    publish_cmd.add_argument("--host-label", help="Label recorded with published results")
    status_cmd = commands.add_parser("status", help="Show campaign progress and top candidates")
    status_cmd.add_argument(
        "campaign", nargs="?", help="Campaign ID (auto-selected if database contains only one)"
    )
    status_cmd.add_argument("--db", type=Path, help="Local swarm campaign database")
    status_cmd.add_argument(
        "--json", action="store_true", dest="as_json", help="Emit canonical JSON"
    )
    watch_cmd = commands.add_parser("watch", help="Watch campaign progress and leaderboard live")
    watch_cmd.add_argument(
        "campaign", nargs="?", help="Campaign ID (auto-selected if only one exists)"
    )
    watch_cmd.add_argument("--db", type=Path, help="Local swarm campaign database")
    watch_cmd.add_argument(
        "--interval",
        type=float,
        default=1.0,
        help="Polling interval in seconds (default: 1.0)",
    )
    watch_cmd.add_argument("--once", action="store_true", help="Render one snapshot and exit")
    diff_cmd = commands.add_parser("diff", help="Print a candidate's raw unified diff")
    diff_cmd.add_argument(
        "campaign", nargs="?", help="Campaign ID (auto-selected if database contains only one)"
    )
    diff_cmd.add_argument(
        "--candidate", help="Candidate ID or human alias (defaults to selected or best scored)"
    )
    diff_cmd.add_argument("--db", type=Path, help="Local swarm campaign database")
    apply_cmd = commands.add_parser(
        "apply", help="Apply a candidate's unified diff to target files"
    )
    apply_cmd.add_argument(
        "campaign", nargs="?", help="Campaign ID (auto-selected if database contains only one)"
    )
    apply_cmd.add_argument(
        "--candidate", help="Candidate ID or human alias (defaults to selected or best scored)"
    )
    apply_cmd.add_argument("--db", type=Path, help="Local swarm campaign database")
    apply_cmd.add_argument(
        "--dir",
        type=Path,
        default=Path("."),
        dest="directory",
        help="Target directory to patch (default: current directory)",
    )
    apply_cmd.add_argument(
        "--dry-run", action="store_true", help="Validate and simulate the patch without writing"
    )
    submit_cmd = commands.add_parser(
        "submit", help="Submit a candidate into a local campaign queue"
    )
    submit_cmd.add_argument("campaign", help="Target campaign ID")
    submit_cmd.add_argument("--id", required=True, dest="candidate_id", help="Candidate ID")
    submit_cmd.add_argument("--db", type=Path, help="Local swarm campaign database")
    submit_cmd.add_argument("--params", help="Candidate parameters as a JSON object")
    submit_cmd.add_argument("--diff", type=Path, help="Path to a unified diff file")
    submit_cmd.add_argument("--text", type=Path, help="Path to a candidate text artifact")
    submit_cmd.add_argument("--operator", default="cli", help="Recorded operator name")
    submit_cmd.add_argument("--family", default="default", help="Recorded candidate family")
    submit_cmd.add_argument("--seed", type=int, help="Optional evaluation seed override")
    submit_cmd.add_argument("--fidelity", type=float, help="Optional fidelity rung override")
    swarm = commands.add_parser("swarm", help="Run a capacity-driven research campaign")
    swarm_commands = swarm.add_subparsers(dest="swarm_action", required=True)
    swarm_run = swarm_commands.add_parser("run", help="Run or resume a YAML campaign")
    swarm_run.add_argument("spec", type=Path, help="Campaign YAML file")
    swarm_run.add_argument(
        "--extend", action="store_true", help="Raise saved trial/time ceilings on resume"
    )
    swarm_run.add_argument(
        "--retry-exhausted", action="store_true", help="Ask the proposer again after exhaustion"
    )
    swarm_run.add_argument(
        "--db", type=Path, help="SQLite queue (default: swarm.sqlite beside spec)"
    )
    swarm_run.add_argument(
        "--quiet", action="store_true", help="Suppress live progress lines on stderr"
    )
    remote_worker = swarm_commands.add_parser(
        "worker",
        help="Run a locally configured workload for an HTTP campaign, "
        "or pull remote runner trials from a shared service with --service",
    )
    remote_worker.add_argument("spec", type=Path, nargs="?")
    remote_worker.add_argument(
        "--worker-id", help="Stable worker identity (default with --service: host and platform)"
    )
    remote_worker.add_argument("--once", action="store_true", help="Attempt one claim and exit")
    remote_worker.add_argument(
        "--service", help="Shared service URL; pull trials for a remote runner profile"
    )
    remote_worker.add_argument("--project", help="Service project ID (with --service)")
    remote_worker.add_argument("--runner", help="Remote runner profile ID (with --service)")
    remote_worker.add_argument(
        "--repo",
        type=Path,
        help="Local git clone holding the campaign's pinned commit (with --service)",
    )
    remote_worker.add_argument(
        "--labels",
        action="append",
        default=[],
        help="Extra capability labels, comma separated; the host label such as "
        "macos-arm64 is always sent",
    )
    remote_worker.add_argument(
        "--provider-base-url",
        action="append",
        default=[],
        metavar="PROVIDER=URL",
        help="Worker-local endpoint for a model provider, e.g. openai=http://127.0.0.1:8080/v1",
    )
    remote_worker.add_argument(
        "--cache-dir",
        type=Path,
        help="Private workspace cache (default: ~/.cache/research-swarm/worker)",
    )
    remote_worker.add_argument(
        "--poll-seconds", type=float, default=2.0, help="Idle claim interval (with --service)"
    )
    from research_swarm.swarm.agents import add_arguments

    add_arguments(swarm_commands.add_parser("advise", help="Request campaign advice"))
    commands.add_parser("init", help="Initialize a private campaign database")
    serve = commands.add_parser("serve", help="Serve the authenticated control API")
    serve.add_argument("--host", default=None)
    serve.add_argument("--port", type=int, default=None)
    serve.add_argument("--db", type=Path, help="Local swarm campaign database")
    serve.add_argument(
        "--service-config",
        type=Path,
        help="Opt-in multi-project shared campaign service YAML configuration",
    )
    serve.add_argument("--worker-campaign", help="Campaign served to the enrolled worker")
    serve.add_argument("--worker-id", help="Identity recorded on this worker's claims")
    serve.add_argument("--worker-token-file", type=Path, help="Private worker bearer file")
    service = commands.add_parser(
        "service", help="Manage project-scoped campaigns on a shared campaign service"
    )
    service_actions = service.add_subparsers(dest="service_action", required=True)
    svc_proj = service_actions.add_parser("project", help="Show authorized project profile limits")
    svc_proj.add_argument("project_id")
    svc_create = service_actions.add_parser("create", help="Create a campaign from JSON/YAML")
    svc_create.add_argument("project_id")
    svc_create.add_argument(
        "--file", type=Path, required=True, help="Campaign request JSON or YAML"
    )
    svc_create.add_argument("--start", action="store_true", help="Start campaign immediately")
    svc_create.add_argument("--idempotency-key", help="Optional idempotency key")
    _service_budget_arguments(svc_create)
    svc_extend = service_actions.add_parser(
        "extend", help="Raise campaign budget ceilings and leave paused until resume"
    )
    svc_extend.add_argument("project_id")
    svc_extend.add_argument("campaign_id")
    _service_budget_arguments(svc_extend)
    svc_list = service_actions.add_parser("list", help="List campaigns in one project")
    svc_list.add_argument("project_id")
    svc_list.add_argument("--cursor")
    svc_list.add_argument("--limit", type=int, default=100)
    for action_name, help_text in (
        ("status", "Read campaign lifecycle status"),
        ("start", "Start a created campaign"),
        ("pause", "Pause a running campaign cleanly"),
        ("resume", "Resume a paused or failed campaign"),
        ("cancel", "Cancel a campaign permanently"),
        ("result", "Fetch selected result, provenance and artifact list"),
        ("artifacts", "List campaign-scoped artifacts"),
    ):
        sub = service_actions.add_parser(action_name, help=help_text)
        sub.add_argument("project_id")
        sub.add_argument("campaign_id")
    svc_wait = service_actions.add_parser(
        "wait", help="Wait for a campaign to reach terminal state"
    )
    svc_wait.add_argument("project_id")
    svc_wait.add_argument("campaign_id")
    svc_wait.add_argument("--interval", type=float, default=0.5)
    svc_wait.add_argument("--timeout", type=float, default=300.0)
    svc_dl = service_actions.add_parser("download", help="Download a verified campaign artifact")
    svc_dl.add_argument("project_id")
    svc_dl.add_argument("campaign_id")
    svc_dl.add_argument("artifact_id")
    svc_dl.add_argument("destination", type=Path)
    mcp = commands.add_parser("mcp", help="Expose typed agent tools over stdio")
    mcp.add_argument("--db", type=Path, help="Local swarm campaign database")
    reports = commands.add_parser("report", help="Render immutable research reports")
    report_actions = reports.add_subparsers(dest="report_action", required=True)
    for operation in ("plot", "view"):
        plot = report_actions.add_parser(operation, help="Export bounded captured evidence")
        source = plot.add_mutually_exclusive_group()
        source.add_argument("--file", type=Path, help="Offline report record or snapshot JSON")
        source.add_argument("--db", type=Path, help="Local swarm campaign database")
        plot.add_argument("--campaign", help="Campaign ID to read from --db")
        plot.add_argument("--compare-file", action="append", type=Path, default=[])
        plot.add_argument("--comparison-digest")
        plot.add_argument("--metric")
        plot.add_argument("--unit")
        plot.add_argument("--direction", choices=("minimize", "maximize"))
        plot.add_argument(
            "--output", type=Path, required=True, help="New SVG/HTML path; never overwrite"
        )
        plot.add_argument("--title", default="Swarm · campaign")
        plot.add_argument(
            "--label", action="append", help="One display label per report, in input order"
        )
        if operation == "view":
            plot.add_argument(
                "--project-repository", help="Optional HTTPS GitHub project repository for About"
            )
    budget = commands.add_parser("budget")
    budget.add_argument("campaign_id")
    budget.add_argument("--db", type=Path, help="Read measured campaign cost from SQLite")
    events = commands.add_parser("events")
    events.add_argument("--campaign")
    events.add_argument("--db", type=Path)
    events.add_argument("--after", type=int, default=0)
    events.add_argument("--limit", type=int, default=100)
    artifact = commands.add_parser("artifact")
    artifact_actions = artifact.add_subparsers(dest="artifact_action", required=True)
    upload = artifact_actions.add_parser("upload")
    upload.add_argument("path", type=Path)
    upload.add_argument("--db", type=Path, help="Local swarm campaign database")
    download = artifact_actions.add_parser("download")
    download.add_argument("--db", type=Path, help="Local swarm campaign database")
    download.add_argument("identifier")
    download.add_argument("destination", type=Path)
    return root


def _read_json_object(path: Path, *, limit: int) -> dict[str, Any]:
    with path.open("rb") as stream:
        content = stream.read(limit + 1)
    if len(content) > limit:
        raise ValueError("Command body exceeds its limit")
    value = strict_json_loads(content)
    if not isinstance(value, dict):
        raise ValueError("Command request must be an object")
    return dict(value)


def _plot_reports(reports: list[dict[str, Any]], args: argparse.Namespace) -> dict[str, Any]:
    from research_swarm.swarm.records import MetricDefinition
    from research_swarm.swarm.report.plot import render_hill_climb_svg

    snapshots = []
    for report in reports:
        content = report.get("data", report)
        if not isinstance(content, dict):
            raise ValueError("Report content must be an object")
        if "report_digest" in content:
            expected = record_digest(
                "research.report",
                {key: value for key, value in content.items() if key != "report_digest"},
            )
            if content["report_digest"] != expected:
                raise ValueError("Report digest does not match its captured content")
        snapshots.append(content.get("snapshot", content))
    metric = MetricDefinition(name=args.metric, unit=args.unit, direction=args.direction)
    renderer = render_hill_climb_svg
    output_format = "svg"
    if args.report_action == "view":
        from research_swarm.swarm.report.view import render_report_html

        renderer = render_report_html
        output_format = "html"
    presentation = (
        {"project_repository": args.project_repository} if args.report_action == "view" else {}
    )
    rendered = renderer(
        snapshots,
        comparison_digest=args.comparison_digest,
        metric=metric,
        title=args.title,
        labels=args.label,
        **presentation,
    )
    with args.output.open("x", encoding="utf-8", newline="\n") as output:
        output.write(rendered)
    return {"output": str(args.output), "format": output_format, "reports": len(snapshots)}


def _database(args: argparse.Namespace) -> Path:
    from research_swarm.swarm.private_files import campaign_database, default_state_directory

    if args.db is not None:
        if args.state_dir is not None:
            raise ValueError("Choose one database location with --db or --state-dir")
        return Path(args.db).expanduser().absolute()
    return campaign_database(args.state_dir or default_state_directory())


def _read_client(args: argparse.Namespace) -> ResearchClient:
    if args.controller:
        if args.db or args.state_dir or not args.token_file:
            raise ValueError("Remote campaign reads require --controller and --token-file")
        return ResearchClient.connect(args.controller, _token(args.token_file))
    if args.token_file:
        raise ValueError("Local campaign reads use filesystem access")
    return ResearchClient(CampaignReader(_database(args)))


def _token(path: Path) -> str:
    path = path.expanduser().absolute()
    return read_private(path.parent, path.name, limit=256).decode("ascii").strip()


def _require_local(args: argparse.Namespace, message: str) -> None:
    if args.controller or args.token_file:
        raise ValueError(message)


def _cmd_artifact(args: argparse.Namespace) -> int:
    from research_swarm.swarm.files import CampaignFiles

    _require_local(args, "Artifact operations require a local campaign database")
    database = _database(args)
    if args.artifact_action == "download":
        if not database.is_file():
            raise FileNotFoundError(database)
    else:
        database.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    files = CampaignFiles(database)
    if args.artifact_action == "upload":
        result = files.put(args.path).model_dump(mode="json")
    else:
        result = files.download(args.identifier, args.destination).model_dump(mode="json")
    _emit_json(result)
    return 0


def _cmd_serve_or_mcp(args: argparse.Namespace) -> int:
    from research_swarm.api.campaign import campaign_app, campaign_tools

    if args.controller:
        raise ValueError("This service reads a local campaign database")
    if args.action == "serve" and args.service_config is not None:
        if any(
            (
                args.db,
                args.state_dir,
                args.token_file,
                args.worker_campaign,
                args.worker_id,
                args.worker_token_file,
            )
        ):
            raise ValueError(
                "--service-config cannot be combined with single-database or worker CLI flags"
            )
        import uvicorn

        from research_swarm.service.app import service_app
        from research_swarm.service.config import load_service_config

        config = load_service_config(args.service_config)
        host = config.host if args.host is None else args.host
        port = config.port if args.port is None else args.port
        uvicorn.run(service_app(config), host=host, port=port)
        return 0
    reader = CampaignReader(_database(args))
    if args.action == "mcp":
        if args.token_file:
            raise ValueError("Local campaign MCP reads the selected database directly")
        campaign_tools(reader).run(transport="stdio")
        return 0
    import uvicorn

    if not args.token_file:
        raise ValueError("Campaign HTTP reads require --token-file")
    token = _token(args.token_file)
    from research_swarm.api.worker import WorkerGrant

    worker = None
    if any((args.worker_campaign, args.worker_id, args.worker_token_file)):
        if not (args.worker_campaign and args.worker_token_file):
            raise ValueError("Supply --worker-campaign and --worker-token-file together")
        worker = WorkerGrant(args.worker_campaign, args.worker_id, _token(args.worker_token_file))
    host = "127.0.0.1" if args.host is None else args.host
    port = 8765 if args.port is None else args.port
    uvicorn.run(campaign_app(reader, token, worker=worker), host=host, port=port)
    return 0


def _service_budget(args: argparse.Namespace) -> dict[str, int | float | bool]:
    budget: dict[str, int | float | bool] = {}
    if args.max_trials is not None:
        if args.max_trials < 1:
            raise ValueError("--max-trials must be positive")
        budget["max_trials"] = args.max_trials
    if args.max_hours is not None:
        if not math.isfinite(args.max_hours) or args.max_hours <= 0:
            raise ValueError("--max-hours must be positive and finite")
        budget["max_hours"] = args.max_hours
    if args.unlimited_trials:
        budget["unlimited_trials"] = True
    if args.unlimited_hours:
        budget["unlimited_hours"] = True
    return budget


def _cmd_service(args: argparse.Namespace) -> int:
    import time

    import yaml

    if args.state_dir or not args.controller or not args.token_file:
        raise ValueError("Service commands require --controller and --token-file")
    action = args.service_action
    with ResearchClient.connect(args.controller, _token(args.token_file)) as client:
        if action == "project":
            result = client.project_info(args.project_id)
        elif action == "create":
            raw_text = args.file.read_text(encoding="utf-8")
            parsed = yaml.safe_load(raw_text)
            if not isinstance(parsed, dict):
                raise ValueError("Campaign request file must contain a JSON or YAML object")
            body = dict(parsed)
            body.update(_service_budget(args))
            for dimension in ("trials", "hours"):
                if body.get(f"unlimited_{dimension}") and body.get(f"max_{dimension}") is not None:
                    raise ValueError(f"Cannot combine unlimited_{dimension} with max_{dimension}")
            if args.start:
                body["start"] = True
            result = client.create_campaign(
                args.project_id, body, idempotency_key=args.idempotency_key
            )
        elif action == "list":
            result = client.project_campaigns(args.project_id, cursor=args.cursor, limit=args.limit)
        elif action == "status":
            result = client.campaign_status(args.project_id, args.campaign_id)
        elif action == "start":
            result = client.start_campaign(args.project_id, args.campaign_id)
        elif action == "pause":
            result = client.pause_campaign(args.project_id, args.campaign_id)
        elif action == "extend":
            budget = _service_budget(args)
            if not budget:
                raise ValueError("Specify at least one new trial or time ceiling")
            result = client.extend_campaign(args.project_id, args.campaign_id, budget)
        elif action == "resume":
            result = client.resume_campaign(args.project_id, args.campaign_id)
        elif action == "cancel":
            result = client.cancel_campaign(args.project_id, args.campaign_id)
        elif action == "result":
            result = client.campaign_result(args.project_id, args.campaign_id)
        elif action == "artifacts":
            result = client.campaign_artifacts(args.project_id, args.campaign_id)
        elif action == "download":
            result = client.download_campaign_artifact(
                args.project_id, args.campaign_id, args.artifact_id, args.destination
            )
        elif action == "wait":
            if args.interval <= 0 or args.timeout <= 0:
                raise ValueError("Wait interval and timeout must be positive")
            deadline = time.monotonic() + args.timeout
            terminal = {"completed", "failed", "cancelled"}
            while True:
                status = client.campaign_status(args.project_id, args.campaign_id)
                if status["runtime_state"] in terminal:
                    result = status
                    break
                if time.monotonic() >= deadline:
                    raise TimeoutError(
                        f"Campaign {args.campaign_id!r} still in state {status['runtime_state']!r}"
                    )
                time.sleep(args.interval)
        else:
            raise ValueError(f"Unknown service action {action!r}")
    _emit_json(result)
    return 0


def _cmd_service_worker(args: argparse.Namespace) -> int:
    import socket

    from research_swarm.service.remote import platform_label
    from research_swarm.service.remote_worker import (
        WorkerRejected,
        WorkerSettings,
        run_service_worker_until_signal,
    )

    if args.spec is not None or args.controller or args.state_dir:
        raise ValueError("--service workers take no SPEC, --controller or --state-dir")
    if not args.project or not args.runner or args.repo is None:
        raise ValueError("--service workers require --project, --runner and --repo")
    host = platform_label()
    extra = [label.strip() for item in args.labels for label in item.split(",") if label.strip()]
    labels = tuple(dict.fromkeys([host, *extra]))
    worker_id = args.worker_id or re.sub(
        r"[^A-Za-z0-9._-]+", "-", f"{socket.gethostname().split('.')[0]}-{host}"
    ).strip("-.")
    base_urls: dict[str, str] = {}
    for item in args.provider_base_url:
        provider, sep, url = item.partition("=")
        if not sep or not provider.strip() or not url.strip():
            raise ValueError("--provider-base-url takes PROVIDER=URL")
        base_urls[provider.strip()] = url.strip()
    cache_dir = (
        args.cache_dir
        if args.cache_dir is not None
        else Path.home() / ".cache" / "research-swarm" / "worker"
    )
    settings = WorkerSettings(
        service=args.service,
        project_id=args.project,
        runner_id=args.runner,
        worker_id=worker_id,
        repo=args.repo.expanduser().absolute(),
        cache_dir=cache_dir.expanduser().absolute(),
        token=_token(args.token_file) if args.token_file else None,
        labels=labels,
        poll_seconds=args.poll_seconds,
        provider_base_urls=base_urls,
    )
    try:
        ran = asyncio.run(run_service_worker_until_signal(settings, once=args.once))
    except WorkerRejected as error:
        raise ValueError(str(error)) from error
    except httpx.HTTPStatusError as error:
        raise ValueError(f"Worker request returned HTTP {error.response.status_code}") from error
    _emit_json({"worker_id": worker_id, "labels": list(labels), "ran": ran})
    return 0


def _cmd_swarm(args: argparse.Namespace) -> int:
    if args.swarm_action == "advise":
        from research_swarm.swarm.agents import advise

        _require_local(args, "Campaign advice reads a local campaign database")
        result = asyncio.run(advise(_database(args), args))
        _emit_json(result)
        return 0 if result["status"] == "ok" else 3
    if args.swarm_action == "worker" and args.service:
        return _cmd_service_worker(args)
    if args.swarm_action == "worker":
        from research_swarm.swarm.http_worker import run_worker

        if args.spec is None or args.project or args.runner or args.repo:
            raise ValueError("Supply a campaign SPEC, or --service with --project and --runner")
        if not args.worker_id:
            raise ValueError("A campaign worker requires --worker-id")

        if args.state_dir or not args.controller or not args.token_file:
            raise ValueError("Remote worker requires --controller and --token-file")
        secret = _token(args.token_file)
        try:
            ran = asyncio.run(
                run_worker(args.spec, args.controller, secret, args.worker_id, once=args.once)
            )
        except httpx.HTTPStatusError as error:
            raise ValueError(
                f"Worker request returned HTTP {error.response.status_code}"
            ) from error
        _emit_json({"worker_id": args.worker_id, "ran": ran})
        return 0
    from research_swarm.swarm.cli_ux import make_progress_printer
    from research_swarm.swarm.command import run_campaign
    from research_swarm.swarm.private_files import campaign_database

    if args.controller or args.token_file or (args.db and args.state_dir):
        raise ValueError("Choose a local swarm database with --db or --state-dir")
    database = args.db or campaign_database(
        args.state_dir or args.spec.parent, project_directory=args.state_dir is None
    )
    try:
        result, code = run_campaign(
            args.spec,
            database,
            retry_exhausted=args.retry_exhausted,
            allow_budget_extension=args.extend,
            on_result=make_progress_printer(quiet=args.quiet),
        )
    except ValueError as error:
        raise ResearchError(ErrorCode.PROJECT_CONTRACT_INVALID, str(error)) from error
    _emit_json(result)
    return code


def _cmd_new(args: argparse.Namespace) -> int:
    from research_swarm.swarm.cli_ux import write_scaffold_campaign

    if args.controller or args.token_file or args.state_dir:
        raise ValueError("Scaffolding a campaign writes a local YAML file")
    result = write_scaffold_campaign(
        args.path,
        template=args.template,
        campaign_id=args.campaign_id,
        target=args.target,
        command=args.command,
        metric=args.metric,
        direction=args.direction,
        provider=args.provider,
        model=args.model,
        metric_regex=args.metric_regex,
        force=args.force,
    )
    _emit_json(result)
    return 0


def _cmd_run(args: argparse.Namespace) -> int:
    from research_swarm.swarm.cli_ux import run_spec_overrides
    from research_swarm.swarm.private_files import campaign_database

    if args.controller or args.token_file or (args.db and args.state_dir):
        raise ValueError("Choose a local swarm database with --db or --state-dir")
    database = args.db or campaign_database(
        args.state_dir or args.spec.parent, project_directory=args.state_dir is None
    )
    publisher = _start_publisher(args, database)
    try:
        result, code = run_spec_overrides(
            args.spec,
            database,
            retry_exhausted=args.retry_exhausted,
            allow_budget_extension=args.extend,
            workers=args.workers,
            trials=args.trials,
            provider=args.provider,
            model=args.model,
            warm=args.warm,
            quiet=args.quiet,
        )
    except ValueError as error:
        raise ResearchError(ErrorCode.PROJECT_CONTRACT_INVALID, str(error)) from error
    finally:
        published = publisher.finish() if publisher is not None else None
    if publisher is not None:
        result = {**result, "publish": published.as_dict() if published else None}
    _emit_json(result)
    return code


def _publish_options(args: argparse.Namespace, database: Path, campaign_id: str) -> Any:
    from research_swarm.publish import PublishOptions, default_host_label

    token_file = getattr(args, "publish_token_file", None)
    every = args.publish_every if args.action == "run" else args.every
    if every is not None and every <= 0:
        raise ValueError("Publish interval must be positive")
    from research_swarm.swarm.endpoints import controller_url

    service = controller_url(args.publish if args.action == "run" else args.service)
    return PublishOptions(
        database=Path(database).expanduser().absolute(),
        campaign_id=campaign_id,
        service=service,
        project_id=args.project,
        token=_token(token_file) if token_file else None,
        host_label=args.host_label or default_host_label(),
        every=every,
        idle_exit=getattr(args, "idle_exit", None),
    )


def _publish_log(message: str) -> None:
    _emit_text(f"[publish] {message}\n", stream=sys.stderr)


def _start_publisher(args: argparse.Namespace, database: Path) -> Any:
    if args.publish is None:
        if args.project or args.publish_token_file or args.host_label:
            raise ValueError("--project, --publish-token-file and --host-label need --publish")
        return None
    if not args.project:
        raise ValueError("--publish requires --project")
    from research_swarm.publish import BackgroundPublisher
    from research_swarm.swarm.spec import load_spec

    campaign_id = load_spec(args.spec).campaign_id
    publisher = BackgroundPublisher(_publish_options(args, database, campaign_id), log=_publish_log)
    publisher.start()
    return publisher


def _cmd_publish(args: argparse.Namespace) -> int:
    from research_swarm.publish import publish_loop

    if args.controller or args.state_dir or args.token_file:
        raise ValueError("Publish takes --service, --db and its own --token-file")
    options = _publish_options(args, args.db, args.campaign)
    result = publish_loop(options, log=_publish_log)
    _emit_json(result.as_dict())
    return 1 if result.exit_reason == "unreachable" else 0


def _cmd_status(args: argparse.Namespace) -> int:
    from research_swarm.swarm.cli_ux import campaign_status, render_status

    _require_local(args, "Campaign status reads a local campaign database")
    data = campaign_status(_database(args), args.campaign)
    if args.as_json:
        _emit_json(data)
    else:
        _emit_text(render_status(data) + "\n")
    return 0


def _cmd_watch(args: argparse.Namespace) -> int:
    from research_swarm.swarm.cli_ux import watch_campaign

    if args.controller:
        with _read_client(args) as reader_client:
            watch_campaign(
                None, args.campaign, client=reader_client, interval=args.interval, once=args.once
            )
    else:
        if args.token_file:
            raise ValueError("Local campaign watch uses filesystem access")
        watch_campaign(_database(args), args.campaign, interval=args.interval, once=args.once)
    return 0


def _cmd_diff(args: argparse.Namespace) -> int:
    from research_swarm.swarm.cli_ux import candidate_diff

    _require_local(args, "Campaign diff reads a local campaign database")
    _, _, diff_text = candidate_diff(_database(args), args.campaign, args.candidate)
    _emit_text(diff_text if diff_text.endswith("\n") else diff_text + "\n")
    return 0


def _cmd_apply(args: argparse.Namespace) -> int:
    from research_swarm.swarm.cli_ux import apply_candidate_diff

    _require_local(args, "Applying a candidate diff requires a local campaign database")
    result = apply_candidate_diff(
        _database(args),
        campaign_id=args.campaign,
        candidate_id=args.candidate,
        directory=args.directory,
        dry_run=args.dry_run,
    )
    _emit_json(result)
    return 0


def _cmd_submit(args: argparse.Namespace) -> int:
    from research_swarm.swarm.cli_ux import submit_cli_candidate

    _require_local(args, "Submitting a candidate requires a local campaign database")
    result = submit_cli_candidate(
        _database(args),
        args.campaign,
        candidate_id=args.candidate_id,
        params_json=args.params,
        diff_file=args.diff,
        text_file=args.text,
        operator=args.operator,
        family=args.family,
        seed=args.seed,
        fidelity=args.fidelity,
    )
    _emit_json(result)
    return 0


def _cmd_budget_or_events(args: argparse.Namespace) -> int:
    with _read_client(args) as reader_client:
        if args.action == "budget":
            result = reader_client.budget(args.campaign_id)
        else:
            result = reader_client.events(
                after=args.after, limit=args.limit, campaign_id=args.campaign
            )
    _emit_json(result)
    return 0


def _cmd_report(args: argparse.Namespace) -> int:
    if args.file is None:
        if not args.campaign or args.compare_file:
            raise ValueError("Select one campaign with --campaign")
        with _read_client(args) as reader_client:
            snapshot = reader_client.snapshot(args.campaign)
        objective = snapshot["research"]["objective"]["primary_metric"]
        selectors = {
            "metric": objective["name"],
            "unit": objective["unit"],
            "direction": objective["direction"],
        }
        for name, recorded in selectors.items():
            requested = getattr(args, name)
            if requested is not None and requested != recorded:
                raise ValueError(f"{name} does not match the recorded campaign")
            setattr(args, name, recorded)
        if args.comparison_digest is None:
            args.comparison_digest = snapshot["comparison_digest"]
        _emit_json(_plot_reports([snapshot], args))
        return 0

    from research_swarm.swarm.report.plot import MAX_RUNS

    if args.campaign or not all((args.metric, args.unit, args.direction, args.comparison_digest)):
        raise ValueError("Archived reports require a metric, unit, direction and comparison digest")
    if args.controller or args.state_dir or args.token_file:
        raise ValueError("Offline reports cannot mix live controller inputs")
    if len(args.compare_file) >= MAX_RUNS:
        raise ValueError("At most eight reports may be plotted")
    _emit_json(
        _plot_reports(
            [
                _read_json_object(path, limit=2 * 1024 * 1024)
                for path in [args.file, *args.compare_file]
            ],
            args,
        )
    )
    return 0


def _cmd_init(args: argparse.Namespace) -> int:
    from research_swarm.swarm.private_files import (
        campaign_database,
        default_state_directory,
        private_state_directory,
    )
    from research_swarm.swarm.store_backend import open_store

    _require_local(args, "Campaign initialization requires a local state directory")
    database = campaign_database(args.state_dir or default_state_directory())
    with private_state_directory(database.parent):
        open_store(database)
    _emit_json({"database": str(database)})
    return 0


_COMMAND_HANDLERS = {
    "artifact": _cmd_artifact,
    "serve": _cmd_serve_or_mcp,
    "service": _cmd_service,
    "mcp": _cmd_serve_or_mcp,
    "swarm": _cmd_swarm,
    "new": _cmd_new,
    "run": _cmd_run,
    "status": _cmd_status,
    "watch": _cmd_watch,
    "diff": _cmd_diff,
    "apply": _cmd_apply,
    "submit": _cmd_submit,
    "budget": _cmd_budget_or_events,
    "events": _cmd_budget_or_events,
    "report": _cmd_report,
    "init": _cmd_init,
    "publish": _cmd_publish,
}


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    try:
        handler = _COMMAND_HANDLERS.get(args.action)
        if handler is None:
            raise ValueError("Unknown campaign operation")
        return handler(args)
    except ResearchError as error:
        _emit_json(error.as_dict(), stream=sys.stderr)
        return 2
    except PublishError as error:
        _emit_json(
            ResearchError(ErrorCode.PROJECT_CONTRACT_INVALID, str(error)).as_dict(),
            stream=sys.stderr,
        )
        return 2
    except LegacyDatabaseError as error:
        _emit_json(
            ResearchError(ErrorCode.SCHEMA_UNSUPPORTED, str(error)).as_dict(), stream=sys.stderr
        )
        return 2
    except (ValueError, OSError, sqlite3.Error, httpx.HTTPError) as error:
        detail = f"{type(error).__name__}: {error}" if str(error) else type(error).__name__
        failure = ResearchError(ErrorCode.PROJECT_CONTRACT_INVALID, detail)
        _emit_json(failure.as_dict(), stream=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
