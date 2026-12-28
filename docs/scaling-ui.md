# Bounded campaign browsing

The Overprint workbench keeps a bounded evidence projection separate from the live
trial browser. The projection is **not the complete archive** and is never a claim
that omitted candidates lost, or that a truncated ancestry path is a root.

## Capture and graph

- At most 50 finished receipts, candidate nodes, recent trials, recent attempts,
  and selection events per capture. Campaigns with more than 50 finished receipts
  use up to 32 receipts, reserving candidate capacity for ancestry.
- Receipts retain the latest receipt for the selected trial, the first successful
  measured baseline and best observed objective receipt at each anchored fidelity,
  eight ordinal history samples, then recent receipts to the cap. Baseline means
  the first eligible **observation** at that fidelity, not a named scientific control.
  Best observed does not override the recorded selection/replicate aggregate.
- At most eight fidelities receive anchors: declared fidelity first, selected
  fidelity next, then descending fidelity. `projection.anchor_fidelities` and
  `anchor_fidelities_omitted` state that limit. Receipts and baseline references keep
  their fidelity-specific comparison digests; incomparable scores are not merged.
- Candidate capture pins the requested focus, selected candidate and receipt
  candidates, walks ancestry breadth-first to 50 nodes / 100 identity probes, then
  fills unused slots with recent candidates. Cycles terminate through visited IDs.
  Parent lists are capped at 64, diff previews at 12,000 characters; parameter objects
  over 4,000 encoded characters are omitted from the projection. Exact payloads
  remain available in the live browser/legacy API.
- `evaluation_window` gives included/omitted counts and policy. Candidate pages give
  total/omitted counts; `projection` records known nonexistent ancestor IDs and the
  unresolved traversal frontier. Uncaptured parents are not presumed nonexistent.
  The graph displays scope, uncaptured edges and known missing ancestry. Filter
  searches the captured nodes only. Opening any live trial from the trials table and
  choosing **Focus lineage** in its drawer reprojects around that trial's candidate,
  without growing the graph indefinitely.

## Live trials API

`GET /v1/campaigns/{campaign_id}/trials?limit=25&q=fragment`

Authentication remains an Authorization bearer header. Optional parameters:

- `limit`: 1–100 (50 if another paging parameter is supplied without a limit).
- `q`: literal, case-insensitive substring of exact candidate ID or trial ID,
  maximum 200 characters; `%` and `_` are not wildcard syntax.
- `status`: exact queue state; `fidelity`: exact numeric rung.
- `cursor`: opaque next-page value from the previous response.

The response retains `campaign_id` and `trials`, adding `total`, `next_cursor`,
`limit`, `order: insertion`, and `high_water`. Rows use increasing SQLite rowid,
not mutable status/score or lexical IDs. The first page pins the current maximum
rowid. Later pages exclude concurrent inserts, even if their names sort earlier.
Start a new search/first page to include new trials. Status/result updates are live:
this is an insertion window, **not a transaction spanning HTTP requests**; changing
status-filter membership during browsing can change totals/membership.

Cursors are versioned and bound to campaign, search and filters. Mismatches are
rejected; every query independently constrains campaign identity. Cursors are not
credentials or authorization. Invalid page sizes/cursors fail explicitly. SQL
parameters bind all user data. No schema/index migration is performed.

**Compatibility:** no paging/search/filter arguments keeps the original full
`{campaign_id, trials}` response for existing HTTP/Python/MCP clients. This deliberate
legacy path is unbounded and unsuitable for refresh loops. New clients should always
send a limit. Existing per-trial candidate payloads and exact IDs are unchanged.

## Browser behavior and security

The live trials table searches **all database trials**, 100 per request, by exact
trial ID, candidate ID or alias, and opens each row in the candidate drawer with
plain-text payloads and Full evidence. **Load more** continues the pinned insertion
window; a new search restarts it. Sorting and the status and model filters apply to
the rows loaded so far, and the scope line names that count. The offline table
sorts, filters and pages **captured candidates only**, explicitly labelled as such.
The lineage toolbar uses the same Trials view without implying that candidates
were omitted. On mobile, the header, scrollable report (or live frame), and dock
occupy separate rows; result rows never scroll underneath the navigation.

The parent shell alone holds the read credential in memory and makes HTTP requests.
The sandboxed iframe requests pages/focus via source-checked messages; the shell
rechecks frame identity and campaign generation before replying. Credentials never
enter report HTML, URLs, messages or browser storage. Content is rendered with
text nodes, not HTML injection; CSP hashes and iframe sandboxing are preserved.
Auto-refresh reads the bounded snapshot's revision and `meter.trials` count, never
the legacy full trial list. Campaign selection loads 100 runs at a time, with an
explicit More campaigns action rather than eagerly enumerating all runs.

## Complexity and qualification

This is bounded **transfer, decoding and rendering**, not constant-time database
work. Aggregate counts, best-per-fidelity selection, ordinal sampling and substring
search scan campaign history inside SQLite. Exact totals cost a scan per trial
page; the schema's current indexes may also require sorting. No new persisted
rollup or search index is introduced. The graph has at most 50 nodes / 3,200
explicit parent references; layout/path algorithms operate on that fixed bound.
Captured row limits do not impose a byte quota on raw stored observations, live
trial artifacts or legacy responses. Existing KPI failure-class aggregation and
checkpoint JSON parsing retain their producer-dependent sizes.

`tests/swarm/test_report_scaling.py` covers 0/1/100/10,000 synthetic trials, bounded
JSON decoding/report sizes, traversal cycles/caps/missing parents, fidelity anchors,
selected/baseline/best outside the tail, exact paging without duplicates/omissions,
concurrent inserts, search and cross-campaign/filter cursor rejection.
`tests/visual/scaling-smoke.mjs` qualifies a task-owned synthetic 10,000-trial live
server in a fresh **existing managed browser** context, using `CDP_URL`,
`PLAYWRIGHT_MODULE`, `SWARM_TEST_URL`, `SWARM_TEST_BEARER`, and `SWARM_TEST_OUTPUT`.
It records desktop/mobile evidence and checks actual paging, Load more, search, the
row drawer, lineage focus, filtering, credential boundaries and counter-only polling.
Synthetic proof is not a scientific result or a real-campaign screenshot.
