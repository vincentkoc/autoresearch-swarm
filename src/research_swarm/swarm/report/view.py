"""Overprint 4-view research workbench (offline HTML report + embedded live canvas)."""

from __future__ import annotations

import json
import math
import re
from collections.abc import Sequence
from html import escape
from typing import Any
from xml.etree.ElementTree import Element, SubElement, tostring

from research_swarm.swarm.kpis import KPI_LABELS
from research_swarm.swarm.records import JsonObject, MetricDefinition
from research_swarm.swarm.report import overprint
from research_swarm.swarm.report.panel_layout import csp_hash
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

_STYLE = overprint.STYLE + overprint.WORKBENCH_STYLE

_SCRIPT = (
    overprint.SCRIPT
    + r"""
(() => {
  if (parent !== window) {
    document.body.classList.add('wb-embedded');
  }
  const navTabs = [...document.querySelectorAll('[data-tab]')];
  const panels = [...document.querySelectorAll('[data-panel]')];
  const dockBtns = [...document.querySelectorAll('[data-dock-tab]')];
  const selHeadline = document.querySelector('.graph-selection');
  const candDrawer = document.querySelector('#candidate-drawer');
  const auditDrawer = document.querySelector('#audit-drawer');

  function activateTab(tabName) {
    if (!panels.some(p => p.dataset.panel === tabName)) return;
    navTabs.forEach(btn => {
      const active = btn.dataset.tab === tabName;
      btn.setAttribute('aria-selected', String(active));
      btn.tabIndex = active ? 0 : -1;
    });
    dockBtns.forEach(btn => {
      if (btn.dataset.dockTab === tabName) btn.setAttribute('aria-current', 'page');
      else btn.removeAttribute('aria-current');
    });
    panels.forEach(panel => {
      panel.hidden = panel.dataset.panel !== tabName;
    });
    if (parent !== window) {
      parent.postMessage({type: 'swarm-tab-active', tab: tabName}, '*');
    }
  }

  navTabs.forEach((tab, index) => {
    tab.addEventListener('click', () => activateTab(tab.dataset.tab));
    tab.addEventListener('keydown', event => {
      const next = event.key === 'Home' ? 0 : event.key === 'End' ? navTabs.length - 1 :
        event.key === 'ArrowRight' ? (index + 1) % navTabs.length :
        event.key === 'ArrowLeft' ? (index + navTabs.length - 1) % navTabs.length : null;
      if (next !== null) {
        event.preventDefault();
        activateTab(navTabs[next].dataset.tab);
        navTabs[next].focus();
      }
    });
  });
  dockBtns.forEach(btn => btn.addEventListener('click', () => activateTab(btn.dataset.dockTab)));

  function openDialog(dlg) {
    if (!dlg) return;
    if (typeof dlg.showModal === 'function') {
      if (!dlg.open) dlg.showModal();
    } else {
      dlg.setAttribute('open', '');
    }
  }
  function closeDialog(dlg) {
    if (!dlg) return;
    if (typeof dlg.close === 'function' && dlg.open) dlg.close();
    else dlg.removeAttribute('open');
  }
  document.querySelectorAll('[data-open-audit]').forEach(btn =>
    btn.addEventListener('click', () => openDialog(auditDrawer))
  );
  document.querySelectorAll('[data-close-dialog]').forEach(btn =>
    btn.addEventListener('click', () => closeDialog(btn.closest('dialog')))
  );
  [candDrawer, auditDrawer].forEach(dlg => {
    if (!dlg) return;
    dlg.addEventListener('click', event => {
      if (event.target === dlg) closeDialog(dlg);
    });
  });

  window.addEventListener('message', event => {
    if (parent !== window && event.source === parent) {
      if (event.data?.type === 'swarm-tab' && typeof event.data.tab === 'string') {
        activateTab(event.data.tab);
      } else if (event.data?.type === 'swarm-audit') {
        openDialog(auditDrawer);
      }
    }
  });

  function renderDiffInto(pre, diffText) {
    pre.replaceChildren();
    if (!diffText) {
      const empty = document.createElement('span');
      empty.className = 'wb-diff-line';
      empty.textContent = 'No unified diff captured for this candidate.';
      pre.append(empty);
      return;
    }
    for (const line of diffText.split(String.fromCharCode(10))) {
      const span = document.createElement('span');
      let cls = 'wb-diff-line';
      if (line.startsWith('+++') || line.startsWith('---')) cls += ' diff-file';
      else if (line.startsWith('@@')) cls += ' diff-hunk';
      else if (line.startsWith('+')) cls += ' diff-add';
      else if (line.startsWith('-')) cls += ' diff-del';
      span.className = cls;
      span.textContent = line;
      pre.append(span);
    }
  }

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
      edge.setAttribute('stroke-width', active ? '2' : '1');
      edge.setAttribute('stroke-opacity', active ? '.95' : edge.dataset.opacity);
      edge.dataset.highlighted = String(active);
    });
    graph.querySelectorAll('[data-candidate]').forEach(point => {
      const active = ancestors.has(point.dataset.candidate);
      const circle = point.querySelector('circle');
      circle.setAttribute('fill', active ? '#348a92' : '#b9c4c3');
      circle.setAttribute('fill-opacity', active ? '1' : '.4');
      circle.setAttribute('r', active ? '5.5' : '3.5');
      point.setAttribute('aria-pressed', String(point === target));
    });
    const claim = graph.closest('[data-run]')?.querySelector('[data-lineage-claim]');
    if (claim) claim.textContent = 'Inspected candidate ancestry · not a promotion or winner claim';
  }

  function openCandidateDrawer(node) {
    const title = node.dataset.detailTitle || node.getAttribute('aria-label') || 'Candidate';
    if (selHeadline) selHeadline.textContent = title;
    const cid = node.dataset.selectCandidate || node.dataset.candidate
      || node.dataset.detailCandidate || '';
    if (cid) highlightLineageById(cid, node);
    if (!candDrawer) return;
    const heading = candDrawer.querySelector('[data-drawer-title]');
    const chips = candDrawer.querySelector('[data-drawer-chips]');
    const kvs = candDrawer.querySelector('[data-drawer-kvs]');
    const summaryEl = candDrawer.querySelector('[data-drawer-summary]');
    const failEl = candDrawer.querySelector('[data-drawer-failing]');
    const diffPre = candDrawer.querySelector('[data-drawer-diff]');
    const paramsEl = candDrawer.querySelector('[data-drawer-params]');
    heading.textContent = cid || title;
    chips.replaceChildren();
    for (const piece of (node.dataset.detailMeta || '').split(' · ').filter(Boolean)) {
      const span = document.createElement('span');
      span.className = 'op-badge';
      span.textContent = piece;
      chips.append(span);
    }
    kvs.replaceChildren();
    let metricsObj = {};
    try { metricsObj = JSON.parse(node.dataset.detailMetricsJson || '{}'); } catch {}
    const entries = Object.entries(metricsObj);
    if (entries.length) {
      for (const [k, v] of entries) {
        const box = document.createElement('div');
        box.className = 'wb-kv';
        const lbl = document.createElement('span');
        lbl.textContent = k;
        const val = document.createElement('strong');
        val.textContent = typeof v === 'number'
          ? Number(v).toPrecision(5).replace(/\.?0+$/, '') : String(v);
        box.append(lbl, val);
        kvs.append(box);
      }
      kvs.hidden = false;
    } else {
      kvs.hidden = true;
    }
    const summary = node.dataset.detailSummary || '';
    summaryEl.textContent = summary;
    summaryEl.hidden = !summary;
    const failing = node.dataset.detailFailing || '';
    failEl.textContent = failing ? 'Failing checks: ' + failing : '';
    failEl.hidden = !failing;
    const params = node.dataset.detailParams || '';
    paramsEl.textContent = params;
    paramsEl.hidden = !params;
    renderDiffInto(diffPre, node.dataset.detailDiff || '');
    openDialog(candDrawer);
  }

  document.querySelectorAll(
    '[data-select-candidate], [data-candidate], [data-observation]'
  ).forEach(node => {
    const handle = event => {
      if (event.type === 'keydown' && event.key !== 'Enter' && event.key !== ' ') return;
      if (event.type === 'keydown') event.preventDefault();
      if (node.hasAttribute('data-open-drawer') || node.hasAttribute('data-select-candidate')) {
        openCandidateDrawer(node);
      } else {
        const headline = node.dataset.detailTitle || node.getAttribute('aria-label') || '';
        if (selHeadline) selHeadline.textContent = headline;
        const cid = node.dataset.candidate || node.dataset.detailCandidate || '';
        if (cid) highlightLineageById(cid, node);
      }
    };
    node.addEventListener('click', handle);
    node.addEventListener('keydown', handle);
  });

  // Ranked list status filters
  document.querySelectorAll('[data-filter-group]').forEach(group => {
    const buttons = [...group.querySelectorAll('[data-filter]')];
    const list = group.closest('.wb-panel')?.querySelector('.wb-rank-list');
    if (!list) return;
    buttons.forEach(btn => btn.addEventListener('click', () => {
      const mode = btn.dataset.filter;
      buttons.forEach(b => b.setAttribute('aria-pressed', String(b === btn)));
      const rows = [...list.querySelectorAll('.wb-rank-row')];
      rows.forEach((row, idx) => {
        const status = row.dataset.rowStatus || 'ok';
        const show = mode === 'all' || (mode === 'top' && idx < 5)
          || (mode === 'ok' && status === 'ok') || (mode === 'fail' && status !== 'ok');
        row.hidden = !show;
      });
    }));
  });

  // Side-by-side compare in Trials & Diffs
  document.querySelectorAll('[data-compare-root]').forEach(root => {
    const selA = root.querySelector('[data-compare-a]');
    const selB = root.querySelector('[data-compare-b]');
    const tbody = root.querySelector('[data-compare-metrics]');
    const diffPre = root.querySelector('[data-compare-diff]');
    const diffLabel = root.querySelector('[data-compare-diff-label]');
    function updateCompare() {
      const optA = selA?.selectedOptions[0];
      const optB = selB?.selectedOptions[0];
      if (!optA || !optB || !tbody || !diffPre) return;
      let mA = {}, mB = {};
      try { mA = JSON.parse(optA.dataset.metricsJson || '{}'); } catch {}
      try { mB = JSON.parse(optB.dataset.metricsJson || '{}'); } catch {}
      const keys = [...new Set([...Object.keys(mA), ...Object.keys(mB)])];
      tbody.replaceChildren();
      for (const key of keys) {
        const tr = document.createElement('tr');
        const vA = mA[key], vB = mB[key];
        const tdK = document.createElement('td');
        tdK.className = 'op-key';
        tdK.textContent = key;
        const fmtN = x => Number(x).toPrecision(5).replace(/\.?0+$/, '');
        const tdA = document.createElement('td');
        tdA.className = 'op-number';
        tdA.textContent = typeof vA === 'number' ? fmtN(vA) : '—';
        const tdB = document.createElement('td');
        tdB.className = 'op-number';
        tdB.textContent = typeof vB === 'number' ? fmtN(vB) : '—';
        const tdD = document.createElement('td');
        tdD.className = 'op-number';
        if (typeof vA === 'number' && typeof vB === 'number') {
          const d = vB - vA;
          const sign = d > 0 ? '+' : '';
          const pct = Math.abs(vA) > 1e-12
            ? ' (' + sign + ((d / Math.abs(vA)) * 100).toFixed(1) + '%)' : '';
          tdD.textContent = sign + Number(d).toPrecision(4).replace(/\.?0+$/, '') + pct;
        } else {
          tdD.textContent = '—';
        }
        tr.append(tdK, tdA, tdB, tdD);
        tbody.append(tr);
      }
      if (diffLabel) diffLabel.textContent = 'Unified diff · ' + optB.textContent;
      renderDiffInto(diffPre, optB.dataset.diff || '');
    }
    if (selA) selA.addEventListener('change', updateCompare);
    if (selB) selB.addEventListener('change', updateCompare);
    updateCompare();
  });

  // Evolved program.md version switcher in Brain view
  document.querySelectorAll('[data-program-switcher]').forEach(wrap => {
    const btns = [...wrap.querySelectorAll('[data-prog-ver]')];
    const ratEl = wrap.querySelector('[data-prog-rationale]');
    const preEl = wrap.querySelector('[data-prog-content]');
    btns.forEach(btn => btn.addEventListener('click', () => {
      btns.forEach(b => b.setAttribute('aria-pressed', String(b === btn)));
      if (ratEl) ratEl.textContent = btn.dataset.progRationale || '';
      if (preEl) preEl.textContent = btn.dataset.progContent || '';
    }));
  });

  // Multi-campaign selector
  const runSelector = document.querySelector('[data-run-selector]');
  if (runSelector) {
    runSelector.addEventListener('change', () => {
      document.querySelectorAll('[data-run]').forEach(run => {
        run.hidden = run.dataset.run !== runSelector.value;
      });
    });
  }
})();
"""
)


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


def _delta_parts(value: float, reference: float | None, direction: str) -> tuple[str, str, str]:
    """Return (compact_pct_or_diff, full_delta_label, tone: good|danger|neutral)."""
    if reference is None or not (math.isfinite(value) and math.isfinite(reference)):
        return "", "", "neutral"
    gain = (reference - value) if direction == "minimize" else (value - reference)
    if abs(gain) < 1e-12:
        return "base", "base", "neutral"
    tone = "good" if gain > 0 else "danger"
    sign = "+" if gain > 0 else ""
    if abs(reference) > 1e-12:
        pct = (gain / abs(reference)) * 100.0
        if math.isfinite(pct) and abs(pct) < 10000:
            pct_str = f"{sign}{pct:.1f}%"
            return pct_str, f"{sign}{gain:.4g} ({pct_str})", tone
    return f"{sign}{gain:.4g}", f"{sign}{gain:.4g}", tone


def _render_diff_html(diff_text: str, *, max_lines: int | None = None) -> str:
    if not diff_text.strip():
        return "<span class=wb-diff-line>No unified diff captured for this candidate.</span>"
    lines = diff_text.splitlines()
    truncated = max_lines is not None and len(lines) > max_lines
    shown = lines[:max_lines] if max_lines is not None else lines
    rendered = []
    for line in shown:
        cls = "wb-diff-line"
        if line.startswith(("+++", "---")):
            cls += " diff-file"
        elif line.startswith("@@"):
            cls += " diff-hunk"
        elif line.startswith("+"):
            cls += " diff-add"
        elif line.startswith("-"):
            cls += " diff-del"
        rendered.append(f"<span class='{cls}'>{_e(line)}</span>")
    if truncated:
        rendered.append(
            f"<span class='wb-diff-line diff-hunk'>… {len(lines) - len(shown)} more lines "
            "(click Inspect full diff to read all)</span>"
        )
    return "".join(rendered)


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
            display = f"{value:.4g} {unit}".strip()
        else:
            display = "Unavailable"
        rows.append(
            f"<dt>{_e(label)}</dt><dd><strong>{_e(display)}</strong><br>"
            f"<small class=wb-panel-sub>{_e(detail)}</small></dd>"
        )
    return (
        "<details class=op-details open><summary>Campaign KPIs</summary><dl class=kpis>"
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
) -> tuple[str, str]:
    """Return (lineage_panel_html, lineage_audit_html)."""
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
    if pending:
        highlighted.clear()
        claim = "Cyclic captured lineage; selection path unavailable"
        depth.update(dict.fromkeys(pending, 0))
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
            "viewBox": "0 0 740 640" if has_unscored else "0 0 740 590",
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
                "stroke-width": "2" if active else "1",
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
            "data-open-drawer": "1",
            "aria-label": description,
            "role": "button",
            "tabindex": "0",
        }
        for key, attr in (
            ("title", "data-detail-title"),
            ("meta", "data-detail-meta"),
            ("summary", "data-detail-summary"),
            ("metrics_json", "data-detail-metrics-json"),
            ("failing", "data-detail-failing"),
            ("params", "data-detail-params"),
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
                "r": "5.5" if identifier in highlighted else "3.5",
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
    audit_block = (
        f"<p class=wb-panel-sub>{_e(scope)}. All {len(rows)} captured candidates shown; "
        f"{len(known)} captured parent edges, {len(missing)} missing-parent references; "
        f"{omitted} truncated parent lists.</p>"
        "<p class=wb-panel-sub>Arrows: explicit parent → child only. Older generations fade; "
        "highlighted ancestry stays visible.</p>"
        + (
            "<details class=op-details><summary>Missing parents (not invented)</summary>"
            f"<ul>{missing_list}</ul></details>"
            if missing
            else ""
        )
    )
    panel_html = (
        "<div class=wb-panel><div class=wb-panel-head>"
        f"<h2 class=wb-panel-title>Lineage &amp; evolution</h2>"
        f"<span class=wb-panel-sub data-lineage-claim>{_e(claim)}</span></div>"
        + (
            "<div class='wb-lineage-box lineage'>" + tostring(svg, encoding="unicode") + "</div>"
            if rows
            else (
                "<div class=wb-panel-body>"
                "<p class=wb-empty>No captured candidate lineage.</p></div>"
            )
        )
        + f"<div class=wb-chart-foot><span>{len(rows)} candidates · {len(known)} parent edges · "
        "click any node to trace ancestry and inspect diff</span>"
        "<button type=button class=op-button data-tone=quiet data-open-audit>Provenance</button>"
        "</div></div>"
    )
    return panel_html, audit_block


def _xml_lines(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _hill_climb_panel(
    run: PlotRun,
    metric: MetricDefinition,
    *,
    obs_details: dict[str, dict[str, str]] | None = None,
    crop_idle_tail: bool = False,
) -> tuple[str, str]:
    """Return (hill_climb_panel_html, hill_climb_audit_html)."""
    svg = Element(
        "svg",
        {
            "viewBox": "0 0 740 420",
            "role": "img",
            "aria-label": "Trial scores and best observed over elapsed time",
            "xmlns": "http://www.w3.org/2000/svg",
        },
    )
    group = SubElement(svg, "g", {"fill": "#627280"})
    _draw_time_chart(
        group, [run], metric, bounds=(82.0, 718.0, 18.0, 352.0), crop_idle_tail=crop_idle_tail
    )
    for dot in svg.iter("circle"):
        label = dot.findtext("title") or "Observation"
        eval_id = dot.attrib["data-evaluation"]
        dot.set("data-observation", eval_id)
        dot.set("data-open-drawer", "1")
        dot.set("tabindex", "0")
        dot.set("role", "button")
        dot.set("aria-label", _xml_lines(label))
        detail = (obs_details or {}).get(eval_id, {})
        for key, attr in (
            ("candidate", "data-detail-candidate"),
            ("title", "data-detail-title"),
            ("meta", "data-detail-meta"),
            ("summary", "data-detail-summary"),
            ("metrics_json", "data-detail-metrics-json"),
            ("failing", "data-detail-failing"),
            ("params", "data-detail-params"),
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
    audit_html = (
        "<p class=wb-panel-sub>Dots: chronological evaluation receipts. Steps: running best "
        "observed for this campaign only, not a confirmed winner or parent relationship.</p>"
        + (
            (
                "<p class=wb-panel-sub>Dotted line: recorded selection score "
                "at each selection event.</p>"
            )
            if run.selections
            else ""
        )
        + "<p class=wb-panel-sub>Last best held to capture time; "
        "idle tail is not a new observation.</p>"
        f"<p class=wb-panel-sub>{_e(baseline)}</p>"
        f"<p class=wb-panel-sub>{status}: {run.included}/{run.total} receipts captured; "
        f"{len(run.points)} plotted. Excluded: {run.ineligible} ineligible, "
        f"{run.nonmatching} other cohort/metric, {run.untimed} missing/invalid timing.</p>"
        f"<p class=wb-panel-sub>Origin: {_e(run.origin or 'unavailable')}; "
        f"captured {_e(run.captured_at)}; revision {run.revision}; "
        f"event {run.evidence_through}.</p>"
    )
    metric_hdr = (
        f"{metric.name} [{unit_clean}] · {metric.direction}"
        if unit_clean
        else f"{metric.name} · {metric.direction}"
    )
    panel_html = (
        "<div class=wb-panel><div class=wb-panel-head>"
        "<h2 class=wb-panel-title>Progress over time</h2>"
        f"<span class=wb-panel-sub>{_e(metric_hdr)}</span></div>"
        f"<div class='wb-chart-box score time-plot'>{chart}</div>"
        f"<div class=wb-chart-foot><span>{run.included}/{run.total} receipts · "
        "click any dot to inspect diff &amp; metrics</span>"
        "<button type=button class=op-button data-tone=quiet data-open-audit>Audit</button>"
        "</div></div>"
    )
    return panel_html, audit_html


def _render_brain_view(brain: JsonObject) -> str:
    if not brain:
        return (
            "<div class=wb-panel><div class=wb-panel-head>"
            "<h2 class=wb-panel-title>Research brain</h2>"
            "<span class=wb-panel-sub>No search checkpoints recorded yet</span></div>"
            "<div class=wb-panel-body><div class=wb-empty>"
            "This capture does not contain distilled scratchpad memory, evolved program history, "
            "or adaptive search telemetry yet. Enable scratchpad refresh, program evolution, or "
            "adaptive exploration in your campaign spec to populate this view."
            "</div></div></div>"
        )
    cards: list[str] = []

    # 1. Evolved program.md card
    prog = brain.get("program") if isinstance(brain.get("program"), dict) else None
    if prog and prog.get("history"):
        history = prog["history"]
        active_ver = prog.get("active_version")
        best_ver = prog.get("best_version")
        best_hr = prog.get("best_hit_rate")
        ver_btns = []
        default_entry = history[-1]
        for entry in history:
            ver = entry.get("version", 0)
            hr = entry.get("hit_rate")
            hr_txt = f"{hr * 100:.0f}% hit" if isinstance(hr, (int, float)) else "unrated"
            tags = []
            if ver == active_ver:
                tags.append("active")
            if ver == best_ver:
                tags.append("best")
            tag_suffix = f" · {'/'.join(tags)}" if tags else ""
            is_default = entry is default_entry
            ver_btns.append(
                f"<button type=button class=op-button data-prog-ver='{ver}' "
                f"aria-pressed='{'true' if is_default else 'false'}' "
                f"data-prog-rationale='{_e(entry.get('rationale', ''))}' "
                f"data-prog-content='{_e(entry.get('content', ''))}'>"
                f"v{ver} ({hr_txt}{tag_suffix})</button>"
            )
        best_hr_pct = f"{best_hr * 100:.1f}%" if isinstance(best_hr, (int, float)) else "—"
        cards.append(
            "<div class=wb-panel data-program-switcher><div class=wb-panel-head>"
            "<h2 class=wb-panel-title>Evolved program.md</h2>"
            f"<span class=wb-panel-sub>active v{_e(active_ver)} · best v{_e(best_ver)} "
            f"({best_hr_pct} hit rate)</span></div>"
            "<div class=wb-panel-body>"
            f"<div class=wb-prog-versions>{''.join(ver_btns)}</div>"
            f"<div class=wb-prog-meta data-prog-rationale>"
            f"{_e(default_entry.get('rationale', ''))}</div>"
            f"<pre class=op-log data-prog-content>{_e(default_entry.get('content', ''))}</pre>"
            "</div></div>"
        )

    # 2. Scratchpad card (insights, hypotheses, next directions)
    pad = brain.get("scratchpad") if isinstance(brain.get("scratchpad"), dict) else None
    if pad:
        pad_sections = []
        for key, heading, tone in (
            ("confirmed_insights", "Confirmed insights", "good"),
            ("working_hypotheses", "Working hypotheses", "active"),
            ("next_directions", "Next directions", "muted"),
        ):
            items = pad.get(key) or []
            if items:
                li_html = "".join(
                    f"<li class=wb-brain-item data-tone={tone}>{_e(item)}</li>" for item in items
                )
                pad_sections.append(
                    f"<div class=wb-section-kicker>{heading} ({len(items)})</div>"
                    f"<ul class=wb-brain-list>{li_html}</ul>"
                )
        if pad_sections:
            cards.append(
                "<div class=wb-panel><div class=wb-panel-head>"
                "<h2 class=wb-panel-title>Research scratchpad</h2>"
                f"<span class=wb-panel-sub>{brain.get('scratchpad_rounds', 0)} refresh rounds · "
                f"{brain.get('result_count', 0)} observations</span></div>"
                f"<div class=wb-panel-body>{''.join(pad_sections)}</div></div>"
            )

        # 3. Dead Ends, Killed Hypotheses & Roofline Pivots card
        kill_sections = []
        for key, heading, tone in (
            ("pivot_directives", "Roofline & architecture pivots", "active"),
            ("killed_hypotheses", "Killed hypotheses (Do Not Retry)", "danger"),
            ("dead_ends", "Confirmed dead ends", "danger"),
            ("prior_kb_notes", "Cross-run KB findings", "good"),
        ):
            items = pad.get(key) or []
            if items:
                li_html = "".join(
                    f"<li class=wb-brain-item data-tone={tone}>{_e(item)}</li>" for item in items
                )
                kill_sections.append(
                    f"<div class=wb-section-kicker>{heading} ({len(items)})</div>"
                    f"<ul class=wb-brain-list>{li_html}</ul>"
                )
        if kill_sections:
            cards.append(
                "<div class=wb-panel><div class=wb-panel-head>"
                "<h2 class=wb-panel-title>Dead ends, kills &amp; pivots</h2>"
                "<span class=wb-panel-sub>Negative memory &amp; guardrails</span></div>"
                f"<div class=wb-panel-body>{''.join(kill_sections)}</div></div>"
            )

    # 4. Operators & Adaptive Search card
    ops = brain.get("operators") or []
    adaptive = brain.get("adaptive") if isinstance(brain.get("adaptive"), dict) else None
    if ops or adaptive:
        tel_parts = []
        if adaptive:
            exp = adaptive.get("exploration_rate")
            stag = adaptive.get("stagnation_count", 0)
            vel = adaptive.get("velocity")
            exp_pct = f"{exp * 100:.0f}%" if isinstance(exp, (int, float)) else "—"
            vel_str = f"{vel:+.4g}" if isinstance(vel, (int, float)) else "—"
            tel_parts.append(
                "<div class=wb-kv-grid>"
                f"<div class=wb-kv><span>Exploration</span><strong>{exp_pct}</strong></div>"
                f"<div class=wb-kv><span>Stagnation</span><strong>{stag}</strong></div>"
                f"<div class=wb-kv><span>Velocity</span><strong>{vel_str}</strong></div></div>"
            )
        if ops:
            op_rows = []
            for op in ops:
                name = op.get("name", "unknown")
                hits = int(op.get("hits", 0))
                trials = max(1, int(op.get("trials", 1)))
                pct = round(100.0 * hits / trials)
                op_rows.append(
                    f"<div class=wb-op-row><code>{_e(name)}</code>"
                    f"<div class=op-meter><span style='width:{pct}%'></span></div>"
                    f"<span class=wb-panel-sub>{hits}/{trials} ({pct}%)</span></div>"
                )
            tel_parts.append(
                "<div class=wb-section-kicker>Operator hit rates (recent window)</div>"
                + "".join(op_rows)
            )
        cards.append(
            "<div class=wb-panel><div class=wb-panel-head>"
            "<h2 class=wb-panel-title>Search telemetry &amp; operators</h2>"
            "<span class=wb-panel-sub>Bandit &amp; adaptive control</span></div>"
            f"<div class=wb-panel-body>{''.join(tel_parts)}</div></div>"
        )

    left_cards = [c for i, c in enumerate(cards) if i != 1]
    right_cards = [c for i, c in enumerate(cards) if i == 1]
    if not right_cards:
        return f"<div class=wb-brain-grid>{''.join(cards)}</div>"
    return (
        "<div class=wb-brain-grid>"
        f"<div class=wb-brain-col>{''.join(left_cards)}</div>"
        f"<div class=wb-brain-col>{''.join(right_cards)}</div>"
        "</div>"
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
    """Render the unified 4-view Overprint research workbench."""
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
            f"<a href='https://github.com/{owner}/{repo}' "
            f"target=_blank rel='noopener noreferrer' aria-label='Project repository on GitHub'>"
            f"Project ↗ {_e(owner)}/{_e(repo)}</a>"
        )
    runs = project_hill_climb(snapshots, comparison_digest=comparison_digest, metric=metric)
    _validate_labels(labels, len(runs))
    overview_runs, trials_runs, lineage_runs, brain_runs, audit_runs = [], [], [], [], []
    all_workers: set[str] = set()
    total_trials = 0
    has_brain_any = False
    primary_state = "recorded"
    unit_clean = _fmt_unit(metric.unit)

    for index, (snapshot, run) in enumerate(zip(snapshots, runs, strict=True)):
        label = labels[index] if labels is not None else str(snapshot["campaign_id"])
        research = snapshot["research"]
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
        attempts, attempt_scope = _page(research, "attempts")
        workers = {row["worker_id"] for row in attempts if row.get("worker_id")}
        all_workers.update(workers)
        cand_rows, _ = _page(research, "candidates")
        cand_by_id = {row["id"]: row for row in cand_rows if isinstance(row.get("id"), str)}
        trials, trial_scope = _page(research, "trials")
        total_trials += len(trials)

        first_seq: dict[str, int] = {}
        trial_ordinal: dict[str, int] = {}
        obs_by_eval: dict[str, JsonObject] = {}
        latest_obs_by_cand: dict[str, JsonObject] = {}
        point_by_cand: dict[str, Any] = {}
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
            point_by_cand[point.candidate_id] = point

        reference_score = (
            run.baseline.value
            if run.baseline is not None
            else (run.points[0].value if run.points else None)
        )
        reference_kind = "baseline" if run.baseline is not None else "first"
        reference_cid = (
            run.baseline.candidate_id
            if run.baseline is not None
            else (run.points[0].candidate_id if run.points else None)
        )

        # Build rich detail map per candidate
        detail_map: dict[str, dict[str, str]] = {}
        for cid, crow in cand_by_id.items():
            obs = latest_obs_by_cand.get(cid) or {}
            odata = obs.get("data") or {}
            score_val = candidates.get(cid)
            parents = [p for p in crow.get("parent_ids") or [] if isinstance(p, str)]
            meta_parts = []
            if cid in trial_ordinal:
                meta_parts.append(f"trial #{trial_ordinal[cid]}")
            if isinstance(crow.get("operator"), str):
                meta_parts.append(f"op {crow['operator']}")
            meta_parts.append(
                "root"
                if not parents
                else f"{len(parents)} {'parent' if len(parents) == 1 else 'parents'}"
            )
            if isinstance(odata.get("elapsed_seconds"), (int, float)):
                meta_parts.append(f"exec {odata['elapsed_seconds']:.2f}s")
            if cid in selected:
                meta_parts.append("selected")
            _, full_delta, _ = (
                _delta_parts(score_val, reference_score, metric.direction)
                if score_val is not None
                else ("", "", "neutral")
            )
            unit_suffix = f" {unit_clean}" if unit_clean else ""
            score_str = (
                f"{metric.name}={score_val:.6g}{unit_suffix}"
                if score_val is not None
                else "unscored"
            )
            title_parts = [cid, score_str]
            if full_delta and full_delta != "base":
                title_parts.append(f"{full_delta} vs {reference_kind}")
            metrics_dict: dict[str, float] = {}
            if score_val is not None and math.isfinite(score_val):
                metrics_dict[metric.name] = score_val
            if isinstance(odata.get("metrics"), dict):
                for mk, mv in odata["metrics"].items():
                    if (
                        isinstance(mv, (int, float))
                        and not isinstance(mv, bool)
                        and math.isfinite(mv)
                    ):
                        metrics_dict[str(mk)] = float(mv)
            params_str = ""
            if isinstance(crow.get("params"), dict) and crow["params"]:
                params_str = "Params: " + ", ".join(
                    f"{k}={v}" for k, v in list(crow["params"].items())[:12]
                )
            failing_list = odata.get("failing_tests") or []
            failing_str = (
                ", ".join(str(x) for x in failing_list[:8])
                if isinstance(failing_list, list)
                else ""
            )
            detail_map[cid] = {
                "candidate": cid,
                "title": " · ".join(title_parts),
                "meta": " · ".join(meta_parts),
                "summary": str(odata.get("summary") or ""),
                "metrics_json": json.dumps(metrics_dict),
                "failing": failing_str,
                "params": params_str,
                "diff": str(crow.get("diff_preview") or "").strip(),
                "operator": str(crow.get("operator") or ""),
                "status": str(odata.get("status") or crow.get("state") or "ok"),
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
            obs_details[point.evaluation_id] = base_detail

        campaign_state = str(snapshot.get("campaign_state") or "recorded")
        if index == 0:
            primary_state = campaign_state
        winner_cid = next(iter(selected), ordered[0][0] if ordered else "")
        winner_score = candidates.get(winner_cid) if winner_cid else None
        winner_detail = detail_map.get(winner_cid, {})
        best_pct, best_full_delta, best_tone = (
            _delta_parts(winner_score, reference_score, metric.direction)
            if winner_score is not None
            else ("", "", "neutral")
        )
        meter = snapshot.get("meter")
        max_trials = (
            int(meter["max_trials"]) if meter and meter.get("max_trials") else max(1, run.total)
        )
        progress_pct = min(100, round(100.0 * run.included / max(1, max_trials)))
        run_span_hours = max((point.hours for point in run.points), default=0.0)
        kpi_data = snapshot.get("kpis") or {}
        ttft = (kpi_data.get("time_to_first_trial") or {}).get("value")
        tph = (kpi_data.get("trials_per_hour") or {}).get("value")
        ttft_str = f"{ttft:.3g}s" if isinstance(ttft, (int, float)) else "—"
        dur_str = format_duration_hours(run_span_hours) if run_span_hours > 0 else "—"
        tph_str = f"{tph:.3g}/h" if isinstance(tph, (int, float)) and tph > 0 else ""

        # --- OVERVIEW VIEW ---
        hill_panel_html, hill_audit_html = _hill_climb_panel(
            run,
            metric,
            obs_details=obs_details,
            crop_idle_tail=(campaign_state == "completed"),
        )
        # Hero 4 cards
        best_val_txt = f"{winner_score:.6g}" if winner_score is not None else "—"
        delta_pill_html = (
            f"<span class=wb-delta data-tone={best_tone} "
            f"title='{_e(best_full_delta)} vs {_e(reference_kind)}'>"
            f"{_e(best_pct)}</span>"
            if best_pct and best_pct != "base"
            else ""
        )
        winner_diff_btn = (
            f"<button type=button class=op-button data-tone=primary "
            f"data-select-candidate='{_e(winner_cid)}' "
            f"data-detail-title='{_e(winner_detail.get('title', winner_cid))}' "
            f"data-detail-meta='{_e(winner_detail.get('meta', ''))}' "
            f"data-detail-summary='{_e(winner_detail.get('summary', ''))}' "
            f"data-detail-metrics-json='{_e(winner_detail.get('metrics_json', '{}'))}' "
            f"data-detail-failing='{_e(winner_detail.get('failing', ''))}' "
            f"data-detail-params='{_e(winner_detail.get('params', ''))}' "
            f"data-detail-diff='{_e(winner_detail.get('diff', ''))}'>"
            "Inspect diff →</button>"
            if winner_cid
            else ""
        )
        win_sum = winner_detail.get("summary") or _short_candidate(winner_cid) or "No candidate"
        hero_html = (
            "<div class=wb-hero-grid>"
            "<div class=wb-hero-card data-accent=true>"
            f"<div class=wb-hero-head><span class=wb-hero-label>Best {_e(metric.name)}</span>"
            f"{delta_pill_html}</div>"
            f"<div class='wb-hero-value is-accent'>{_e(best_val_txt)}</div>"
            f"<div class=wb-hero-sub>"
            f"{_e(_short_candidate(winner_cid) if winner_cid else 'none')} · "
            f"{_e(claim)}</div></div>"
            "<div class=wb-hero-card>"
            "<div class=wb-hero-head><span class=wb-hero-label>Progress</span>"
            f"<span class=wb-panel-sub>{progress_pct}%</span></div>"
            f"<div class=wb-hero-value>{run.included}/{max_trials}</div>"
            f"<div class=op-meter><span style='width:{progress_pct}%'></span></div>"
            f"<div class=wb-hero-sub>Span {dur_str} · TTFT {ttft_str}"
            + (f" · {tph_str}" if tph_str else "")
            + "</div></div>"
            "<div class=wb-hero-card>"
            "<div class=wb-hero-head><span class=wb-hero-label>Run health</span>"
            f"<span class=wb-status-pill "
            f"data-tone={'good' if campaign_state == 'completed' else 'active'}>"
            f"{_e(campaign_state)}</span></div>"
            f"<div class=wb-hero-value>{len(ordered)}/{len(cand_rows)}</div>"
            f"<div class=wb-hero-sub>Scored candidates · {len(workers) or 0} "
            f"{'worker' if len(workers) == 1 else 'workers'} · rev {run.revision}</div></div>"
            "<div class=wb-hero-card>"
            "<div class=wb-hero-head><span class=wb-hero-label>Selected candidate</span>"
            f"<span class=wb-panel-sub>"
            f"{_e(winner_detail.get('operator') or 'recorded')}</span></div>"
            f"<div class=wb-winner-summary>{_e(win_sum)}</div>"
            f"<div class=wb-winner-foot><code class=wb-panel-sub>"
            f"{_e(_short_candidate(winner_cid) if winner_cid else '—')}</code>"
            f"{winner_diff_btn}</div></div></div>"
        )

        # Inline winning diff panel right below Hill Climb
        winner_diff_text = winner_detail.get("diff", "")
        if winner_diff_text:
            winner_code_panel = (
                "<div class=wb-panel><div class=wb-panel-head>"
                f"<h2 class=wb-panel-title>Winning diff · {_e(_short_candidate(winner_cid))}</h2>"
                f"{winner_diff_btn}</div>"
                f"<div class=wb-panel-body><pre class=wb-diff>"
                f"{_render_diff_html(winner_diff_text, max_lines=26)}</pre></div></div>"
            )
        else:
            params_or_note = (
                winner_detail.get("params")
                or winner_detail.get("summary")
                or ("No code diff recorded for the current selection (parameter or synthetic run).")
            )
            winner_code_panel = (
                "<div class=wb-panel><div class=wb-panel-head>"
                f"<h2 class=wb-panel-title>Selected candidate · "
                f"{_e(_short_candidate(winner_cid) if winner_cid else 'none')}</h2>"
                f"{winner_diff_btn}</div>"
                f"<div class=wb-panel-body><p class=wb-panel-sub>{_e(params_or_note)}</p>"
                "</div></div>"
            )

        # Ranked trials list with horizontal score tracks
        score_vals = [v for _, v in ordered if math.isfinite(v)]
        bar_scale = max((abs(v) for v in score_vals), default=1.0) or 1.0
        norm_scores = [v / bar_scale for v in score_vals]
        min_s = min(norm_scores, default=0.0)
        max_s = max(norm_scores, default=1.0)
        span_s = max_s - min_s
        rank_rows_html = []
        for rank, (cid, val) in enumerate(ordered, 1):
            short_name = _short_candidate(cid)
            d_pct, d_full, d_tone = _delta_parts(val, reference_score, metric.direction)
            det = detail_map.get(cid, {})
            is_sel = cid in selected
            if is_sel:
                badge = "★"
            elif cid == "baseline":
                badge = "B"
            elif cid in trial_ordinal:
                badge = f"T{trial_ordinal[cid]}"
            else:
                badge = f"{rank:02d}"
            if span_s > 1e-12 and math.isfinite(val):
                nv = val / bar_scale
                frac = (
                    (max_s - nv) / span_s
                    if metric.direction == "minimize"
                    else (nv - min_s) / span_s
                )
                bar_w = max(8, min(100, round(frac * 100))) if math.isfinite(frac) else 100
            else:
                bar_w = 100
            pt = point_by_cand.get(cid)
            dur_lbl = format_duration_hours(pt.hours) if pt is not None else ""
            row_status = det.get("status", "ok")
            op_pill = (
                f"<span class=wb-rank-op>{_e(det['operator'])}</span>"
                if det.get("operator")
                else ""
            )
            delta_span = (
                f"<span class=wb-delta data-tone={d_tone}>{_e(d_pct)}</span>" if d_pct else ""
            )
            rank_rows_html.append(
                f"<li class='wb-rank-row{' is-selected' if is_sel else ''}' "
                f"role=button tabindex=0 data-row-status='{_e(row_status)}' "
                f"data-select-candidate='{_e(cid)}' "
                f"data-detail-title='{_e(det.get('title', cid))}' "
                f"data-detail-meta='{_e(det.get('meta', ''))}' "
                f"data-detail-summary='{_e(det.get('summary', ''))}' "
                f"data-detail-metrics-json='{_e(det.get('metrics_json', '{}'))}' "
                f"data-detail-failing='{_e(det.get('failing', ''))}' "
                f"data-detail-params='{_e(det.get('params', ''))}' "
                f"data-detail-diff='{_e(det.get('diff', ''))}'>"
                f"<span class='wb-rank-badge{' is-winner' if is_sel else ''}'>{_e(badge)}</span>"
                "<div class=wb-rank-main>"
                f"<div class=wb-rank-top><span class=wb-rank-id title='{_e(cid)}'>"
                f"{_e(short_name)}</span>{op_pill}{delta_span}</div>"
                + (
                    f"<div class=wb-rank-summary title='{_e(det['summary'])}'>"
                    f"{_e(det['summary'])}</div>"
                    if det.get("summary")
                    else ""
                )
                + f"<div class=wb-rank-bar><span style='width:{bar_w}%'></span></div></div>"
                "<div class=wb-rank-right>"
                f"<span class='leader-score number'>{val:.6g}</span>"
                + (f"<span class=wb-rank-dur>{_e(dur_lbl)}</span>" if dur_lbl else "")
                + "</div></li>"
            )
        ok_count = sum(
            1 for cid, _ in ordered if detail_map.get(cid, {}).get("status", "ok") == "ok"
        )
        fail_count = len(ordered) - ok_count
        ranked_panel = (
            "<div class=wb-panel><div class=wb-panel-head>"
            "<h2 class=wb-panel-title>Leaderboard</h2>"
            "<div class=wb-filter-row data-filter-group>"
            f"<button type=button class=wb-filter-btn data-filter=all "
            f"aria-pressed=true>All ({len(ordered)})</button>"
            f"<button type=button class=wb-filter-btn data-filter=top "
            "aria-pressed=false>Top 5</button>"
            f"<button type=button class=wb-filter-btn data-filter=ok "
            f"aria-pressed=false>Passed ({ok_count})</button>"
            + (
                f"<button type=button class=wb-filter-btn data-filter=fail "
                f"aria-pressed=false>Other ({fail_count})</button>"
                if fail_count
                else ""
            )
            + "</div></div><div class='wb-panel-body no-pad'>"
            + (
                f"<ol class=wb-rank-list>{''.join(rank_rows_html)}</ol>"
                if rank_rows_html
                else (
                    "<div class=wb-panel-body><p class=wb-empty>No eligible timed scores.</p></div>"
                )
            )
            + "</div></div>"
        )
        overview_runs.append(
            f"<div class=wb-view data-run='{index}'"
            + (" hidden>" if index else ">")
            + hero_html
            + "<div class=wb-overview-grid><div class=wb-col-stack>"
            + hill_panel_html
            + winner_code_panel
            + "</div>"
            + ranked_panel
            + "</div></div>"
        )

        # --- TRIALS & DIFFS VIEW ---
        compare_opts_a = []
        compare_opts_b = []
        default_a = reference_cid or (ordered[-1][0] if ordered else "")
        default_b = winner_cid or (ordered[0][0] if ordered else "")
        for cid, val in ordered:
            det = detail_map.get(cid, {})
            opt_lbl = f"{_short_candidate(cid)} ({val:.5g})"
            attrs = (
                f"value='{_e(cid)}' data-metrics-json='{_e(det.get('metrics_json', '{}'))}' "
                f"data-diff='{_e(det.get('diff', ''))}'"
            )
            compare_opts_a.append(
                f"<option {attrs}{' selected' if cid == default_a else ''}>{_e(opt_lbl)}</option>"
            )
            compare_opts_b.append(
                f"<option {attrs}{' selected' if cid == default_b else ''}>{_e(opt_lbl)}</option>"
            )
        compare_panel = (
            "<div class=wb-panel data-compare-root><div class=wb-panel-head>"
            "<h2 class=wb-panel-title>Side-by-side compare</h2>"
            "<div class=wb-compare-controls>"
            f"<label>Baseline / A "
            f"<select data-compare-a>{''.join(compare_opts_a)}</select></label>"
            f"<label>Candidate / B "
            f"<select data-compare-b>{''.join(compare_opts_b)}</select></label>"
            "</div></div><div class=wb-panel-body><div class=wb-compare-grid>"
            "<div class=op-scroll><table class=op-table><thead><tr>"
            "<th class=op-key>Metric</th><th class=op-number>A</th>"
            "<th class=op-number>B</th><th class=op-number>Delta</th>"
            "</tr></thead><tbody data-compare-metrics></tbody></table></div>"
            "<div><div class=wb-section-kicker data-compare-diff-label>Unified diff</div>"
            "<pre class=wb-diff data-compare-diff></pre></div></div></div></div>"
            if ordered
            else ""
        )
        table_rows = []
        for rank, (cid, val) in enumerate(ordered, 1):
            det = detail_map.get(cid, {})
            d_pct, _, d_tone = _delta_parts(val, reference_score, metric.direction)
            pt = point_by_cand.get(cid)
            dur_lbl = format_duration_hours(pt.hours) if pt is not None else "—"
            table_rows.append(
                f"<tr role=button tabindex=0 data-select-candidate='{_e(cid)}' "
                f"data-detail-title='{_e(det.get('title', cid))}' "
                f"data-detail-meta='{_e(det.get('meta', ''))}' "
                f"data-detail-summary='{_e(det.get('summary', ''))}' "
                f"data-detail-metrics-json='{_e(det.get('metrics_json', '{}'))}' "
                f"data-detail-failing='{_e(det.get('failing', ''))}' "
                f"data-detail-params='{_e(det.get('params', ''))}' "
                f"data-detail-diff='{_e(det.get('diff', ''))}'>"
                f"<td class=op-number>{rank:02d}</td>"
                f"<td class=op-key title='{_e(cid)}'><code>{_e(_short_candidate(cid))}</code></td>"
                f"<td class=op-number><strong>{val:.6g}</strong></td>"
                f"<td class=op-number><span class=wb-delta "
                f"data-tone={d_tone}>{_e(d_pct or '—')}</span></td>"
                f"<td>{_e(det.get('operator') or '—')}</td>"
                f"<td class=op-number>{_e(dur_lbl)}</td>"
                f"<td class=wb-cell-summary>{_e(det.get('summary') or '—')}</td>"
                "<td><button type=button class=op-button data-tone=quiet>Inspect</button></td></tr>"
            )
        trials_table_panel = (
            "<div class=wb-panel><div class=wb-panel-head>"
            "<h2 class=wb-panel-title>All evaluated candidates</h2>"
            f"<span class=wb-panel-sub>{len(ordered)} scored · "
            f"{len(trials)} captured trials</span></div>"
            "<div class='wb-panel-body no-pad'><div class=op-scroll>"
            "<table class='op-table wb-trials-table'><thead><tr>"
            "<th class=op-number>#</th><th class=op-key>Candidate</th>"
            f"<th class=op-number>{_e(metric.name)}</th><th class=op-number>Delta</th>"
            "<th>Operator</th><th class=op-number>Time</th><th>Summary</th><th></th>"
            f"</tr></thead><tbody>{''.join(table_rows)}</tbody></table></div></div></div>"
        )
        trials_runs.append(
            f"<div class=wb-view data-run='{index}'"
            + (" hidden>" if index else ">")
            + compare_panel
            + trials_table_panel
            + "</div>"
        )

        # --- LINEAGE VIEW ---
        lineage_panel_html, lineage_audit_html = _lineage(
            research,
            metric,
            index,
            candidates,
            selected,
            claim,
            first_seq=first_seq,
            detail_map=detail_map,
        )
        lineage_runs.append(
            f"<div class=wb-view data-run='{index}'"
            + (" hidden>" if index else ">")
            + lineage_panel_html
            + "</div>"
        )

        # --- BRAIN VIEW ---
        brain = research.get("brain") if isinstance(research.get("brain"), dict) else {}
        if brain:
            has_brain_any = True
        brain_runs.append(
            f"<div class=wb-view data-run='{index}'"
            + (" hidden>" if index else ">")
            + _render_brain_view(brain)
            + "</div>"
        )

        # --- AUDIT & PROVENANCE DRAWER CONTENT ---
        budget = "".join(
            f"<tr><td>{_e(item.get('dimension', 'unknown'))}</td>"
            f"<td class=op-number>{_e(item.get('consumed', 'unknown'))}</td>"
            f"<td class=op-number>{_e(item.get('reserved', 'unknown'))}</td>"
            f"<td class=op-number>{_e(item.get('uncertain', 'unknown'))}</td></tr>"
            for item in snapshot.get("budget", [])
        )
        selection_html = ""
        if selection:
            selection_html = (
                f"<p class=wb-panel-sub>Selected trial <code>{_e(selection['trial_id'])}</code> · "
                f"score {_e(selection.get('score'))} · "
                f"replicates {_e(selection.get('replicates'))} · "
                f"recorded {_e(selection.get('recorded_at'))}</p>"
            )
        cost_label = "Measured cost"
        coverage = ""
        if meter and meter.get("total_cost") is None:
            missing_p = ", ".join(meter.get("missing_prices", []))
            reason = f"missing {_e(missing_p)}" if missing_p else "price coverage was not recorded"
            cost_label = "Known cost subtotal" if missing_p else "Recorded cost"
            coverage = f"Total cost: Unavailable ({reason}). "
        accounting = (
            f"<p class=wb-panel-sub>{cost_label}: {_e(meter['measured_cost'])}. {coverage}"
            f"Additional active estimate: {_e(meter['pending_estimate'])}. "
            f"Trials: {_e(meter['trials'])}/{_e(meter['max_trials'])}.</p>"
            if meter
            else "<h3>Budget ledger</h3><table class=op-table><thead><tr><th>Unit</th>"
            "<th class=op-number>Used</th><th class=op-number>Held</th>"
            f"<th class=op-number>Uncertain</th></tr></thead><tbody>{budget}</tbody></table>"
            + ("<p class=wb-panel-sub>No captured budget ledger.</p>" if not budget else "")
        )
        cost_unit = (
            f" (costs in {_e(meter.get('cost_unit', 'campaign currency'))})" if meter else ""
        )
        trial_rows_html = "".join(
            f"<tr><td><code>{_e(row.get('id', 'unknown'))}</code></td>"
            f"<td>{_e(row.get('execution_outcome', 'unknown'))}</td>"
            f"<td>{_e(row.get('evaluation_status', 'unknown'))}</td></tr>"
            for row in trials
        )
        proposal_details = ""
        if "proposals" in research:
            proposals, proposal_scope = _page(research, "proposals")
            proposal_rows = "".join(
                f"<li><code>{_e(row.get('id', 'unknown'))}</code> · "
                f"{_e(row.get('state', 'unknown'))}</li>"
                for row in proposals
            )
            proposal_details = (
                f"<div class=wb-section-kicker>Proposal actions</div>"
                f"<small class=wb-panel-sub>{_e(proposal_scope)}; "
                f"states only, timestamps unavailable.</small><ul>{proposal_rows}</ul>"
            )
        audit_runs.append(
            f"<div data-run='{index}'"
            + (" hidden>" if index else ">")
            + f"<div class=op-notice>Captured report only. No live concurrency inferred. "
            "Observed extrema are not confirmed or official wins.</div>"
            f"<div class=wb-section-kicker>Campaign · {_e(label)}</div>"
            f"<p class=wb-panel-sub>Campaign ID: <code>{_e(run.campaign_id)}</code> · "
            f"State: {_e(campaign_state)} · {_e(claim)}</p>"
            f"<p class=wb-panel-sub>Captured workers: "
            f"{len(workers) if workers else 'unavailable'} distinct historical IDs; "
            "not live concurrency.</p>"
            f"{_campaign_kpis(snapshot)}"
            f"<details class=op-details><summary>Budget &amp; capture details{cost_unit}</summary>"
            f"<small class=wb-panel-sub>Attempts: {_e(attempt_scope)}</small>"
            f"{accounting}{selection_html}</details>"
            "<details class=op-details><summary>Hill-climb &amp; lineage provenance</summary>"
            f"{hill_audit_html}{lineage_audit_html}</details>"
            "<details class=op-details><summary>Comparison identity</summary>"
            f"<code>{_e(comparison_digest)}</code></details>"
            "<details class=op-details><summary>All captured trials</summary>"
            f"<small class=wb-panel-sub>{_e(trial_scope)}</small>"
            "<div class=op-scroll><table class=op-table><thead><tr>"
            "<th>Trial</th><th>Execution</th><th>Evaluation</th></tr></thead>"
            f"<tbody>{trial_rows_html}</tbody></table></div>{proposal_details}</details></div>"
        )

    script_hash = csp_hash(_SCRIPT)
    selectors = "".join(
        f"<option value='{i}'>{_e(labels[i] if labels else runs[i].campaign_id)}</option>"
        for i in range(len(runs))
    )
    brain_badge = "<span class=wb-tab-count>●</span>" if has_brain_any else ""
    body_open = (
        '<body class="op overprint-pop wb-embedded" data-density="compact">'
        if embedded
        else overprint.BODY
    )
    return (
        "<!doctype html><html lang=en><head><meta charset=utf-8>"
        "<meta name=viewport content='width=device-width,initial-scale=1'>"
        f"<meta http-equiv=Content-Security-Policy content=\"default-src 'none'; "
        f"style-src 'unsafe-inline'; font-src data:; img-src data:; "
        f"script-src 'sha256-{script_hash}'; "
        "base-uri 'none'; form-action 'none'\">"
        f"<title>{_e(title)}</title><style>{_STYLE}</style></head>{body_open}"
        "<header class='op-shell-bar wb-header'>"
        "<div class=wb-brand>"
        f"<h1>{_e(title)}</h1>"
        f"<span class=wb-status-pill "
        f"data-tone={'good' if primary_state == 'completed' else 'active'}>"
        f"{_e(primary_state)}</span>"
        "<span class=wb-repo-links>"
        "<a href='https://github.com/vincentkoc/autoresearch-swarm' "
        "target=_blank rel='noopener noreferrer'>autoresearch-swarm ↗</a>"
        + project_link
        + "</span></div>"
        "<div class='op-tablist wb-nav-tabs' role=tablist aria-label='Workbench views'>"
        "<button id=tab-overview class=op-tab role=tab data-tab=overview aria-selected=true "
        "aria-controls=panel-overview>Overview</button>"
        "<button id=tab-trials class=op-tab role=tab data-tab=trials aria-selected=false "
        f"aria-controls=panel-trials tabindex=-1>Trials &amp; diffs "
        f"<span class=wb-tab-count>{total_trials}</span></button>"
        "<button id=tab-lineage class=op-tab role=tab data-tab=lineage aria-selected=false "
        "aria-controls=panel-lineage tabindex=-1>Lineage</button>"
        "<button id=tab-brain class=op-tab role=tab data-tab=brain aria-selected=false "
        f"aria-controls=panel-brain tabindex=-1>Brain {brain_badge}</button></div>"
        "<div class=wb-header-actions>"
        + (
            f"<select data-run-selector class=op-input aria-label='Campaign'>{selectors}</select>"
            if len(runs) > 1
            else ""
        )
        + overprint.THEME_CONTROL
        + "<button type=button class=op-button data-tone=quiet data-open-audit>Audit</button>"
        "</div></header>"
        "<main class=wb-main>"
        "<section data-panel=overview id=panel-overview role=tabpanel aria-labelledby=tab-overview>"
        + "".join(overview_runs)
        + "</section>"
        "<section data-panel=trials id=panel-trials role=tabpanel "
        "aria-labelledby=tab-trials hidden>" + "".join(trials_runs) + "</section>"
        "<section data-panel=lineage id=panel-lineage role=tabpanel "
        "aria-labelledby=tab-lineage hidden>" + "".join(lineage_runs) + "</section>"
        "<section data-panel=brain id=panel-brain role=tabpanel aria-labelledby=tab-brain hidden>"
        + "".join(brain_runs)
        + "</section>"
        "<div class='op-sr-only graph-selection' aria-live=polite>"
        "Select a candidate to inspect its diff and observed score.</div>"
        "</main>"
        "<nav class='op-dock wb-dock' aria-label='Views'>"
        "<button type=button data-dock-tab=overview aria-current=page>Overview</button>"
        f"<button type=button data-dock-tab=trials>Trials ({total_trials})</button>"
        "<button type=button data-dock-tab=lineage>Lineage</button>"
        "<button type=button data-dock-tab=brain>Brain</button>"
        "</nav>"
        "<dialog class='op-dialog op-drawer wb-drawer' id=candidate-drawer>"
        "<div class=wb-drawer-head><h2 data-drawer-title>Candidate</h2>"
        "<button type=button class=op-button data-tone=quiet data-close-dialog>Close</button></div>"
        "<div class=wb-drawer-body>"
        "<div class=wb-chip-row data-drawer-chips></div>"
        "<div class=wb-kv-grid data-drawer-kvs hidden></div>"
        "<p data-drawer-summary hidden></p>"
        "<div class=op-notice data-status=error data-drawer-failing hidden></div>"
        "<pre class=op-log data-drawer-params hidden></pre>"
        "<div class=wb-section-kicker>Unified diff</div>"
        "<pre class='wb-diff is-drawer' data-drawer-diff></pre>"
        "</div></dialog>"
        "<dialog class='op-dialog op-drawer wb-drawer' id=audit-drawer>"
        "<div class=wb-drawer-head><h2>Audit &amp; provenance</h2>"
        "<button type=button class=op-button data-tone=quiet data-close-dialog>Close</button></div>"
        "<div class=wb-drawer-body>" + "".join(audit_runs) + "</div></dialog>"
        f"<script>{_SCRIPT}</script></body></html>\n"
    )
