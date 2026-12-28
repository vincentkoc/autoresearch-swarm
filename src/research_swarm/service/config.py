"""Validated server-owned configuration for shared campaign service mode."""

from __future__ import annotations

import hashlib
import hmac
import re
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    FiniteFloat,
    StrictBool,
    StrictInt,
    field_validator,
)

from research_swarm.swarm.interfaces import Direction
from research_swarm.swarm.private_files import read_private

IDENTIFIER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
CAMPAIGN_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
EvaluationMode = Literal["auto", "direct", "smoke", "calibrated"]
ResourceKind = Literal["cpu", "gpu", "llm"]

_FORBIDDEN_ENV_KEYS = frozenset(
    {
        "LD_PRELOAD",
        "LD_LIBRARY_PATH",
        "DYLD_INSERT_LIBRARIES",
        "DYLD_LIBRARY_PATH",
        "PYTHONPATH",
        "PYTHONHOME",
        "PYTHONSTARTUP",
        "PYTHONUSERBASE",
    }
)


def validate_identifier(value: str, label: str = "identifier") -> str:
    if not isinstance(value, str) or not IDENTIFIER_RE.fullmatch(value) or ".." in value:
        raise ValueError(
            f"Invalid {label}: expected 1-64 ASCII characters matching [A-Za-z0-9._-] "
            "without '..' traversal"
        )
    return value


def validate_campaign_id(value: str) -> str:
    if not isinstance(value, str) or not CAMPAIGN_ID_RE.fullmatch(value) or ".." in value:
        raise ValueError(
            "Invalid campaign_id: expected 1-128 ASCII characters matching [A-Za-z0-9._-] "
            "without '..' traversal"
        )
    return value


def _token_verifier(token: str) -> str:
    return hashlib.sha256(token.encode("ascii")).hexdigest()


def _read_token_file(path: Path) -> str:
    resolved = path.expanduser().absolute()
    raw = read_private(resolved.parent, resolved.name, limit=256)
    try:
        token = raw.decode("ascii").strip()
    except UnicodeDecodeError as exc:
        raise ValueError(f"Bearer token file {resolved.name!r} must contain ASCII text") from exc
    if not token or any(ch.isspace() for ch in token):
        raise ValueError(
            f"Bearer token file {resolved.name!r} must contain a non-empty token without whitespace"
        )
    return token


class RunnerProfile(BaseModel):
    """Server-registered execution profile. Clients select a runner ID, never argv."""

    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)

    runner_id: str
    command: tuple[str, ...]
    resource: ResourceKind = "cpu"
    backend: str | None = None
    worker: str | None = None
    proposer: str | None = None
    selection_policy: str | None = None
    panel_policy: str | None = None
    evaluation_mode: EvaluationMode = "direct"
    apply_diff: StrictBool = False
    metric_regex: str | None = None
    options: dict[str, Any] = Field(default_factory=dict)
    search: dict[str, Any] = Field(default_factory=dict)
    verify: dict[str, Any] = Field(default_factory=dict)
    max_workers: StrictInt = Field(default=1, ge=1, le=256)
    max_trials: StrictInt = Field(default=100, ge=1, le=100_000)
    trial_timeout_seconds: FiniteFloat = Field(default=300.0, gt=0)
    proposal_timeout_seconds: FiniteFloat = Field(default=10.0, gt=0)
    poll_interval_seconds: FiniteFloat = Field(default=0.25, gt=0)
    max_attempts: StrictInt = Field(default=2, ge=1, le=20)
    max_hours: FiniteFloat | None = Field(default=24.0, gt=0)
    max_cost: FiniteFloat | None = Field(default=None, ge=0)
    price_per_hour: FiniteFloat | None = Field(default=None, ge=0)
    price_per_million_input_tokens: FiniteFloat | None = Field(default=None, ge=0)
    price_per_million_output_tokens: FiniteFloat | None = Field(default=None, ge=0)
    estimated_input_tokens: StrictInt = Field(default=0, ge=0)
    estimated_output_tokens: StrictInt = Field(default=0, ge=0)
    env_allowlist: tuple[str, ...] = ()
    max_staging_bytes: StrictInt = Field(
        default=64 * 1024 * 1024, ge=1024, le=2 * 1024 * 1024 * 1024
    )
    max_staging_files: StrictInt = Field(default=2000, ge=1, le=50_000)

    @field_validator("runner_id")
    @classmethod
    def _valid_runner_id(cls, value: str) -> str:
        return validate_identifier(value, "runner_id")

    @field_validator("command")
    @classmethod
    def _valid_command(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if not value or not value[0] or any(not isinstance(part, str) for part in value):
            raise ValueError("Runner command must be a non-empty argument vector")
        return value

    @field_validator("env_allowlist")
    @classmethod
    def _valid_env_allowlist(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        for name in value:
            if not ENV_NAME_RE.fullmatch(name):
                raise ValueError(f"Invalid environment variable name {name!r}")
            if name in _FORBIDDEN_ENV_KEYS or name.startswith("SWARM_"):
                raise ValueError(f"Environment variable {name!r} cannot be forwarded via allowlist")
        return value

    @field_validator("metric_regex")
    @classmethod
    def _valid_metric_regex(cls, value: str | None) -> str | None:
        if value is not None:
            if not value:
                raise ValueError("metric_regex must be non-empty")
            re.compile(value, re.MULTILINE)
        return value


class ProjectProfile(BaseModel):
    """Server-registered project scope, approved workspace and resource limits."""

    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)

    project_id: str
    workspace: Path
    token_file: Path
    allowed_runners: tuple[str, ...]
    default_runner: str | None = None
    max_active_campaigns: StrictInt = Field(default=2, ge=1, le=64)
    max_trials_limit: StrictInt = Field(default=100, ge=1, le=100_000)
    max_workers_limit: StrictInt = Field(default=4, ge=1, le=256)
    max_hours_limit: FiniteFloat = Field(default=24.0, gt=0)
    max_cost_limit: FiniteFloat | None = Field(default=None, ge=0)
    max_attempts_limit: StrictInt = Field(default=4, ge=1, le=20)
    max_trial_timeout_seconds: FiniteFloat = Field(default=3600.0, gt=0)
    allowed_metrics: tuple[str, ...] | None = None
    default_metric: str | None = None
    default_direction: Direction | None = None
    require_pinned_revision: StrictBool = True
    require_git: StrictBool = False
    # Opt-in: accept read-only campaign databases published by machines running locally.
    allow_published: StrictBool = False
    max_published_bytes: StrictInt = Field(
        default=256 * 1024 * 1024, ge=64 * 1024, le=4 * 1024 * 1024 * 1024
    )

    @field_validator("project_id")
    @classmethod
    def _valid_project_id(cls, value: str) -> str:
        return validate_identifier(value, "project_id")

    @field_validator("allowed_runners")
    @classmethod
    def _nonempty_runners(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if not value:
            raise ValueError("Project must allow at least one runner profile")
        seen: set[str] = set()
        for runner_id in value:
            validate_identifier(runner_id, "runner_id")
            if runner_id in seen:
                raise ValueError(f"Duplicate runner_id {runner_id!r} in allowed_runners")
            seen.add(runner_id)
        return value

    @field_validator("allowed_metrics")
    @classmethod
    def _valid_metrics(cls, value: tuple[str, ...] | None) -> tuple[str, ...] | None:
        if value is not None and (not value or any(not item.strip() for item in value)):
            raise ValueError("allowed_metrics must contain non-blank metric names")
        return value

    def public_view(self) -> dict[str, Any]:
        """Expose only safe metadata without host paths or credential locations."""
        return {
            "project_id": self.project_id,
            "allowed_runners": list(self.allowed_runners),
            "default_runner": self.default_runner or self.allowed_runners[0],
            "max_active_campaigns": self.max_active_campaigns,
            "max_trials_limit": self.max_trials_limit,
            "max_workers_limit": self.max_workers_limit,
            "max_hours_limit": self.max_hours_limit,
            "max_cost_limit": self.max_cost_limit,
            "max_attempts_limit": self.max_attempts_limit,
            "max_trial_timeout_seconds": self.max_trial_timeout_seconds,
            "allowed_metrics": list(self.allowed_metrics) if self.allowed_metrics else None,
            "default_metric": self.default_metric,
            "default_direction": self.default_direction,
            "require_pinned_revision": self.require_pinned_revision,
            "require_git": self.require_git,
            "allow_published": self.allow_published,
        }


class ServiceConfig(BaseModel):
    """Complete opt-in shared campaign service configuration."""

    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)

    state_dir: Path
    host: str = "127.0.0.1"
    port: StrictInt = Field(default=8765, ge=1, le=65535)
    max_active_campaigns: StrictInt = Field(default=4, ge=1, le=256)
    poll_interval_seconds: FiniteFloat = Field(default=0.25, gt=0)
    shutdown_grace_seconds: FiniteFloat = Field(default=5.0, gt=0, le=300.0)
    lease_seconds: FiniteFloat = Field(default=30.0, gt=1.0, le=3600.0)
    admin_token_file: Path | None = None
    # Opt-out for trusted private networks only: every route acts with admin scope.
    require_auth: StrictBool = True
    runners: dict[str, RunnerProfile]
    projects: dict[str, ProjectProfile]

    @field_validator("runners")
    @classmethod
    def _nonempty_runners(cls, value: dict[str, RunnerProfile]) -> dict[str, RunnerProfile]:
        if not value:
            raise ValueError("Configure at least one runner profile")
        for key, runner in value.items():
            if key != runner.runner_id:
                raise ValueError(
                    f"Runner key {key!r} does not match runner_id {runner.runner_id!r}"
                )
        return value

    @field_validator("projects")
    @classmethod
    def _nonempty_projects(cls, value: dict[str, ProjectProfile]) -> dict[str, ProjectProfile]:
        if not value:
            raise ValueError("Configure at least one project profile")
        for key, project in value.items():
            if key != project.project_id:
                raise ValueError(
                    f"Project key {key!r} does not match project_id {project.project_id!r}"
                )
        return value

    def model_post_init(self, __context: Any) -> None:
        for project in self.projects.values():
            for runner_id in project.allowed_runners:
                if runner_id not in self.runners:
                    raise ValueError(
                        f"Project {project.project_id!r} references unknown runner {runner_id!r}"
                    )
            if project.default_runner is not None and (
                project.default_runner not in project.allowed_runners
            ):
                raise ValueError(
                    f"Project {project.project_id!r} default_runner "
                    f"{project.default_runner!r} is not in allowed_runners"
                )
            if (
                project.default_metric is not None
                and project.allowed_metrics is not None
                and project.default_metric not in project.allowed_metrics
            ):
                raise ValueError(
                    f"Project {project.project_id!r} default_metric is not in allowed_metrics"
                )

    @property
    def registry_db(self) -> Path:
        return self.state_dir / "service.sqlite"

    def resolve_runner(self, project: ProjectProfile, runner_id: str | None) -> RunnerProfile:
        chosen = runner_id or project.default_runner or project.allowed_runners[0]
        if chosen not in project.allowed_runners:
            raise ValueError(f"Runner {chosen!r} is not allowed for project {project.project_id!r}")
        return self.runners[chosen]


class TokenVerifier:
    """Compare bearer credentials against hashed secrets without retaining raw tokens."""

    def __init__(self, verifiers: dict[str, str], admin_verifier: str | None = None) -> None:
        self._verifiers = dict(verifiers)
        self._admin_verifier = admin_verifier

    @classmethod
    def from_config(cls, config: ServiceConfig) -> TokenVerifier:
        verifiers: dict[str, str] = {}
        seen: dict[str, str] = {}
        for project_id, project in config.projects.items():
            token = _read_token_file(project.token_file)
            digest = _token_verifier(token)
            if digest in seen:
                raise ValueError(
                    f"Projects {seen[digest]!r} and {project_id!r} must use distinct bearer tokens"
                )
            seen[digest] = project_id
            verifiers[project_id] = digest
        admin_verifier: str | None = None
        if config.admin_token_file is not None:
            admin_token = _read_token_file(config.admin_token_file)
            admin_digest = _token_verifier(admin_token)
            if admin_digest in seen:
                raise ValueError(
                    f"Admin bearer token must be distinct from project {seen[admin_digest]!r} token"
                )
            admin_verifier = admin_digest
        return cls(verifiers, admin_verifier=admin_verifier)

    def authenticate_scope(self, presented: str) -> tuple[bool, str | None]:
        """Return (is_admin, project_id) using constant-time digest comparisons."""
        try:
            candidate = _token_verifier(presented.encode("ascii").decode("ascii"))
        except UnicodeEncodeError:
            return False, None
        matched_project: str | None = None
        for project_id, expected in self._verifiers.items():
            if hmac.compare_digest(candidate, expected):
                matched_project = project_id
        is_admin = self._admin_verifier is not None and hmac.compare_digest(
            candidate, self._admin_verifier
        )
        return is_admin, (None if is_admin else matched_project)

    def authenticate(self, presented: str) -> str | None:
        """Return the authenticated project_id if a project token matched, else None."""
        is_admin, project_id = self.authenticate_scope(presented)
        return None if is_admin else project_id

    def authenticate_admin(self, presented: str) -> bool:
        """Return True only when the opt-in admin bearer token matched."""
        is_admin, _ = self.authenticate_scope(presented)
        return is_admin


def _resolve_path(base: Path, raw: Any, label: str) -> Path:
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError(f"{label} must be a non-empty path string")
    candidate = Path(raw).expanduser()
    if not candidate.is_absolute():
        candidate = base / candidate
    return candidate.absolute()


def load_service_config(path: Path) -> ServiceConfig:
    """Load and validate a shared-service YAML configuration file."""
    resolved = path.expanduser().resolve(strict=True)
    try:
        raw = yaml.safe_load(resolved.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise ValueError(f"Invalid service configuration YAML: {exc}") from exc
    if not isinstance(raw, dict):
        raise ValueError("Service configuration must be a YAML mapping")
    data = dict(raw)
    base = resolved.parent
    data["state_dir"] = _resolve_path(base, data.get("state_dir"), "state_dir")
    if data.get("admin_token_file") is not None:
        data["admin_token_file"] = _resolve_path(
            base, data.get("admin_token_file"), "admin_token_file"
        )

    raw_runners = data.get("runners")
    if not isinstance(raw_runners, dict):
        raise ValueError("runners must be a mapping")
    runners: dict[str, dict[str, Any]] = {}
    for runner_id, entry in raw_runners.items():
        if not isinstance(entry, dict):
            raise ValueError(f"Runner {runner_id!r} must be a mapping")
        item = dict(entry)
        item.setdefault("runner_id", runner_id)
        if isinstance(item.get("command"), list):
            item["command"] = tuple(item["command"])
        if isinstance(item.get("env_allowlist"), list):
            item["env_allowlist"] = tuple(item["env_allowlist"])
        runners[runner_id] = item
    data["runners"] = runners

    raw_projects = data.get("projects")
    if not isinstance(raw_projects, dict):
        raise ValueError("projects must be a mapping")
    projects: dict[str, dict[str, Any]] = {}
    for project_id, entry in raw_projects.items():
        if not isinstance(entry, dict):
            raise ValueError(f"Project {project_id!r} must be a mapping")
        item = dict(entry)
        item.setdefault("project_id", project_id)
        workspace = _resolve_path(base, item.get("workspace"), f"projects.{project_id}.workspace")
        if not workspace.is_dir():
            raise ValueError(f"Approved workspace for project {project_id!r} does not exist")
        item["workspace"] = workspace.resolve(strict=True)
        item["token_file"] = _resolve_path(
            base, item.get("token_file"), f"projects.{project_id}.token_file"
        )
        if isinstance(item.get("allowed_runners"), list):
            item["allowed_runners"] = tuple(item["allowed_runners"])
        if isinstance(item.get("allowed_metrics"), list):
            item["allowed_metrics"] = tuple(item["allowed_metrics"])
        projects[project_id] = item
    data["projects"] = projects

    config = ServiceConfig.model_validate(data)
    # Fail fast on missing, world-readable, empty, or duplicated token files.
    TokenVerifier.from_config(config)
    return config
