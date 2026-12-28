"""Overprint Press research workbench (offline HTML report + embedded live canvas)."""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from html import escape
from typing import Any
from xml.etree.ElementTree import Element, SubElement, tostring

from research_swarm.swarm.kpis import KPI_LABELS
from research_swarm.swarm.names import (
    candidate_aliases,
    display_candidate_id,
    is_three_word_id,
    legacy_hex_prefix,
)
from research_swarm.swarm.records import JsonObject, MetricDefinition
from research_swarm.swarm.report import overprint
from research_swarm.swarm.report.logos import (
    collect_llm_summary,
    js_logo_helpers,
    render_llm_marks_html,
    render_resolved_marks_html,
    resolve_llm_brands,
)
from research_swarm.swarm.report.panel_layout import csp_hash
from research_swarm.swarm.report.plot import (
    MAX_OBSERVATIONS,
    PlotRun,
    _validate_labels,
    build_time_plot,
    cohort_selection,
    format_clock,
    format_number,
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

  function make(tag, className, text) {
    const el = document.createElement(tag);
    if (className) el.className = className;
    if (text !== undefined) el.textContent = text;
    return el;
  }
  function inkSquare(ink) {
    const square = make('i', 'wb-ink');
    square.dataset.ink = ink || 'none';
    return square;
  }
  // provider:model for `operator@provider:model`; the full name stays in the tooltip.
  function opLabel(op) {
    const at = String(op || '').indexOf('@');
    const spec = at >= 0 ? op.slice(at + 1).trim() : '';
    return spec || op;
  }
  const pendingCopies = new Map();
  let copySeq = 0;
  function flashCopied(btn, ok) {
    if (!btn) return;
    const label = btn.querySelector('[data-copy-label]');
    const orig = btn.dataset.origLabel || (label ? label.textContent : btn.textContent);
    btn.dataset.origLabel = orig;
    if (ok) {
      btn.dataset.copied = 'true';
      if (label) label.textContent = 'Copied';
      else btn.textContent = 'Copied';
    } else if (label) {
      label.textContent = 'Failed';
    }
    clearTimeout(btn._copyTimer);
    btn._copyTimer = setTimeout(() => {
      delete btn.dataset.copied;
      if (label) label.textContent = orig;
      else btn.textContent = orig;
    }, 1400);
  }
  function fallbackCopy(text) {
    const ta = document.createElement('textarea');
    const focused = document.activeElement;
    try {
      ta.value = text;
      ta.setAttribute('readonly', '');
      ta.style.position = 'fixed';
      ta.style.opacity = '0';
      (document.querySelector('dialog[open]') || document.body).append(ta);
      ta.select();
      return Boolean(document.execCommand('copy'));
    } catch {
      return false;
    } finally {
      ta.remove();
      if (focused instanceof HTMLElement) focused.focus({preventScroll: true});
    }
  }
  function copyText(text, btn) {
    const value = String(text ?? '');
    if (!value) return;
    if (parent !== window) {
      const id = ++copySeq;
      pendingCopies.set(id, {btn, text: value});
      parent.postMessage({type: 'swarm-copy', id, text: value}, '*');
      setTimeout(() => {
        const entry = pendingCopies.get(id);
        if (!entry) return;
        pendingCopies.delete(id);
        flashCopied(entry.btn, fallbackCopy(entry.text));
      }, 600);
      return;
    }
    const clip = navigator.clipboard;
    if (clip && typeof clip.writeText === 'function') {
      clip.writeText(value).then(
        () => flashCopied(btn, true),
        () => flashCopied(btn, fallbackCopy(value)),
      );
    } else {
      flashCopied(btn, fallbackCopy(value));
    }
  }
  function appendInlineMd(parentEl, line) {
    const re = /(`[^`]+`|\*\*[^*]+\*\*)/g;
    let last = 0;
    let m;
    while ((m = re.exec(line)) !== null) {
      if (m.index > last) parentEl.append(document.createTextNode(line.slice(last, m.index)));
      const tok = m[0];
      if (tok.startsWith('`')) parentEl.append(make('code', '', tok.slice(1, -1)));
      else parentEl.append(make('strong', '', tok.slice(2, -2)));
      last = m.index + tok.length;
    }
    if (last < line.length) parentEl.append(document.createTextNode(line.slice(last)));
  }
  function renderMarkdownInto(container, text) {
    container.replaceChildren();
    const lines = String(text || '').replace(/\r\n?/g, '\n').split('\n');
    let i = 0;
    while (i < lines.length) {
      const raw = lines[i];
      const trimmed = raw.trim();
      if (!trimmed) { i++; continue; }
      if (trimmed.startsWith('```')) {
        const codeLines = [];
        i++;
        while (i < lines.length && !lines[i].trim().startsWith('```')) {
          codeLines.push(lines[i++]);
        }
        if (i < lines.length) i++;
        const pre = make('pre');
        pre.append(make('code', '', codeLines.join('\n')));
        container.append(pre);
        continue;
      }
      const hm = /^(#{1,3})\s+(.*)$/.exec(trimmed);
      if (hm) {
        const h = make('h' + hm[1].length);
        appendInlineMd(h, hm[2]);
        container.append(h);
        i++;
        continue;
      }
      if (/^[-*]\s+/.test(trimmed)) {
        const ul = make('ul');
        while (i < lines.length && /^[-*]\s+/.test(lines[i].trim())) {
          const li = make('li');
          appendInlineMd(li, lines[i].trim().replace(/^[-*]\s+/, ''));
          ul.append(li);
          i++;
        }
        container.append(ul);
        continue;
      }
      if (/^\d+\.\s+/.test(trimmed)) {
        const ol = make('ol');
        while (i < lines.length && /^\d+\.\s+/.test(lines[i].trim())) {
          const li = make('li');
          appendInlineMd(li, lines[i].trim().replace(/^\d+\.\s+/, ''));
          ol.append(li);
          i++;
        }
        container.append(ol);
        continue;
      }
      if (trimmed.startsWith('>')) {
        const bq = make('blockquote');
        const parts = [];
        while (i < lines.length && lines[i].trim().startsWith('>')) {
          parts.push(lines[i].trim().replace(/^>\s?/, ''));
          i++;
        }
        appendInlineMd(bq, parts.join(' '));
        container.append(bq);
        continue;
      }
      const pLines = [];
      while (i < lines.length) {
        const cur = lines[i].trim();
        if (!cur || cur.startsWith('```') || /^(#{1,3})\s+/.test(cur) ||
            /^[-*]\s+/.test(cur) || /^\d+\.\s+/.test(cur) || cur.startsWith('>')) break;
        pLines.push(cur);
        i++;
      }
      const p = make('p');
      appendInlineMd(p, pLines.join(' '));
      container.append(p);
    }
  }
"""
    + js_logo_helpers()
    + r"""
  // One record per captured candidate, held in leaderboard order.
  const registries = new Map();
  document.querySelectorAll('[data-registry]').forEach(registry => {
    const byId = new Map();
    const order = [];
    registry.querySelectorAll('[data-record]').forEach(el => {
      let rec = null;
      try { rec = JSON.parse(el.dataset.json || 'null'); } catch {}
      if (rec && typeof rec.id === 'string') {
        byId.set(rec.id, rec);
        order.push(rec.id);
      }
    });
    registries.set(registry.dataset.registry, {byId, order});
  });
  function activeRun() {
    const view = document.querySelector('[data-panel]:not([hidden]) [data-run]:not([hidden])');
    return view ? view.dataset.run : '0';
  }
  function runOf(node) {
    const scope = node ? node.closest('[data-run]') : null;
    return scope ? scope.dataset.run : activeRun();
  }
  function record(run, cid) {
    const registry = registries.get(run);
    return registry ? registry.byId.get(cid) || null : null;
  }
  function runView(panel, run) {
    return [...document.querySelectorAll('[data-panel=' + panel + '] [data-run]')]
      .find(el => el.dataset.run === run) || null;
  }

  // The graph takes the rest of the window below it, whichever element scrolls the page.
  function sizeLineage(viewport) {
    if (!viewport.clientWidth) return;
    const main = viewport.closest('.wb-main');
    const scroller = main && /auto|scroll/.test(getComputedStyle(main).overflowY) &&
      main.scrollHeight > main.clientHeight ? main : null;
    const top = scroller ? scroller.getBoundingClientRect().top : 0;
    const room = scroller ? scroller.clientHeight : innerHeight;
    const offset = viewport.getBoundingClientRect().top - top +
      (scroller ? scroller.scrollTop : scrollY);
    const height = room - Math.min(offset, room * 0.45) - 56;
    viewport.style.height = Math.max(300, Math.round(height)) + 'px';
  }
  addEventListener('resize', () => {
    document.querySelectorAll('[data-panel=lineage] .op-net-viewport').forEach(sizeLineage);
  });

  function centerLineage() {
    document.querySelectorAll('[data-panel=lineage] [data-run]:not([hidden]) .op-net-viewport')
      .forEach(viewport => {
        sizeLineage(viewport);
        if (viewport.dataset.centered || !viewport.clientWidth) return;
        const node = viewport.querySelector('[aria-pressed=true]');
        if (node) {
          viewport.scrollLeft = Math.max(
            0, node.offsetLeft + node.offsetWidth + 32 - viewport.clientWidth);
          viewport.scrollTop = Math.max(0, node.offsetTop - 64);
        }
        viewport.dataset.centered = 'true';
      });
  }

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
    if (tabName === 'lineage') centerLineage();
    if (parent !== window) {
      parent.postMessage({type: 'swarm-tab-active', tab: tabName}, '*');
    } else {
      writeReportHash();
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
      } else if (event.data?.type === 'swarm-copy-result' && Number.isInteger(event.data.id)) {
        const entry = pendingCopies.get(event.data.id);
        if (entry) {
          pendingCopies.delete(event.data.id);
          flashCopied(entry.btn, event.data.ok || fallbackCopy(entry.text));
        }
      }
    }
  });

  function renderDiffInto(pre, diffText, emptyText, omitted) {
    pre.replaceChildren();
    pre.classList.toggle('is-empty', !diffText);
    if (!diffText) {
      pre.append(make('span', 'wb-diff-line diff-note',
        emptyText || 'No unified diff captured for this candidate.'));
      return;
    }
    for (const line of diffText.split(String.fromCharCode(10))) {
      let cls = 'wb-diff-line';
      if (line.startsWith('+++') || line.startsWith('---')) cls += ' diff-file';
      else if (line.startsWith('@@')) cls += ' diff-hunk';
      else if (line.startsWith('+')) cls += ' diff-add';
      else if (line.startsWith('-')) cls += ' diff-del';
      pre.append(make('span', cls, line));
    }
    if (omitted) pre.append(make('span', 'wb-diff-line diff-note', omitted));
    pre.scrollTop = 0;
  }

  // Lineage: trace explicit parent edges back from one candidate, then list the chain.
  function railStep(rec) {
    const item = make('li', 'wb-rail-step');
    const btn = make('button', 'wb-rail-btn');
    btn.type = 'button';
    btn.dataset.selectCandidate = rec.id;
    const delta = make('span', 'wb-delta', rec.step ? rec.step.text : '');
    delta.dataset.tone = rec.step ? rec.step.tone : 'neutral';
    const meta = make('span', 'wb-rail-meta');
    if (rec.operator) meta.title = rec.operator;
    const marks = llmMarks(rec.operator);
    if (marks) meta.append(marks);
    meta.append((opLabel(rec.operator) || 'no operator') + ' · gen ' + rec.gen);
    btn.append(
      inkSquare(rec.ink),
      make('span', 'wb-rail-id', rec.short),
      make('strong', 'number', rec.score || 'unscored'),
      meta,
      delta,
    );
    item.append(btn);
    return item;
  }
  function renderRail(view, run, cid) {
    const list = view.querySelector('[data-rail-list]');
    if (!list) return;
    const chain = [];
    const seen = new Set();
    let cursor = record(run, cid);
    while (cursor && !seen.has(cursor.id)) {
      seen.add(cursor.id);
      chain.unshift(cursor);
      cursor = cursor.primary ? record(run, cursor.primary) : null;
    }
    list.replaceChildren(...chain.map(railStep));
  }
  // The reader's own inspection, kept across live refreshes; the server default is not.
  let traced = null;
  // An exported report keeps its tab and open candidate in `#tab/candidate/id`; a live
  // shell owns the URL, so an embedded report reports changes to it instead.
  let hashArmed = false;
  function writeReportHash() {
    if (!hashArmed || parent !== window) return;
    const tab = navTabs.find(btn => btn.getAttribute('aria-selected') === 'true');
    if (!tab) return;
    const open = candDrawer && candDrawer.open && drawer.cid;
    const hash = '#' + tab.dataset.tab +
      (open ? '/candidate/' + encodeURIComponent(drawer.cid) : '');
    if (hash === location.hash) return;
    try { history.replaceState(null, '', hash); } catch {}
  }
  function noteCandidate(cid) {
    if (parent !== window) parent.postMessage({type: 'swarm-candidate', id: cid || null}, '*');
    else writeReportHash();
  }
  function traceLineage(run, cid) {
    const view = runView('lineage', run);
    const graph = view ? view.querySelector('.lineage') : null;
    if (!graph || !cid || graph.querySelector('[data-cyclic=true]')) return;
    const nodes = [...graph.querySelectorAll('[data-candidate]')];
    const target = nodes.find(el => el.dataset.candidate === cid);
    if (!target) return;
    traced = {run, cid};
    const ancestors = new Set([cid]);
    const edges = [...graph.querySelectorAll('[data-parent]')];
    for (let i = 0; i < nodes.length; i++) {
      edges.forEach(edge => {
        if (ancestors.has(edge.dataset.child)) ancestors.add(edge.dataset.parent);
      });
    }
    edges.forEach(edge => {
      const active = ancestors.has(edge.dataset.parent) && ancestors.has(edge.dataset.child);
      edge.setAttribute('stroke', active ? '#168273' : '#bbc1bd');
      edge.setAttribute('stroke-width', active ? '2.5' : '1');
      edge.setAttribute('stroke-opacity', active ? '.95' : edge.dataset.opacity);
      edge.dataset.highlighted = String(active);
      if (active) edge.parentNode.append(edge);
    });
    nodes.forEach(node => {
      node.dataset.onPath = String(ancestors.has(node.dataset.candidate));
      node.setAttribute('aria-pressed', String(node === target));
    });
    const claim = view.querySelector('[data-lineage-claim]');
    if (claim) claim.textContent = 'Inspected candidate ancestry · not a promotion or winner claim';
    renderRail(view, run, cid);
  }

  // A bounded browser: offline searches captured records; the live parent owns HTTP/auth.
  let live = false;
  let requestId = 0;
  let pendingBrowser = null;
  // Live refresh: rows new since the shell's previous capture arrive once, after reveal.
  const seenTrials = new Set();
  const arrivals = [];
  let knownTrials = null;
  let revealed = parent === window;
  function animateArrival(el) {
    el.classList.add('wb-arrive');
    el.addEventListener('animationend', () => el.classList.remove('wb-arrive'), {once: true});
  }
  function arrive(el) {
    el.dataset.arrived = 'true';
    if (revealed) animateArrival(el);
    else arrivals.push(el);
  }
  const browsers = [...document.querySelectorAll('[data-trial-browser]')];
  function browse(box, cursor = null) {
    const q = box.querySelector('[data-browse-query]').value.trim();
    const note = box.querySelector('[data-browse-scope]');
    const next = box.querySelector('[data-browse-next]');
    next.disabled = true;
    if (live) {
      pendingBrowser = box;
      note.textContent = 'Loading trial page…';
      parent.postMessage({type: 'swarm-trials-request', id: ++requestId, q, cursor}, '*');
    } else {
      const registry = registries.get(runOf(box));
      const needle = q.toLowerCase();
      const matches = registry ? registry.order.filter(id => {
        const rec = record(runOf(box), id);
        return id.toLowerCase().includes(needle)
          || (rec && typeof rec.short === 'string' && rec.short.toLowerCase().includes(needle));
      }) : [];
      const start = Number(cursor || 0);
      const rows = matches.slice(start, start + 25).map(id => {
        const rec = record(runOf(box), id);
        return {candidate_id: id,
          candidate_alias: rec && typeof rec.short === 'string' ? rec.short : id,
          operator: rec && typeof rec.operator === 'string' ? rec.operator : '',
          ink: rec && typeof rec.ink === 'string' ? rec.ink : 'none',
          trial_id: 'Captured candidate', status: 'see evidence',
          score: rec ? rec.score : null};
      });
      renderPage(box, {trials: rows, total: matches.length,
        next_cursor: start + 25 < matches.length ? String(start + 25) : null});
    }
  }
  function renderPage(box, page) {
    const body = box.querySelector('tbody');
    body.replaceChildren();
    const run = runOf(box);
    let inkMap = {};
    try { inkMap = JSON.parse(box.dataset.inks || '{}') || {}; } catch {}
    for (const trial of page.trials) {
      const row = make('tr');
      const cell = make('td');
      const alias = typeof trial.candidate_alias === 'string' ? trial.candidate_alias : '';
      const label = alias && alias !== trial.candidate_id
        ? alias + ' (' + trial.candidate_id + ')'
        : trial.candidate_id;
      const actions = make('div', 'wb-row-actions');
      const button = make('button', 'op-button', label);
      button.type = 'button';
      button.addEventListener('click', () => {
        const detailWrap = box.querySelector('[data-browse-detail-wrap]');
        const detail = box.querySelector('[data-browse-detail]');
        const detailLabel = box.querySelector('[data-browse-detail-label]');
        // Exact JSON and diffs remain plain text; never interpret user content as markup.
        detail.textContent = JSON.stringify(trial, null, 2);
        if (detailLabel) {
          detailLabel.textContent = 'Trial ' + (trial.trial_id || '') + ' · ' + label;
        }
        if (detailWrap) detailWrap.hidden = false;
        detail.hidden = false;
        if (!live) showCandidate(run, trial.candidate_id);
      });
      actions.append(button);
      if (live) {
        if (trial.trial_id) {
          const evBtn = make('button', 'wb-copy-btn', 'Evidence');
          evBtn.type = 'button';
          evBtn.dataset.trialEvidence = trial.trial_id;
          evBtn.title = 'Inspect full attempts, diagnostics, and diff for ' + trial.trial_id;
          evBtn.addEventListener('click', () => parent.postMessage(
            {type: 'swarm-trial-evidence', trial_id: trial.trial_id}, '*'));
          actions.append(evBtn);
        }
        const expand = make('button', 'wb-copy-btn', 'Lineage');
        expand.type = 'button';
        expand.title = 'Focus lineage on ' + trial.candidate_id;
        expand.addEventListener('click', () => parent.postMessage(
          {type: 'swarm-focus', id: trial.candidate_id}, '*'));
        actions.append(expand);
      }
      cell.append(actions);
      const rec = record(run, trial.candidate_id);
      const op = (typeof trial.operator === 'string' && trial.operator)
        || (trial.candidate && typeof trial.candidate.operator === 'string'
          && trial.candidate.operator)
        || (rec && typeof rec.operator === 'string' && rec.operator)
        || '';
      const ink = (typeof trial.ink === 'string' && trial.ink && trial.ink !== 'none')
        ? trial.ink
        : (rec && typeof rec.ink === 'string' && rec.ink)
          || (op && typeof inkMap[op] === 'string' ? inkMap[op] : 'none');
      const opCell = make('td');
      const opWrap = make('span', 'wb-op-cell');
      opWrap.append(inkSquare(ink));
      const marks = llmMarks(op);
      if (marks) opWrap.append(marks);
      if (op) opWrap.title = op;
      opWrap.append(make('span', 'wb-op-label', opLabel(op) || '—'));
      opCell.append(opWrap);
      row.append(cell, opCell, make('td', '', trial.trial_id), make('td', '', trial.status),
        make('td', 'op-number', trial.score == null ? '—' : String(trial.score)));
      body.append(row);
      if (live && typeof trial.trial_id === 'string' && trial.trial_id) {
        row.dataset.trialId = trial.trial_id;
        if (knownTrials && !knownTrials.has(trial.trial_id)) arrive(row);
        seenTrials.add(trial.trial_id);
      }
    }
    const next = box.querySelector('[data-browse-next]');
    next.disabled = !page.next_cursor;
    next.dataset.cursor = page.next_cursor || '';
    box.querySelector('[data-browse-scope]').textContent = (live ?
      'Live database · insertion order · ' : 'Offline captured subset only · ') +
      page.trials.length + ' shown / ' + page.total + ' matching · next continues this window';
  }
  browsers.forEach(box => {
    box.querySelector('[data-browse-search]').addEventListener('click', () => browse(box));
    box.querySelector('[data-browse-query]').addEventListener('keydown', event => {
      if (event.key === 'Enter') { event.preventDefault(); browse(box); }
    });
    box.querySelector('[data-browse-next]').addEventListener('click', event =>
      browse(box, event.target.dataset.cursor));
    browse(box);
  });
  window.addEventListener('message', event => {
    if (parent === window || event.source !== parent) return;
    if (event.data?.type === 'swarm-live') {
      live = true;
      document.querySelectorAll('[data-full-evidence]').forEach(button => button.hidden = false);
      if (browsers[0]) browse(browsers[0]);
    } else if (event.data?.type === 'swarm-trials-page' && event.data.id === requestId) {
      if (event.data.error) {
        pendingBrowser.querySelector('[data-browse-scope]').textContent = event.data.error;
      } else renderPage(pendingBrowser, event.data.page);
    }
  });
  document.querySelectorAll('[data-browse-all]').forEach(button =>
    button.addEventListener('click', () => {
      activateTab('trials');
      const box = browsers.find(b => runOf(b) === runOf(button));
      if (box) { box.scrollIntoView(); box.querySelector('input').focus(); }
    }));
  document.querySelectorAll('[data-lineage-filter]').forEach(input => {
    input.addEventListener('input', () => {
      const view = input.closest('[data-run]');
      view.querySelectorAll('[data-candidate]').forEach(node => {
        node.hidden = !node.dataset.candidate.toLowerCase().includes(input.value.toLowerCase());
      });
    });
  });

  // Candidate slide-over.
  const drawer = {run: '0', cid: ''};
  function fill(selector, text) {
    const el = candDrawer.querySelector(selector);
    el.textContent = text || '';
    el.hidden = !text;
  }
  function showCandidate(run, cid) {
    const rec = record(run, cid);
    if (!rec || !candDrawer) return false;
    drawer.run = run;
    drawer.cid = cid;
    if (selHeadline) selHeadline.textContent = rec.sr;
    candDrawer.querySelector('[data-drawer-title]').textContent = rec.title;
    const headerLlm = candDrawer.querySelector('[data-drawer-llm]');
    if (headerLlm) {
      headerLlm.replaceChildren();
      const headMarks = llmMarks(rec.operator);
      if (headMarks) headerLlm.append(headMarks);
      headerLlm.hidden = !headMarks;
    }
    candDrawer.querySelector('[data-drawer-id]').textContent = rec.id;
    candDrawer.querySelector('[data-copy-status]').textContent = '';
    const chips = candDrawer.querySelector('[data-drawer-chips]');
    chips.replaceChildren();
    if (rec.operator) {
      const chip = make('span', 'wb-chip');
      chip.append(inkSquare(rec.ink));
      const chipMarks = llmMarks(rec.operator);
      if (chipMarks) chip.append(chipMarks);
      chip.append(rec.operator);
      chips.append(chip);
    }
    for (const text of rec.chips || []) chips.append(make('span', 'wb-chip', text));
    for (const parentRef of rec.parents || []) {
      const chip = make('button', 'wb-chip wb-chip-link', 'parent ' + parentRef.short + ' ›');
      chip.type = 'button';
      chip.dataset.selectCandidate = parentRef.id;
      chip.title = 'Open parent ' + parentRef.id;
      chips.append(chip);
    }
    const metrics = candDrawer.querySelector('[data-drawer-kvs]');
    metrics.replaceChildren();
    for (const metric of rec.metrics || []) {
      const row = make('div', 'wb-metric');
      const delta = make('span', 'wb-delta', metric.delta || '');
      delta.dataset.tone = metric.tone || 'neutral';
      row.append(
        make('span', 'wb-metric-label', metric.label),
        make('strong', 'number', metric.text),
        delta,
      );
      metrics.append(row);
    }
    metrics.hidden = !(rec.metrics || []).length;
    const tests = candDrawer.querySelector('[data-drawer-tests]');
    tests.replaceChildren();
    if (rec.tests) {
      const strip = make('span', 'wb-tests');
      for (const [name, passed] of rec.tests.cases) {
        const square = make('i');
        square.dataset.pass = String(Boolean(passed));
        square.title = name + (passed ? ' · passed' : ' · failed');
        strip.append(square);
      }
      strip.append(make('span', 'wb-tests-count',
        rec.tests.passed + '/' + rec.tests.total + ' tests passed'));
      tests.append(strip);
    }
    tests.hidden = !rec.tests;
    fill('[data-drawer-summary]', rec.summary);
    fill('[data-drawer-failing]', rec.failing ? 'Failing checks: ' + rec.failing : '');
    const paramsWrap = candDrawer.querySelector('[data-drawer-params-wrap]');
    if (paramsWrap) paramsWrap.hidden = !rec.params;
    fill('[data-drawer-params]', rec.params);
    const copyDiffBtn = candDrawer.querySelector('[data-copy-drawer-diff]');
    if (copyDiffBtn) copyDiffBtn.hidden = !rec.diff;
    renderDiffInto(
      candDrawer.querySelector('[data-drawer-diff]'), rec.diff || '', rec.nodiff, rec.omitted);
    const order = registries.get(run).order;
    const index = order.indexOf(cid);
    candDrawer.querySelector('[data-drawer-pos]').textContent = (index + 1) + ' / ' + order.length;
    candDrawer.querySelector('[data-drawer-prev]').disabled = index <= 0;
    candDrawer.querySelector('[data-drawer-next]').disabled = index >= order.length - 1;
    candDrawer.querySelector('.wb-drawer-body').scrollTop = 0;
    return true;
  }
  function stepCandidate(offset) {
    const registry = registries.get(drawer.run);
    if (!registry) return;
    const next = registry.order[registry.order.indexOf(drawer.cid) + offset];
    if (registry.order.indexOf(drawer.cid) < 0 || next === undefined) return;
    traceLineage(drawer.run, next);
    showCandidate(drawer.run, next);
    noteCandidate(next);
  }
  function openCandidate(run, cid) {
    traceLineage(run, cid);
    if (!showCandidate(run, cid)) return false;
    openDialog(candDrawer);
    noteCandidate(cid);
    return true;
  }
  if (candDrawer) candDrawer.addEventListener('close', () => noteCandidate(''));
  document.querySelectorAll('[data-full-evidence]').forEach(button =>
    button.addEventListener('click', () => {
      if (live && drawer.cid) parent.postMessage(
        {type: 'swarm-evidence', candidate_id: drawer.cid}, '*');
    }));
  if (candDrawer) {
    candDrawer.querySelector('[data-drawer-prev]')
      .addEventListener('click', () => stepCandidate(-1));
    candDrawer.querySelector('[data-drawer-next]')
      .addEventListener('click', () => stepCandidate(1));
    candDrawer.querySelector('[data-copy-id]').addEventListener('click', event => {
      const idEl = candDrawer.querySelector('[data-drawer-id]');
      const btn = event.currentTarget;
      copyText(idEl.textContent || '', btn);
    });
    const copyDrawerDiff = candDrawer.querySelector('[data-copy-drawer-diff]');
    if (copyDrawerDiff) {
      copyDrawerDiff.addEventListener('click', () => {
        const rec = record(drawer.run, drawer.cid);
        if (rec && rec.diff) copyText(rec.diff, copyDrawerDiff);
      });
    }
    const copyDrawerParams = candDrawer.querySelector('[data-copy-drawer-params]');
    if (copyDrawerParams) {
      copyDrawerParams.addEventListener('click', () => {
        const rec = record(drawer.run, drawer.cid);
        if (rec && rec.params) copyText(rec.params, copyDrawerParams);
      });
    }
  }
  // J / K step through the leaderboard while the candidate drawer is open.
  document.addEventListener('keydown', event => {
    if (!candDrawer || !candDrawer.open || event.altKey || event.ctrlKey || event.metaKey) return;
    if (event.target instanceof Element && event.target.closest('input, select, textarea')) return;
    const key = event.key.toLowerCase();
    if (key !== 'j' && key !== 'k') return;
    event.preventDefault();
    stepCandidate(key === 'j' ? 1 : -1);
  });

  const pickable = '[data-select-candidate], [data-candidate], [data-observation]';
  function activate(node) {
    const cid = node.dataset.selectCandidate || node.dataset.candidate
      || node.dataset.detailCandidate || '';
    if (!cid) return;
    const run = node.closest('#candidate-drawer') ? drawer.run : runOf(node);
    if (!openCandidate(run, cid) && selHeadline) {
      selHeadline.textContent = node.getAttribute('aria-label') || cid;
    }
  }
  // Capture phase: synthetic clicks that do not bubble still reach the workbench.
  document.addEventListener('click', event => {
    const node = event.target instanceof Element ? event.target.closest(pickable) : null;
    if (node) activate(node);
  }, true);
  document.addEventListener('keydown', event => {
    if (event.key !== 'Enter' && event.key !== ' ') return;
    const node = event.target instanceof Element ? event.target.closest(pickable) : null;
    if (!node || node !== event.target || node.tagName === 'BUTTON') return;
    event.preventDefault();
    activate(node);
  });

  // Leaderboard status filters.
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

  // Trials & diffs: directional delta strip plus A and B diffs side by side.
  function fmt(value) {
    if (!Number.isFinite(value)) return '—';
    if (value === 0) return '0';
    const magnitude = Math.abs(value);
    if (magnitude >= 1e-4 && magnitude < 1e6) {
      const decimals = Math.max(0, 3 - Math.floor(Math.log10(magnitude)));
      const text = value.toFixed(decimals);
      return text.includes('.') ? text.replace(/0+$/, '').replace(/\.$/, '') : text;
    }
    return value.toPrecision(4);
  }
  function signed(value, text) {
    return (value > 0 ? '+' : '') + text;
  }
  function deltaCell(from, to) {
    const cell = make('div', 'wb-delta-cell');
    const change = to.v - from.v;
    let main = to.v === from.v ? 'no change' : '—';
    let tone = 'neutral';
    if (Number.isFinite(change) && Math.abs(change) > 1e-12) {
      const percent = Math.abs(from.v) > 1e-12 ? change / Math.abs(from.v) * 100 : null;
      if (to.fmt === 'pct') main = signed(change, (change * 100).toFixed(1)) + ' pts';
      else if (Number.isFinite(percent) && Math.abs(percent) < 10000) {
        main = signed(percent, percent.toFixed(1)) + '%';
      } else main = signed(change, fmt(change));
      if (to.dir === 'max') tone = change > 0 ? 'good' : 'danger';
      else if (to.dir === 'min') tone = change < 0 ? 'good' : 'danger';
    }
    const value = make('strong', 'wb-delta-value', main);
    value.dataset.tone = tone;
    cell.append(
      make('span', 'wb-stat-label', to.label), value,
      make('span', 'wb-delta-detail', from.text + ' → ' + to.text),
    );
    return cell;
  }
  document.querySelectorAll('[data-compare-root]').forEach(root => {
    const run = runOf(root);
    const selA = root.querySelector('[data-compare-a]');
    const selB = root.querySelector('[data-compare-b]');
    const strip = root.querySelector('[data-compare-strip]');
    function pane(side, rec) {
      const label = root.querySelector('[data-compare-label-' + side + ']');
      const pre = root.querySelector('[data-compare-diff-' + side + ']');
      const copyBtn = root.querySelector('[data-copy-compare=' + side + ']');
      if (label) {
        label.textContent = side.toUpperCase() + ' · ' + rec.short
          + (rec.score ? ' · ' + rec.score : ' · unscored');
      }
      if (copyBtn) copyBtn.hidden = !rec.diff;
      if (pre) renderDiffInto(pre, rec.diff || '', rec.nodiff, rec.omitted);
    }
    function updateCompare() {
      const a = record(run, selA.value);
      const b = record(run, selB.value);
      if (!a || !b || !strip) return;
      const cells = [];
      for (const to of b.metrics || []) {
        const from = (a.metrics || []).find(metric => metric.k === to.k);
        if (from) cells.push(deltaCell(from, to));
        if (cells.length === 3) break;
      }
      if (!cells.length) {
        cells.push(make('div', 'wb-delta-cell wb-delta-none',
          'No shared metrics recorded for A and B.'));
      }
      strip.replaceChildren(...cells);
      pane('a', a);
      pane('b', b);
    }
    if (selA) selA.addEventListener('change', updateCompare);
    if (selB) selB.addEventListener('change', updateCompare);
    root.querySelectorAll('[data-copy-compare]').forEach(btn => {
      btn.addEventListener('click', () => {
        const sel = btn.dataset.copyCompare === 'a' ? selA : selB;
        const rec = sel ? record(run, sel.value) : null;
        if (rec && rec.diff) copyText(rec.diff, btn);
      });
    });
  });

  // Overview diff copy buttons and browse-trial detail copy buttons.
  document.querySelectorAll('[data-copy-diff-cid]').forEach(btn => {
    btn.addEventListener('click', () => {
      const rec = record(runOf(btn), btn.dataset.copyDiffCid || '');
      if (rec && rec.diff) copyText(rec.diff, btn);
    });
  });
  document.querySelectorAll('[data-copy-browse-detail]').forEach(btn => {
    btn.addEventListener('click', () => {
      const box = btn.closest('[data-trial-browser]');
      const pre = box ? box.querySelector('[data-browse-detail]') : null;
      if (pre && pre.textContent) copyText(pre.textContent, btn);
    });
  });

  // Evolved program.md version switcher, formatted/raw toggle, and copy button in Brain view.
  document.querySelectorAll('[data-program-switcher]').forEach(wrap => {
    const btns = [...wrap.querySelectorAll('[data-prog-ver]')];
    const ratEl = wrap.querySelector('[data-prog-rationale-view]');
    const mdEl = wrap.querySelector('[data-prog-md-view]');
    const rawEl = wrap.querySelector('[data-prog-raw-view]');
    const copyBtn = wrap.querySelector('[data-copy-program]');
    const modeBtns = [...wrap.querySelectorAll('[data-prog-mode]')];
    const dataNode = wrap.querySelector('[data-program-history]');
    let history = [];
    try { history = JSON.parse(dataNode ? dataNode.textContent || '[]' : '[]'); } catch {}
    const byVer = new Map(history.map(item => [String(item.version), item]));
    const initial = btns.find(btn => btn.getAttribute('aria-pressed') === 'true');
    const initialEntry = initial ? byVer.get(String(initial.dataset.progVer)) : null;
    let activeContent = initialEntry ? String(initialEntry.content || '') : '';
    if (rawEl) rawEl.textContent = activeContent;
    let mode = 'formatted';
    function applyMode(nextMode) {
      mode = nextMode === 'raw' ? 'raw' : 'formatted';
      modeBtns.forEach(b => b.setAttribute('aria-pressed', String(b.dataset.progMode === mode)));
      if (mdEl) mdEl.hidden = mode !== 'formatted';
      if (rawEl) rawEl.hidden = mode !== 'raw';
    }
    modeBtns.forEach(btn => btn.addEventListener('click', () => applyMode(btn.dataset.progMode)));
    btns.forEach(btn => btn.addEventListener('click', () => {
      const entry = byVer.get(String(btn.dataset.progVer));
      btns.forEach(b => b.setAttribute('aria-pressed', String(b === btn)));
      if (!entry) return;
      activeContent = String(entry.content || '');
      if (ratEl) ratEl.textContent = String(entry.rationale || '');
      if (rawEl) rawEl.textContent = activeContent;
      if (mdEl) renderMarkdownInto(mdEl, activeContent);
    }));
    if (copyBtn) {
      copyBtn.addEventListener('click', () => copyText(activeContent, copyBtn));
    }
  });

  // Lineage zoom: buttons, keys, Ctrl/⌘ + wheel (trackpad pinch), Safari gestures, touch pinch.
  const ZOOM_MIN = 0.04;
  const ZOOM_MAX = 2.5;
  function lineageZoom(net) {
    if (net.wbZoom) return net.wbZoom;
    const viewport = net.querySelector('.op-net-viewport');
    const sizer = net.querySelector('.wb-net-zoom');
    const plane = net.querySelector('.wb-net-plane');
    const level = net.querySelector('[data-net-zoom-level]');
    if (!viewport || !sizer || !plane) return null;
    let scale = 1;
    let baseW = 0;
    let baseH = 0;
    function measure() {
      plane.style.transform = '';
      plane.style.width = '';
      sizer.style.width = '';
      sizer.style.height = '';
      sizer.style.marginTop = '';
      baseW = plane.offsetWidth;
      baseH = plane.offsetHeight;
      if (baseW) plane.style.width = baseW + 'px';
    }
    function apply(next, ax, ay) {
      if (!baseW) measure();
      if (!baseW || !Number.isFinite(next)) return;
      next = Math.min(ZOOM_MAX, Math.max(ZOOM_MIN, next));
      const px = ax ?? viewport.clientWidth / 2;
      const py = ay ?? viewport.clientHeight / 2;
      const cx = (viewport.scrollLeft + px - sizer.offsetLeft) / scale;
      const cy = (viewport.scrollTop + py - sizer.offsetTop) / scale;
      scale = next;
      plane.style.transform = scale === 1 ? '' : 'scale(' + scale + ')';
      sizer.style.width = baseW * scale + 'px';
      sizer.style.height = baseH * scale + 'px';
      // A graph shorter than the viewport sits in its middle instead of hugging the top.
      const pad = getComputedStyle(viewport);
      const roomY = viewport.clientHeight - parseFloat(pad.paddingTop) -
        parseFloat(pad.paddingBottom);
      sizer.style.marginTop = Math.max(0, (roomY - baseH * scale) / 2) + 'px';
      viewport.scrollLeft = cx * scale + sizer.offsetLeft - px;
      viewport.scrollTop = cy * scale + sizer.offsetTop - py;
      net.dataset.zoom = scale.toFixed(3);
      if (level) level.textContent = Math.round(scale * 100) + '%';
    }
    function fit() {
      measure();
      if (!baseW) return;
      const room = 24;
      apply(Math.min(1, (viewport.clientWidth - room) / baseW,
        (viewport.clientHeight - room) / baseH), 0, 0);
      viewport.scrollLeft = 0;
      viewport.scrollTop = 0;
    }
    function focus() {
      if (!baseW) measure();
      const node = plane.querySelector('[aria-pressed=true]') || plane.querySelector('.op-node');
      if (!node) return;
      viewport.scrollLeft = sizer.offsetLeft + (node.offsetLeft + node.offsetWidth / 2) * scale
        - viewport.clientWidth / 2;
      viewport.scrollTop = sizer.offsetTop + (node.offsetTop + node.offsetHeight / 2) * scale
        - viewport.clientHeight / 2;
    }
    function local(clientX, clientY) {
      const r = viewport.getBoundingClientRect();
      return [clientX - r.left, clientY - r.top];
    }
    net.querySelectorAll('[data-net-zoom]').forEach(btn => btn.addEventListener('click', () => {
      const action = btn.dataset.netZoom;
      if (action === 'in') apply(scale * 1.25);
      else if (action === 'out') apply(scale / 1.25);
      else if (action === 'reset') apply(1);
      else if (action === 'fit') fit();
      else if (action === 'focus') focus();
    }));
    viewport.addEventListener('wheel', event => {
      if (!event.ctrlKey && !event.metaKey) return;
      event.preventDefault();
      const unit = event.deltaMode === 1 ? 16 : event.deltaMode === 2 ? 400 : 1;
      const delta = Math.max(-60, Math.min(60, event.deltaY * unit));
      apply(scale * Math.exp(-delta * 0.01), ...local(event.clientX, event.clientY));
    }, {passive: false});
    let gestureFrom = 1;
    viewport.addEventListener('gesturestart', event => {
      event.preventDefault();
      gestureFrom = scale;
    });
    viewport.addEventListener('gesturechange', event => {
      event.preventDefault();
      apply(gestureFrom * event.scale, ...local(event.clientX, event.clientY));
    });
    let pinch = null;
    const spread = touches => Math.hypot(touches[0].clientX - touches[1].clientX,
      touches[0].clientY - touches[1].clientY);
    viewport.addEventListener('touchstart', event => {
      if (event.touches.length === 2) pinch = {d: spread(event.touches) || 1, s: scale};
    }, {passive: true});
    viewport.addEventListener('touchmove', event => {
      if (!pinch || event.touches.length !== 2) return;
      event.preventDefault();
      const mx = (event.touches[0].clientX + event.touches[1].clientX) / 2;
      const my = (event.touches[0].clientY + event.touches[1].clientY) / 2;
      apply(pinch.s * spread(event.touches) / pinch.d, ...local(mx, my));
    }, {passive: false});
    viewport.addEventListener('touchend', event => {
      if (event.touches.length < 2) pinch = null;
    });
    let drag = null;
    viewport.addEventListener('pointerdown', event => {
      if (event.pointerType !== 'mouse' || event.button !== 0 ||
          event.target.closest('.op-node, button, a, input')) return;
      drag = {x: event.clientX, y: event.clientY,
        left: viewport.scrollLeft, top: viewport.scrollTop};
      viewport.setPointerCapture(event.pointerId);
      net.dataset.dragging = 'true';
    });
    viewport.addEventListener('pointermove', event => {
      if (!drag) return;
      viewport.scrollLeft = drag.left - (event.clientX - drag.x);
      viewport.scrollTop = drag.top - (event.clientY - drag.y);
    });
    const endDrag = () => { drag = null; delete net.dataset.dragging; };
    viewport.addEventListener('pointerup', endDrag);
    viewport.addEventListener('pointercancel', endDrag);
    viewport.addEventListener('keydown', event => {
      if (event.target !== viewport || event.altKey || event.ctrlKey || event.metaKey) return;
      const key = event.key.toLowerCase();
      const act = {'+': () => apply(scale * 1.25), '=': () => apply(scale * 1.25),
        '-': () => apply(scale / 1.25), '0': () => apply(1), 'f': fit, 'c': focus}[key];
      if (act) { event.preventDefault(); act(); }
    });
    net.wbZoom = {apply, fit, focus, scale: () => scale};
    return net.wbZoom;
  }
  document.querySelectorAll('.wb-lineage').forEach(lineageZoom);

  // Progress playback: replay observations from the first trial; the scrubber is the timeline.
  function fmtClock(seconds) {
    const total = Math.max(0, Math.round(seconds));
    const h = Math.floor(total / 3600);
    const m = Math.floor(total % 3600 / 60);
    const s = String(total % 60).padStart(2, '0');
    return h ? h + ':' + String(m).padStart(2, '0') + ':' + s : m + ':' + s;
  }
  const fmtValue = value => String(Number(value.toPrecision(4)));
  document.querySelectorAll('[data-playback]').forEach(figure => {
    const svg = figure.querySelector('.wb-graph svg');
    const range = figure.querySelector('[data-playback-range]');
    const play = figure.querySelector('[data-playback-play]');
    const readout = figure.querySelector('[data-playback-readout]');
    if (!svg || !range || !play || !readout) return;
    const NS = 'http://www.w3.org/2000/svg';
    const box = svg.viewBox.baseVal;
    const width = box && box.width ? box.width : 1000;
    const height = box && box.height ? box.height : 400;
    const dots = [...svg.querySelectorAll('[data-at]')].map(g => ({
      g, at: Number(g.dataset.at),
      value: g.dataset.value === undefined ? null : Number(g.dataset.value),
    }));
    const maximize = figure.dataset.direction === 'maximize';
    const xmax = Number(figure.dataset.xmaxSeconds) || 0;
    const clipId = 'wb-reveal-' + Math.random().toString(36).slice(2, 10);
    const clip = document.createElementNS(NS, 'clipPath');
    clip.setAttribute('id', clipId);
    const rect = document.createElementNS(NS, 'rect');
    rect.setAttribute('x', '-20');
    rect.setAttribute('y', String(-height));
    rect.setAttribute('height', String(height * 3));
    clip.append(rect);
    const defs = document.createElementNS(NS, 'defs');
    defs.append(clip);
    svg.prepend(defs);
    const lines = [...svg.querySelectorAll(
      '[data-series=best-observed], [data-series=recorded-selection]')];
    const head = document.createElementNS(NS, 'line');
    head.setAttribute('y1', '0');
    head.setAttribute('y2', String(height));
    head.setAttribute('vector-effect', 'non-scaling-stroke');
    head.setAttribute('data-playhead', '');
    svg.append(head);
    function render(f) {
      const full = f >= 1;
      const x = f * width;
      rect.setAttribute('width', String(x + 20));
      lines.forEach(path => {
        if (full) path.removeAttribute('clip-path');
        else path.setAttribute('clip-path', 'url(#' + clipId + ')');
      });
      let shown = 0;
      let best = null;
      dots.forEach(dot => {
        const on = full || dot.at <= f + 1e-9;
        dot.g.style.display = on ? '' : 'none';
        if (!on) return;
        shown++;
        if (dot.value !== null && Number.isFinite(dot.value) &&
            (best === null || (maximize ? dot.value > best : dot.value < best))) best = dot.value;
      });
      head.setAttribute('x1', String(x));
      head.setAttribute('x2', String(x));
      head.style.display = full ? 'none' : '';
      figure.toggleAttribute('data-replaying', !full);
      range.value = String(Math.round(f * 1000));
      readout.textContent = (full ? 'All ' : 't+' + fmtClock(f * xmax) + ' · ') +
        shown + '/' + dots.length + ' observations' +
        (best === null ? '' : ' · best ' + fmtValue(best));
    }
    let raf = 0;
    let started = 0;
    let from = 0;
    const duration = Math.min(12000, Math.max(4000, dots.length * 400));
    function stop() {
      if (raf) cancelAnimationFrame(raf);
      raf = 0;
      play.textContent = 'Play';
      play.setAttribute('aria-pressed', 'false');
    }
    function step(now) {
      const f = Math.min(1, from + (now - started) / duration);
      render(f);
      if (f < 1) raf = requestAnimationFrame(step);
      else stop();
    }
    play.addEventListener('click', () => {
      if (raf) { stop(); return; }
      const at = Number(range.value) / 1000;
      from = at >= 1 ? 0 : at;
      render(from);
      started = performance.now();
      play.textContent = 'Pause';
      play.setAttribute('aria-pressed', 'true');
      raf = requestAnimationFrame(step);
    });
    range.addEventListener('input', () => {
      stop();
      render(Number(range.value) / 1000);
    });
    render(1);
  });

  // Initialize layout from the server-selected panel (including deep-linked lineage).
  activateTab(document.querySelector('[role=tab][aria-selected=true]').dataset.tab);

  // Multi-campaign selector.
  const runSelector = document.querySelector('[data-run-selector]');
  if (runSelector) {
    runSelector.addEventListener('change', () => {
      document.querySelectorAll('[data-run]').forEach(run => {
        run.hidden = run.dataset.run !== runSelector.value;
      });
      centerLineage();
    });
  }

  // Live Elapsed: while the shell reports a running campaign, count up from the campaign start
  // on the capture's own clock (immune to local clock skew); freeze at the capture otherwise.
  const elapsedEls = [...document.querySelectorAll('[data-elapsed-origin]')];
  const elapsedLoaded = performance.now();
  const tickingStates = ['running', 'starting', 'stopping'];
  let runState = '';
  let offline = false;
  let elapsedTimer = 0;
  function elapsedBase(el) {
    const origin = Date.parse(el.dataset.elapsedOrigin);
    const captured = Date.parse(el.dataset.elapsedCaptured);
    return Number.isFinite(origin) && Number.isFinite(captured) && captured >= origin
      ? (captured - origin) / 1000 : null;
  }
  function tickElapsed() {
    const since = (performance.now() - elapsedLoaded) / 1000;
    elapsedEls.forEach(el => {
      const base = elapsedBase(el);
      if (base !== null) el.textContent = fmtClock(base + since);
    });
  }
  function syncElapsed() {
    elapsedEls.forEach(el => {
      const run = live && tickingStates.includes(runState || el.dataset.elapsedState);
      el.toggleAttribute('data-ticking', run);
      el.toggleAttribute('data-stale', run && offline);
      el.title = run && offline ? 'Offline: counting from the campaign start' : '';
      if (!run) el.textContent = el.dataset.elapsedFinal || el.textContent;
    });
    const run = elapsedEls.some(el => el.hasAttribute('data-ticking'));
    if (run && !elapsedTimer) {
      tickElapsed();
      elapsedTimer = setInterval(tickElapsed, 1000);
    } else if (!run && elapsedTimer) {
      clearInterval(elapsedTimer);
      elapsedTimer = 0;
    }
  }
  window.addEventListener('message', event => {
    if (parent === window || event.source !== parent) return;
    if (event.data?.type === 'swarm-live') {
      syncElapsed();
    } else if (event.data?.type === 'swarm-run-state') {
      runState = typeof event.data.state === 'string' ? event.data.state.slice(0, 32) : '';
      offline = event.data.offline === true;
      syncElapsed();
    }
  });

  // Live refresh bridge. The shell asks the visible frame for the reader's place and what it
  // shows, hands both to the preloaded replacement, then reveals it. Ids and scroll offsets
  // only: no credentials, and nothing here touches storage or the network.
  const arrivalKinds = {
    ranks: ['.wb-rank-row[data-select-candidate]', 'selectCandidate'],
    rows: ['tr[data-select-candidate]', 'selectCandidate'],
    nodes: ['.lineage [data-candidate]', 'candidate'],
    dots: ['[data-observation]', 'observation'],
  };
  function inventory() {
    const shown = {trials: [...seenTrials].slice(-2000)};
    for (const [kind, [selector, key]] of Object.entries(arrivalKinds)) {
      shown[kind] = [...document.querySelectorAll(selector)].map(el => el.dataset[key]);
    }
    return shown;
  }
  function lineageViewport() {
    return document.querySelector(
      '[data-panel=lineage] [data-run]:not([hidden]) .op-net-viewport');
  }
  function uiState() {
    const main = document.querySelector('.wb-main');
    const viewport = lineageViewport();
    const net = viewport ? viewport.closest('.wb-lineage') : null;
    const query = browsers[0] ? browsers[0].querySelector('[data-browse-query]') : null;
    const tab = navTabs.find(btn => btn.getAttribute('aria-selected') === 'true');
    return {
      tab: tab ? tab.dataset.tab : null,
      run: runSelector ? runSelector.value : null,
      mainTop: main ? main.scrollTop : 0,
      pageTop: document.scrollingElement ? document.scrollingElement.scrollTop : 0,
      traced,
      lineage: viewport ? {left: viewport.scrollLeft, top: viewport.scrollTop,
        zoom: net && net.wbZoom ? net.wbZoom.scale() : 1} : null,
      drawer: candDrawer && candDrawer.open && drawer.cid ? {run: drawer.run, cid: drawer.cid,
        top: candDrawer.querySelector('.wb-drawer-body').scrollTop} : null,
      query: query ? query.value : '',
    };
  }
  function restoreState(state) {
    if (!state || typeof state !== 'object') return;
    if (runSelector && typeof state.run === 'string' && state.run !== runSelector.value &&
        [...runSelector.options].some(option => option.value === state.run)) {
      runSelector.value = state.run;
      runSelector.dispatchEvent(new Event('change'));
    }
    if (state.traced && typeof state.traced.cid === 'string') {
      traceLineage(String(state.traced.run), state.traced.cid);
    }
    const query = browsers[0] ? browsers[0].querySelector('[data-browse-query]') : null;
    if (query && typeof state.query === 'string') query.value = state.query.slice(0, 200);
    const viewport = lineageViewport();
    if (viewport && state.lineage && typeof state.lineage === 'object') {
      const net = viewport.closest('.wb-lineage');
      const zoom = Number(state.lineage.zoom);
      if (net && net.wbZoom && Number.isFinite(zoom) && zoom !== 1) net.wbZoom.apply(zoom);
      viewport.scrollLeft = Number(state.lineage.left) || 0;
      viewport.scrollTop = Number(state.lineage.top) || 0;
    }
    if (state.drawer && typeof state.drawer.cid === 'string' &&
        showCandidate(String(state.drawer.run), state.drawer.cid)) {
      openDialog(candDrawer);
      candDrawer.querySelector('.wb-drawer-body').scrollTop = Number(state.drawer.top) || 0;
    }
    const main = document.querySelector('.wb-main');
    if (main) main.scrollTop = Number(state.mainTop) || 0;
    if (document.scrollingElement) {
      document.scrollingElement.scrollTop = Number(state.pageTop) || 0;
    }
  }
  function markArrivals(known) {
    if (!known || typeof known !== 'object') return 0;
    let count = 0;
    for (const [kind, [selector, key]] of Object.entries(arrivalKinds)) {
      if (!Array.isArray(known[kind])) continue;
      const seen = new Set(known[kind]);
      document.querySelectorAll(selector).forEach(el => {
        if (!seen.has(el.dataset[key])) { arrive(el); count++; }
      });
    }
    if (Array.isArray(known.trials)) knownTrials = new Set(known.trials);
    return count;
  }
  window.addEventListener('message', event => {
    if (parent === window || event.source !== parent) return;
    const data = event.data;
    if (data?.type === 'swarm-state-request' && Number.isInteger(data.id)) {
      parent.postMessage({type: 'swarm-state', id: data.id, state: uiState(),
        inventory: inventory()}, '*');
    } else if (data?.type === 'swarm-restore' && Number.isInteger(data.id)) {
      if (typeof data.tab === 'string') activateTab(data.tab);
      restoreState(data.state);
      const count = markArrivals(data.known);
      parent.postMessage({type: 'swarm-restored', id: data.id, arrivals: count,
        candidate: candDrawer && candDrawer.open ? drawer.cid : ''}, '*');
    } else if (data?.type === 'swarm-reveal') {
      revealed = true;
      arrivals.splice(0).forEach(animateArrival);
    } else if (data?.type === 'swarm-show-candidate') {
      // The shell followed a link or Back to this candidate, or away from any.
      if (typeof data.id === 'string' && data.id) openCandidate(activeRun(), data.id.slice(0, 200));
      else closeDialog(candDrawer);
    }
  });
  if (parent === window) {
    const followHash = () => {
      const match = /^#(overview|trials|lineage|brain)(?:\/candidate\/(.+))?$/.exec(location.hash);
      if (!match) return;
      let cid = '';
      try { cid = match[2] ? decodeURIComponent(match[2]) : ''; } catch {}
      activateTab(match[1]);
      if (cid) openCandidate(activeRun(), cid);
      else closeDialog(candDrawer);
    };
    followHash();
    hashArmed = true;
    addEventListener('hashchange', followHash);
  }
})();
"""
)

_INKS = ("blue", "orange", "lilac", "yellow", "green")
# The built-in operators keep one spot ink in every report; other names hash to one.
_KNOWN_INKS = {
    "llm-code-diff": "blue",
    "llm-code-crossover": "orange",
    "crossover": "orange",
    "llm-text-rewrite": "lilac",
    "llm-choice-rewrite": "lilac",
    "param-random-mutate": "lilac",
    "seed": "yellow",
    "params": "green",
    "param-mutate": "green",
    "optuna": "green",
}

_Contour = dict[int, int]  # generation -> row
_NODE_HEIGHT = 46
_ROW_PITCH = 58
_PLANE_TOP = 28
_COLUMN_UNITS = 1000.0
_NODE_UNITS = 760.0


_COPY_SVG = (
    "<svg viewBox='0 0 16 16' width='11' height='11' aria-hidden='true' focusable='false'>"
    "<rect x='5.5' y='5.5' width='8' height='8' fill='none' "
    "stroke='currentColor' stroke-width='1.4'/>"
    "<path d='M3.5 10.5H2.5V2.5H10.5V3.5' fill='none' stroke='currentColor' stroke-width='1.4'/>"
    "</svg>"
)


def _e(value: object) -> str:
    return escape(str(value), quote=True)


def _copy_btn(attrs: str, *, label: str = "Copy", title: str = "Copy to clipboard") -> str:
    return (
        f"<button type=button class=wb-copy-btn {attrs} title='{_e(title)}' "
        f"aria-label='{_e(title)}'>{_COPY_SVG}<span data-copy-label>{_e(label)}</span></button>"
    )


_INLINE_MD_RE = re.compile(r"(`[^`]+`|\*\*[^*]+\*\*)")


def _inline_markdown_safe(text: str) -> str:
    parts: list[str] = []
    cursor = 0
    for match in _INLINE_MD_RE.finditer(text):
        if match.start() > cursor:
            parts.append(_e(text[cursor : match.start()]))
        token = match.group(0)
        if token.startswith("`"):
            parts.append(f"<code>{_e(token[1:-1])}</code>")
        else:
            parts.append(f"<strong>{_e(token[2:-2])}</strong>")
        cursor = match.end()
    if cursor < len(text):
        parts.append(_e(text[cursor:]))
    return "".join(parts)


def _render_markdown_safe(text: str) -> str:
    """Render bounded, escaped Markdown for program.md without raw HTML passthrough."""
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    out: list[str] = []
    i = 0
    while i < len(lines):
        trimmed = lines[i].strip()
        if not trimmed:
            i += 1
            continue
        if trimmed.startswith("```"):
            code_lines: list[str] = []
            i += 1
            while i < len(lines) and not lines[i].strip().startswith("```"):
                code_lines.append(lines[i])
                i += 1
            if i < len(lines):
                i += 1
            out.append(f"<pre><code>{_e(chr(10).join(code_lines))}</code></pre>")
            continue
        hm = re.match(r"^(#{1,3})\s+(.*)$", trimmed)
        if hm:
            lvl = len(hm.group(1))
            out.append(f"<h{lvl}>{_inline_markdown_safe(hm.group(2))}</h{lvl}>")
            i += 1
            continue
        if re.match(r"^[-*]\s+", trimmed):
            items: list[str] = []
            while i < len(lines) and re.match(r"^[-*]\s+", lines[i].strip()):
                body = re.sub(r"^[-*]\s+", "", lines[i].strip())
                items.append(f"<li>{_inline_markdown_safe(body)}</li>")
                i += 1
            out.append(f"<ul>{''.join(items)}</ul>")
            continue
        if re.match(r"^\d+\.\s+", trimmed):
            items = []
            while i < len(lines) and re.match(r"^\d+\.\s+", lines[i].strip()):
                body = re.sub(r"^\d+\.\s+", "", lines[i].strip())
                items.append(f"<li>{_inline_markdown_safe(body)}</li>")
                i += 1
            out.append(f"<ol>{''.join(items)}</ol>")
            continue
        if trimmed.startswith(">"):
            qparts: list[str] = []
            while i < len(lines) and lines[i].strip().startswith(">"):
                qparts.append(re.sub(r"^>\s?", "", lines[i].strip()))
                i += 1
            out.append(f"<blockquote>{_inline_markdown_safe(' '.join(qparts))}</blockquote>")
            continue
        plines: list[str] = []
        while i < len(lines):
            cur = lines[i].strip()
            if (
                not cur
                or cur.startswith("```")
                or re.match(r"^(#{1,3})\s+", cur)
                or re.match(r"^[-*]\s+", cur)
                or re.match(r"^\d+\.\s+", cur)
                or cur.startswith(">")
            ):
                break
            plines.append(cur)
            i += 1
        out.append(f"<p>{_inline_markdown_safe(' '.join(plines))}</p>")
    return "".join(out)


def _fmt_unit(unit: str) -> str:
    cleaned = unit.strip()
    return "" if not cleaned or cleaned.lower() == "unspecified" else cleaned


def _short_candidate(identifier: str) -> str:
    return display_candidate_id(identifier)


def _humanize(name: str) -> str:
    words = name.replace("_", " ").replace("-", " ").split()
    return " ".join(words).capitalize() if words else name


def _signed(value: float) -> str:
    text = format_number(value)
    return f"+{text}" if value > 0 else text


def _milliseconds(value: float) -> str:
    decimals = 2 if value < 10 else 1 if value < 100 else 0
    return f"{value:.{decimals}f} ms"


def _percent(fraction: float) -> str:
    return f"{fraction * 100:.0f}%"


def _change(
    value: float | None, reference: float | None, direction: str | None
) -> tuple[str, str, str]:
    """Return (signed change, signed percent change, tone) of a value against a reference.

    The change keeps its real sign. Tone alone says whether that direction is an
    improvement, so a lower latency reads as a green negative number.
    """
    if (
        value is None
        or reference is None
        or not (math.isfinite(value) and math.isfinite(reference))
    ):
        return "", "", "neutral"
    scale = max(abs(value), abs(reference)) or 1.0
    step = value / scale - reference / scale
    if abs(step) < 1e-12:
        return "0", "", "neutral"
    tone = (
        "neutral"
        if direction not in ("minimize", "maximize")
        else "good"
        if (step < 0) == (direction == "minimize")
        else "danger"
    )
    amount = step * scale
    amount_text = ""
    if math.isfinite(amount):
        if 1e-4 <= scale < 1e6:
            # Same decimal places as the scores being compared: 4.909 - 4.844 reads +0.065.
            decimals = max(0, 3 - math.floor(math.log10(scale)))
            amount_text = f"{amount:+.{decimals}f}"
            if "." in amount_text:
                amount_text = amount_text.rstrip("0").rstrip(".")
            if amount_text in ("+0", "-0"):
                amount_text = _signed(amount)
        else:
            amount_text = _signed(amount)
    percent_text = ""
    if abs(reference) > 1e-12:
        percent = step * (scale / abs(reference)) * 100.0
        if math.isfinite(percent) and abs(percent) < 10000:
            percent_text = f"{percent:+.1f}%"
    return amount_text, percent_text, tone


def _render_diff_html(diff_text: str, *, max_lines: int | None = None, note: str = "") -> str:
    if not diff_text.strip():
        return (
            "<span class='wb-diff-line diff-note'>"
            f"{_e(note or 'No unified diff captured for this candidate.')}</span>"
        )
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
            f"<span class='wb-diff-line diff-note'>… {len(lines) - len(shown)} more lines "
            "in the candidate drawer</span>"
        )
    elif note:
        rendered.append(f"<span class='wb-diff-line diff-note'>{_e(note)}</span>")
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
    omitted = f"; {total - len(rows)} omitted" if isinstance(total, int) else ""
    return rows, f"{len(rows)}/{total} captured; {status}{omitted}"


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


def _operator_label(operator: str) -> str:
    """Short display label: provider:model for `operator@provider:model`, else the name.

    Suffixes after the model (for example a reasoning tier) stay in the label; the full
    operator string remains in tooltips, drawers and evidence.
    """
    _, has_at, spec = operator.partition("@")
    return spec.strip() if has_at and spec.strip() else operator


def _operator_inks(names: Iterable[str]) -> dict[str, str]:
    """Map each operator to the spot ink of its label, the same in every view of a report.

    Operators sharing a provider:model share one ink. Built-in operators claim their
    fixed ink first. Any other label prefers the ink its hash picks and falls through to
    the next free one; beyond five labels inks repeat.
    """
    by_label: dict[str, str] = {}
    unique = set(names)
    labels = {_operator_label(name) for name in unique}
    for label in sorted(labels, key=lambda label: (label not in _KNOWN_INKS, label)):
        preferred = _KNOWN_INKS.get(label)
        start = (
            _INKS.index(preferred)
            if preferred is not None
            else hashlib.sha256(label.encode("utf-8")).digest()[0] % len(_INKS)
        )
        taken = set(by_label.values())
        by_label[label] = next(
            (
                _INKS[(start + step) % len(_INKS)]
                for step in range(len(_INKS))
                if _INKS[(start + step) % len(_INKS)] not in taken
            ),
            _INKS[start],
        )
    return {name: by_label[_operator_label(name)] for name in unique}


def _operator_key(operators: Iterable[str], inks: Mapping[str, str]) -> str:
    """One legend entry per label; every full operator name stays in its tooltip."""
    grouped: dict[str, list[str]] = {}
    for name in sorted(set(operators)):
        grouped.setdefault(_operator_label(name), []).append(name)
    return "".join(
        f"<span title='{_e(', '.join(names))}'>{_ink_square(inks.get(names[0], 'none'))}"
        f"{render_llm_marks_html(names[0])}{_e(label)}</span>"
        for label, names in sorted(grouped.items())
    )


def _ink_square(ink: str, title: str = "") -> str:
    label = f" title='{_e(title)}'" if title else ""
    return f"<i class=wb-ink data-ink={ink}{label}></i>"


@dataclass
class _Graph:
    """Captured parent relationships only; nothing here is inferred from scores."""

    rows: list[JsonObject]
    scope: str
    by_id: dict[str, JsonObject]
    known: list[tuple[str, str]]
    missing: list[tuple[str, str]]
    depth: dict[str, int]
    cyclic: bool
    primary: dict[str, str]


def _build_graph(research: JsonObject) -> _Graph:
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
    cyclic = bool(pending)
    depth.update(dict.fromkeys(pending, 0))
    # A candidate's layout parent is its deepest captured parent, so a tree edge
    # always spans exactly one generation; other parents are drawn as cross links.
    primary: dict[str, str] = {}
    if not cyclic:
        for row in rows:
            captured = [p for p in dict.fromkeys(row.get("parent_ids", [])) if p in by_id]
            if captured:
                primary[row["id"]] = max(captured, key=lambda parent: depth[parent])
    return _Graph(rows, scope, by_id, known, missing, depth, cyclic, primary)


@dataclass
class _Cand:
    cid: str
    short: str
    alias_scoped: bool = False
    score: float | None = None
    rank: int | None = None
    operator: str = ""
    ink: str = "none"
    state: str = ""
    status: str = "ok"
    selected: bool = False
    gen: int = 0
    primary: str | None = None
    parents: list[str] = field(default_factory=list)
    has_parents: bool = False
    summary: str = ""
    failing: list[str] = field(default_factory=list)
    cases: list[tuple[str, bool]] = field(default_factory=list)
    median_ms: float | None = None
    pass_rate: float | None = None
    extra: dict[str, float] = field(default_factory=dict)
    exec_seconds: float | None = None
    trial_no: int | None = None
    hours: float | None = None
    diff: str = ""
    diff_omitted: int = 0
    params: str = ""

    @property
    def score_text(self) -> str:
        return format_number(self.score) if self.score is not None else ""

    @property
    def tests(self) -> tuple[int, int] | None:
        if not self.cases:
            return None
        return sum(1 for _, passed in self.cases if passed), len(self.cases)


def _tests_strip(cand: _Cand) -> str:
    """Filled squares for passed cases, hollow for failed, in the evaluator's order."""
    counts = cand.tests
    if counts is None:
        if cand.pass_rate is None:
            return ""
        return (
            "<span class=wb-tests><span class=wb-tests-count>"
            f"{_percent(cand.pass_rate)}</span></span>"
        )
    passed, total = counts
    failing = [name for name, ok in cand.cases if not ok]
    label = f"{passed}/{total} tests passed" + (
        "; failing: " + ", ".join(failing[:8]) if failing else ""
    )
    squares = "".join(f"<i data-pass={'true' if ok else 'false'}></i>" for _, ok in cand.cases[:24])
    more = f"<span class=wb-tests-count>+{total - 24}</span>" if total > 24 else ""
    return (
        f"<span class=wb-tests role=img aria-label='{_e(label)}' title='{_e(label)}'>"
        f"{squares}{more}<span class=wb-tests-count>{passed}/{total}</span></span>"
    )


def _metric_rows(
    cand: _Cand,
    reference: _Cand | None,
    kind: str,
    metric: MetricDefinition,
    unit: str,
) -> list[dict[str, Any]]:
    """Humanized metric rows with a signed change against the candidate's reference."""
    rows: list[dict[str, Any]] = []

    def add(
        key: str,
        label: str,
        value: float | None,
        text: str,
        direction: str | None,
        other: float | None,
        style: str = "",
    ) -> None:
        if value is None or not math.isfinite(value):
            return
        amount, percent, tone = _change(value, other, direction)
        if not amount and not percent:
            delta = ""
        elif amount == "0":
            delta = f"no change vs {kind}"
        elif style == "pct" and other is not None:
            delta = f"{(value - other) * 100:+.1f} pts vs {kind}"
        elif key == metric.name:
            delta = f"{amount or percent} vs {kind}"
        else:
            delta = f"{percent or amount} vs {kind}"
        row: dict[str, Any] = {
            "k": key,
            "label": label,
            "v": value,
            "text": text,
            "dir": {"maximize": "max", "minimize": "min"}.get(direction or "", ""),
            "delta": delta,
            "tone": tone,
        }
        if style:
            row["fmt"] = style
        rows.append(row)

    suffix = f" {unit}" if unit else ""
    add(
        metric.name,
        _humanize(metric.name),
        cand.score,
        f"{cand.score_text}{suffix}",
        metric.direction,
        reference.score if reference else None,
    )
    if cand.median_ms is not None:
        add(
            "median_ms",
            "Median latency",
            cand.median_ms,
            _milliseconds(cand.median_ms),
            "minimize",
            reference.median_ms if reference else None,
        )
    if cand.pass_rate is not None:
        counts = cand.tests
        text = _percent(cand.pass_rate) + (f" ({counts[0]}/{counts[1]})" if counts else "")
        add(
            "pass_rate",
            "Pass rate",
            cand.pass_rate,
            text,
            "maximize",
            reference.pass_rate if reference else None,
            "pct",
        )
    for key, value in cand.extra.items():
        base, _, tail = key.rpartition("_")
        unit_tail = {"ms": " ms", "s": " s", "seconds": " s"}.get(tail, "") if base else ""
        add(
            key,
            _humanize(base if unit_tail else key),
            value,
            f"{format_number(value)}{unit_tail}",
            None,
            reference.extra.get(key) if reference else None,
        )
    return rows


def _reference(
    cand: _Cand, cands: dict[str, _Cand], reference_cid: str | None, reference_kind: str
) -> tuple[_Cand | None, str]:
    """A candidate is compared with its layout parent, else with the baseline or first receipt."""
    parent = cands.get(cand.primary) if cand.primary else None
    if parent is not None and parent.score is not None:
        return parent, "parent"
    base = cands.get(reference_cid) if reference_cid else None
    if base is not None and base is not cand and base.score is not None:
        return base, reference_kind
    return None, reference_kind


def _track_at(value: float, scale: float, low: float, span: float) -> float:
    """Percent along a zero-based score track; values are normalized first to avoid overflow."""
    return max(0.0, min(100.0, (value / scale - low) / span * 100.0))


def _xml_lines(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _page_title(kicker: str, title: str, meta: str) -> str:
    return (
        "<div class=wb-page-title><div>"
        f"<div class=op-meta>{kicker}</div><h1>{_e(title)}</h1></div>"
        f"<div class='op-meta wb-page-meta'>{_e(meta)}</div></div>"
    )


def _hill_climb_panel(
    run: PlotRun,
    metric: MetricDefinition,
    *,
    cands: dict[str, _Cand],
    inks: dict[str, str],
    crop_idle_tail: bool = False,
) -> tuple[str, str]:
    """Return (progress panel, provenance text). The plot is the native Overprint layout."""
    plot = build_time_plot(run, metric, crop_idle_tail=crop_idle_tail)
    for dot in plot.svg.iter("g"):
        eval_id = dot.attrib.get("data-evaluation")
        if eval_id is None:
            continue
        label = dot.findtext("title") or "Observation"
        point = next(p for p in run.points if p.evaluation_id == eval_id)
        cand = cands.get(point.candidate_id)
        dot.set("data-observation", eval_id)
        dot.set("data-detail-candidate", point.candidate_id)
        dot.set("data-ink", cand.ink if cand else "none")
        dot.set("tabindex", "0")
        dot.set("role", "button")
        dot.set("aria-label", _xml_lines(label))
        # Playback reveals each observation at its plotted elapsed position.
        dot.set("data-at", f"{min(1.0, max(0.0, point.hours / plot.x_max_hours)):.6f}")
        if math.isfinite(point.value):
            dot.set("data-value", repr(point.value))
    chart = _xml_lines(tostring(plot.svg, encoding="unicode"))
    unit_clean = _fmt_unit(metric.unit)
    unit_suffix = f" {unit_clean}" if unit_clean else ""
    status = "complete" if run.history_complete else "INCOMPLETE"
    baseline = (
        f"Original baseline: {run.baseline.value:.6g}{unit_suffix} (dashed)."
        if run.baseline
        else "Original baseline unavailable for this cohort/time window."
    )
    if not run.selections:
        selection_note = ""
    elif plot.selection_drawn:
        selection_note = (
            "<p class=wb-panel-sub>Dotted line: recorded selection score "
            "at each selection event.</p>"
        )
    else:
        selection_note = (
            "<p class=wb-panel-sub>Every recorded selection scored the best observed value "
            "at its selection time, so no separate selection trace is drawn.</p>"
        )
    audit_html = (
        "<p class=wb-panel-sub>Dots: chronological evaluation receipts. Steps: running best "
        "observed for this campaign only, not a confirmed winner or parent relationship.</p>"
        + selection_note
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
    key = ["<span data-key=best>Best observed</span>"]
    if plot.baseline:
        key.append("<span data-key=baseline>Baseline</span>")
    if plot.selection_drawn:
        key.append("<span data-key=selection>Recorded selection</span>")
    plotted_operators = sorted(
        {
            cands[point.candidate_id].operator
            for point in run.points
            if point.candidate_id in cands and cands[point.candidate_id].operator
        }
    )
    key.append(_operator_key(plotted_operators, inks))
    labels = ""
    if plot.best is not None:
        best_value, best_at = plot.best
        place = "below" if best_at < 9 else "above"
        labels += (
            f"<span class=wb-plot-label data-label=best data-place={place} "
            f"style='top:{best_at:.2f}%'>best {format_number(best_value)}</span>"
        )
        if plot.baseline is not None and abs(plot.baseline[1] - best_at) > 1e-6:
            base_value, base_at = plot.baseline
            # Keep the two direct labels apart when the lines run close together.
            base_place = "below" if 0 <= base_at - best_at < 14 or base_at < 9 else "above"
            if place == "below" and 0 <= best_at - base_at < 14:
                base_place = "above"
            labels += (
                f"<span class=wb-plot-label data-label=baseline data-place={base_place} "
                f"style='top:{base_at:.2f}%'>baseline {format_number(base_value)}</span>"
            )
    width = max((len(label) for label, _ in plot.y_ticks), default=1)
    y_ticks = "".join(
        f"<span style='top:{at:.2f}%'>{_e(label)}</span>" for label, at in plot.y_ticks
    )
    x_ticks = "".join(
        f"<span style='left:{at:.2f}%'"
        + (" data-edge=end" if at > 96 else " data-edge=start" if at < 4 else "")
        + f">{_e(label)}</span>"
        for label, at in plot.x_ticks
    )
    metric_hdr = (
        f"{metric.name} [{unit_clean}] · {metric.direction}"
        if unit_clean
        else f"{metric.name} · {metric.direction}"
    )
    body = (
        "<div class='op-plot wb-plot'>"
        f"<div class='op-scale wb-scale' aria-hidden=true style='min-width:{width}ch'>"
        f"{y_ticks}</div>"
        f"<div class='op-graph wb-graph'>{chart}{labels}</div>"
        "<span></span>"
        f"<div class='op-ticks wb-xticks' aria-hidden=true>{x_ticks}</div></div>"
        if plot.plotted
        else "<p class=wb-empty>No eligible timed observations in the selected cohort</p>"
    )
    panel_html = (
        "<section class='wb-panel wb-chart-panel'><div class=wb-panel-head>"
        "<h2 class=wb-panel-title>Progress over time</h2>"
        f"<div class='chart-key wb-chart-key'>{''.join(key)}</div></div>"
        "<figure class='op-chart wb-chart score time-plot'"
        + (
            f" data-playback data-direction={_e(metric.direction)} "
            f"data-xmax-seconds={plot.x_max_hours * 3600:.3f}"
            if plot.plotted
            else ""
        )
        + f">{body}"
        + (
            "<div class=wb-playback>"
            "<button type=button class='op-button wb-play' data-playback-play "
            "aria-pressed=false>Play</button>"
            "<input type=range min=0 max=1000 step=1 value=1000 data-playback-range "
            "aria-label='Replay progress from the first observation'>"
            "<span class=wb-playback-readout data-playback-readout aria-live=polite></span>"
            "</div>"
            if plot.plotted
            else ""
        )
        + "<figcaption class=wb-chart-foot>"
        f"<span>{_e(metric_hdr)} · elapsed {plot.x_caption} since campaign creation</span>"
        f"<span>{run.included}/{run.total} receipts · select a dot to inspect</span>"
        "<button type=button class=wb-link data-open-audit>Audit</button>"
        "</figcaption></figure></section>"
    )
    return panel_html, audit_html


def _lineage_rows(
    graph: _Graph, highlighted: set[str], first_seq: dict[str, int]
) -> dict[str, int]:
    """Assign rows so each generation column stays compact and no tree edge crosses another.

    A parent shares the row of its first child; highlighted candidates sort first,
    so the traced ancestry runs along the top as a straight spine. Every further
    child subtree drops just far enough to clear what is already placed in the
    generations they share, so a long chain with short side branches needs two
    rows, not one row per leaf.
    """
    index_of = {row["id"]: index for index, row in enumerate(graph.rows)}

    def order(cid: str) -> tuple[bool, int, int]:
        return cid not in highlighted, first_seq.get(cid, 10**12), index_of[cid]

    children: dict[str, list[str]] = {}
    for cid in sorted(graph.by_id, key=order):
        parent = graph.primary.get(cid)
        if parent is not None:
            children.setdefault(parent, []).append(cid)

    def merge(
        rows: dict[str, int],
        top: _Contour,
        bottom: _Contour,
        block: tuple[dict[str, int], _Contour, _Contour],
        *,
        first: bool,
    ) -> None:
        block_rows, block_top, block_bottom = block
        shift = 0
        if not first:
            shift = max(
                [1] + [bottom[gen] - block_top[gen] + 1 for gen in block_top if gen in bottom]
            )
        for cid, row in block_rows.items():
            rows[cid] = row + shift
        for gen, row in block_top.items():
            top[gen] = min(top.get(gen, row + shift), row + shift)
        for gen, row in block_bottom.items():
            bottom[gen] = max(bottom.get(gen, row + shift), row + shift)

    def place(cid: str) -> tuple[dict[str, int], _Contour, _Contour]:
        gen = graph.depth[cid]
        rows, top, bottom = {cid: 0}, {gen: 0}, {gen: 0}
        for position, kid in enumerate(children.get(cid, [])):
            merge(rows, top, bottom, place(kid), first=position == 0)
        return rows, top, bottom

    row_of: dict[str, int] = {}
    forest_top: _Contour = {}
    forest_bottom: _Contour = {}
    roots = sorted((cid for cid in graph.by_id if cid not in graph.primary), key=order)
    for position, root in enumerate(roots):
        merge(row_of, forest_top, forest_bottom, place(root), first=position == 0)
    return row_of


def _rail_step(cand: _Cand, step: dict[str, str]) -> str:
    marks = render_llm_marks_html(cand.operator)
    return (
        "<li class=wb-rail-step><button type=button class=wb-rail-btn "
        f"data-select-candidate='{_e(cand.cid)}'>{_ink_square(cand.ink)}"
        f"<span class=wb-rail-id>{_e(cand.short)}</span>"
        f"<strong class=number>{_e(cand.score_text or 'unscored')}</strong>"
        f"<span class=wb-rail-meta title='{_e(cand.operator)}'>{marks}"
        f"{_e(_operator_label(cand.operator) or 'no operator')} · gen {cand.gen}</span>"
        f"<span class=wb-delta data-tone={step['tone']}>{_e(step['text'])}</span>"
        "</button></li>"
    )


def _lineage(
    graph: _Graph,
    cands: dict[str, _Cand],
    steps: dict[str, dict[str, str]],
    descriptions: dict[str, str],
    selected: set[str],
    claim: str,
    focus: str,
    *,
    first_seq: dict[str, int],
    inks: dict[str, str],
) -> tuple[str, str]:
    """Return (lineage body, provenance text): generations on X, branches on Y."""
    rows, known = graph.rows, graph.known
    highlighted = set(selected)
    for _ in rows:
        highlighted.update(parent for parent, child in known if child in highlighted)
    if graph.cyclic:
        highlighted.clear()
        claim = "Cyclic captured lineage; selection path unavailable"
        focus = ""
    row_of = _lineage_rows(graph, highlighted, first_seq)
    generations = max(graph.depth.values(), default=0) + 1
    lanes = max(row_of.values(), default=0) + 1
    height = _PLANE_TOP + lanes * _ROW_PITCH

    def left(cid: str) -> float:
        return graph.depth[cid] * _COLUMN_UNITS

    def middle(cid: str) -> float:
        return _PLANE_TOP + row_of[cid] * _ROW_PITCH + _NODE_HEIGHT / 2

    svg = Element(
        "svg",
        {
            "xmlns": "http://www.w3.org/2000/svg",
            "class": "wb-net-edges",
            "viewBox": f"0 0 {generations * _COLUMN_UNITS:g} {height}",
            "preserveAspectRatio": "none",
            "aria-hidden": "true",
            "data-cyclic": str(graph.cyclic).lower(),
        },
    )
    gap = (_COLUMN_UNITS - _NODE_UNITS) / 2
    latest_generation = generations - 1
    drawn = []
    for parent, child in known:
        age = latest_generation - graph.depth[child] if not graph.cyclic else 0
        opacity = max(0.45, 0.9 * 0.85**age)
        x1, y1 = left(parent) + _NODE_UNITS, middle(parent)
        x2, y2 = left(child), middle(child)
        if graph.primary.get(child) == parent or x2 - x1 <= _COLUMN_UNITS:
            # One generation apart: a single elbow through the gap between columns.
            turn = x2 - gap if x2 > x1 else x1 + gap
            path = f"M {x1:.2f} {y1:.2f} H {turn:.2f} V {y2:.2f} H {x2:.2f}"
        else:
            # A cross link over several generations runs between rows, never through a chip.
            lane = y2 - _ROW_PITCH / 2
            path = (
                f"M {x1:.2f} {y1:.2f} H {x1 + gap:.2f} V {lane:.2f} "
                f"H {x2 - gap:.2f} V {y2:.2f} H {x2:.2f}"
            )
        active = parent in highlighted and child in highlighted
        attributes = {
            "d": path,
            "fill": "none",
            "stroke": "#168273" if active else "#bbc1bd",
            "stroke-width": "2.5" if active else "1",
            "stroke-opacity": "0.95" if active else f"{opacity:.4f}",
            "vector-effect": "non-scaling-stroke",
            "data-parent": parent,
            "data-child": child,
            "data-generation-age": str(age),
            "data-opacity": f"{opacity:.4f}",
            "data-highlighted": str(active).lower(),
        }
        scored = cands[parent].score is not None and cands[child].score is not None
        if not scored:
            attributes["stroke-dasharray"] = "3 4"
        title = (
            f"Parent {parent} → child {child}; captured generation age {age}; "
            f"muted opacity {opacity:.4f}; highlighted opacity 0.95"
            if not graph.cyclic
            else f"Parent {parent} → child {child}; cyclic lineage; age unavailable"
        )
        drawn.append((active, attributes, title))
    # Paint the traced ancestry last so it stays on top of muted branches.
    for _, attributes, title in sorted(drawn, key=lambda item: item[0]):
        SubElement(SubElement(svg, "path", attributes), "title").text = title
    nodes = []
    for cid in sorted(graph.by_id, key=lambda item: (graph.depth[item], row_of[item])):
        cand = cands[cid]
        top = _PLANE_TOP + row_of[cid] * _ROW_PITCH
        step = steps[cid]
        detail = cand.score_text or "unscored"
        if cand.score is not None and step["tone"] != "neutral":
            detail += f" · {step['text'].split(' ', 1)[0]}"
        nodes.append(
            "<button type=button class='op-node chart-node' "
            f"data-candidate='{_e(cid)}' data-open-drawer=1 data-gen={graph.depth[cid]} "
            f"data-on-path={'true' if cid in highlighted else 'false'} "
            f"data-unscored={'true' if cand.score is None else 'false'} "
            f"aria-pressed={'true' if cid == focus else 'false'} "
            f"aria-label='{_e(descriptions[cid])}' title='{_e(descriptions[cid])}' "
            f"style='left:calc(100% * {graph.depth[cid]} / {generations});top:{top}px;"
            f"width:calc({_NODE_UNITS / _COLUMN_UNITS * 100:g}% / {generations})'>"
            f"<span class=wb-ink data-ink={cand.ink}></span>"
            f"<b>{render_llm_marks_html(cand.operator)}"
            f"<span class=wb-node-name>{_e(cand.short)}</span></b>"
            f"<small>{_e(detail)}</small></button>"
        )
    labels = "".join(
        f"<span class='op-meta wb-gen-label' "
        f"style='left:calc(100% * {generation} / {generations})'>"
        f"Gen {generation}{' · root' if generation == 0 else ''}</span>"
        for generation in range(generations)
    )
    omitted = sum(row.get("parent_ids_complete") is False for row in rows)
    missing_list = "".join(
        f"<li><code>{_e(parent)}</code> → <code>{_e(child)}</code></li>"
        for parent, child in graph.missing
    )
    audit_block = (
        f"<p class=wb-panel-sub>{_e(graph.scope)}. All {len(rows)} captured candidates shown; "
        f"{len(known)} captured parent edges, {len(graph.missing)} missing-parent references; "
        f"{omitted} truncated parent lists.</p>"
        "<p class=wb-panel-sub>Connectors: explicit parent → child only, parent on the left. "
        "Older generations fade; highlighted ancestry stays visible.</p>"
        + (
            "<details class=op-details><summary>Missing parents (not invented)</summary>"
            f"<ul>{missing_list}</ul></details>"
            if graph.missing
            else ""
        )
    )
    chain: list[str] = []
    cursor: str | None = focus if focus in graph.by_id else None
    while cursor is not None and cursor not in chain:
        chain.insert(0, cursor)
        cursor = graph.primary.get(cursor)
    rail = "".join(_rail_step(cands[cid], steps[cid]) for cid in chain)
    operators = sorted({cands[cid].operator for cid in graph.by_id if cands[cid].operator})
    key = _operator_key(operators, inks)
    unscored = sum(1 for cid in graph.by_id if cands[cid].score is None)
    if unscored:
        key += "<span data-key=unscored>Unscored / failed · no score inferred</span>"
    # Reserve an untruncated monospace label plus the chip ink, LLM logo, padding and borders.
    # Short named fixtures retain their original column spacing.
    name_length = max(
        (len(cand.short) for cand in cands.values() if is_three_word_id(cand.short)), default=0
    )
    logo_pad = max(
        (
            38 if len(brands) > 1 else 20 if brands else 0
            for cand in cands.values()
            for brands, _ in (resolve_llm_brands(cand.operator),)
        ),
        default=0,
    )
    column_width = max(
        200, math.ceil((name_length * 8 + 40 + logo_pad) * _COLUMN_UNITS / _NODE_UNITS)
    )
    zoom_tools = (
        "<div class=wb-net-tools role=toolbar aria-label='Lineage zoom'>"
        "<button type=button data-net-zoom=out aria-label='Zoom out' "
        "title='Zoom out (−)'>−</button>"
        "<button type=button data-net-zoom=reset data-net-zoom-level "
        "aria-label='Reset zoom to 100%' title='Reset zoom (0)'>100%</button>"
        "<button type=button data-net-zoom=in aria-label='Zoom in' title='Zoom in (+)'>+</button>"
        "<button type=button data-net-zoom=fit title='Fit to screen (F)'>Fit</button>"
        "<button type=button data-net-zoom=focus title='Center the selected candidate (C)'>"
        "Center</button></div>"
    )
    plane = (
        "<div class='op-network wb-lineage lineage'>"
        f"{zoom_tools}"
        "<div class=op-net-viewport tabindex=0 role=group "
        "aria-label='Candidate lineage: generations left to right. "
        "Pinch or Ctrl/⌘ + scroll to zoom; drag or scroll to pan.'>"
        "<div class=wb-net-zoom>"
        f"<div class='op-net-plane wb-net-plane' style='min-width:{generations * column_width}px;"
        f"max-width:{generations * max(340, column_width)}px;height:{height}px'>"
        f"{labels}{tostring(svg, encoding='unicode')}{''.join(nodes)}</div></div></div></div>"
        if rows
        else "<p class=wb-empty>No captured candidate lineage.</p>"
    )
    body = (
        "<div class=wb-lineage-grid>"
        "<section class=wb-panel><div class=wb-panel-head>"
        "<h2 class=wb-panel-title>Generations</h2>"
        f"<div class='chart-key wb-chart-key'><span data-key=best>Traced ancestry</span>{key}"
        "</div></div>"
        f"{plane}"
        f"<div class=wb-chart-foot><span>{len(rows)} candidates · {len(known)} parent edges · "
        f"{generations if rows else 0} generations · select a chip to trace its ancestry</span>"
        "<button type=button class=wb-link data-open-audit>Provenance</button></div></section>"
        "<aside class='wb-panel wb-rail' aria-label='Ancestry rail'><div class=wb-panel-head>"
        "<h2 class=wb-panel-title>Ancestry</h2></div>"
        f"<p class=wb-panel-sub data-lineage-claim>{_e(claim)}</p>"
        f"<ol class=wb-rail-list data-rail-list>{rail}</ol>"
        + (
            ""
            if rail
            else "<p class=wb-panel-sub>Select a candidate chip to list each parent → "
            "child step and its score change.</p>"
        )
        + "</aside></div>"
    )
    return body, audit_block


_CLIP = re.compile(r"\s*(?:\.\.\.|…)$")


def _candidate_links(
    cands: Mapping[str, _Cand], *, complete: bool = True
) -> dict[str, tuple[str, str]]:
    """Map recognizable prose candidate tokens to ``(stored_cid, display_label)``."""
    links: dict[str, tuple[str, str]] = {}
    ambiguous: set[str] = set()

    def add(token: str, cid: str, label: str) -> None:
        previous = links.get(token)
        if previous is not None and previous[0] != cid:
            ambiguous.add(token)
        else:
            links[token] = (cid, label)

    for cid, cand in cands.items():
        hex_prefix = legacy_hex_prefix(cid)
        if hex_prefix is not None:
            raw = cid.split("-candidate-")[-1]
            tokens = (
                (cid, raw, hex_prefix, cand.short)
                if complete
                else (cid, cand.short)
                if cand.alias_scoped
                else (cid,)
            )
            for token in tokens:
                add(token, cid, cand.short)
            continue
        # Only link tokens that read as identifiers, never ordinary words.
        for token in (cid, cand.short) if complete or cand.alias_scoped else (cid,):
            if is_three_word_id(token) or (
                len(token) >= 6 and any(char.isdigit() for char in token)
            ):
                add(token, cid, token)
    # Never pick the first candidate when a legacy prefix or display alias is shared.
    links = {token: entry for token, entry in links.items() if token not in ambiguous}
    # Exact named IDs always outrank another candidate's derived alias.
    for cid, cand in cands.items():
        if (
            legacy_hex_prefix(cid)
            or is_three_word_id(cid)
            or (len(cid) >= 6 and any(char.isdigit() for char in cid))
        ):
            links[cid] = (cid, cand.short)
    return links


def _prose(text: str, links: Mapping[str, tuple[str, str]]) -> str:
    """Escape memory prose, link candidate IDs, and mark text that was clipped upstream."""
    clipped = bool(_CLIP.search(text))
    if clipped:
        # The stored note ends inside a word; end on the last whole word instead.
        text = _CLIP.sub("", text)
        head, _, _ = text.rpartition(" ")
        text = (head or text).rstrip(" (,;:-")
    parts = []
    cursor = 0
    for match in re.finditer(r"[A-Za-z0-9][A-Za-z0-9_.-]{5,}", text):
        token = match.group(0).rstrip(".")
        entry = links.get(token)
        if entry is None:
            continue
        target, label = entry
        parts.append(_e(text[cursor : match.start()]))
        parts.append(
            f"<button type=button class=wb-cid data-select-candidate='{_e(target)}' "
            f"title='Open candidate {_e(target)}'>{_e(label)}</button>"
        )
        cursor = match.start() + len(token)
    parts.append(_e(text[cursor:]))
    if clipped:
        parts.append(
            " <span class=wb-clipped title='This note was clipped when the search memory "
            "was recorded; the report cannot recover the rest.'>… clipped at capture</span>"
        )
    return "".join(parts)


def _brain_rows(items: Sequence[str], tone: str, links: Mapping[str, tuple[str, str]]) -> str:
    return "".join(
        f"<li class=wb-brain-item data-tone={tone}><i class=wb-tone></i>"
        f"<p>{_prose(item, links)}</p></li>"
        for item in items
    )


def _brain_sections(
    pad: JsonObject,
    groups: Sequence[tuple[str, str, str]],
    links: Mapping[str, tuple[str, str]],
) -> str:
    sections = []
    for key, heading, tone in groups:
        items = [item for item in pad.get(key) or [] if isinstance(item, str)]
        if items:
            sections.append(
                f"<h3 class=wb-section-kicker>{heading} "
                f"<span class=op-meta>{len(items)}</span></h3>"
                f"<ul class=wb-brain-list>{_brain_rows(items, tone, links)}</ul>"
            )
    return "".join(sections)


def _render_brain_view(
    brain: JsonObject,
    links: Mapping[str, tuple[str, str]],
    inks: dict[str, str],
    *,
    run_operators: Sequence[str] = (),
) -> str:
    if not brain:
        return (
            "<section class=wb-panel><div class=wb-panel-head>"
            "<h2 class=wb-panel-title>No search checkpoints recorded yet</h2></div>"
            "<p class=wb-empty>"
            "This capture does not contain distilled scratchpad memory, evolved program history, "
            "or adaptive search telemetry yet. Enable scratchpad refresh, program evolution, or "
            "adaptive exploration in your campaign spec to populate this view."
            "</p></section>"
        )
    pad = brain.get("scratchpad") if isinstance(brain.get("scratchpad"), dict) else None
    primary = ""
    negative = ""
    if pad:
        primary = _brain_sections(
            pad,
            (
                ("confirmed_insights", "Confirmed insights", "good"),
                ("working_hypotheses", "Working hypotheses", "open"),
                ("next_directions", "Next directions", "next"),
            ),
            links,
        )
        negative = _brain_sections(
            pad,
            (
                ("pivot_directives", "Roofline &amp; architecture pivots", "open"),
                ("killed_hypotheses", "Killed hypotheses (do not retry)", "danger"),
                ("dead_ends", "Confirmed dead ends", "danger"),
                ("prior_kb_notes", "Cross-run KB findings", "good"),
            ),
            links,
        )
    side: list[str] = []

    prog = brain.get("program") if isinstance(brain.get("program"), dict) else None
    if prog and prog.get("history"):
        history = prog["history"]
        active_ver = prog.get("active_version")
        best_ver = prog.get("best_version")
        best_hr = prog.get("best_hit_rate")
        # Open on the version the search is actually running, not the newest draft.
        default_entry = next(
            (entry for entry in history if entry.get("version", 0) == active_ver), history[-1]
        )
        ver_btns = []
        for entry in history:
            ver = entry.get("version", 0)
            hr = entry.get("hit_rate")
            tags = [_percent(hr) if isinstance(hr, (int, float)) else "unrated"]
            if ver == active_ver:
                tags.append("active")
            if ver == best_ver:
                tags.append("best")
            ver_btns.append(
                f"<button type=button class=op-button data-prog-ver='{_e(ver)}' "
                f"aria-pressed='{'true' if entry is default_entry else 'false'}'>"
                f"v{_e(ver)} · {' · '.join(tags)}</button>"
            )
        history_payload = [
            {
                "version": entry.get("version", 0),
                "rationale": str(entry.get("rationale") or ""),
                "content": str(entry.get("content") or ""),
            }
            for entry in history
        ]
        history_json = json.dumps(history_payload, separators=(",", ":")).replace("<", "\\u003c")
        default_content = str(default_entry.get("content") or "")
        best_txt = f" at {_percent(best_hr)} hit rate" if isinstance(best_hr, (int, float)) else ""
        side.append(
            "<section class=wb-panel data-program-switcher><div class=wb-panel-head>"
            "<h2 class=wb-panel-title>Evolved program.md</h2>"
            f"<span class=wb-panel-sub>active v{_e(active_ver)} · best v{_e(best_ver)}"
            f"{best_txt}</span></div>"
            "<div class=wb-prog-toolbar>"
            f"<div class=wb-prog-versions>{''.join(ver_btns)}</div>"
            "<div class=wb-prog-actions>"
            "<div class=wb-prog-versions role=group aria-label='Program display mode'>"
            "<button type=button class=op-button data-prog-mode=formatted aria-pressed=true>"
            "Formatted</button>"
            "<button type=button class=op-button data-prog-mode=raw aria-pressed=false>"
            "Raw</button></div>"
            + _copy_btn("data-copy-program", title="Copy program.md")
            + "</div></div>"
            f"<p class=wb-prog-meta data-prog-rationale-view>"
            f"{_e(default_entry.get('rationale', ''))}</p>"
            f"<div class=wb-md data-prog-md-view>{_render_markdown_safe(default_content)}</div>"
            f"<pre class=op-log data-prog-raw-view hidden>{_e(default_content)}</pre>"
            f"<script type=application/json data-program-history>{history_json}</script>"
            "</section>"
        )
    if negative:
        side.append(
            "<section class=wb-panel><div class=wb-panel-head>"
            "<h2 class=wb-panel-title>Dead ends, kills &amp; pivots</h2>"
            "<span class=wb-panel-sub>Negative memory &amp; guardrails</span></div>"
            f"{negative}</section>"
        )

    ops = brain.get("operators") or []
    adaptive = brain.get("adaptive") if isinstance(brain.get("adaptive"), dict) else None
    llm_summary = collect_llm_summary(
        [*(str(op.get("name", "")) for op in ops if isinstance(op, dict)), *run_operators]
    )
    if ops or adaptive or llm_summary:
        telemetry = []
        if llm_summary:
            summary_items = "".join(
                f"<span class=wb-brain-model-item>"
                f"{render_resolved_marks_html(brands, label)}<span>{_e(label)}</span></span>"
                for brands, label in llm_summary
            )
            telemetry.append(
                f"<div class=wb-brain-models data-brain-models>"
                f"<span class=wb-stat-label>Models</span>{summary_items}</div>"
            )
        if ops:
            op_rows = []
            for op in ops:
                name = str(op.get("name", "unknown"))
                hits = int(op.get("hits", 0))
                trials = max(1, int(op.get("trials", 1)))
                pct = round(100.0 * hits / trials)
                marks = render_llm_marks_html(name)
                name_inner = (
                    f"{marks}<span class=wb-op-label>{_e(name)}</span>" if marks else _e(name)
                )
                op_rows.append(
                    f"<div class=wb-op-row>{_ink_square(inks.get(name, 'none'))}"
                    f"<span class=wb-op-name>{name_inner}</span>"
                    f"<span class=op-track><b style='width:{pct}%'></b></span>"
                    f"<span class=number>{hits}/{trials}</span>"
                    f"<strong class=number>{pct}%</strong></div>"
                )
            telemetry.append(
                "<h3 class=wb-section-kicker>Operator hit rates "
                "<span class=op-meta>recent window</span></h3>"
                f"<div class=wb-op-list>{''.join(op_rows)}</div>"
            )
        if adaptive:
            exp = adaptive.get("exploration_rate")
            vel = adaptive.get("velocity")
            cells = (
                ("Exploration", _percent(exp) if isinstance(exp, (int, float)) else "—"),
                ("Stagnation", str(adaptive.get("stagnation_count", 0))),
                ("Velocity", f"{vel:+.4g}" if isinstance(vel, (int, float)) else "—"),
            )
            telemetry.append(
                "<h3 class=wb-section-kicker>Adaptive search</h3><div class=wb-delta-strip>"
                + "".join(
                    f"<div class=wb-delta-cell><span class=wb-stat-label>{label}</span>"
                    f"<strong class='wb-delta-value number'>{_e(value)}</strong></div>"
                    for label, value in cells
                )
                + "</div>"
            )
        side.append(f"<div class=wb-ops>{''.join(telemetry)}</div>")
    scratch = (
        "<section class='wb-panel wb-scratch'><div class=wb-panel-head>"
        "<h2 class=wb-panel-title>Research scratchpad</h2>"
        f"<span class=wb-panel-sub>{_e(brain.get('scratchpad_rounds', 0))} refresh rounds · "
        f"{_e(brain.get('result_count', 0))} observations</span></div>"
        + (primary or "<p class=wb-empty>No distilled insights recorded yet.</p>")
        + "</section>"
    )
    grid_cls = "wb-brain-grid is-program-first" if (not primary and side) else "wb-brain-grid"
    return f"<div class='{grid_cls}'>{scratch}<div class=wb-brain-col>{''.join(side)}</div></div>"


def _trial_browser(inks: Mapping[str, str] | None = None) -> str:
    inks_attr = _e(json.dumps(dict(inks or {}), separators=(",", ":")))
    return (
        f"<section class='wb-panel wb-trials' data-trial-browser data-inks='{inks_attr}'>"
        "<div class=wb-panel-head><h2 class=wb-panel-title>Browse trials</h2></div>"
        "<div class=op-row role=search>"
        "<label class=op-field>Search exact IDs, aliases, or substrings "
        "<input class=op-input data-browse-query maxlength=200 type=search></label>"
        "<button type=button class=op-button data-browse-search>"
        "Search / first page</button></div>"
        "<p class=op-meta data-browse-scope role=status>Offline captured subset only</p>"
        "<div class=op-scroll><table class=op-table><thead><tr>"
        "<th>Candidate / inspect</th><th>Operator</th><th>Trial ID</th>"
        "<th>Status</th><th>Score</th>"
        "</tr></thead><tbody></tbody></table></div>"
        "<button type=button class=op-button data-browse-next disabled>Next page</button>"
        "<div class=wb-browse-detail-wrap data-browse-detail-wrap hidden>"
        "<div class=wb-code-head>"
        "<span class=wb-panel-sub data-browse-detail-label>Trial JSON</span>"
        + _copy_btn("data-copy-browse-detail", title="Copy trial JSON")
        + "</div><pre class=wb-diff data-browse-detail hidden></pre></div></section>"
    )


def _receipt_order(item: JsonObject) -> tuple[int, str]:
    sequence = (item.get("commit_event") or {}).get("sequence")
    return (sequence if type(sequence) is int else -1, str(item.get("id", "")))


def render_report_html(
    snapshots: Sequence[JsonObject],
    *,
    comparison_digest: str,
    metric: MetricDefinition,
    title: str = "Swarm · campaign evidence",
    labels: Sequence[str] | None = None,
    project_repository: str | None = None,
    embedded: bool = False,
    initial_tab: str = "overview",
) -> str:
    """Render the unified four-view Overprint research workbench."""
    tabs = ("overview", "trials", "lineage", "brain")
    if initial_tab not in tabs:
        raise ValueError("Initial tab must be overview, trials, lineage or brain")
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
    graphs = [_build_graph(snapshot["research"]) for snapshot in snapshots]
    operator_names: set[str] = set()
    for snapshot, graph in zip(snapshots, graphs, strict=True):
        operator_names.update(
            row["operator"]
            for row in graph.rows
            if isinstance(row.get("operator"), str) and row["operator"]
        )
        brain_ops = (snapshot["research"].get("brain") or {}).get("operators") or []
        operator_names.update(str(op.get("name")) for op in brain_ops if isinstance(op, dict))
    inks = _operator_inks(operator_names)

    overview_runs, trials_runs, lineage_runs, brain_runs, audit_runs = [], [], [], [], []
    registries = []
    total_trials = 0
    unit_clean = _fmt_unit(metric.unit)
    unit_suffix = f" {unit_clean}" if unit_clean else ""
    metric_label = _humanize(metric.name)
    metric_hdr = (
        f"{metric.name} [{unit_clean}] · {metric.direction}"
        if unit_clean
        else f"{metric.name} · {metric.direction}"
    )

    for index, (snapshot, run, graph) in enumerate(zip(snapshots, runs, graphs, strict=True)):
        label = labels[index] if labels is not None else str(snapshot["campaign_id"])
        research = snapshot["research"]
        selection = cohort_selection(snapshot, comparison_digest)
        view = {**snapshot, "_view_comparison": comparison_digest, "recorded_selection": selection}
        scores: dict[str, float] = {}
        extremum = min if metric.direction == "minimize" else max
        for point in run.points:
            scores[point.candidate_id] = extremum(
                scores.get(point.candidate_id, point.value), point.value
            )
        ordered = sorted(
            scores.items(),
            key=lambda item: (item[1] if metric.direction == "minimize" else -item[1], item[0]),
        )
        selected, claim = _leaders(view, ordered, metric)
        is_selection = not claim.startswith(("Best observed", "No eligible"))
        attempts, attempt_scope = _page(research, "attempts")
        workers = {row["worker_id"] for row in attempts if row.get("worker_id")}
        trials, trial_scope = _page(research, "trials")
        total_trials += len(trials)

        first_seq: dict[str, int] = {}
        trial_ordinal: dict[str, int] = {}
        latest_obs_by_cand: dict[str, JsonObject] = {}
        observations_by_id: dict[str, JsonObject] = {}
        point_by_cand: dict[str, Any] = {}
        for eval_item in snapshot.get("recent_evaluations") or []:
            if not isinstance(eval_item, dict):
                continue
            data = eval_item.get("data") or {}
            cid = data.get("candidate_id")
            seq = (eval_item.get("commit_event") or {}).get("sequence")
            observations_by_id[str(eval_item.get("id"))] = eval_item
            if isinstance(cid, str) and eval_item.get("comparison_digest") == comparison_digest:
                if isinstance(seq, int):
                    first_seq[cid] = min(first_seq.get(cid, seq), seq)
                previous = latest_obs_by_cand.get(cid)

                if previous is None or _receipt_order(eval_item) > _receipt_order(previous):
                    latest_obs_by_cand[cid] = eval_item
        for pos, point in enumerate(run.points, 1):
            # Keep the earliest plotted extremum, not the last seed/retry.
            previous_point = point_by_cand.get(point.candidate_id)
            if previous_point is None or (
                point.value != previous_point.value
                and extremum(point.value, previous_point.value) == point.value
            ):
                point_by_cand[point.candidate_id] = point
                trial_ordinal[point.candidate_id] = pos

        reference_cid = (
            run.baseline.candidate_id
            if run.baseline is not None
            else (run.points[0].candidate_id if run.points else None)
        )
        reference_kind = "baseline" if run.baseline is not None else "first"

        # One record per candidate: everything every view says about it comes from here.
        cands: dict[str, _Cand] = {}
        display_names = candidate_aliases(
            [*graph.by_id, *(c for c in scores if c not in graph.by_id)]
        )
        rank_of = {cid: rank for rank, (cid, _) in enumerate(ordered, 1)}
        for cid in [*graph.by_id, *(c for c in scores if c not in graph.by_id)]:
            crow = graph.by_id.get(cid, {})
            timed = point_by_cand.get(cid)
            primary = (
                observations_by_id[timed.evaluation_id]
                if timed is not None
                else latest_obs_by_cand.get(cid) or {}
            )
            odata = primary.get("data") or {}
            operator = str(crow["operator"]) if isinstance(crow.get("operator"), str) else ""
            cand = _Cand(
                cid=cid,
                alias_scoped=isinstance(crow.get("candidate_alias"), str)
                or isinstance(odata.get("candidate_alias"), str),
                short=str(
                    crow.get("candidate_alias")
                    or odata.get("candidate_alias")
                    or display_names.get(cid)
                    or _short_candidate(cid)
                ),
                score=scores.get(cid),
                rank=rank_of.get(cid),
                operator=operator,
                ink=inks.get(operator, "none"),
                state=str(crow.get("state") or ""),
                # An eligible score is itself the evidence that the evaluation succeeded.
                status=str(odata.get("status") or ("ok" if cid in scores else "unscored")),
                selected=cid in selected,
                gen=graph.depth.get(cid, 0),
                primary=graph.primary.get(cid),
                parents=[
                    parent
                    for parent in dict.fromkeys(crow.get("parent_ids") or [])
                    if parent in graph.by_id
                ],
                has_parents=bool(crow.get("parent_ids")),
                summary=str(odata.get("summary") or ""),
                trial_no=trial_ordinal.get(cid),
                diff=str(crow.get("diff_preview") or ""),
            )
            omitted = crow.get("diff_omitted_chars")
            if type(omitted) is int and omitted > 0:
                cand.diff_omitted = omitted
            if isinstance(odata.get("failing_tests"), list):
                cand.failing = [str(item) for item in odata["failing_tests"][:8]]
            if isinstance(odata.get("case_scores"), dict):
                cand.cases = [
                    (str(name), float(value) >= 1.0 - 1e-9)
                    for name, value in list(odata["case_scores"].items())[:64]
                    if isinstance(value, (int, float)) and not isinstance(value, bool)
                ]
            for attr in ("median_ms", "pass_rate", "elapsed_seconds"):
                value = odata.get(attr)
                if (
                    isinstance(value, (int, float))
                    and not isinstance(value, bool)
                    and math.isfinite(value)
                ):
                    target = "exec_seconds" if attr == "elapsed_seconds" else attr
                    setattr(cand, target, float(value))
            if cand.pass_rate is None and cand.tests is not None:
                cand.pass_rate = cand.tests[0] / cand.tests[1]
            if isinstance(odata.get("metrics"), dict):
                for key, value in odata["metrics"].items():
                    if (
                        isinstance(value, (int, float))
                        and not isinstance(value, bool)
                        and math.isfinite(value)
                        and key not in (metric.name, "pass_rate")
                        and not (key == "elapsed_ms" and cand.median_ms is not None)
                    ):
                        cand.extra[str(key)] = float(value)
            if isinstance(crow.get("params"), dict) and crow["params"]:
                cand.params = json.dumps(crow["params"], ensure_ascii=False, indent=2)
            timed = point_by_cand.get(cid)
            if timed is not None:
                cand.hours = timed.hours
            cands[cid] = cand

        steps: dict[str, dict[str, str]] = {}
        descriptions: dict[str, str] = {}
        records: dict[str, JsonObject] = {}
        registry_order = [cid for cid, _ in ordered] + [c for c in cands if c not in scores]
        for cid in registry_order:
            cand = cands[cid]
            reference, kind = _reference(cand, cands, reference_cid, reference_kind)
            amount, percent, tone = _change(
                cand.score, reference.score if reference else None, metric.direction
            )
            parent = cands.get(cand.primary) if cand.primary else None
            if cand.score is None:
                step = {"text": "unscored", "tone": "neutral"}
            elif parent is None:
                step = {
                    "text": "parent not captured" if cand.has_parents else "root",
                    "tone": "neutral",
                }
            elif parent.score is None:
                step = {"text": "parent unscored", "tone": "neutral"}
            else:
                p_amount, p_percent, p_tone = _change(cand.score, parent.score, metric.direction)
                text = "no change" if p_amount == "0" else p_amount or p_percent
                if p_amount not in ("", "0") and p_percent:
                    text += f" ({p_percent})"
                step = {"text": text or "—", "tone": p_tone}
            steps[cid] = step
            descriptions[cid] = f"{cid} · {cand.state or 'recorded'} · " + (
                f"{metric.name}={cand.score:.6g}{unit_suffix}"
                if cand.score is not None
                else "unscored"
            )
            title_parts = [cand.short, cand.score_text or "unscored"]
            if amount == "0":
                title_parts.append(f"no change vs {kind}")
            elif amount or percent:
                title_parts.append(f"{amount or percent} vs {kind}")
            chips = []
            if cand.trial_no is not None:
                chips.append(f"trial #{cand.trial_no}")
            if cand.rank is not None:
                chips.append(f"rank {cand.rank} of {len(ordered)}")
            chips.append(f"gen {cand.gen}")
            if cand.exec_seconds is not None:
                chips.append(f"exec {cand.exec_seconds:.2f}s")
            if cand.hours is not None:
                chips.append(f"t+{format_clock(cand.hours * 3600)}")
            if cand.selected:
                chips.append("selected" if is_selection else "best observed")
            if cand.status not in ("ok", "evaluated", ""):
                chips.append(cand.status)
            if not cand.parents:
                chips.append("parent not captured" if cand.has_parents else "root")
            timed = point_by_cand.get(cid)
            primary = (
                observations_by_id[timed.evaluation_id]
                if timed is not None
                else latest_obs_by_cand.get(cid) or {}
            )
            latest = latest_obs_by_cand.get(cid) or {}
            receipt_data = primary.get("data") or {}
            receipt = {
                "evaluation_id": primary.get("id"),
                "trial_id": receipt_data.get("trial_id"),
                "seed": receipt_data.get("observed_seed"),
                "fidelity": receipt_data.get("fidelity"),
                "comparison_digest": primary.get("comparison_digest"),
                "status": cand.status,
            }
            evidence_note = (
                ("Best observed receipt" if timed is not None else "Latest captured receipt")
                + f": {primary.get('id')} · trial {receipt_data.get('trial_id', 'unknown')}"
                + f" · seed {receipt_data.get('observed_seed', 'unknown')}"
                + f" · {comparison_digest} · {cand.status}."
                if primary
                else "No captured observation in the selected cohort."
            )
            if latest and latest.get("id") != primary.get("id"):
                evidence_note += (
                    f" Latest captured receipt: {latest.get('id')} · "
                    f"{(latest.get('data') or {}).get('status', 'unknown')}; "
                    "not the measurement displayed above."
                )
            counts = cand.tests
            record: JsonObject = {
                "id": cid,
                "short": cand.short,
                "title": " · ".join(title_parts),
                "sr": descriptions[cid],
                "score": cand.score_text,
                "operator": cand.operator,
                "ink": cand.ink,
                "gen": cand.gen,
                "primary": cand.primary or "",
                "parents": [{"id": p, "short": cands[p].short} for p in cand.parents],
                "chips": chips,
                "step": step,
                "metrics": _metric_rows(cand, reference, kind, metric, unit_clean),
                "summary": " ".join(part for part in (cand.summary, evidence_note) if part),
                "receipt": receipt,
                "status": cand.status,
                "failing": ", ".join(cand.failing),
                "params": cand.params,
                "diff": cand.diff,
                "nodiff": (
                    f"No diff recorded: {cand.short} is a root candidate."
                    if not cand.has_parents
                    else "No unified diff captured for this candidate."
                ),
                "omitted": (
                    f"… diff preview ends here; {cand.diff_omitted:,} more characters were "
                    "recorded for this candidate"
                    if cand.diff_omitted
                    else ""
                ),
            }
            if counts is not None:
                record["tests"] = {
                    "passed": counts[0],
                    "total": counts[1],
                    "cases": [[name, passed] for name, passed in cand.cases],
                }
            records[cid] = record
        registries.append(
            f"<div hidden data-registry='{index}'>"
            + "".join(
                f"<i data-record='{_e(cid)}' "
                f"data-json='{_e(json.dumps(records[cid], allow_nan=False))}'></i>"
                for cid in registry_order
            )
            + "</div>"
        )

        campaign_state = str(snapshot.get("campaign_state") or "recorded")
        state_tone = "good" if campaign_state == "completed" else "active"
        state_html = f"<span class=wb-state data-tone={state_tone}>{_e(campaign_state)}</span>"
        winner_cid = next(
            (cid for cid, _ in ordered if cid in selected), next(iter(selected), "")
        ) or (ordered[0][0] if ordered else "")
        winner = cands.get(winner_cid)
        baseline_cand = cands.get(reference_cid) if reference_cid else None
        best_amount, best_percent, best_tone = _change(
            winner.score if winner else None,
            baseline_cand.score if baseline_cand and baseline_cand is not winner else None,
            metric.direction,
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

        # --- OVERVIEW ---
        hill_panel_html, hill_audit_html = _hill_climb_panel(
            run,
            metric,
            cands=cands,
            inks=inks,
            crop_idle_tail=(campaign_state == "completed"),
        )
        best_delta = (
            f"<span class=wb-delta data-tone={best_tone}>{_e(best_percent or best_amount)}</span>"
            f" vs {_e(reference_kind)} {_e(baseline_cand.score_text if baseline_cand else '')}"
            if (best_percent or best_amount) and best_amount != "0"
            else _e(claim)
        )
        elapsed_text = format_clock(run_span_hours * 3600) if run_span_hours > 0 else "—"
        # A live shell ticks this from the campaign start; captures and exports stay fixed.
        elapsed_attrs = (
            f" data-elapsed-origin='{_e(run.origin)}' data-elapsed-captured='{_e(run.captured_at)}'"
            f" data-elapsed-state='{_e(campaign_state)}' data-elapsed-final='{_e(elapsed_text)}'"
            if run.origin and run.captured_at
            else ""
        )
        elapsed_sub = [
            f"first trial {ttft:.3g}s" if isinstance(ttft, (int, float)) else "",
            f"{len(workers)} {'worker' if len(workers) == 1 else 'workers'}" if workers else "",
            f"{tph:.3g} trials/h" if isinstance(tph, (int, float)) and tph > 0 else "",
        ]
        winner_has_diff = bool(winner and winner.diff)
        winner_cta = (
            f"<button type=button class=op-button data-tone=primary "
            f"data-select-candidate='{_e(winner_cid)}'>"
            f"{'Inspect diff' if winner_has_diff else 'Inspect candidate'} →</button>"
            if winner
            else ""
        )
        winner_evidence = ""
        if winner:
            strip = _tests_strip(winner)
            latency = (
                f"<span>{_milliseconds(winner.median_ms)} median</span>"
                if winner.median_ms is not None
                else ""
            )
            winner_evidence = (
                f"<div class=wb-stat-evidence>{strip}{latency}</div>"
                if strip or latency
                else f"<p class=wb-stat-note>{_e(winner.summary or claim)}</p>"
            )
        hero_html = (
            "<div class=wb-hero-grid>"
            f"<div class=wb-stat><span class=wb-stat-label>Best {_e(metric.name)}</span>"
            "<strong class=wb-stat-value>"
            f"{_e((winner.score_text if winner else '') or '—')}</strong>"
            f"<span class=wb-stat-sub>{best_delta}</span></div>"
            "<div class=wb-stat><span class=wb-stat-label>Trials</span>"
            f"<strong class=wb-stat-value>{run.included}/{max_trials}</strong>"
            f"<span class=wb-meter role=img aria-label='{progress_pct}% of the trial budget'>"
            f"<i style='width:{progress_pct}%'></i></span>"
            f"<span class=wb-stat-sub>{len(ordered)} of {len(graph.rows)} candidates scored"
            "</span></div>"
            "<div class=wb-stat><span class=wb-stat-label>Elapsed</span>"
            f"<strong class=wb-stat-value{elapsed_attrs}>{_e(elapsed_text)}</strong>"
            f"<span class=wb-stat-sub>{_e(' · '.join(part for part in elapsed_sub if part))}"
            "</span></div>"
            "<div class='wb-stat wb-stat-pick'><span class=wb-stat-label>"
            f"{'Selected candidate' if is_selection else 'Best observed candidate'}</span>"
            "<div class=wb-stat-id>"
            + (
                f"{_ink_square(winner.ink, winner.operator)}"
                f"<strong title='{_e(winner.cid)}'>{_e(winner.short)}</strong>"
                f"<span class=wb-op-tag title='{_e(winner.operator)}'>"
                f"{render_llm_marks_html(winner.operator)}"
                f"{_e(_operator_label(winner.operator))}</span>"
                if winner
                else "<strong>none</strong>"
            )
            + f"</div>{winner_evidence}{winner_cta}</div></div>"
        )

        open_winner = (
            f"<button type=button class=wb-link data-select-candidate='{_e(winner_cid)}'>"
            "Open in drawer ›</button>"
            if winner
            else ""
        )
        diff_title = "Selected diff" if is_selection else "Best observed diff"
        if winner_has_diff and winner:
            copy_winner = _copy_btn(
                f"data-copy-diff-cid='{_e(winner.cid)}'",
                title="Copy captured unified diff",
            )
            winner_code_panel = (
                "<section class='wb-panel wb-diff-panel'><div class=wb-panel-head>"
                f"<h2 class=wb-panel-title>{diff_title}</h2>"
                f"<span class=wb-panel-sub>{_e(winner.short)}</span>"
                f"{copy_winner}{open_winner}</div>"
                f"<pre class=wb-diff>{_render_diff_html(winner.diff, max_lines=26)}</pre>"
                "</section>"
            )
        else:
            note = (winner.params or winner.summary if winner else "") or (
                "No code diff recorded for the current selection (parameter or synthetic run)."
            )
            winner_code_panel = (
                "<section class='wb-panel wb-diff-panel'><div class=wb-panel-head>"
                f"<h2 class=wb-panel-title>"
                f"{'Selected candidate' if is_selection else 'Best observed candidate'}</h2>"
                f"<span class=wb-panel-sub>{_e(winner.short if winner else 'none')}</span>"
                f"{open_winner}</div><p class=wb-panel-note>{_e(note)}</p></section>"
            )

        # Leaderboard: zero-based score tracks, so bar length is the real magnitude.
        finite = [value for _, value in ordered if math.isfinite(value)]
        if baseline_cand and baseline_cand.score is not None:
            finite.append(baseline_cand.score)
        bar_scale = max((abs(value) for value in finite), default=1.0) or 1.0
        lo = min(0.0, min((value / bar_scale for value in finite), default=0.0))
        hi = max(0.0, max((value / bar_scale for value in finite), default=1.0))
        bar_span = (hi - lo) or 1.0

        zero_at = _track_at(0.0, bar_scale, lo, bar_span)
        best_score = ordered[0][1] if ordered else None
        rank_rows_html = []
        for rank, (cid, val) in enumerate(ordered, 1):
            cand = cands[cid]
            at = _track_at(val, bar_scale, lo, bar_span)
            tick = (
                f"<i style='left:{_track_at(baseline_cand.score, bar_scale, lo, bar_span):.2f}%' "
                f"title='{_e(reference_kind)} {_e(baseline_cand.score_text)}'></i>"
                if baseline_cand and baseline_cand.score is not None
                else ""
            )
            meta = []
            if cand.median_ms is not None:
                meta.append(_milliseconds(cand.median_ms))
            gap_amount, _, _ = _change(val, best_score, metric.direction)
            meta.append("best" if rank == 1 or gap_amount == "0" else f"{gap_amount} vs best")
            if cand.hours is not None:
                meta.append(f"t+{format_clock(cand.hours * 3600)}")
            badge = (
                f"<span class='op-badge wb-winner'>{'selected' if is_selection else 'best'}</span>"
                if cand.selected
                else ""
            )
            rank_rows_html.append(
                f"<li class='wb-rank-row{' is-selected' if cand.selected else ''}' "
                f"role=button tabindex=0 data-row-status='{_e(cand.status)}' "
                f"data-select-candidate='{_e(cid)}' aria-label='{_e(descriptions[cid])}'>"
                f"<span class=wb-rank-num>{rank}</span>"
                f"<span class=wb-rank-id>{_ink_square(cand.ink, cand.operator)}"
                f"{render_llm_marks_html(cand.operator)}"
                f"<span title='{_e(cid)}'>{_e(cand.short)}</span>{badge}</span>"
                f"{_tests_strip(cand) or '<span></span>'}"
                f"<strong><span class='leader-score number'>{format_number(val)}</span></strong>"
                f"<div class=op-track><b style='margin-left:{min(at, zero_at):.2f}%;"
                f"width:{abs(at - zero_at):.2f}%'></b>{tick}</div>"
                f"<small>{_e(' · '.join(meta))}</small></li>"
            )
        ok_count = sum(1 for cid, _ in ordered if cands[cid].status == "ok")
        fail_count = len(ordered) - ok_count
        unscored_count = len(cands) - len(ordered)
        ranked_panel = (
            "<section class='wb-panel is-raised op-ranks wb-ranks'><div class=wb-panel-head>"
            "<h2 class=wb-panel-title>Leaderboard</h2>"
            "<div class=wb-filter-row data-filter-group>"
            f"<button type=button class=wb-filter-btn data-filter=all "
            f"aria-pressed=true>All {len(ordered)}</button>"
            f"<button type=button class=wb-filter-btn data-filter=top "
            "aria-pressed=false>Top 5</button>"
            f"<button type=button class=wb-filter-btn data-filter=ok "
            f"aria-pressed=false>Passed {ok_count}</button>"
            + (
                f"<button type=button class=wb-filter-btn data-filter=fail "
                f"aria-pressed=false>Other {fail_count}</button>"
                if fail_count
                else ""
            )
            + "</div></div>"
            + (
                f"<ol class=wb-rank-list>{''.join(rank_rows_html)}</ol>"
                if rank_rows_html
                else "<p class=wb-empty>No eligible timed scores.</p>"
            )
            + (
                f"<p class=wb-panel-sub>{unscored_count} captured "
                f"{'candidate has' if unscored_count == 1 else 'candidates have'} "
                "no eligible score and no rank.</p>"
                if unscored_count
                else ""
            )
            + "</section>"
        )
        overview_runs.append(
            f"<div class='wb-view wb-overview' data-run='{index}'"
            + (" hidden>" if index else ">")
            + _page_title(
                f"Campaign · {state_html} · {_e(claim)}",
                label,
                f"{metric_hdr} · rev {run.revision}",
            )
            + hero_html
            + "<div class=wb-overview-grid>"
            + hill_panel_html
            + ranked_panel
            + winner_code_panel
            + "</div></div>"
        )

        # --- TRIALS & DIFFS ---
        default_a = reference_cid or (ordered[-1][0] if ordered else "")
        default_b = winner_cid or (ordered[0][0] if ordered else "")
        options_a, options_b = [], []
        for cid, _ in ordered:
            cand = cands[cid]
            option = f"{cand.short} · {cand.score_text}"
            options_a.append(
                f"<option value='{_e(cid)}'{' selected' if cid == default_a else ''}>"
                f"{_e(option)}</option>"
            )
            options_b.append(
                f"<option value='{_e(cid)}'{' selected' if cid == default_b else ''}>"
                f"{_e(option)}</option>"
            )
        compare_panel = ""
        if ordered and default_a in records and default_b in records:
            rec_a, rec_b = records[default_a], records[default_b]
            cells = []
            for to in rec_b["metrics"]:
                origin = next((m for m in rec_a["metrics"] if m["k"] == to["k"]), None)
                if origin is None:
                    continue
                direction = {"max": "maximize", "min": "minimize"}.get(to["dir"])
                amount, percent, tone = _change(to["v"], origin["v"], direction)
                if amount == "0" or not (amount or percent):
                    main = "no change"
                elif to.get("fmt") == "pct":
                    main = f"{(to['v'] - origin['v']) * 100:+.1f} pts"
                else:
                    main = percent or amount
                cells.append(
                    f"<div class=wb-delta-cell><span class=wb-stat-label>{_e(to['label'])}</span>"
                    f"<strong class=wb-delta-value data-tone={tone}>{_e(main)}</strong>"
                    f"<span class=wb-delta-detail>{_e(origin['text'])} → {_e(to['text'])}"
                    "</span></div>"
                )
                if len(cells) == 3:
                    break
            if not cells:
                cells.append(
                    "<div class='wb-delta-cell wb-delta-none'>"
                    "No shared metrics recorded for A and B.</div>"
                )

            def pane(side: str, rec: JsonObject) -> str:
                note = rec["omitted"] if rec["diff"] else rec["nodiff"]
                copy_pane = _copy_btn(
                    f"data-copy-compare={side}" + ("" if rec["diff"] else " hidden"),
                    title=f"Copy candidate {side.upper()} diff",
                )
                return (
                    "<div class=wb-compare-pane><div class=wb-pane-label>"
                    f"<span data-compare-label-{side}>{side.upper()} · {_e(rec['short'])} · "
                    f"{_e(rec['score'] or 'unscored')}</span>{copy_pane}</div>"
                    f"<pre class='wb-diff{'' if rec['diff'] else ' is-empty'}' "
                    f"data-compare-diff-{side}>"
                    f"{_render_diff_html(rec['diff'], note=note)}</pre></div>"
                )

            compare_panel = (
                "<section class='wb-panel wb-compare' data-compare-root><div class=wb-panel-head>"
                "<h2 class=wb-panel-title>Side-by-side compare</h2>"
                "<div class=wb-compare-controls>"
                f"<label>A <select data-compare-a aria-label='Candidate A'>"
                f"{''.join(options_a)}</select></label>"
                f"<label>B <select data-compare-b aria-label='Candidate B'>"
                f"{''.join(options_b)}</select></label>"
                "</div></div>"
                f"<div class=wb-delta-strip data-compare-strip>{''.join(cells)}</div>"
                f"<div class=wb-compare-panes>{pane('a', rec_a)}{pane('b', rec_b)}</div>"
                "</section>"
            )
        has_tests = any(c.tests is not None or c.pass_rate is not None for c in cands.values())
        has_median = any(c.median_ms is not None for c in cands.values())
        table_rows = []
        for cid in registry_order:
            cand = cands[cid]
            gap_amount, _, _ = _change(cand.score, best_score, metric.direction)
            gap_text = (
                "—"
                if cand.score is None
                else "best"
                if cand.rank == 1 or gap_amount == "0"
                else gap_amount or "—"
            )
            cells_html = [
                f"<td class=op-number>{cand.rank if cand.rank is not None else '—'}</td>",
                f"<td title='{_e(cid)}'><code>{_e(cand.short)}</code>"
                + ("<span class='op-badge wb-winner'>" if cand.selected else "")
                + (("selected" if is_selection else "best") + "</span>" if cand.selected else "")
                + "</td>",
            ]
            if has_tests:
                cells_html.append(f"<td>{_tests_strip(cand) or '—'}</td>")
            if has_median:
                cells_html.append(
                    "<td class=op-number>"
                    + (f"{cand.median_ms:.2f}" if cand.median_ms is not None else "—")
                    + "</td>"
                )
            cells_html += [
                "<td class=op-number><strong>"
                f"{_e(cand.score_text or (cand.state or 'unscored'))}</strong></td>",
                f"<td class=op-number>{_e(gap_text)}</td>",
                f"<td><span class=wb-op-cell title='{_e(cand.operator)}'>"
                f"{_ink_square(cand.ink)}{render_llm_marks_html(cand.operator)}"
                f"<span class=wb-op-label>{_e(_operator_label(cand.operator) or '—')}</span>"
                "</span></td>",
                "<td class=op-number>"
                + (f"t+{format_clock(cand.hours * 3600)}" if cand.hours is not None else "—")
                + "</td>",
                "<td class=wb-chevron aria-hidden=true>›</td>",
            ]
            table_rows.append(
                f"<tr role=button tabindex=0 data-select-candidate='{_e(cid)}' "
                f"aria-label='{_e(descriptions[cid])}'"
                f"{' data-unscored=true' if cand.score is None else ''}>"
                + "".join(cells_html)
                + "</tr>"
            )
        columns = ["<col class=wb-col-rank>", "<col class=wb-col-id>"]
        heads = ["<th class=op-number>#</th>", "<th>Candidate</th>"]
        if has_tests:
            columns.append("<col class=wb-col-tests>")
            heads.append("<th>Tests</th>")
        if has_median:
            columns.append("<col class=wb-col-num>")
            heads.append("<th class=op-number>Median ms</th>")
        columns += [
            "<col class=wb-col-num>",
            "<col class=wb-col-gap>",
            "<col class=wb-col-op>",
            "<col class=wb-col-num>",
            "<col class=wb-col-chevron>",
        ]
        heads += [
            f"<th class=op-number>{_e(metric_label)}</th>",
            "<th class=op-number>Delta vs best</th>",
            "<th>Operator</th>",
            "<th class=op-number>t+</th>",
            "<th aria-label=Inspect></th>",
        ]
        trials_table_panel = (
            "<section class='wb-panel wb-trials'><div class=wb-panel-head>"
            "<h2 class=wb-panel-title>Captured candidates</h2>"
            f"<span class=wb-panel-sub>{len(ordered)} scored · "
            + (f"{unscored_count} unscored · " if unscored_count else "")
            + f"{len(trials)} captured trials</span></div>"
            "<div class=op-scroll><table class='op-table wb-trials-table'>"
            f"<colgroup>{''.join(columns)}</colgroup>"
            f"<thead><tr>{''.join(heads)}</tr></thead>"
            f"<tbody>{''.join(table_rows)}</tbody></table></div></section>"
            if table_rows
            else "<section class='wb-panel wb-trials'><div class=wb-panel-head>"
            "<h2 class=wb-panel-title>Captured candidates</h2></div>"
            "<p class=wb-empty>No captured candidates.</p></section>"
        )
        trials_runs.append(
            f"<div class=wb-view data-run='{index}'"
            + (" hidden>" if index else ">")
            + _page_title(
                _e(label),
                "Trials & diffs",
                f"{len(ordered)} scored · {len(trials)} captured trials",
            )
            + _trial_browser(inks)
            + compare_panel
            + trials_table_panel
            + "</div>"
        )

        # --- LINEAGE ---
        lineage_body, lineage_audit_html = _lineage(
            graph,
            cands,
            steps,
            descriptions,
            selected,
            claim,
            winner_cid,
            first_seq=first_seq,
            inks=inks,
        )
        projection = snapshot.get("projection") or {}
        cand_meta = (
            research.get("candidates") if isinstance(research.get("candidates"), dict) else {}
        )
        cand_total = max(len(graph.rows), int(cand_meta.get("total") or len(graph.rows)))
        cand_omitted = max(0, cand_total - len(graph.rows))
        missing_n = len(graph.missing)
        truncated_parents = sum(row.get("parent_ids_complete") is False for row in graph.rows)
        if not graph.rows:
            lineage_summary = "No candidates captured yet."
        else:
            parts = [f"{len(graph.rows)} of {cand_total} candidates captured"]
            if cand_omitted:
                parts.append(f"{cand_omitted} omitted")
            if missing_n:
                parts.append(
                    f"{missing_n} uncaptured parent {'link' if missing_n == 1 else 'links'}"
                )
            if truncated_parents:
                parts.append(f"{truncated_parents} truncated parent lists")
            lineage_summary = " · ".join(parts)
        lineage_tech = (
            f"{_e(graph.scope)} · "
            f"{missing_n} uncaptured parent edges; {truncated_parents} truncated parent lists; "
            "not a full ancestry claim. "
            f"Focus: {_e(projection.get('focus_candidate') or 'selection')}. "
            f"Known missing ancestors: {_e(projection.get('known_missing_ancestors', []))}. "
            f"Focus evidence: {_e(projection.get('focus_receipts', 0))} receipts "
            f"(limit {_e(projection.get('focus_receipt_limit', 18))}); "
            f"{_e(projection.get('focus_ancestry_pending', 0))} pending ancestry references; "
            f"{_e(projection.get('focus_latest_receipts_omitted', 0))} latest receipts omitted."
        )
        lineage_runs.append(
            f"<div class=wb-view data-run='{index}'"
            + (" hidden>" if index else ">")
            + _page_title(
                _e(label),
                "Lineage",
                f"{len(graph.rows)} candidates · {len(graph.known)} parent edges",
            )
            + "<div class=wb-lineage-meta-row>"
            + f"<p class=op-meta>{_e(lineage_summary)}</p>"
            + "<details class='op-details wb-lineage-details'>"
            + "<summary>Capture details</summary>"
            + f"<p class=op-meta>{lineage_tech}</p></details></div>"
            + "<div class=wb-lineage-toolbar><label class=wb-lineage-filter>"
            + "<span>Filter captured nodes</span>"
            + "<input class=op-input type=search data-lineage-filter></label>"
            + "<button type=button class=op-button data-browse-all>"
            + "Browse trials</button>"
            + "</div>"
            + lineage_body
            + "</div>"
        )

        # --- BRAIN ---
        brain = research.get("brain") if isinstance(research.get("brain"), dict) else {}
        links = _candidate_links(
            cands, complete=bool((research.get("candidates") or {}).get("complete", False))
        )
        brain_runs.append(
            f"<div class=wb-view data-run='{index}'"
            + (" hidden>" if index else ">")
            + _page_title(
                _e(label),
                "Research brain",
                (
                    f"{brain.get('scratchpad_rounds', 0)} refresh rounds · "
                    f"{brain.get('result_count', 0)} observations"
                    if brain
                    else "no search checkpoint"
                ),
            )
            + _render_brain_view(
                brain,
                links,
                inks,
                run_operators=sorted({cand.operator for cand in cands.values() if cand.operator}),
            )
            + "</div>"
        )

        # --- AUDIT & PROVENANCE DRAWER ---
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
            else "<h3 class=wb-section-kicker>Budget ledger</h3>"
            "<table class=op-table><thead><tr><th>Unit</th>"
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
                "<h3 class=wb-section-kicker>Proposal actions</h3>"
                f"<small class=wb-panel-sub>{_e(proposal_scope)}; "
                f"states only, timestamps unavailable.</small><ul>{proposal_rows}</ul>"
            )
        audit_runs.append(
            f"<div data-run='{index}'"
            + (" hidden>" if index else ">")
            + "<div class=op-notice>Captured report only. No live concurrency inferred. "
            "Observed extrema are not confirmed or official wins.</div>"
            f"<h3 class=wb-section-kicker>Campaign · {_e(label)}</h3>"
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
        f"<strong>{_e(title)}</strong>"
        "<span class=wb-repo-links>"
        "<a href='https://github.com/vincentkoc/autoresearch-swarm' "
        "target=_blank rel='noopener noreferrer'>autoresearch-swarm ↗</a>"
        + project_link
        + "</span></div>"
        "<div class='op-tablist wb-nav-tabs' role=tablist aria-label='Workbench views'>"
        + "".join(
            f"<button id=tab-{tab} class=op-tab role=tab data-tab={tab} "
            f"aria-selected={'true' if tab == initial_tab else 'false'} "
            f"aria-controls=panel-{tab} tabindex={'0' if tab == initial_tab else '-1'}>"
            + {
                "overview": "Overview",
                "trials": f"Trials &amp; diffs <span class=wb-tab-count>{total_trials}</span>",
                "lineage": "Lineage",
                "brain": "Brain",
            }[tab]
            + "</button>"
            for tab in tabs
        )
        + "</div>"
        + "<div class=wb-header-actions>"
        + (
            f"<select data-run-selector class=op-input aria-label='Campaign'>{selectors}</select>"
            if len(runs) > 1
            else ""
        )
        + overprint.more_menu(
            overprint.THEME_CONTROL
            + "<button type=button class=op-button data-tone=quiet data-open-audit>Audit</button>"
        )
        + "</div></header>"
        "<main class=wb-main>"
        + "".join(
            f"<section data-panel={tab} id=panel-{tab} role=tabpanel "
            f"aria-labelledby=tab-{tab}"
            + (" hidden>" if tab != initial_tab else ">")
            + "".join(contents)
            + "</section>"
            for tab, contents in zip(
                tabs, (overview_runs, trials_runs, lineage_runs, brain_runs), strict=True
            )
        )
        + "<div class='op-sr-only graph-selection' aria-live=polite>"
        "Select a candidate to inspect its diff and observed score.</div>"
        + "".join(registries)
        + "</main>"
        "<nav class='op-dock wb-dock' aria-label='Views'>"
        + "".join(
            f"<button type=button data-dock-tab={tab}"
            + (" aria-current=page" if tab == initial_tab else "")
            + f">{tab.title()}</button>"
            for tab in tabs
        )
        + "</nav>"
        "<dialog class='op-dialog op-drawer wb-drawer' id=candidate-drawer "
        "aria-labelledby=candidate-drawer-title>"
        "<div class=wb-drawer-head><div class=wb-drawer-heading>"
        "<div class=wb-drawer-title-row>"
        "<span class=wb-drawer-llm data-drawer-llm hidden></span>"
        "<h2 id=candidate-drawer-title data-drawer-title>Candidate</h2></div>"
        "<div class=wb-id-line><code data-drawer-id></code>"
        + _copy_btn("data-copy-id", title="Copy candidate ID")
        + "<span data-copy-status role=status></span>"
        "<button type=button class=wb-link data-full-evidence hidden>Full evidence</button>"
        "</div></div>"
        "<div class=wb-drawer-nav>"
        "<button type=button class=op-button data-tone=quiet data-drawer-prev "
        "aria-label='Previous candidate' title='Previous candidate (K)'>‹ <kbd>K</kbd></button>"
        "<span class=op-meta data-drawer-pos></span>"
        "<button type=button class=op-button data-tone=quiet data-drawer-next "
        "aria-label='Next candidate' title='Next candidate (J)'><kbd>J</kbd> ›</button>"
        "<button type=button class=op-button data-tone=quiet data-close-dialog>Close</button>"
        "</div></div>"
        "<div class=wb-drawer-body>"
        "<div class=wb-chip-row data-drawer-chips></div>"
        "<div class=wb-metric-list data-drawer-kvs hidden></div>"
        "<div class=wb-tests-block data-drawer-tests hidden></div>"
        "<p class=wb-drawer-summary data-drawer-summary hidden></p>"
        "<div class=op-notice data-status=error data-drawer-failing hidden></div>"
        "<div class=wb-code-head data-drawer-params-wrap hidden>"
        "<h3 class=wb-section-kicker>Parameters</h3>"
        + _copy_btn("data-copy-drawer-params", title="Copy parameters")
        + "</div>"
        "<pre class=op-log data-drawer-params hidden></pre>"
        "<div class=wb-code-head><h3 class=wb-section-kicker>Unified diff</h3>"
        + _copy_btn("data-copy-drawer-diff", title="Copy unified diff")
        + "</div>"
        "<pre class='wb-diff is-drawer' data-drawer-diff></pre>"
        "</div></dialog>"
        "<dialog class='op-dialog op-drawer wb-drawer' id=audit-drawer>"
        "<div class=wb-drawer-head><div class=wb-drawer-heading>"
        "<h2>Audit &amp; provenance</h2></div>"
        "<button type=button class=op-button data-tone=quiet data-close-dialog>Close</button></div>"
        "<div class=wb-drawer-body>" + "".join(audit_runs) + "</div></dialog>"
        f"<script>{_SCRIPT}</script></body></html>\n"
    )
