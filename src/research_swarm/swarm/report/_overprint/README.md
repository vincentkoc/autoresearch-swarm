# Vendored Overprint native assets

Source: https://github.com/vincentkoc/overprint
Revision: `003a1c7d726f858db59302fce8127eb09ee0548e`
Package version: 0.3.0. Built with the upstream locked dependencies using
`npm ci --ignore-scripts` and `npm run build`.

`overprint.css`, `tokens.json`, both Latin variable WOFF2 fonts and their OFL
notices are unmodified copies from `dist/library`. Overprint code is MIT;
the Geist fonts are SIL OFL 1.1. The upstream notices are included here.
No Solid, React, Vue or Svelte runtime is copied or required.

The consuming Swarm styles live in `../overprint.css`. They retain the
off-white Swarm canvas in Pop while using Overprint for typography, controls,
theme colors and shared tokens. `../overprint.py` embeds fonts as data URLs
so HTML exports do not need a server or third-party network requests.

To update, build an explicitly pinned upstream revision, replace this asset set
and its licences, update this provenance, then run the report, API, packaging
and real-browser tests in Swarm. Do not hand-edit the vendored stylesheet.
