# Overprint campaign UI

The campaign browser, offline report and experiment inventory use the native
HTML/CSS entry point of [vincentkoc/overprint](https://github.com/vincentkoc/overprint).
The pinned revision is recorded with hashes in
`src/research_swarm/swarm/report/_overprint/manifest.json`.

## Behavior

- Choose Pop, Mono, Night or Ink using the visible Theme selector. Theme changes
  do not reset the selected candidate, graph layout or resizable panels.
- The authenticated campaign shell carries its chosen theme into refreshed report
  frames. Credentials remain in memory, never theme settings or URLs.
- Reports embed the official stylesheet and both Geist variable fonts. They work
  offline without a CDN, JavaScript framework or frontend build at installation.
- Existing graph layout, filtering, keyboard navigation, collapsible/resizable
  panels and evidence/selection semantics are unchanged. Pop retains the Swarm
  canvas paper tint; the other colors and typography use Overprint tokens.

The CSS and font licence notices ship with the Python package. To update assets,
follow the provenance README beside the manifest; do not patch vendored CSS.

## Candidate names and exact identity

Reports show three-word aliases (for example, `amber-cedar-falcon`) for generated
hex candidate IDs, including legacy archives. Operators still mint UUID-backed
IDs: aliases never replace stored candidates, trial IDs, source revisions,
parent edges, provenance or the drawer Copy value. Explicit names such as
`baseline`, `manual-1` and `grid-0` remain unchanged.

Aliases use three fixed, disjoint 256-word vocabularies. Collisions are expected
in a finite display space, not identity failures. The complete campaign ID list
is used to assign deterministic suffixes (`-2`, `-3`, ...) while reserving explicit
names. Snapshot and trial metadata expose `candidate_alias` beside canonical IDs.
Captured reports reuse those campaign-qualified aliases even when their visible
window is incomplete; older offline exports qualify aliases only within their
captured candidates. Historical eight-character hex references link only when
unambiguous in a complete capture. Exact named IDs always take precedence.

Use a displayed name with existing CLI commands:

```sh
research diff my-campaign --db campaign.sqlite --candidate amber-cedar-falcon > candidate.patch
research apply my-campaign --db campaign.sqlite --candidate amber-cedar-falcon --dry-run
```

Authenticated read-only lookup is available at
`GET /v1/campaigns/{campaign_id}/candidate?identifier=ALIAS_OR_EXACT_ID` and through
`CampaignReader.candidate(campaign_id, identifier)`. It returns both the canonical ID and alias, plus the unchanged recipe.
An ambiguous unsuffixed alias returns explicit choices (HTTP 409); it never picks
the first match. Unknown candidates return HTTP 404. A subsequent campaign
addition can change collision suffixes, so persist exact IDs for automation and
audit. There are no alias tables, schema migrations or writes during lookup.

## Browser qualification

Run the Python report/API tests, then regenerate the synthetic report fixture:

```sh
uv run python examples/hill_climb/generate.py
uv run pytest tests/control/test_overprint.py tests/control/test_report_view.py tests/api/test_campaign_ui.py
```

`tests/visual/overprint-smoke.mjs` uses an already installed Playwright package.
Set `PLAYWRIGHT_MODULE` to its module URL when it is not installed in this repo.
It checks four themes, desktop/mobile overflow, embedded fonts, panel controls,
keyboard selection, graph filtering, CSP errors and unexpected network requests.
It emits labelled synthetic screenshots and a JSON proof receipt.

```sh
PYTHON=.venv/bin/python node tests/visual/overprint-smoke.mjs
```

An optional `BROWSER_CDP` connects to an existing authorized managed browser
(use its advertised WebSocket endpoint when HTTP discovery is incompatible).
The test creates and closes only its own browser context, leaving existing tabs
untouched. Without this option it launches a sandboxed browser. Do not disable
sandbox policy to make a browser test pass.

For a real local campaign, set `SWARM_UI_URL` to its loopback `research serve`
address and `SWARM_TOKEN_FILE` to a private file containing that server's ephemeral
credential. The same test connects, enables auto-refresh, checks frame theme
propagation and waits for the first refresh before capturing the actual run.
The mobile capture preserves the viewport and checks the report frame's header
controls as well as the outer page. `OVERPRINT_OUTPUT` selects the output
directory. Real-run screenshots are distinct from synthetic fixture screenshots;
a working dashboard is not evidence of a scientific improvement.
