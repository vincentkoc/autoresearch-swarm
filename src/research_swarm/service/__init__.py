"""Opt-in multi-project shared campaign service mode."""

from __future__ import annotations

from research_swarm.service.app import service_app
from research_swarm.service.config import (
    ProjectProfile,
    RunnerProfile,
    ServiceConfig,
    load_service_config,
)
from research_swarm.service.registry import ServiceRegistry
from research_swarm.service.supervisor import CampaignSupervisor

__all__ = [
    "CampaignSupervisor",
    "ProjectProfile",
    "RunnerProfile",
    "ServiceConfig",
    "ServiceRegistry",
    "load_service_config",
    "service_app",
]
