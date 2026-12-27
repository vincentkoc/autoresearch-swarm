"""Offline campaign cockpit using only captured report evidence."""

from __future__ import annotations

import math
import re
from collections.abc import Sequence
from html import escape
from xml.etree.ElementTree import Element, SubElement, tostring

from research_swarm.swarm.kpis import KPI_LABELS
from research_swarm.swarm.records import JsonObject, MetricDefinition
from research_swarm.swarm.report import overprint
from research_swarm.swarm.report.panel_layout import PANEL_SCRIPT, PANEL_STYLE, csp_hash
from research_swarm.swarm.report.plot import (
    MAX_OBSERVATIONS,
    PlotRun,
    _draw_time_chart,
    _validate_labels,
    cohort_selection,
    format_duration_hours,
    nice_axis_bounds,
    project_hill_climb,
)

_STYLE = """
:root{color-scheme:light;--paper:#fafaf8;--ink:#21272a;--muted:#7e8588;--line:#e9eae8;
--teal:#348a92}*{box-sizing:border-box}body{margin:0;background:var(--paper);color:var(--ink);
font:12px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif}header{height:52px;
padding:0 20px;display:flex;align-items:center;justify-content:space-between;border-bottom:1px
solid var(--line);background:#fdfdfc;gap:20px}h1{font-size:16px;font-weight:600;margin:0}
h2{font-size:10px;letter-spacing:.08em;text-transform:uppercase;font-weight:650;margin:0}
h3{font-size:11px;font-weight:600;margin:16px 0 7px}p{margin:8px 0}small,.muted{color:var(--muted)}
main{--left-width:18%;--right-width:28.5%;display:grid;
grid-template-columns:var(--left-width) 8px minmax(0,1fr) 8px var(--right-width);
height:calc(100vh - 52px);
min-height:600px;margin:0}.sidebar{min-width:0;border-right:1px solid var(--line);overflow:auto}
.sidebar{grid-column:1}.splitter[data-resize=left]{grid-column:2}
.graph-panel{grid-column:3}.splitter[data-resize=right]{grid-column:4}.right{grid-column:5}
.sidebar-section{padding:18px 20px;border-bottom:1px solid var(--line)}
.sidebar h2{margin-bottom:14px}.graph-panel{display:flex;flex-direction:column;min-width:0;
overflow:hidden}.panel-heading{display:flex;align-items:center;justify-content:space-between;
padding:14px 16px;gap:12px;min-height:52px}.graph-body{flex:1;min-height:0;position:relative}
.graph-body>[data-panel]{height:100%;display:flex;flex-direction:column}
.graph-body [data-run]{height:100%;display:flex;flex-direction:column}
.graph-body .lineage{flex:1;min-height:0}.graph-body .graph-note{order:2}
.lineage svg{width:100%;height:100%;display:block}
.graph-note{padding:10px 20px;font-size:10px;color:var(--muted);border-top:1px solid var(--line)}
.graph-note p{margin:2px 0}.right{border-left:1px solid var(--line);display:grid;
grid-template-rows:44% 56%;min-width:0;min-height:0}.right-section{display:flex;
flex-direction:column;min-height:0;overflow:hidden}.right-section+.right-section{border-top:1px
solid var(--line)}.scroll{overflow:auto;min-height:0}.number,code,svg text{font-family:
ui-monospace,SFMono-Regular,Menlo,monospace}code{font-size:10px;overflow-wrap:anywhere}
table{width:100%;border-collapse:collapse;font-size:10px}td,th{text-align:left;border-bottom:1px
solid var(--line);padding:7px 3px;overflow-wrap:anywhere}th{font-weight:400;color:var(--muted)}
.tabs{display:flex;padding:2px;background:#f1f2ef;border-radius:5px;gap:2px}
button,select{font:inherit;font-size:10px;color:inherit;border:0;background:transparent;
padding:4px 10px;border-radius:3px;cursor:pointer}
button[aria-selected=true]{background:#fff;box-shadow:0 1px 3px #00000012}
select{border:1px solid var(--line);max-width:180px}.accent{color:var(--teal)}
.kpis dt{margin-top:10px}.kpis dd{margin:2px 0}.kpis small{color:var(--muted)}
.badge{font-size:10px;color:var(--muted)}details{margin:10px 0}summary{cursor:pointer;color:
var(--muted);font-size:10px}[hidden]{display:none!important}.run+.run{border-top:1px solid
var(--line);margin-top:18px;padding-top:8px}.leader{display:grid;grid-template-columns:22px
28px minmax(0,1fr) auto;align-items:center;gap:9px;padding:11px 15px;border-bottom:1px solid
#eff0ed}.leader.selected{background:#eff5f8}.rank{font-size:10px;color:#6f858f}
.avatar{display:flex;align-items:center;justify-content:center;width:27px;height:27px;
border-radius:50%;background:#e6edef;color:#42828a;font:9px ui-monospace,monospace}
.leader-name{font-size:11px;font-weight:600;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.leader-detail{font-size:10px;color:var(--muted);white-space:nowrap;overflow:hidden;
text-overflow:ellipsis}.leader-score{font-size:11px;align-self:start;padding-top:2px}
.activity-item{display:grid;grid-template-columns:24px minmax(0,1fr) auto;gap:10px;padding:
13px 15px;border-bottom:1px solid #eff0ed}.activity-icon{border:1px solid var(--line);
border-radius:50%;width:23px;height:23px;text-align:center;line-height:21px;color:#8b9597}
.activity-title{font-size:11px;overflow-wrap:anywhere}.activity-meta{font-size:10px;
color:var(--muted);margin-top:3px}.scope{padding:0 16px 10px;font-size:10px;color:var(--muted)}
.graph-selection{min-height:32px;padding:7px 20px;border-top:1px solid var(--line);
font:10px ui-monospace,monospace;color:var(--muted)}.chart-node{cursor:pointer}
.chart-node:focus-visible circle,.chart-node:hover circle{stroke:#243c44;stroke-width:2}
.score svg{width:100%;height:100%}
.time-plot{flex:1;min-height:120px}.time-evidence{flex:none;max-height:45%;overflow:auto;
border-top:1px solid var(--line);padding:10px 16px;font-size:11px;overflow-wrap:anywhere}
.time-evidence p{margin:3px 0}.time-run{border-left:3px solid;padding-left:9px;margin-top:10px}
.time-metric{padding:8px 16px;font-size:11px;overflow-wrap:anywhere}
.header-meta{font-size:11px;color:var(--muted);text-align:right}
a{color:var(--teal);text-decoration:none}a:hover{text-decoration:underline}
.repo-link{display:block;overflow-wrap:anywhere;margin:8px 0;font:10px/1.5
ui-monospace,SFMono-Regular,Menlo,monospace}.header-title{display:flex;gap:16px;
align-items:center;min-width:0}.header-actions{display:flex;gap:8px;align-items:center}
.rail-toggle{border:1px solid var(--line);white-space:nowrap}
.rail-toggle[aria-expanded=false]{background:#e6edef}.splitter{cursor:col-resize;
touch-action:none;position:relative;background:var(--paper)}
.splitter:after{content:"";position:absolute;top:45%;bottom:45%;left:3px;
border-left:2px solid #c7ccca}.splitter:hover,.splitter:focus-visible{background:#e6edef;
outline:1px solid var(--teal);outline-offset:-1px}
main[data-left-collapsed=true]{--left-width:0px!important}
main[data-right-collapsed=true]{--right-width:0px!important}
body.resizing{cursor:col-resize;user-select:none}
@media(min-width:1800px){main{--left-width:300px;--right-width:480px}}
@media(max-width:1000px){main{--left-width:185px;--right-width:270px}
.sidebar-section{padding:14px}.leader{padding:10px;gap:6px}.header-meta{font-size:10px}}
@media(max-width:720px){header{height:auto;min-height:52px;padding:12px;align-items:start}
.header-title{display:block;flex:1}.header-actions{flex:1;min-width:0;flex-wrap:wrap;justify-content:flex-end}
.header-title .repo-link{font-size:9px;margin:3px 0}.splitter{display:none}
h1{font-size:13px}main{display:flex;flex-direction:column;height:auto;min-height:0}
.sidebar{order:2;border:0}.graph-panel{order:0;height:600px}.right{order:1;border:0;
grid-template-rows:300px 350px}.graph-note{font-size:9px}.header-meta{max-width:140px}
.sidebar-section{padding:16px;border-top:1px solid var(--line)}}
"""
_STYLE = overprint.STYLE + _STYLE + PANEL_STYLE + overprint.BRIDGE_STYLE

_SCRIPT = """
if (parent !== window) {
  document.querySelector('header')?.classList.add('embedded-header');
  document.querySelector('main')?.setAttribute('data-embedded', 'true');
}
const tabs = [...document.querySelectorAll('[data-tab]')];
const selHeadline = document.querySelector('.graph-selection');
const inspBody = document.querySelector('[data-inspector-body]');
const inspMeta = document.querySelector('[data-inspector-meta]');
const inspSummary = document.querySelector('[data-inspector-summary]');
const inspMetrics = document.querySelector('[data-inspector-metrics]');
const inspDiffWrap = document.querySelector('[data-inspector-diff-wrap]');
const inspDiff = document.querySelector('[data-inspector-diff]');
function clearInspector() {
  selHeadline.textContent = 'Select a trial, dot, or leaderboard row to inspect details.';
  if (inspBody) inspBody.hidden = true;
}
function populateInspector(node) {
  const headline = node.dataset.detailTitle || node.getAttribute('aria-label') || '';
  selHeadline.textContent = headline;
  if (!inspBody) return;
  const meta = node.dataset.detailMeta || '';
  const summary = node.dataset.detailSummary || '';
  const metrics = node.dataset.detailMetrics || '';
  const diff = node.dataset.detailDiff || '';
  const hasDetails = Boolean(meta || summary || metrics || diff);
  inspBody.hidden = !hasDetails;
  if (!hasDetails) return;
  inspMeta.textContent = meta;
  inspMeta.hidden = !meta;
  inspSummary.textContent = summary;
  inspSummary.hidden = !summary;
  inspMetrics.textContent = metrics;
  inspMetrics.hidden = !metrics;
  inspDiff.textContent = diff;
  inspDiffWrap.hidden = !diff;
  if (!diff) inspDiffWrap.open = false;
}
const closeBtn = document.querySelector('[data-inspector-close]');
if (closeBtn) closeBtn.addEventListener('click', clearInspector);
function showPanel(tab) {
  tabs.forEach(button => {
    const active = button === tab;
    button.setAttribute('aria-selected', String(active));
    button.tabIndex = active ? 0 : -1;
  });
  document.querySelectorAll('[data-panel]').forEach(panel => {
    panel.hidden = panel.dataset.panel !== tab.dataset.tab;
  });
  clearInspector();
}
tabs.forEach((tab, index) => {
  tab.addEventListener('click', () => showPanel(tab));
  tab.addEventListener('keydown', event => {
    const next = event.key === 'Home' ? 0 : event.key === 'End' ? tabs.length - 1 :
      event.key === 'ArrowRight' ? (index + 1) % tabs.length :
      event.key === 'ArrowLeft' ? (index + tabs.length - 1) % tabs.length : null;
    if (next !== null) {
      event.preventDefault();
      showPanel(tabs[next]);
      tabs[next].focus();
    }
  });
});
function highlightLineageById(candidateId, sourceNode) {
  const graph = sourceNode?.closest('.lineage') ||
    document.querySelector('[data-panel=lineage] [data-run]:not([hidden]) .lineage');
  if (!graph || !candidateId || graph.querySelector('[data-cyclic=true]')) return;
  const target = [...graph.querySelectorAll('[data-candidate]')]
    .find(el => el.dataset.candidate === candidateId);
  if (!target) return;
  const ancestors = new Set([candidateId]);
  const edges = [...graph.querySelectorAll('[data-parent]')];
  for (let i = 0; i < graph.querySelectorAll('[data-candidate]').length; i++) {
    edges.forEach(edge => {
      if (ancestors.has(edge.dataset.child)) ancestors.add(edge.dataset.parent);
    });
  }
  edges.forEach(edge => {
    const active = ancestors.has(edge.dataset.parent) && ancestors.has(edge.dataset.child);
    edge.setAttribute('stroke', active ? '#168273' : '#bbc1bd');
    edge.setAttribute('stroke-width', active ? '1.8' : '1');
    edge.setAttribute('stroke-opacity', active ? '.95' : edge.dataset.opacity);
    edge.dataset.highlighted = String(active);
  });
  graph.querySelectorAll('[data-candidate]').forEach(point => {
    const active = ancestors.has(point.dataset.candidate);
    const circle = point.querySelector('circle');
    circle.setAttribute('fill', active ? '#348a92' : '#b9c4c3');
    circle.setAttribute('fill-opacity', active ? '1' : '.4');
    circle.setAttribute('r', active ? '5' : '3.5');
    point.setAttribute('aria-pressed', String(point === target));
  });
  const claim = graph.parentElement.querySelector('[data-lineage-claim]');
  if (claim) claim.textContent = 'Inspected candidate ancestry · not a promotion or winner claim';
}
function highlightLeader(candidateId) {
  if (!candidateId) return;
  document.querySelectorAll('.leader[data-select-candidate]').forEach(row => {
    row.classList.toggle('active-inspect', row.dataset.selectCandidate === candidateId);
  });
}
const runSelector = document.querySelector('[data-run-selector]');
if (runSelector) runSelector.addEventListener('change', () => {
  document.querySelectorAll('[data-run]').forEach(run => {
    run.hidden = run.dataset.run !== runSelector.value;
  });
  document.querySelectorAll('[data-kpi-run]').forEach(strip => {
    strip.hidden = strip.dataset.kpiRun !== runSelector.value;
  });
  clearInspector();
});
document.querySelectorAll(
  '[data-candidate], [data-observation], [data-select-candidate]'
).forEach(node => {
  const select = () => {
    populateInspector(node);
    const cid = node.dataset.selectCandidate || node.dataset.candidate
      || node.dataset.detailCandidate;
    if (cid) {
      highlightLineageById(cid, node);
      highlightLeader(cid);
    }
  };
  node.addEventListener('click', select);
  node.addEventListener('keydown', event => {
    if (event.key === 'Enter' || event.key === ' ') {
      event.preventDefault();
      select();
    }
  });
});
"""
_SCRIPT = overprint.SCRIPT + PANEL_SCRIPT + _SCRIPT


def _e(value: object) -> str:
    return escape(str(value), quote=True)


def _fmt_unit(unit: str) -> str:
    cleaned = unit.strip()
    return "" if not cleaned or cleaned.lower() == "unspecified" else cleaned


def _short_candidate(identifier: str) -> str:
    raw = identifier.split("-candidate-")[-1]
    if re.fullmatch(r"[0-9a-f]{24,}", raw):
        return raw[:8]
    return raw


def _delta_label(value: float, reference: float | None, direction: str) -> str:
    if reference is None or not (math.isfinite(value) and math.isfinite(reference)):
        return ""
    gain = (reference - value) if direction == "minimize" else (value - reference)
    if abs(gain) < 1e-12:
        return "base"
    sign = "+" if gain > 0 else ""
    if abs(reference) > 1e-12:
        pct = (gain / abs(reference)) * 100.0
        if math.isfinite(pct) and abs(pct) < 10000:
            return f"{sign}{gain:.4g} ({sign}{pct:.1f}%)"
    return f"{sign}{gain:.4g}"


def _campaign_kpis(snapshot: JsonObject) -> str:
    metrics = snapshot.get("kpis") or {}
    rows = []
    for key, label in KPI_LABELS.items():
        metric = metrics.get(key) or {}
        value = metric.get("value")
        detail = metric.get("detail", "This archive did not capture this KPI.")
        if (
            key == "cost_per_0_01_improvement"
            and value is not None
            and (snapshot.get("meter") or {}).get("total_cost") is None
        ):
            value = None
            detail = "This archive did not establish total cost for the recorded usage."
        unit = metric.get("unit", "")
        if isinstance(value, dict):
            display = (
                ", ".join(f"{cause} {percent:.3g}%" for cause, percent in value.items()) or "0%"
            )
        elif isinstance(value, (int, float)):
            display = f"{value:.4g} {unit}"
        else:
            display = "Unavailable"
        rows.append(
            f"<dt>{_e(label)}</dt><dd><strong>{_e(display)}</strong><br>"
            f"<small>{_e(detail)}</small></dd>"
        )
    return (
        "<details open><summary>Campaign KPIs</summary><dl class=kpis>"
        + "".join(rows)
        + "</dl></details>"
    )


def _page(research: JsonObject, name: str) -> tuple[list[JsonObject], str]:
    page = research.get(name) or {}
    if not isinstance(page, dict):
        raise ValueError("Captured detail page must be an object")
    rows = page.get("items", [])
    if (
        not isinstance(rows, list)
        or len(rows) > MAX_OBSERVATIONS
        or any(not isinstance(row, dict) for row in rows)
    ):
        raise ValueError("Report view requires bounded captured detail pages")
    total = page.get("total", "unknown")
    if total != "unknown" and (type(total) is not int or total < len(rows)):
        raise ValueError("Captured page total is inconsistent")
    if page.get("complete") is True and total != len(rows):
        raise ValueError("Complete detail page must include its total")
    if "included" in page and (type(page["included"]) is not int or page["included"] != len(rows)):
        raise ValueError("Captured page included count is inconsistent")
    status = "complete" if page.get("complete") is True else "INCOMPLETE / unknown"
    return rows, f"{len(rows)}/{total} captured; {status}"


def _leaders(
    snapshot: JsonObject, ranked: list[tuple[str, float]], metric: MetricDefinition
) -> tuple[set[str], str]:
    selection = snapshot.get("recorded_selection")
    if snapshot.get("schema_version") == "swarm-campaign-1" and selection:
        return {selection["candidate_id"]}, "Recorded campaign selection"
    incumbent = snapshot.get("incumbent") or {}
    captured_metric = (snapshot["research"].get("objective") or {}).get("primary_metric") or {}
    if (
        incumbent.get("evidence_level") == "confirmed"
        and incumbent.get("eligibility") == "eligible"
        and tuple(captured_metric.get(key) for key in ("name", "unit", "direction"))
        == (metric.name, metric.unit, metric.direction)
    ):
        for cohort in snapshot["research"].get("confirmed_cohorts", []):
            selected = cohort.get("best_confirmed")
            if (
                selected
                and selected.get("is_current_incumbent") is True
                and selected.get("candidate_id") == incumbent.get("candidate_id")
                and cohort.get("history_complete") is True
                and cohort.get("status") == "selected"
                and cohort.get("comparison_digest") == snapshot.get("_view_comparison")
            ):
                return {selected["candidate_id"]}, "Confirmed current selection"
    if not ranked:
        return set(), "No eligible timed observations; no winner claim"
    return (
        {candidate for candidate, score in ranked if score == ranked[0][1]},
        "Best observed path (ties retained); no confirmed winner",
    )


def _lineage(
    research: JsonObject,
    metric: MetricDefinition,
    run_index: int,
    values: dict[str, float],
    selected: set[str],
    claim: str,
    *,
    first_seq: dict[str, int] | None = None,
    detail_map: dict[str, dict[str, str]] | None = None,
) -> str:
    rows, scope = _page(research, "candidates")
    by_id: dict[str, JsonObject] = {}
    for row in rows:
        identifier = row.get("id")
        parents = row.get("parent_ids", [])
        if not isinstance(identifier, str) or not identifier.strip() or identifier in by_id:
            raise ValueError("Captured candidates require unique nonempty string IDs")
        if (
            not isinstance(parents, list)
            or len(parents) > 64
            or any(not isinstance(parent, str) or not parent.strip() for parent in parents)
        ):
            raise ValueError("Candidate parents require at most 64 nonempty string IDs")
        by_id[identifier] = row
    edges = list(
        dict.fromkeys((parent, row["id"]) for row in rows for parent in row.get("parent_ids", []))
    )
    missing = [(parent, child) for parent, child in edges if parent not in by_id]
    known = [(parent, child) for parent, child in edges if parent in by_id]
    highlighted = set(selected)
    for _ in rows:
        highlighted.update(parent for parent, child in known if child in highlighted)
    depth: dict[str, int] = {}
    pending = set(by_id)
    for _ in rows:
        ready = sorted(
            identifier
            for identifier in pending
            if all(parent not in pending for parent, child in known if child == identifier)
        )
        if not ready:
            break
        for identifier in ready:
            depth[identifier] = max(
                (depth[parent] + 1 for parent, child in known if child == identifier), default=0
            )
            pending.remove(identifier)
    # Malformed cyclic source data is disclosed, never presented as a winning lineage.
    if pending:
        highlighted.clear()
        claim = "Cyclic captured lineage; selection path unavailable"
        depth.update(dict.fromkeys(pending, 0))
    # Order left-to-right by lineage depth and earliest commit sequence so parent -> child
    # flows naturally left-to-right while preserving already-ordered captured fixtures.
    if not pending and rows:
        seq_map = first_seq or {}
        ordered_rows = [
            row
            for _, row in sorted(
                enumerate(rows),
                key=lambda item: (
                    depth.get(item[1]["id"], 0),
                    seq_map.get(item[1]["id"], 10**12),
                    item[0],
                ),
            )
        ]
    else:
        ordered_rows = list(rows)
    has_unscored = any(row["id"] not in values for row in ordered_rows)
    # Normalize before subtraction: opposite finite extremes must not yield NaN positions.
    scale = max((abs(value) for value in values.values()), default=1.0) or 1.0
    normalized = [value / scale for value in values.values()]
    low, high = min(normalized, default=0.0), max(normalized, default=1.0)
    span = high - low or 0.1
    low, high, y_ticks = nice_axis_bounds(
        low - span * 0.12, high + span * 0.12, scale, target_ticks=5
    )
    positions: dict[str, tuple[float, float]] = {}
    for index, row in enumerate(ordered_rows):
        identifier = row["id"]
        x = 64 + index * 626 / max(1, len(ordered_rows) - 1)
        value = values.get(identifier)
        if value is None:
            y = 586.0
        else:
            fraction = (value / scale - low) / (high - low)
            y = 42 + (fraction if metric.direction == "minimize" else 1 - fraction) * 478
        positions[identifier] = (x, y)
    svg = Element(
        "svg",
        {
            "xmlns": "http://www.w3.org/2000/svg",
            "viewBox": "0 0 740 640" if has_unscored else "0 0 740 595",
            "role": "img",
            "aria-label": "Captured candidate parent relationships positioned by observed score",
            "data-cyclic": str(bool(pending)).lower(),
        },
    )
    marker = SubElement(
        SubElement(svg, "defs"),
        "marker",
        {
            "id": f"parent-arrow-{run_index}",
            "viewBox": "0 0 10 10",
            "refX": "14",
            "refY": "5",
            "markerWidth": "5",
            "markerHeight": "5",
            "orient": "auto",
        },
    )
    SubElement(marker, "path", {"d": "M 0 0 L 10 5 L 0 10 z", "fill": "context-stroke"})
    for norm_val in y_ticks:
        fraction = (norm_val - low) / (high - low)
        y = 42 + (fraction if metric.direction == "minimize" else 1 - fraction) * 478
        tick_val = norm_val * scale
        SubElement(
            svg,
            "line",
            {
                "x1": "60",
                "x2": "702",
                "y1": str(y),
                "y2": str(y),
                "stroke": "#f0f1ee",
                "stroke-dasharray": "2 5",
            },
        )
        SubElement(
            svg,
            "text",
            {
                "x": "49",
                "y": str(y + 4),
                "text-anchor": "end",
                "font-size": "10",
                "fill": "#909799",
            },
        ).text = f"{tick_val:.4g}" if math.isfinite(tick_val) else ""
    for tick in range(min(len(ordered_rows), 8)):
        index = round(tick * max(0, len(ordered_rows) - 1) / max(1, min(len(ordered_rows), 8) - 1))
        x = 64 + index * 626 / max(1, len(ordered_rows) - 1)
        SubElement(
            svg,
            "text",
            {
                "x": str(x),
                "y": "550",
                "text-anchor": "middle",
                "font-size": "10",
                "fill": "#909799",
            },
        ).text = str(index + 1)
    SubElement(
        svg,
        "text",
        {"x": "375", "y": "572", "text-anchor": "middle", "font-size": "10", "fill": "#909799"},
    ).text = "Experiment · captured candidate order"
    unit_clean = _fmt_unit(metric.unit)
    SubElement(
        svg,
        "text",
        {
            "x": "14",
            "y": "285",
            "transform": "rotate(-90 14 285)",
            "text-anchor": "middle",
            "font-size": "10",
            "fill": "#909799",
        },
    ).text = f"{metric.name} [{unit_clean}]" if unit_clean else metric.name
    if has_unscored:
        SubElement(
            svg, "text", {"x": "64", "y": "613", "font-size": "10", "fill": "#909799"}
        ).text = "Unscored / failed · no score inferred"
    latest_generation = max(depth.values(), default=0)
    for parent, child in known:
        age = latest_generation - depth[child] if not pending else 0
        opacity = max(0.08, 0.5 * 0.8**age)
        x1, y1 = positions[parent]
        x2, y2 = positions[child]
        active = parent in highlighted and child in highlighted
        edge = SubElement(
            svg,
            "path",
            {
                "d": f"M {x1:.2f} {y1:.2f} L {x2:.2f} {y2:.2f}",
                "fill": "none",
                "stroke": "#168273" if active else "#bbc1bd",
                "stroke-width": "1.8" if active else "1",
                "stroke-opacity": "0.95" if active else f"{opacity:.4f}",
                "data-parent": parent,
                "data-child": child,
                "data-generation-age": str(age),
                "data-opacity": f"{opacity:.4f}",
                "data-highlighted": str(active).lower(),
                "marker-end": f"url(#parent-arrow-{run_index})",
                "stroke-dasharray": "3 4"
                if parent not in values or child not in values
                else "none",
            },
        )
        SubElement(edge, "title").text = (
            f"Parent {parent} → child {child}; captured generation age {age}; "
            f"muted opacity {opacity:.4f}; highlighted opacity 0.95"
            if not pending
            else f"Parent {parent} → child {child}; cyclic lineage; age unavailable"
        )
    for row in ordered_rows:
        identifier = row["id"]
        x, y = positions[identifier]
        value = values.get(identifier)
        unit_suffix = f" {unit_clean}" if unit_clean else ""
        description = f"{identifier} · {row.get('state', 'recorded')} · " + (
            f"{metric.name}={value:.6g}{unit_suffix}" if value is not None else "unscored"
        )
        detail = (detail_map or {}).get(identifier, {})
        node_attrs = {
            "class": "chart-node",
            "data-candidate": identifier,
            "aria-label": description,
            "role": "button",
            "tabindex": "0",
        }
        for key, attr in (
            ("title", "data-detail-title"),
            ("meta", "data-detail-meta"),
            ("summary", "data-detail-summary"),
            ("metrics", "data-detail-metrics"),
            ("diff", "data-detail-diff"),
        ):
            if detail.get(key):
                node_attrs[attr] = detail[key]
        node = SubElement(svg, "g", node_attrs)
        SubElement(node, "title").text = description
        SubElement(
            node,
            "circle",
            {
                "cx": str(x),
                "cy": str(y),
                "r": "5" if identifier in highlighted else "3.5",
                "fill": "#348a92" if identifier in highlighted else "#b9c4c3",
                "fill-opacity": "1" if identifier in highlighted else "0.4",
                "stroke": "#fafaf8",
                "stroke-width": "1.2",
            },
        )
    omitted = sum(row.get("parent_ids_complete") is False for row in rows)
    missing_list = "".join(
        f"<li><code>{_e(parent)}</code> → <code>{_e(child)}</code></li>"
        for parent, child in missing
    )
    return (
        f"<div class=graph-note><p class=accent data-lineage-claim>{_e(claim)}</p>"
        f"<details class=audit-drawer><summary>Lineage provenance · {len(rows)} candidates · "
        f"{len(known)} edges</summary>"
        f"<p class=muted>{_e(scope)}. All {len(rows)} captured candidates shown; "
        f"{len(known)} captured parent edges, {len(missing)} missing-parent references; "
        f"{omitted} truncated parent lists.</p>"
        "<p>Arrows: explicit parent → child only. Older generations fade; "
        "highlighted ancestry stays visible.</p></details></div><div class=lineage>"
        + tostring(svg, encoding="unicode")
        + "</div>"
        + (
            "<details><summary>Missing parents (not invented)</summary>"
            f"<ul>{missing_list}</ul></details>"
            if missing
            else ""
        )
        + ("<p>No captured candidate lineage.</p>" if not rows else "")
    )


def _xml_lines(text: str) -> str:
    """Keep the embedded chart's XML 1.0 line endings for archived identifiers."""
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _hill_climb(
    run: PlotRun,
    metric: MetricDefinition,
    *,
    obs_details: dict[str, dict[str, str]] | None = None,
    crop_idle_tail: bool = False,
) -> str:
    """Reuse the bounded chronological projection, keeping each run's best independent."""
    svg = Element(
        "svg",
        {
            "viewBox": "0 0 740 440",
            "role": "img",
            "aria-label": "Trial scores and best observed over elapsed time",
            "xmlns": "http://www.w3.org/2000/svg",
        },
    )
    group = SubElement(svg, "g", {"fill": "#627280"})
    _draw_time_chart(
        group, [run], metric, bounds=(90.0, 715.0, 20.0, 370.0), crop_idle_tail=crop_idle_tail
    )
    for dot in svg.iter("circle"):
        label = dot.findtext("title") or "Observation"
        eval_id = dot.attrib["data-evaluation"]
        dot.set("data-observation", eval_id)
        dot.set("tabindex", "0")
        dot.set("role", "button")
        dot.set("aria-label", _xml_lines(label))
        detail = (obs_details or {}).get(eval_id, {})
        for key, attr in (
            ("candidate", "data-detail-candidate"),
            ("meta", "data-detail-meta"),
            ("summary", "data-detail-summary"),
            ("metrics", "data-detail-metrics"),
            ("diff", "data-detail-diff"),
        ):
            if detail.get(key):
                dot.set(attr, _xml_lines(detail[key]))
    chart = _xml_lines(tostring(svg, encoding="unicode"))
    status = "complete" if run.history_complete else "INCOMPLETE"
    unit_clean = _fmt_unit(metric.unit)
    unit_suffix = f" {unit_clean}" if unit_clean else ""
    baseline = (
        f"Original baseline: {run.baseline.value:.6g}{unit_suffix} (dashed)."
        if run.baseline
        else "Original baseline unavailable for this cohort/time window."
    )
    return (
        f"<div class='score time-plot'>{chart}</div>"
        "<div class=time-evidence>"
        f"<details class=audit-drawer><summary>Audit &amp; provenance · {status}: "
        f"{run.included}/{run.total} receipts · rev {run.revision}</summary>"
        "<p>Dots: chronological evaluation receipts. Steps: running best observed for this "
        "campaign only, not a confirmed winner or parent relationship.</p>"
        + (
            "<p>Dotted line: recorded selection score at each selection event.</p>"
            if run.selections
            else ""
        )
        + "<p>Last best held to capture time; idle tail is not a new observation.</p>"
        f"<p>{_e(baseline)}</p><p>{status}: {run.included}/{run.total} receipts captured; "
        f"{len(run.points)} plotted. Excluded: {run.ineligible} ineligible, "
        f"{run.nonmatching} other cohort/metric, {run.untimed} missing/invalid timing.</p>"
        f"<p>Origin: {_e(run.origin or 'unavailable')}; captured {_e(run.captured_at)}; "
        f"revision {run.revision}; event {run.evidence_through}.</p></details></div>"
    )


def render_report_html(
    snapshots: Sequence[JsonObject],
    *,
    comparison_digest: str,
    metric: MetricDefinition,
    title: str = "Swarm · campaign evidence",
    labels: Sequence[str] | None = None,
    project_repository: str | None = None,
    embedded: bool = False,
) -> str:
    """Render captured evidence with local layout controls and optional project attribution."""
    project_link = ""
    if project_repository is not None:
        match = re.fullmatch(
            r"https://github[.]com/([A-Za-z0-9][A-Za-z0-9-]*)/([A-Za-z0-9_.-]+)/?",
            project_repository,
        )
        if not match or match[2] in {".", ".."}:
            raise ValueError("Project repository must be an HTTPS GitHub repository URL")
        owner, repo = match[1], match[2].removesuffix(".git")
        if not repo or repo in {".", ".."}:
            raise ValueError("Project repository must name a repository")
        project_link = (
            f"<a class=repo-link href='https://github.com/{owner}/{repo}' "
            f"target=_blank rel='noopener noreferrer' aria-label='Project repository on GitHub'>"
            f"Project ↗ {_e(owner)}/{_e(repo)}</a>"
        )
    runs = project_hill_climb(snapshots, comparison_digest=comparison_digest, metric=metric)
    _validate_labels(labels, len(runs))
    about, lineage, hill_climb, leaderboard, activity, kpi_strips = [], [], [], [], [], []
    all_workers: set[str] = set()
    trial_count = 0
    unit_clean = _fmt_unit(metric.unit)
    for index, (snapshot, run) in enumerate(zip(snapshots, runs, strict=True)):
        label = labels[index] if labels is not None else str(snapshot["campaign_id"])
        research = snapshot["research"]
        # A local copy supplies the selector, without mutating report evidence.
        selection = cohort_selection(snapshot, comparison_digest)
        view = {**snapshot, "_view_comparison": comparison_digest, "recorded_selection": selection}
        candidates: dict[str, float] = {}
        extremum = min if metric.direction == "minimize" else max
        for point in run.points:
            candidates[point.candidate_id] = extremum(
                candidates.get(point.candidate_id, point.value), point.value
            )
        ordered = sorted(
            candidates.items(),
            key=lambda item: (item[1] if metric.direction == "minimize" else -item[1], item[0]),
        )
        selected, claim = _leaders(view, ordered, metric)
        objective = research.get("objective") or {}
        attempts, attempt_scope = _page(research, "attempts")
        workers = {row["worker_id"] for row in attempts if row.get("worker_id")}
        all_workers.update(workers)
        budget = "".join(
            f"<tr><td>{_e(item.get('dimension', 'unknown'))}</td>"
            f"<td class=number>{_e(item.get('consumed', 'unknown'))}</td>"
            f"<td class=number>{_e(item.get('reserved', 'unknown'))}</td>"
            f"<td class=number>{_e(item.get('uncertain', 'unknown'))}</td></tr>"
            for item in snapshot.get("budget", [])
        )
        selection_html = ""
        if selection:
            selection_html = (
                f"<p>Selected trial <code>{_e(selection['trial_id'])}</code> · "
                f"score {_e(selection.get('score'))} · "
                f"replicates {_e(selection.get('replicates'))} · "
                f"recorded {_e(selection.get('recorded_at'))}</p>"
            )
        meter = snapshot.get("meter")
        cost_label = "Measured cost"
        coverage = ""
        if meter and meter.get("total_cost") is None:
            missing = ", ".join(meter.get("missing_prices", []))
            reason = f"missing {_e(missing)}" if missing else "price coverage was not recorded"
            cost_label = "Known cost subtotal" if missing else "Recorded cost"
            coverage = f"Total cost: Unavailable ({reason}). "
        accounting = (
            f"<p>{cost_label}: {_e(meter['measured_cost'])}. {coverage}"
            f"Additional active estimate: {_e(meter['pending_estimate'])}. "
            f"Trials: {_e(meter['trials'])}/{_e(meter['max_trials'])}.</p>"
            if meter
            else "<h3>Budget ledger</h3><table><thead><tr><th>Unit</th><th>Used</th><th>Held</th>"
            f"<th>Uncertain</th></tr></thead><tbody>{budget}</tbody></table>"
            + ("<p class=muted>No captured budget ledger.</p>" if not budget else "")
        )
        cost_unit = (
            f" (costs in {_e(meter.get('cost_unit', 'campaign currency'))})" if meter else ""
        )
        cand_rows, _ = _page(research, "candidates")
        cand_by_id = {row["id"]: row for row in cand_rows if isinstance(row.get("id"), str)}
        first_seq: dict[str, int] = {}
        trial_ordinal: dict[str, int] = {}
        obs_by_eval: dict[str, JsonObject] = {}
        latest_obs_by_cand: dict[str, JsonObject] = {}
        for eval_item in snapshot.get("recent_evaluations") or []:
            if not isinstance(eval_item, dict):
                continue
            eval_id = eval_item.get("id")
            if isinstance(eval_id, str):
                obs_by_eval[eval_id] = eval_item
            data = eval_item.get("data") or {}
            cid = data.get("candidate_id")
            seq = (eval_item.get("commit_event") or {}).get("sequence")
            if isinstance(cid, str):
                if isinstance(seq, int):
                    first_seq[cid] = min(first_seq.get(cid, seq), seq)
                latest_obs_by_cand[cid] = eval_item
        for pos, point in enumerate(run.points, 1):
            trial_ordinal.setdefault(point.candidate_id, pos)
        reference_score = (
            run.baseline.value
            if run.baseline is not None
            else (run.points[0].value if run.points else None)
        )
        reference_kind = "baseline" if run.baseline is not None else "first"
        detail_map: dict[str, dict[str, str]] = {}
        for cid, crow in cand_by_id.items():
            obs = latest_obs_by_cand.get(cid) or {}
            odata = obs.get("data") or {}
            score_val = candidates.get(cid)
            parents = [p for p in crow.get("parent_ids") or [] if isinstance(p, str)]
            meta_parts = [f"id {cid}"]
            if cid in trial_ordinal:
                meta_parts.append(f"trial #{trial_ordinal[cid]}")
            if isinstance(crow.get("operator"), str):
                meta_parts.append(f"op {crow['operator']}")
            if not parents:
                meta_parts.append("root")
            else:
                meta_parts.append(f"{len(parents)} {'parent' if len(parents) == 1 else 'parents'}")
            if isinstance(odata.get("elapsed_seconds"), (int, float)):
                meta_parts.append(f"exec {odata['elapsed_seconds']:.2f}s")
            delta_str = (
                _delta_label(score_val, reference_score, metric.direction)
                if score_val is not None
                else ""
            )
            unit_suffix = f" {unit_clean}" if unit_clean else ""
            score_str = (
                f"{metric.name}={score_val:.6g}{unit_suffix}"
                if score_val is not None
                else "unscored"
            )
            title_parts = [cid, score_str]
            if delta_str and delta_str != "base":
                title_parts.append(f"{delta_str} vs {reference_kind}")
            metrics_str = ""
            if isinstance(odata.get("metrics"), dict):
                metrics_str = " · ".join(
                    f"{k}={v:.4g}"
                    for k, v in odata["metrics"].items()
                    if isinstance(v, (int, float))
                )
            diff_parts = []
            if isinstance(crow.get("params"), dict) and crow["params"]:
                diff_parts.append(
                    "params: " + ", ".join(f"{k}={v}" for k, v in list(crow["params"].items())[:8])
                )
            if isinstance(crow.get("diff_preview"), str) and crow["diff_preview"].strip():
                diff_parts.append(crow["diff_preview"].strip())
            detail_map[cid] = {
                "candidate": cid,
                "title": " · ".join(title_parts),
                "meta": " · ".join(meta_parts),
                "summary": str(odata.get("summary") or ""),
                "metrics": metrics_str,
                "diff": "\n\n".join(diff_parts),
            }
        obs_details: dict[str, dict[str, str]] = {}
        for point in run.points:
            base_detail = dict(
                detail_map.get(point.candidate_id, {"candidate": point.candidate_id})
            )
            obs = obs_by_eval.get(point.evaluation_id) or {}
            odata = obs.get("data") or {}
            if isinstance(odata.get("summary"), str) and odata["summary"]:
                base_detail["summary"] = odata["summary"]
            if isinstance(odata.get("metrics"), dict):
                base_detail["metrics"] = " · ".join(
                    f"{k}={v:.4g}"
                    for k, v in odata["metrics"].items()
                    if isinstance(v, (int, float))
                )
            obs_details[point.evaluation_id] = base_detail
        campaign_state = str(snapshot.get("campaign_state") or "recorded")
        metric_line = (
            f"{metric.name} [{unit_clean}] · {metric.direction}"
            if unit_clean
            else f"{metric.name} · {metric.direction}"
        )
        best_val_str = f"{ordered[0][1]:.6g}" if ordered else "—"
        best_delta_full = (
            _delta_label(ordered[0][1], reference_score, metric.direction) if ordered else ""
        )
        best_delta_compact = best_delta_full
        if "(" in best_delta_full and best_delta_full.endswith(")"):
            best_delta_compact = best_delta_full.split("(", 1)[1][:-1]
        kpi_data = snapshot.get("kpis") or {}
        tph = (kpi_data.get("trials_per_hour") or {}).get("value")
        ttft = (kpi_data.get("time_to_first_trial") or {}).get("value")
        run_span_hours = max((point.hours for point in run.points), default=0.0)
        if campaign_state == "completed" and (not tph) and run_span_hours > 0:
            rate_label = "Duration"
            rate_str = format_duration_hours(run_span_hours)
        else:
            rate_label = "Throughput"
            rate_str = f"{tph:.3g}/h" if isinstance(tph, (int, float)) else "—"
        ttft_str = f"{ttft:.3g}s" if isinstance(ttft, (int, float)) else "—"
        kpi_strips.append(
            f"<div class=kpi-strip data-kpi-run='{index}'"
            + (" hidden>" if index else ">")
            + f"<div class=kpi-cell><span class=kpi-label>Best {_e(metric.name)}</span>"
            f"<strong class='kpi-value accent number'>{_e(best_val_str)}</strong></div>"
            + (
                f"<div class=kpi-cell title='{_e(best_delta_full)}'>"
                f"<span class=kpi-label>Vs {_e(reference_kind)}</span>"
                f"<strong class='kpi-value number'>{_e(best_delta_compact or '—')}</strong></div>"
                if ordered
                else ""
            )
            + f"<div class=kpi-cell><span class=kpi-label>Receipts</span>"
            f"<strong class='kpi-value number'>{run.included}/{run.total}</strong></div>"
            f"<div class=kpi-cell><span class=kpi-label>{rate_label}</span>"
            f"<strong class='kpi-value number'>{_e(rate_str)}</strong></div>"
            f"<div class=kpi-cell><span class=kpi-label>First trial</span>"
            f"<strong class='kpi-value number'>{_e(ttft_str)}</strong></div>"
            f"<div class=kpi-cell><span class=kpi-label>State</span>"
            f"<strong class=kpi-value>{_e(campaign_state)}</strong></div></div>"
        )
        objective_name = str(objective.get("name") or "").strip()
        objective_html = (
            f"<p class=muted>{_e(objective_name)}</p>"
            if objective_name and objective_name != metric.name
            else ""
        )
        campaign_id_code = "" if label == run.campaign_id else f"<code>{_e(run.campaign_id)}</code>"
        about.append(
            f"<div class=run data-run='{index}'"
            + (" hidden>" if index else ">")
            + f"<h3>{_e(label)}</h3>"
            + objective_html
            + campaign_id_code
            + f"<p class=state-line><span class=state-pill>{_e(campaign_state)}</span> "
            f"<span class=number>{_e(metric_line)}</span></p>"
            f"<p class=badge>{_e(claim)}</p><p class=muted>Captured workers: "
            f"{len(workers) if workers else 'unavailable'} distinct historical IDs; "
            "not live concurrency.</p>"
            f"{_campaign_kpis(snapshot)}"
            f"<details><summary>Budget &amp; capture details{cost_unit}</summary>"
            f"<small>Attempts: {_e(attempt_scope)}</small>{accounting}{selection_html}"
            + "<details><summary>Capture provenance</summary>"
            f"<p class=muted>Captured {_e(run.captured_at)} · revision {run.revision} · "
            f"event {run.evidence_through}</p></details></details></div>"
        )
        lineage.append(
            f"<div data-run='{index}'"
            + (" hidden>" if index else ">")
            + _lineage(
                research,
                metric,
                index,
                candidates,
                selected,
                claim,
                first_seq=first_seq,
                detail_map=detail_map,
            )
            + "</div>"
        )
        hill_climb.append(
            f"<div data-run='{index}'"
            + (" hidden>" if index else ">")
            + _hill_climb(
                run,
                metric,
                obs_details=obs_details,
                crop_idle_tail=(campaign_state == "completed"),
            )
            + "</div>"
        )
        leader_items = []
        for rank, (identifier, value) in enumerate(ordered, 1):
            short_name = _short_candidate(identifier)
            delta = _delta_label(value, reference_score, metric.direction)
            detail = detail_map.get(identifier, {})
            summary_snip = detail.get("summary", "")
            if len(runs) > 1:
                avatar_text = f"{index + 1:02d}"
            elif identifier in selected:
                avatar_text = "★"
            elif identifier == "baseline":
                avatar_text = "B"
            elif identifier in trial_ordinal:
                avatar_text = f"T{trial_ordinal[identifier]}"
            else:
                avatar_text = f"{rank:02d}"
            detail_parts = []
            if len(runs) > 1:
                detail_parts.append(label)
            if delta:
                detail_parts.append(delta)
            if summary_snip:
                detail_parts.append(summary_snip)
            elif not detail_parts:
                detail_parts.append("best observed receipt")
            leader_items.append(
                f"<div class='leader{' selected' if identifier in selected else ''}' "
                f"role=button tabindex=0 data-select-candidate='{_e(identifier)}' "
                f"data-detail-title='{_e(detail.get('title', short_name))}' "
                f"data-detail-meta='{_e(detail.get('meta', ''))}' "
                f"data-detail-summary='{_e(summary_snip)}' "
                f"data-detail-metrics='{_e(detail.get('metrics', ''))}' "
                f"data-detail-diff='{_e(detail.get('diff', ''))}'>"
                f"<span class='rank number'>{rank:02d}</span>"
                f"<span class='avatar{' avatar-star' if identifier in selected else ''}'>"
                f"{_e(avatar_text)}</span>"
                f"<div><div class=leader-name title='{_e(identifier)}'>"
                f"{_e(short_name)}</div>"
                f"<div class=leader-detail title='{_e(' · '.join(detail_parts))}'>"
                f"{_e(' · '.join(detail_parts))}</div></div>"
                f"<span class='leader-score number'>{value:.6g}</span></div>"
            )
        rows = "".join(leader_items)
        baseline = run.baseline.value if run.baseline else None
        change = ""
        if ordered and baseline is not None:
            delta_val = (
                baseline - ordered[0][1]
                if metric.direction == "minimize"
                else ordered[0][1] - baseline
            )
            difference = (
                f"{delta_val:.6g}" if math.isfinite(delta_val) else "outside finite numeric range"
            )
            unit_suffix = f" {unit_clean}" if unit_clean else ""
            change = (
                "<p>Observed improvement vs original baseline: "
                f"<span class=number>{difference}{_e(unit_suffix)}</span> "
                "(absolute, not a statistical win).</p>"
            )
        leaderboard.append(
            f"<div data-run='{index}'"
            + (" hidden>" if index else ">")
            + f"<div class=scope>{run.included}/{run.total} receipts · "
            "click a row to inspect diff &amp; metrics</div>"
            + rows
            + ("<p class=scope>No eligible timed scores.</p>" if not rows else "")
            + (
                f"<details class=scope><summary>Baseline comparison</summary>{change}</details>"
                if change
                else ""
            )
            + "</div>"
        )
        trials, trial_scope = _page(research, "trials")
        trial_count += len(trials)
        trial_rows = "".join(
            f"<tr><td><code>{_e(row.get('id', 'unknown'))}</code></td>"
            f"<td>{_e(row.get('execution_outcome', 'unknown'))}</td>"
            f"<td>{_e(row.get('evaluation_status', 'unknown'))}</td></tr>"
            for row in trials
        )
        obs_items = []
        for point in reversed(run.points):
            short_name = _short_candidate(point.candidate_id)
            dur_str = format_duration_hours(point.hours)
            detail = obs_details.get(point.evaluation_id, detail_map.get(point.candidate_id, {}))
            summary_snip = detail.get("summary", "")
            meta_line = f"{dur_str} · event {point.event_sequence}"
            if len(runs) > 1:
                meta_line = f"{label} · {meta_line}"
            obs_items.append(
                f"<div class=activity-item role=button tabindex=0 "
                f"data-select-candidate='{_e(point.candidate_id)}' "
                f"data-detail-title='{_e(detail.get('title', short_name))}' "
                f"data-detail-meta='{_e(detail.get('meta', ''))}' "
                f"data-detail-summary='{_e(summary_snip)}' "
                f"data-detail-metrics='{_e(detail.get('metrics', ''))}' "
                f"data-detail-diff='{_e(detail.get('diff', ''))}'>"
                f"<span class=activity-icon>↗</span><div>"
                f"<div class=activity-title title='{_e(point.candidate_id)}'>"
                f"{_e(short_name)}</div>"
                + (f"<div class=activity-summary>{_e(summary_snip)}</div>" if summary_snip else "")
                + f"<div class=activity-meta>{_e(meta_line)}</div></div>"
                f"<span class=number>{point.value:.6g}</span></div>"
            )
        observations = "".join(obs_items)
        proposal_details = ""
        activity_title = "All captured trials"
        if "proposals" in research:
            # Archived controller reports may include their original proposal history.
            proposals, proposal_scope = _page(research, "proposals")
            proposal_rows = "".join(
                f"<li><code>{_e(row.get('id', 'unknown'))}</code> · "
                f"{_e(row.get('state', 'unknown'))}</li>"
                for row in proposals
            )
            proposal_details = (
                f"<h3>Proposal actions</h3><small>{_e(proposal_scope)}; "
                f"states only, timestamps unavailable.</small><ul>{proposal_rows}</ul>"
            )
            activity_title += " &amp; proposal actions"
        activity.append(
            f"<div data-run='{index}'"
            + (" hidden>" if index else ">")
            + f"{observations}<details class=scope>"
            f"<summary>{activity_title}</summary>"
            f"<p class=muted>Chronological commit times, not causal agent attribution.</p>"
            f"<h3>All captured trials</h3><small>{_e(trial_scope)}</small>"
            "<table><thead><tr><th>Trial</th><th>Execution</th><th>Evaluation</th></tr></thead>"
            f"<tbody>{trial_rows}</tbody></table>{proposal_details}</details></div>"
        )
    script_hash = csp_hash(_SCRIPT)
    selectors = "".join(
        f"<option value='{i}'>{_e(labels[i] if labels else runs[i].campaign_id)}</option>"
        for i in range(len(runs))
    )
    return (
        "<!doctype html><html lang=en><head><meta charset=utf-8>"
        "<meta name=viewport content='width=device-width,initial-scale=1'>"
        f"<meta http-equiv=Content-Security-Policy content=\"default-src 'none'; "
        f"style-src 'unsafe-inline'; font-src data:; img-src data:; "
        f"script-src 'sha256-{script_hash}'; "
        "base-uri 'none'; form-action 'none'\">"
        f"<title>{_e(title)}</title><style>{_STYLE}</style></head>{overprint.BODY}"
        f"<header{' class=embedded-header' if embedded else ''}>"
        f"<div class=header-title><h1>{_e(title)}</h1>"
        "<a class=repo-link href='https://github.com/vincentkoc/autoresearch-swarm' "
        "target=_blank rel='noopener noreferrer'>vincentkoc/autoresearch-swarm ↗</a></div>"
        "<div class=header-actions>"
        + overprint.THEME_CONTROL
        + "<button class=rail-toggle data-toggle=left "
        "aria-expanded=true aria-controls=about-rail>About</button>"
        "<button class=rail-toggle data-toggle=right aria-expanded=true "
        "aria-controls=activity-rail>Leaderboard / activity</button><span class=header-meta>"
        f"{len(all_workers)} {'worker' if len(all_workers) == 1 else 'workers'} · "
        f"{trial_count} {'trial' if trial_count == 1 else 'trials'}</span></div></header>"
        f"<main{' data-embedded=true' if embedded else ''}><aside class=sidebar id=about-rail>"
        "<div class=sidebar-section><h2>About</h2>"
        + project_link
        + "".join(about)
        + "</div><div class=sidebar-section><h2>Evidence</h2>"
        "<p class=muted>Captured report only. No live concurrency inferred.</p>"
        "<details><summary>Comparison identity</summary>"
        f"<code>{_e(comparison_digest)}</code></details>"
        "<p class=muted>Observed extrema are not confirmed or official wins.</p></div></aside>"
        "<div class=splitter role=separator tabindex=0 data-resize=left "
        "aria-orientation=vertical aria-label='Resize About panel' "
        "aria-controls=about-rail aria-valuemin=0></div>"
        "<section class=graph-panel><div class=panel-heading>"
        "<div class=tabs role=tablist aria-label='Campaign visualization'>"
        "<button id=hill-tab role=tab data-tab=score aria-selected=true "
        "aria-controls=hill-panel>Hill climb</button>"
        "<button id=graph-tab role=tab data-tab=lineage aria-selected=false "
        "aria-controls=graph-panel tabindex=-1>Graph</button></div>"
        + (
            f"<select data-run-selector aria-label='Campaign'>{selectors}</select>"
            if len(runs) > 1
            else ""
        )
        + "</div>"
        + "".join(kpi_strips)
        + "<div class=graph-body>"
        "<div data-panel=score id=hill-panel role=tabpanel aria-labelledby=hill-tab>"
        + "".join(hill_climb)
        + "</div><div data-panel=lineage id=graph-panel role=tabpanel "
        "aria-labelledby=graph-tab hidden>" + "".join(lineage) + "</div></div>"
        "<div class=inspector-bar><div class=graph-selection>Select a trial, dot, or "
        "leaderboard row to inspect details.</div>"
        "<div class=inspector-body data-inspector-body hidden>"
        "<div class=inspector-head><div class='inspector-meta number' data-inspector-meta></div>"
        "<button type=button class=inspector-close data-inspector-close>Close</button></div>"
        "<div class=inspector-summary data-inspector-summary></div>"
        "<div class='inspector-metrics number' data-inspector-metrics></div>"
        "<details class=inspector-diff-wrap data-inspector-diff-wrap hidden>"
        "<summary>Diff / parameters</summary>"
        "<pre class=inspector-diff data-inspector-diff></pre></details></div></div>"
        "</section><div class=splitter role=separator tabindex=0 data-resize=right "
        "aria-orientation=vertical aria-label='Resize leaderboard and activity panel' "
        "aria-controls=activity-rail aria-valuemin=0></div>"
        "<aside class=right id=activity-rail><section class=right-section>"
        "<div class=panel-heading><h2>Leaderboard</h2><span class=badge>Observed score</span></div>"
        "<div class=scroll>" + "".join(leaderboard) + "</div></section>"
        "<section class=right-section><div class=panel-heading><h2>Activity</h2>"
        "<span class=badge>Evaluation receipts</span></div><div class=scroll>"
        + "".join(activity)
        + "</div></section></aside></main>"
        f"<script>{_SCRIPT}</script></body></html>\n"
    )
