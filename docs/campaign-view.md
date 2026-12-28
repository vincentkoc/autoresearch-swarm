# Campaign view

## Read a campaign

**Overview** opens with the best observed score, trial count, elapsed time and
leaderboard. This example shows four models proposing changes to a character
language model’s training recipe. The 48 trial scores are synthetic, not
a comparison of model performance.

![Four model colors on the loss chart and the Top 5 training recipes](images/campaign-overview.png)

Each dot represents a measurement. In this example, each model uses a distinct
operator. The legend, chart and leaderboard use the same colors: GPT-5.4 in
blue, Claude Sonnet 4.6 in lilac, Gemini 3.1 Pro in green and DeepSeek V4 Flash
in gold. Orange marks the seed. Colors are assigned per report, not permanent
brand colors.

`cosine-warmup` leads the **Top 5** with a validation loss of 2.55. This is the
best observed result, not a confirmed winner.
The step line tracks the best score seen
so far. Select a dot to inspect that candidate without changing the selection.
**Play** replays the observations from the first trial; drag the scrubber to any point.

- **Trials & diffs** is one table of every captured candidate: rank, candidate,
  model, status, score, change against its parent and the baseline, key metrics,
  elapsed time and generation. It fills the window; its header stays put while
  the rows scroll, and on phones the rank and candidate columns stay in view while
  the table scrolls sideways. Click a column to sort, and narrow the rows with the
  search box and the status and model filters; rows come 25 to a page. ↑ and ↓
  move between rows and Enter opens one in the candidate drawer with its diff,
  parameters and metrics. Tick two rows, or Shift-click them, to compare A and B:
  the delta strip and both diffs appear above the table. A parameter-only run may
  have no code diff.
- **Lineage** traces recorded parent links across generations. A link records
  ancestry, not a score improvement. Missing parents are not inferred.
  Zoom with the corner buttons, Ctrl/⌘ + scroll or a pinch; drag or scroll to pan.
  **Fit** shows the whole graph and **Center** returns to the selected candidate.
- **Brain** shows the search notes and versions of `program.md` when recorded.
  Switch versions, read the program formatted or raw, and copy it exactly.

Small copy buttons next to diffs, parameters, IDs and programs copy the full
recorded text, not the clipped preview.

The [experiment inventory](experiment-graph.md) is a separate graph browser.

The reusable Python API remains
`research_swarm.swarm.report.view.render_report_html(snapshots,
comparison_digest=..., metric=..., labels=..., project_repository=...)`.
The views share a bounded snapshot and the same comparison and metric. Live adapters can render new
captures with this API without changing training, scheduling or controller state.

## Serve with the existing API

Start the server with the existing read token file and the campaign database.

~~~sh
research --token-file /path/to/read-token serve --db .research/program.sqlite --host 127.0.0.1 --port 8765
~~~

Open `http://127.0.0.1:8765/` and enter an existing read-scoped bearer credential.
The shell contains no campaign data before authentication. It keeps the
credential only in page memory, never in a URL, cookie or browser storage.
The sliders button opens **Settings**: theme, auto-refresh, comparison cohort,
candidate submission, audit and Disconnect. Disconnect clears the credential
and displayed evidence; reloading requires reconnecting. Remote deployments should use their existing authenticated TLS
ingress.

The theme, the auto-refresh choice and the last tab persist across reloads in one
`localStorage` key, `swarm-workbench-prefs`. It holds only those three
whitelisted values; credentials, project and campaign IDs and evidence never reach
storage. The sandboxed report frame cannot use storage, so the shell sends it the
theme before it is shown. Exported reports do not persist preferences.

With auto-refresh on, a new snapshot loads in a hidden frame and replaces the
visible report only once it is ready. The tab, scroll position, inspected
candidate and open candidate drawer carry over. Leaderboard rows, trial rows,
lineage nodes and chart points that are new since the previous render fade in
once; readers who prefer reduced motion see no animation. The header shows
`updated hh:mm:ss · +N trials` after each change. The trials table keeps its
search, filters, sort, page, focused row, compared pair and scroll position.

In a live shell the trials table reads the service's trial pages, 100 at a time
through the shell, which holds the credential. Each trial takes its alias, model,
score and changes from the captured candidate when the capture holds it; **Load
more** fetches the next page. The search box searches the service; sorting and
the status and model filters apply to the rows loaded so far, and the line above
the table says so, for example `Live · 100 loaded of 340 trials`. A live trial
outside the capture still opens in the drawer, and **Full evidence** shows that
trial's attempts, feedback and logs.

If the service is unreachable or returns a 5xx, 408 or 429 response, the last
good view and the credential stay. The header shows `Offline — retrying in Ns`.
Retries back off from 3 seconds, doubling to at most 60, and the header shows
`Reconnected` on recovery. A 401 or 403 response stops polling and reports an
access problem in the header; reconnect from Settings.

While the shell reports a running campaign, the Overview Elapsed value counts up
every second from the campaign start, measured on the capture's own clock. It
freezes at the captured value once the campaign completes, pauses, fails or is
cancelled, and is marked stale while the header shows Offline.

Legends, trial operator cells, the lineage rail and the hero show operators as
`provider:model`. Operators that share a model share one ink and one legend entry.
Tooltips, candidate drawers and evidence keep the full operator name. Provider
marks sit in one fixed-width slot in the trials table, leaderboard, lineage nodes
and legends, so a name after one mark starts where a name after two marks does.

The URL hash is a shareable link to the current place:
`#/p/<project>/c/<campaign>/<tab>?candidate=<id>` in shared-service mode and
`#/c/<campaign>/<tab>?candidate=<id>` for a single store. Every segment is
URL-encoded. Opening a link signs in first when authentication is on, then shows
that project, campaign, tab and candidate drawer. An unknown project or campaign
shows a note and falls back to the newest. Tab and drawer changes replace the
current history entry; campaign and project changes add one, so Back returns to
the previous campaign. **Copy link** in the header copies the current URL. The
trials table adds its state to the same query:
`?q=<search>&status=<status>&model=<provider:model>&sort=<column>&row=<trial>&compare=<a>,<b>`,
where a leading `-` sorts descending. Table changes replace the history entry, and
a link or reload restores the search, filters, sort, focused row and compared
pair. The hash holds only these identifiers and choices, never a credential. An
exported report supports `#<tab>`, `#<tab>/candidate/<id>` and the same table
query on its own.

The picker loads up to 100 campaigns at a time. Choose **More campaigns**
to load the next page when available.
An empty store shows an empty state. Select a campaign to update the entire
workspace. If captured evidence contains multiple comparison
cohorts, a second selector keeps their scores separate. For a multi-fidelity
campaign, choose a fidelity to see its trial scores, running best, leaderboard
and recorded selections. The browser and local report command initially use the
campaign’s declared fidelity when it appears in the capture. Otherwise they use
the highest captured fidelity. Earlier archived snapshots retain their recorded
cohort.

In shared-service mode, the header button opens a sidebar with a project dropdown
(admin keys), one search box for projects and campaigns, and newest-first campaigns,
each with a state colour, trial count, best score when recorded and last update. Trial rows and candidate drawers open their complete stored
evidence directly; **Raw evidence & events** in Settings browses everything.

Refresh reads current evidence. It does not start jobs, create immutable reports,
append events, or change the campaign. Each render uses a bounded capture and
discloses incomplete history; it is not a live worker-concurrency monitor.
The API serves `/v1/campaigns`, `/v1/campaigns/{id}/snapshot`, and
`/v1/campaigns/{id}/view` with the existing read authorization. The HTML endpoint
requires an explicit `comparison_digest` when several cohorts exist.

## Open a captured export

~~~sh
research report view --file report.json \
  --comparison-digest sha256:COMPARISON_DIGEST \
  --metric validation_loss --unit nats --direction minimize \
  --output campaign.html
~~~

Open the file directly. A single export loads as-is, without a server or
credential. Multiple explicitly supplied reports use a local picker and switch
the chart, trials, leaderboard and lineage together. File exports do not discover
other campaigns or make network requests.

Add `--project-repository https://github.com/OWNER/REPO` when a captured export
should link to its main project. Repository attribution is never guessed.

The standalone `report plot` SVG export remains a compatibility utility; it is
separate from the interactive campaign workspace.
