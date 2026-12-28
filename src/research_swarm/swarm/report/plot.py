"""Dependency-free SVG views of bounded immutable report snapshots, never live state."""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from xml.etree.ElementTree import Element, SubElement, tostring

from pydantic import BaseModel, ConfigDict, Field

from research_swarm.swarm.records import JsonObject, Metric, MetricDefinition

MAX_RUNS = 8
MAX_OBSERVATIONS = 52  # At most 50 recent evaluations plus two pinned receipts.


class _Observation(BaseModel):
    id: str
    eligible: bool = Field(strict=True)
    comparison_digest: str | None = None
    primary_metric: Metric | None = None
    commit_event: JsonObject | None = None
    data: JsonObject


class _Cohort(BaseModel):
    comparison_digest: str


class _Selected(BaseModel):
    comparison_digest: str | None = None
    trial_id: str
    recorded_at: str
    event_sequence: int = Field(strict=True, gt=0)
    score: float | None = Field(allow_inf_nan=False)
    replicates: int | None = Field(strict=True, gt=0)


class _Snapshot(BaseModel):
    model_config = ConfigDict(extra="ignore")

    campaign_id: str
    campaign_revision: int
    schema_version: str
    evidence_through: int
    captured_at: str
    campaign_created_at: str | None = None
    evaluation_count: int = Field(ge=0)
    recent_evaluations: list[_Observation] = Field(max_length=MAX_OBSERVATIONS)
    evaluation_window: JsonObject
    research: JsonObject
    observed_cohorts: list[_Cohort] = Field(default_factory=list)
    selection_history: list[_Selected] = Field(default_factory=list, max_length=50)


@dataclass(frozen=True)
class PlotPoint:
    evaluation_id: str
    trial_id: str
    candidate_id: str
    seed: str
    recorded_at: str
    event_sequence: int
    hours: float
    value: float


@dataclass(frozen=True)
class PlotRun:
    campaign_id: str
    revision: int
    schema: str
    evidence_through: int
    captured_at: str
    origin: str | None
    capture_hours: float | None
    points: tuple[PlotPoint, ...]
    baseline: PlotPoint | None
    selections: tuple[tuple[float, float | None, str], ...]
    history_complete: bool
    included: int
    total: int
    ineligible: int
    nonmatching: int
    untimed: int


def _time(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed if parsed.utcoffset() is not None else None
    except ValueError:
        return None


def project_hill_climb(
    snapshots: Sequence[JsonObject], *, comparison_digest: str, metric: MetricDefinition
) -> tuple[PlotRun, ...]:
    """Select exact metric/cohort evidence; omit untimed points, never invent chronology.

    Each input is the report's data.snapshot, not a live query or report summary.
    Elapsed wall hours start at each campaign's recorded creation. The receipt's
    committed evaluation.recorded event supplies the observation time.
    """
    if not 1 <= len(snapshots) <= MAX_RUNS or not comparison_digest:
        raise ValueError("Select one to eight reports and a comparison digest")
    runs = []
    identities: set[str] = set()
    for raw in snapshots:
        snapshot = _Snapshot.model_validate(raw)
        if snapshot.campaign_id in identities:
            raise ValueError("Use one snapshot per campaign, not duplicate historical windows")
        identities.add(snapshot.campaign_id)
        if snapshot.schema_version == "swarm-campaign-1":
            objective = snapshot.research["objective"]["primary_metric"]
            digests = {cohort.comparison_digest for cohort in snapshot.observed_cohorts}
            if comparison_digest not in (digests or {raw.get("comparison_digest", "")}) or (
                objective["name"],
                objective["unit"],
                objective["direction"],
            ) != (metric.name, metric.unit, metric.direction):
                raise ValueError("Selectors do not match the captured campaign")
        origin, captured = _time(snapshot.campaign_created_at), _time(snapshot.captured_at)
        points = []
        ineligible = nonmatching = untimed = 0
        seen: set[str] = set()
        for observation in snapshot.recent_evaluations:
            if observation.id in seen:
                raise ValueError("Duplicate evaluation in report")
            seen.add(observation.id)
            if not observation.eligible:
                ineligible += 1
                continue
            value = observation.primary_metric
            if (
                observation.comparison_digest != comparison_digest
                or value is None
                or (value.name, value.unit, value.direction)
                != (metric.name, metric.unit, metric.direction)
            ):
                nonmatching += 1
                continue
            if not math.isfinite(value.value):
                raise ValueError("Metric value must be finite")
            event = observation.commit_event or {}
            recorded = _time(event.get("recorded_at"))
            if (
                origin is None
                or captured is None
                or recorded is None
                or not origin <= recorded <= captured
                or type(event.get("sequence")) is not int
                or not 0 < event["sequence"] <= snapshot.evidence_through
            ):
                untimed += 1
                continue
            points.append(
                PlotPoint(
                    evaluation_id=observation.id,
                    trial_id=str(observation.data.get("trial_id", "unknown")),
                    candidate_id=str(observation.data.get("candidate_id", "unknown")),
                    seed=str(observation.data.get("observed_seed", "unknown")),
                    recorded_at=str(event["recorded_at"]),
                    event_sequence=event["sequence"],
                    hours=(recorded - origin).total_seconds() / 3600,
                    value=value.value,
                )
            )
        points.sort(key=lambda item: (item.hours, item.event_sequence, item.evaluation_id))
        baseline = (snapshot.research.get("baselines") or {}).get(comparison_digest) or (
            snapshot.research.get("baseline") or {}
        )
        if not isinstance(baseline, dict):
            raise ValueError("Baseline must be an object or null")
        if len(snapshot.recent_evaluations) > snapshot.evaluation_count:
            raise ValueError("Captured receipt count exceeds total")
        selections: list[tuple[float, float | None, str]] = []
        for item in snapshot.selection_history:
            if item.comparison_digest is not None and item.comparison_digest != comparison_digest:
                continue
            recorded = _time(item.recorded_at)
            if (
                origin is not None
                and captured is not None
                and recorded is not None
                and origin <= recorded <= captured
                and item.event_sequence <= snapshot.evidence_through
            ):
                # An unknown score ends a measured step. Before the first score there is no step.
                if item.score is None and not selections:
                    continue
                selections.append(
                    ((recorded - origin).total_seconds() / 3600, item.score, item.trial_id)
                )
        runs.append(
            PlotRun(
                campaign_id=snapshot.campaign_id,
                revision=snapshot.campaign_revision,
                schema=snapshot.schema_version,
                evidence_through=snapshot.evidence_through,
                captured_at=snapshot.captured_at,
                origin=snapshot.campaign_created_at,
                capture_hours=(
                    (captured - origin).total_seconds() / 3600
                    if captured is not None and origin is not None and captured >= origin
                    else None
                ),
                points=tuple(points),
                selections=tuple(selections),
                baseline=next(
                    (
                        point
                        for point in points
                        if point.evaluation_id == baseline.get("evaluation_id")
                    ),
                    None,
                ),
                history_complete=(
                    snapshot.evaluation_window.get("complete") is True
                    and len(snapshot.recent_evaluations) == snapshot.evaluation_count
                ),
                included=len(snapshot.recent_evaluations),
                total=snapshot.evaluation_count,
                ineligible=ineligible,
                nonmatching=nonmatching,
                untimed=untimed,
            )
        )
    return tuple(runs)


def cohort_selection(snapshot: JsonObject, comparison_digest: str) -> JsonObject | None:
    selection = snapshot.get("recorded_selection")
    if (
        isinstance(selection, dict)
        and selection.get("comparison_digest", comparison_digest) == comparison_digest
    ):
        return selection
    return None


def _clean(value: object) -> str:
    # XML 1.0 forbids controls and lone surrogates, even when escaped.
    return "".join(
        c
        for c in str(value)
        if c in "\n\r\t"
        or 32 <= ord(c) <= 0xD7FF
        or 0xE000 <= ord(c) <= 0xFFFD
        or 0x10000 <= ord(c) <= 0x10FFFF
    )


def _element(parent: Element, tag: str, **attributes: object) -> Element:
    return SubElement(
        parent, tag, {key.replace("_", "-"): _clean(value) for key, value in attributes.items()}
    )


def _text(parent: Element, x: float, y: float, text: str, **attributes: object) -> Element:
    item = _element(parent, "text", x=x, y=y, **attributes)
    item.text = _clean(text)
    return item


RUN_COLORS = (
    "#168273",
    "#507aac",
    "#b76a3b",
    "#8661ad",
    "#9a801a",
    "#aa5282",
    "#427a94",
    "#677b3b",
)


def nice_axis_bounds(
    low_norm: float, high_norm: float, scale: float, *, target_ticks: int = 5
) -> tuple[float, float, list[float]]:
    """Return clean axis bounds and tick positions in normalized coordinates."""
    if not (math.isfinite(scale) and scale > 0 and scale < 1e200):
        ticks_norm = [
            low_norm + i / target_ticks * (high_norm - low_norm) for i in range(target_ticks + 1)
        ]
        return low_norm, high_norm, ticks_norm
    raw_low = low_norm * scale
    raw_high = high_norm * scale
    span = raw_high - raw_low
    if not math.isfinite(span) or span <= 0:
        span = abs(raw_high) * 0.2 or 1.0
        raw_low -= span / 2
        raw_high += span / 2
    rough = span / max(2, target_ticks)
    exponent = math.floor(math.log10(rough))
    mag = 10.0**exponent
    norm_step = rough / mag
    step_mult = (
        1.0
        if norm_step <= 1.2
        else 2.0
        if norm_step <= 2.4
        else 2.5
        if norm_step <= 3.2
        else 5.0
        if norm_step <= 7.0
        else 10.0
    )
    step = step_mult * mag
    nice_low = math.floor(raw_low / step) * step
    nice_high = math.ceil(raw_high / step) * step
    if nice_high <= nice_low:
        nice_high = nice_low + step
    count = int(round((nice_high - nice_low) / step))
    if count > 10 or count < 1:
        ticks_norm = [
            low_norm + i / target_ticks * (high_norm - low_norm) for i in range(target_ticks + 1)
        ]
        return low_norm, high_norm, ticks_norm
    ticks_norm = [
        0.0 if abs(nice_low + i * step) < step * 1e-9 else (nice_low + i * step) / scale
        for i in range(count + 1)
    ]
    return nice_low / scale, nice_high / scale, ticks_norm


def format_duration_hours(hours: float) -> str:
    """Format elapsed wall hours into a compact human-readable duration."""
    if not math.isfinite(hours) or hours < 0:
        return "0s"
    seconds = hours * 3600.0
    if seconds < 60.0:
        return f"{seconds:.1f}s" if seconds < 10.0 and seconds > 0 else f"{seconds:.0f}s"
    if seconds < 7200.0:
        mins, rem = divmod(round(seconds), 60)
        return f"{mins}m {rem:02d}s" if rem else f"{mins}m"
    return f"{hours:.2g}h"


def _time_axis_scale(xmax_hours: float) -> tuple[float, str, str]:
    """Select clean X-axis unit (seconds, minutes, or hours) for the campaign span."""
    if xmax_hours < 2.0 / 60.0:
        return 3600.0, "s", "Elapsed seconds since campaign creation (evaluation commit time)"
    if xmax_hours < 2.0:
        return 60.0, "m", "Elapsed minutes since campaign creation (evaluation commit time)"
    return 1.0, "h", "Elapsed wall hours since each campaign's creation (evaluation commit time)"


def _draw_time_chart(
    group: Element,
    runs: Sequence[PlotRun],
    metric: MetricDefinition,
    *,
    bounds: tuple[float, float, float, float],
    crop_idle_tail: bool = False,
) -> None:
    """Draw only axes and captured series; the caller owns legend and evidence text."""
    left, right, top, bottom = bounds
    points = [point for run in runs for point in run.points]
    last_obs = max((point.hours for point in points), default=0.0)

    def plotted_tail(run: PlotRun) -> float | None:
        if run.capture_hours is None:
            return None
        if (
            crop_idle_tail
            and last_obs > 0
            and run.capture_hours > max(last_obs * 4.0, last_obs + 0.5)
        ):
            return last_obs * 1.05
        return run.capture_hours

    xmax = (
        max([point.hours for point in points] + [plotted_tail(run) or 0.0 for run in runs]) or 1.0
    )
    # Normalize before subtraction to avoid overflow for finite extreme floats.
    scores = [point.value for point in points] + [
        value for run in runs for _, value, _ in run.selections if value is not None
    ]
    scale = max(map(abs, scores), default=1.0) or 1.0
    values = [value / scale for value in scores]
    low, high = min(values, default=0.0), max(values, default=1.0)
    padding = (high - low) * 0.08 or 0.08
    low, high, y_ticks_norm = nice_axis_bounds(low - padding, high + padding, scale, target_ticks=5)
    time_mult, time_unit, time_axis_label = _time_axis_scale(xmax)

    def x(hours: float) -> float:
        return left + hours / xmax * (right - left)

    def y_norm(norm_value: float) -> float:
        return bottom - (norm_value - low) / (high - low) * (bottom - top)

    def y(value: float) -> float:
        return y_norm(value / scale)

    for tick_norm in y_ticks_norm:
        py = y_norm(tick_norm)
        tick_val = tick_norm * scale
        _element(group, "line", x1=left, x2=right, y1=py, y2=py, stroke="#e4e9ee")
        _text(
            group,
            left - 12,
            py + 4,
            f"{tick_val:.4g}" if math.isfinite(tick_val) else "",
            font_size=12,
            font_family="ui-monospace, DejaVu Sans Mono, monospace",
            text_anchor="end",
            fill="#627280",
        )
    for index in range(6):
        fraction = index / 5
        px = left + fraction * (right - left)
        x_val = fraction * xmax * time_mult
        x_label = "0" if abs(x_val) < 1e-9 else f"{x_val:.3g}{time_unit}"
        _text(
            group,
            px,
            bottom + 23,
            x_label,
            font_size=12,
            font_family="ui-monospace, DejaVu Sans Mono, monospace",
            text_anchor="middle",
            fill="#627280",
        )
    _text(
        group,
        (left + right) / 2,
        bottom + 50,
        time_axis_label,
        font_size=13,
        text_anchor="middle",
    )
    for index, run in enumerate(runs):
        color = RUN_COLORS[index]
        line = _element(group, "g", data_campaign=run.campaign_id)
        if run.baseline:
            _element(
                line,
                "line",
                x1=left,
                x2=right,
                y1=y(run.baseline.value),
                y2=y(run.baseline.value),
                stroke=color,
                stroke_dasharray="6 5",
                opacity=0.65,
            )
        if run.selections:
            commands = []
            measured = False
            for hours, score, _ in run.selections:
                if measured:
                    commands.append(f"H {x(hours):.3f}")
                    if score is not None:
                        commands.append(f"V {y(score):.3f}")
                elif score is not None:
                    commands.append(f"M {x(hours):.3f} {y(score):.3f}")
                measured = score is not None
            tail = plotted_tail(run)
            if measured and tail is not None:
                commands.append(f"H {x(tail):.3f}")
            selected_line = _element(
                line,
                "path",
                d=" ".join(commands),
                fill="none",
                stroke=color,
                stroke_width=2,
                stroke_dasharray="2 4",
                data_series="recorded-selection",
            )
            _element(selected_line, "title").text = "Recorded selection scores at selection time"
        if run.points:
            best = run.points[0].value
            path = f"M {x(run.points[0].hours):.3f} {y(best):.3f}"
            for point in run.points[1:]:
                new_best = (
                    min(best, point.value)
                    if metric.direction == "minimize"
                    else max(best, point.value)
                )
                path += f" H {x(point.hours):.3f} V {y(new_best):.3f}"
                best = new_best
            tail = plotted_tail(run)
            if tail is not None:
                path += f" H {x(tail):.3f}"
            _element(
                line,
                "path",
                d=path,
                fill="none",
                stroke=color,
                stroke_width=2.5,
                data_series="best-observed",
            )
        for point in run.points:
            dot = _element(
                line,
                "circle",
                cx=f"{x(point.hours):.3f}",
                cy=f"{y(point.value):.3f}",
                r=4.5,
                fill="#8b969e",
                fill_opacity=0.55,
                data_evaluation=point.evaluation_id,
            )
            _element(dot, "title").text = _clean(
                f"Trial {point.trial_id}; candidate {point.candidate_id}; seed {point.seed}\n"
                f"Evaluation {point.evaluation_id}; committed {point.recorded_at}\n"
                f"{point.hours:.6g} h; {metric.name}={point.value:.8g} {metric.unit}"
            )
    if not points:
        _text(
            group,
            (left + right) / 2,
            (top + bottom) / 2,
            "No eligible timed observations in the selected cohort",
            font_size=16,
            text_anchor="middle",
        )


def format_number(value: float) -> str:
    """Four significant digits for ordinary magnitudes, without padding zeros."""
    if not math.isfinite(value):
        return "—"
    if value == 0:
        return "0"
    magnitude = abs(value)
    if 1e-4 <= magnitude < 1e6:
        decimals = max(0, 3 - math.floor(math.log10(magnitude)))
        text = f"{value:.{decimals}f}"
        return text.rstrip("0").rstrip(".") if "." in text else text
    return f"{value:.4g}"


def format_clock(seconds: float) -> str:
    """Elapsed time as m:ss, or h:mm:ss from one hour."""
    if not math.isfinite(seconds) or seconds < 0:
        return "0:00"
    whole = round(seconds)
    if whole < 3600:
        return f"{whole // 60}:{whole % 60:02d}"
    return f"{whole // 3600}:{whole % 3600 // 60:02d}:{whole % 60:02d}"


def elapsed_ticks(xmax_hours: float) -> tuple[tuple[tuple[str, float], ...], str]:
    """Clean elapsed-time ticks as (label, fraction of the axis) plus the unit caption.

    The axis always spans exactly the plotted time; ticks land on round clock
    values inside it, so no slack is drawn past the captured evidence.
    """
    seconds = xmax_hours * 3600.0
    if not math.isfinite(seconds) or seconds <= 0:
        return (("0:00", 0.0),), "m:ss"
    if seconds < 120.0:
        unit, caption = 1.0, "m:ss"
    elif seconds < 7200.0:
        unit, caption = 60.0, "m:ss"
    else:
        unit, caption = 3600.0, "h:mm"
    span = seconds / unit
    _, _, raw_ticks = nice_axis_bounds(0.0, span, 1.0, target_ticks=4)
    ticks: list[tuple[str, float]] = []
    for raw in raw_ticks:
        if raw < -1e-9 or raw > span * (1 + 1e-9):
            continue
        at = max(0.0, raw) * unit
        if caption == "h:mm":
            minutes = round(at / 60.0)
            label = f"{minutes // 60}:{minutes % 60:02d}"
        elif at != round(at):
            label = f"{at:.3g}s"
        else:
            label = format_clock(at)
        if not ticks or ticks[-1][0] != label:
            ticks.append((label, min(1.0, at / seconds)))
    return tuple(ticks) or (("0:00", 0.0),), caption


def selection_diverges(run: PlotRun, metric: MetricDefinition) -> bool:
    """Whether the recorded selections tell a different story from the best observed.

    Selection events trail the receipts they select, so a selection that scored a
    value the running best had already reached is the same evidence drawn late.
    The trace is a second series only when a selection has an unknown score, scored
    something that was never the best observed by then, or ends on a different
    value from the final best observed.
    """
    if not run.selections:
        return False
    scale = max((abs(point.value) for point in run.points), default=1.0) or 1.0

    def same(left: float, right: float) -> bool:
        return abs(left / scale - right / scale) <= 1e-9

    steps: list[tuple[float, float]] = []  # (hours, running best) at each receipt
    best: float | None = None
    for point in run.points:
        if best is None:
            best = point.value
        elif metric.direction == "minimize":
            best = min(best, point.value)
        else:
            best = max(best, point.value)
        steps.append((point.hours, best))
    for hours, score, _ in run.selections:
        if score is None:
            return True
        reached = [value for at, value in steps if at <= hours]
        if not any(same(score, value) for value in reached):
            return True
    final = run.selections[-1][1]
    return best is None or final is None or not same(final, best)


PLOT_WIDTH = 1000.0
PLOT_HEIGHT = 400.0


@dataclass(frozen=True)
class TimePlot:
    """A stretchable plot body with its axis text kept out of the SVG.

    The SVG fills its box with ``preserveAspectRatio="none"``; every stroke is
    non-scaling. Tick and series labels are returned as percentages so the caller
    can set them in real HTML type instead of scaled SVG text.
    """

    svg: Element
    y_ticks: tuple[tuple[str, float], ...]  # (label, percent from top)
    x_ticks: tuple[tuple[str, float], ...]  # (label, percent from left)
    x_caption: str
    best: tuple[float, float] | None  # (final best observed, percent from top)
    baseline: tuple[float, float] | None  # (baseline value, percent from top)
    selection_drawn: bool
    plotted: int
    x_max_hours: float = 1.0  # elapsed hours at the right edge of the plot


def build_time_plot(
    run: PlotRun, metric: MetricDefinition, *, crop_idle_tail: bool = False
) -> TimePlot:
    """Project one run onto a text-free SVG for the native Overprint plot layout."""
    points = run.points
    last_obs = max((point.hours for point in points), default=0.0)
    tail = run.capture_hours
    if (
        tail is not None
        and crop_idle_tail
        and last_obs > 0
        and tail > max(last_obs * 4.0, last_obs + 0.5)
    ):
        tail = last_obs * 1.05
    xmax = max(last_obs, tail or 0.0) or 1.0
    draw_selection = bool(run.selections) and selection_diverges(run, metric)
    scores = [point.value for point in points]
    if draw_selection:
        scores += [value for _, value, _ in run.selections if value is not None]
    # Normalize before subtraction to avoid overflow for finite extreme floats.
    scale = max(map(abs, scores), default=1.0) or 1.0
    values = [value / scale for value in scores]
    low, high = min(values, default=0.0), max(values, default=1.0)
    padding = (high - low) * 0.08 or 0.08
    low, high, y_ticks_norm = nice_axis_bounds(low - padding, high + padding, scale, target_ticks=5)

    def x(hours: float) -> float:
        return hours / xmax * PLOT_WIDTH

    def y(value: float) -> float:
        return (high - value / scale) / (high - low) * PLOT_HEIGHT

    svg = Element(
        "svg",
        {
            "xmlns": "http://www.w3.org/2000/svg",
            "viewBox": f"0 0 {PLOT_WIDTH:g} {PLOT_HEIGHT:g}",
            "preserveAspectRatio": "none",
            "role": "img",
            "aria-label": "Trial scores and best observed over elapsed time",
        },
    )
    y_ticks: list[tuple[str, float]] = []
    for tick_norm in y_ticks_norm:
        py = (high - tick_norm) / (high - low) * PLOT_HEIGHT
        tick_val = tick_norm * scale
        _element(
            svg,
            "line",
            x1=0,
            x2=f"{PLOT_WIDTH:g}",
            y1=f"{py:.3f}",
            y2=f"{py:.3f}",
            data_grid="y",
            vector_effect="non-scaling-stroke",
        )
        if math.isfinite(tick_val):
            y_ticks.append((f"{tick_val:.4g}", py / PLOT_HEIGHT * 100.0))
    x_ticks_raw, x_caption = elapsed_ticks(xmax)
    x_ticks = tuple((label, fraction * 100.0) for label, fraction in x_ticks_raw)
    series = _element(svg, "g", data_campaign=run.campaign_id)
    baseline: tuple[float, float] | None = None
    if run.baseline:
        py = y(run.baseline.value)
        _element(
            series,
            "line",
            x1=0,
            x2=f"{PLOT_WIDTH:g}",
            y1=f"{py:.3f}",
            y2=f"{py:.3f}",
            stroke_dasharray="6 5",
            data_series="baseline",
            vector_effect="non-scaling-stroke",
        )
        baseline = (run.baseline.value, py / PLOT_HEIGHT * 100.0)
    if draw_selection:
        commands = []
        measured = False
        for hours, score, _ in run.selections:
            if measured:
                commands.append(f"H {x(hours):.3f}")
                if score is not None:
                    commands.append(f"V {y(score):.3f}")
            elif score is not None:
                commands.append(f"M {x(hours):.3f} {y(score):.3f}")
            measured = score is not None
        if measured and tail is not None:
            commands.append(f"H {x(tail):.3f}")
        selected_line = _element(
            series,
            "path",
            d=" ".join(commands),
            fill="none",
            stroke_dasharray="2 4",
            data_series="recorded-selection",
            vector_effect="non-scaling-stroke",
        )
        _element(selected_line, "title").text = "Recorded selection scores at selection time"
    best: tuple[float, float] | None = None
    if points:
        running = points[0].value
        path = f"M {x(points[0].hours):.3f} {y(running):.3f}"
        for point in points[1:]:
            improved = (
                min(running, point.value)
                if metric.direction == "minimize"
                else max(running, point.value)
            )
            path += f" H {x(point.hours):.3f} V {y(improved):.3f}"
            running = improved
        if tail is not None:
            path += f" H {x(tail):.3f}"
        _element(
            series,
            "path",
            d=path,
            fill="none",
            data_series="best-observed",
            vector_effect="non-scaling-stroke",
        )
        best = (running, y(running) / PLOT_HEIGHT * 100.0)
    for point in points:
        # A zero-length round-capped stroke stays a true circle however the box stretches.
        mark = f"M {x(point.hours):.3f} {y(point.value):.3f} h 0"
        dot = _element(series, "g", data_evaluation=point.evaluation_id)
        _element(dot, "title").text = _clean(
            f"Trial {point.trial_id}; candidate {point.candidate_id}; seed {point.seed}\n"
            f"Evaluation {point.evaluation_id}; committed {point.recorded_at}\n"
            f"{point.hours:.6g} h; {metric.name}={point.value:.8g} {metric.unit}"
        )
        for layer in ("hit", "halo", "mark"):
            _element(dot, "path", d=mark, data_dot=layer, vector_effect="non-scaling-stroke")
    return TimePlot(
        svg=svg,
        y_ticks=tuple(y_ticks),
        x_ticks=x_ticks,
        x_caption=x_caption,
        best=best,
        baseline=baseline,
        selection_drawn=draw_selection,
        plotted=len(points),
        x_max_hours=xmax,
    )


def _validate_labels(labels: Sequence[str] | None, run_count: int) -> None:
    if labels is not None and (
        len(labels) != run_count or any(not label.strip() for label in labels)
    ):
        raise ValueError("Supply one nonempty label per report, or omit labels")


def render_hill_climb_svg(
    snapshots: Sequence[JsonObject],
    *,
    comparison_digest: str,
    metric: MetricDefinition,
    title: str = "Swarm · hill-climb observations",
    labels: Sequence[str] | None = None,
) -> str:
    """Return standalone UTF-8 SVG, without scripts, external assets or plotting dependencies."""
    runs = project_hill_climb(snapshots, comparison_digest=comparison_digest, metric=metric)
    _validate_labels(labels, len(runs))
    height = 660 + 138 * len(runs)
    svg = Element(
        "svg",
        {
            "xmlns": "http://www.w3.org/2000/svg",
            "viewBox": f"0 0 1120 {height}",
            "width": "1120",
            "height": str(height),
            "role": "img",
            "aria-labelledby": "plot-title plot-description",
        },
    )
    _element(svg, "title", id="plot-title").text = _clean(title)
    _element(svg, "desc", id="plot-description").text = (
        "Eligible trial receipt scores versus elapsed wall-clock hours since campaign creation. "
        "Steps show best observed among captured points, not confirmed winners. "
        "Dashed lines show each run's eligible original baseline when available. "
        "Best observed is carried to report capture time, not extrapolated improvement. "
        "No worker count, training-time or speedup inference is made."
    )
    _element(svg, "rect", width=1120, height=height, fill="#f7f6f2")
    group = _element(svg, "g", font_family="system-ui, DejaVu Sans, sans-serif", fill="#192632")
    _text(group, 48, 42, "RESEARCH SWARM / EVIDENCE VIEW", font_size=12, letter_spacing=2)
    _text(
        group, 48, 80, title[:65] + ("…" if len(title) > 65 else ""), font_size=28, font_weight=700
    )
    _text(
        group,
        48,
        110,
        f"{metric.name} [{metric.unit}] · {metric.direction} · exact comparison cohort",
        font_size=15,
    )
    _text(group, 48, 135, comparison_digest, font_size=12, fill="#627280")
    _element(group, "rect", x=48, y=156, width=1024, height=405, rx=12, fill="#fffefa")
    _draw_time_chart(group, runs, metric, bounds=(110.0, 1040.0, 190.0, 495.0))
    for index, run in enumerate(runs):
        color = RUN_COLORS[index]
        note_y = 660 + index * 138
        _element(group, "rect", x=48, y=note_y - 20, width=4, height=112, fill=color)
        label = labels[index] if labels is not None else f"Run {index + 1}"
        heading = _text(
            group, 64, note_y, f"{label[:64]} · {run.campaign_id}", font_size=14, font_weight=650
        )
        _element(heading, "title").text = _clean(f"{label} · {run.campaign_id}")
        scope = "complete capture" if run.history_complete else "INCOMPLETE capture"
        _text(
            group,
            64,
            note_y + 22,
            f"{scope}: {run.included}/{run.total} receipts; {len(run.points)} plotted. "
            f"Excluded: {run.ineligible} ineligible, {run.nonmatching} other cohort/metric, "
            f"{run.untimed} missing/invalid timing.",
            font_size=12,
        )
        baseline = (
            f"original baseline = {run.baseline.value:.6g} [{metric.unit}]"
            if run.baseline
            else "original baseline unavailable for this cohort/time window"
        )
        _text(group, 64, note_y + 44, f"Dashed reference: {baseline}.", font_size=12)
        _text(
            group,
            64,
            note_y + 66,
            f"Schema {run.schema}; campaign revision {run.revision}; "
            f"evidence through event {run.evidence_through}; captured {run.captured_at}.",
            font_size=12,
            fill="#627280",
        )
        _text(
            group,
            64,
            note_y + 88,
            f"Time origin: {run.origin or 'unavailable (legacy report; no timestamps invented)'}.",
            font_size=12,
            fill="#627280",
        )
        selection = cohort_selection(snapshots[index], comparison_digest)
        if selection:
            _text(
                group,
                64,
                note_y + 110,
                f"Selected trial {selection['trial_id']}: score {selection.get('score')}, "
                f"{selection.get('replicates')} replicates.",
                font_size=12,
            )
    _text(
        group,
        48,
        590,
        "● Trial receipts   ━ Best observed in captured evidence   ╌ Original baseline",
        font_size=14,
    )
    _text(
        group,
        48,
        614,
        "Captured best is held to capture time, including idle periods; not new evaluations or "
        "confirmed winners.",
        font_size=13,
        fill="#627280",
    )
    return '<?xml version="1.0" encoding="utf-8"?>\n' + tostring(svg, encoding="unicode") + "\n"
