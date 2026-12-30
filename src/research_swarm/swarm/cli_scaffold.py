"""Campaign YAML scaffolding and in-memory CLI override execution."""

from __future__ import annotations

import copy
import re
import shlex
from dataclasses import replace
from pathlib import Path
from typing import Any, Literal

import yaml

from research_swarm.swarm import command as swarm_command
from research_swarm.swarm.cli_status import make_progress_printer
from research_swarm.swarm.interfaces import CampaignSpec
from research_swarm.swarm.spec import load_spec

_VALID_TEMPLATES = ("code", "script", "params")
_VALID_DIRECTIONS = ("maximize", "minimize")
_VALID_PROVIDERS = (
    "openai",
    "anthropic",
    "ollama",
    "gemini",
    "openrouter",
    "mistral",
    "deepseek",
    "xai",
    "agent",
    "claude-cli",
    "codex-cli",
)
_DEFAULT_MODELS: dict[str, str] = {
    "openai": "gpt-4o-mini",
    "anthropic": "claude-sonnet-4-6",
    "ollama": "qwen2.5-coder:7b",
    "gemini": "gemini-2.5-flash",
    "openrouter": "anthropic/claude-sonnet-4-6",
    "mistral": "mistral-large-latest",
    "deepseek": "deepseek-chat",
    "xai": "grok-3-mini",
}


def apply_spec_overrides(
    spec: CampaignSpec,
    *,
    workers: int | None = None,
    trials: int | None = None,
    provider: str | None = None,
    model: str | None = None,
    warm: bool = False,
) -> CampaignSpec:
    """Return a copy of spec with CLI overrides applied without mutating YAML."""
    max_workers = spec.max_workers
    if workers is not None:
        if workers < 1:
            raise ValueError("--workers must be a positive integer")
        max_workers = workers
    max_trials = spec.max_trials
    if trials is not None:
        if trials < 1:
            raise ValueError("--trials must be a positive integer")
        max_trials = trials

    options = copy.deepcopy(spec.options)
    if (
        workers is not None
        and isinstance(options.get("backend"), dict)
        and "slots" in options["backend"]
    ):
        options["backend"]["slots"] = max_workers
    if warm:
        backend_opts = dict(options.get("backend", {}))
        backend_opts["warm"] = True
        options["backend"] = backend_opts
    if provider is not None or model is not None:
        search_opts = dict(options.get("search", {}))
        if provider is not None:
            search_opts["provider"] = provider
        if model is not None:
            search_opts["model"] = model
        options["search"] = search_opts

    return replace(spec, max_workers=max_workers, max_trials=max_trials, options=options)


def run_spec_overrides(
    path: Path,
    database: Path,
    *,
    retry_exhausted: bool = False,
    allow_budget_extension: bool = False,
    workers: int | None = None,
    trials: int | None = None,
    provider: str | None = None,
    model: str | None = None,
    warm: bool = False,
    quiet: bool = False,
) -> tuple[dict[str, Any], int]:
    """Run a YAML campaign with optional in-memory CLI overrides."""
    has_overrides = any(
        (
            workers is not None,
            trials is not None,
            provider is not None,
            model is not None,
            warm,
        )
    )
    on_result = None if quiet else make_progress_printer()
    if not has_overrides:
        return swarm_command.run_campaign(
            path,
            database,
            retry_exhausted=retry_exhausted,
            allow_budget_extension=allow_budget_extension,
            on_result=on_result,
        )
    spec = apply_spec_overrides(
        load_spec(path),
        workers=workers,
        trials=trials,
        provider=provider,
        model=model,
        warm=warm,
    )
    return swarm_command.run_spec(
        spec,
        database,
        retry_exhausted=retry_exhausted,
        allow_budget_extension=allow_budget_extension,
        on_result=on_result,
    )


def scaffold_campaign_yaml(
    *,
    template: Literal["code", "script", "params"] = "code",
    campaign_id: str | None = None,
    target: str | None = None,
    command: str | None = None,
    metric: str | None = None,
    direction: Literal["maximize", "minimize"] = "maximize",
    provider: str = "openai",
    model: str | None = None,
    metric_regex: str | None = None,
) -> str:
    """Generate a clean, runnable campaign YAML for code, script, or params templates."""
    if template not in _VALID_TEMPLATES:
        raise ValueError(
            f"Unknown template {template!r}; choose from: {', '.join(_VALID_TEMPLATES)}"
        )
    if direction not in _VALID_DIRECTIONS:
        raise ValueError(
            f"Unknown direction {direction!r}; choose from: {', '.join(_VALID_DIRECTIONS)}"
        )

    resolved_id = (campaign_id if campaign_id is not None else f"{template}-opt").strip()
    if not resolved_id:
        raise ValueError("campaign_id must not be blank")

    resolved_metric = (metric if metric is not None else "score").strip()
    if not resolved_metric:
        raise ValueError("metric must not be blank")

    resolved_regex: str | None
    if metric_regex is not None:
        if not metric_regex:
            raise ValueError("metric_regex must be a non-empty regular expression")
        try:
            re.compile(metric_regex, re.MULTILINE)
        except re.error as exc:
            raise ValueError(f"Invalid metric_regex {metric_regex!r}: {exc}") from exc
        resolved_regex = metric_regex
    elif template in ("code", "script"):
        resolved_regex = rf"{re.escape(resolved_metric)}:\s*([0-9eE.+-]+)"
    else:
        resolved_regex = None

    default_target = {"code": "app.py", "script": "train.py", "params": "eval.py"}[template]
    resolved_target = (target if target is not None else default_target).strip()
    if not resolved_target:
        raise ValueError("target must not be blank")

    if command is not None:
        resolved_command = shlex.split(command)
        if not resolved_command:
            raise ValueError("command must not be empty")
    elif template == "code":
        resolved_command = ["python", "eval.py"]
    else:
        resolved_command = ["python", resolved_target]

    data: dict[str, Any] = {
        "campaign_id": resolved_id,
        "metric": resolved_metric,
        "direction": direction,
        "command": resolved_command,
    }

    if template == "code":
        if provider not in _VALID_PROVIDERS:
            raise ValueError(
                f"Unknown provider {provider!r}; choose from: {', '.join(_VALID_PROVIDERS)}"
            )
        data["apply_diff"] = True
        data["metric_regex"] = resolved_regex
        data["max_trials"] = 20
        data["max_workers"] = 2
        search_cfg: dict[str, Any] = {"provider": provider}
        if provider == "agent":
            if model is not None:
                cleaned_model = model.strip()
                if not cleaned_model:
                    raise ValueError("model must not be blank")
                search_cfg["model"] = cleaned_model
            search_cfg["agent_command"] = ["claude", "-p", "--output-format", "text"]
        else:
            resolved_model = model.strip() if model is not None else _DEFAULT_MODELS[provider]
            if not resolved_model:
                raise ValueError("model must not be blank")
            search_cfg["model"] = resolved_model
        search_cfg["paths"] = [resolved_target]
        verb = "Maximize" if direction == "maximize" else "Minimize"
        search_cfg["objective"] = f"{verb} {resolved_metric} by improving {resolved_target}."
        data["search"] = search_cfg
    elif template == "script":
        data["metric_regex"] = resolved_regex
        data["proposer"] = "queue"
        data["max_trials"] = 20
        data["max_workers"] = 1
    else:
        if resolved_regex is not None:
            data["metric_regex"] = resolved_regex
        data["max_trials"] = 20
        data["max_workers"] = 2
        data["search_space"] = {
            "lr": [0.001, 0.003, 0.01, 0.03],
            "batch_size": [16, 32, 64],
            "dropout": [0.0, 0.1, 0.2],
        }
        data["search"] = {"operators": ["param-mutate", "crossover"]}

    return yaml.safe_dump(data, sort_keys=False)


def write_scaffold_campaign(
    output: Path,
    *,
    template: Literal["code", "script", "params"] = "code",
    campaign_id: str | None = None,
    target: str | None = None,
    command: str | None = None,
    metric: str | None = None,
    direction: Literal["maximize", "minimize"] = "maximize",
    provider: str = "openai",
    model: str | None = None,
    metric_regex: str | None = None,
    force: bool = False,
) -> dict[str, str]:
    """Scaffold and write a campaign YAML file, refusing to overwrite without force."""
    default_id = output.stem.strip()
    resolved_id = campaign_id if campaign_id is not None else (default_id or f"{template}-opt")
    content = scaffold_campaign_yaml(
        template=template,
        campaign_id=resolved_id,
        target=target,
        command=command,
        metric=metric,
        direction=direction,
        provider=provider,
        model=model,
        metric_regex=metric_regex,
    )
    if output.exists() and not force:
        raise ValueError(
            f"Refusing to overwrite existing file: {output} (pass --force to overwrite)"
        )
    output.parent.mkdir(parents=True, exist_ok=True)
    if force:
        output.write_text(content, encoding="utf-8", newline="\n")
    else:
        try:
            with output.open("x", encoding="utf-8", newline="\n") as handle:
                handle.write(content)
        except FileExistsError as exc:
            raise ValueError(
                f"Refusing to overwrite existing file: {output} (pass --force to overwrite)"
            ) from exc
    return {
        "path": str(output),
        "template": template,
        "campaign_id": resolved_id.strip(),
    }
