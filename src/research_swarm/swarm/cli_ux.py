"""Compatibility facade re-exporting CLI status, patch, and scaffold helpers."""

from __future__ import annotations

import time as time

from research_swarm.swarm.cli_patch import (
    _atomic_write_text as _atomic_write_text,
)
from research_swarm.swarm.cli_patch import (
    _extract_diff_paths as _extract_diff_paths,
)
from research_swarm.swarm.cli_patch import (
    apply_candidate_diff as apply_candidate_diff,
)
from research_swarm.swarm.cli_patch import (
    candidate_diff as candidate_diff,
)
from research_swarm.swarm.cli_patch import (
    submit_cli_candidate as submit_cli_candidate,
)
from research_swarm.swarm.cli_scaffold import (
    apply_spec_overrides as apply_spec_overrides,
)
from research_swarm.swarm.cli_scaffold import (
    run_spec_overrides as run_spec_overrides,
)
from research_swarm.swarm.cli_scaffold import (
    scaffold_campaign_yaml as scaffold_campaign_yaml,
)
from research_swarm.swarm.cli_scaffold import (
    write_scaffold_campaign as write_scaffold_campaign,
)
from research_swarm.swarm.cli_status import (
    campaign_status as campaign_status,
)
from research_swarm.swarm.cli_status import (
    format_trial_progress as format_trial_progress,
)
from research_swarm.swarm.cli_status import (
    make_progress_printer as make_progress_printer,
)
from research_swarm.swarm.cli_status import (
    render_status as render_status,
)
from research_swarm.swarm.cli_status import (
    watch_campaign as watch_campaign,
)

__all__ = [
    "apply_candidate_diff",
    "apply_spec_overrides",
    "campaign_status",
    "candidate_diff",
    "format_trial_progress",
    "make_progress_printer",
    "render_status",
    "run_spec_overrides",
    "scaffold_campaign_yaml",
    "submit_cli_candidate",
    "watch_campaign",
    "write_scaffold_campaign",
]
