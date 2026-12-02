# Dough plugin for Claude Code

Datalake analysis with Dough, from your own Claude Code session.

## Install

```
/plugin marketplace add Dough-AI/dough-plugin
/plugin install dough@dough-plugins
```

On first use, Claude Code will prompt you to sign in to Dough (OAuth). Then run
`/dough:status` to confirm your connection and what your org can do.

## What's inside

- **MCP connector** to the Dough tools (`integrations`, `queries`, `mappings`,
  `tables`, `proposals`). Points at `https://app.usedough.ai/api/mcp`, a
  literal url: the Claude Desktop app does not expand `${VAR}` in an
  org-installed connector and refuses sign-in if it sees one (USE-736). To run
  against a local Dough or a tunnel, see UPDATING.md, "Point a checkout at
  another Dough".
- **Skills:** `getting-started`, `datalake`, `pnl` (consistent income-statement
  presentation), `dashboard` (build a page of widgets over the org's saved
  queries, at a URL anyone in the org can open), `uploads` (shape a
  human-formatted spreadsheet into an uploaded table and prove the parse ties
  out), `excel` (Dough-managed Excel workbooks: a visible `Dough Manifest`
  sheet maps data sheets to saved queries, so Claude can refresh them
  without re-deriving anything — includes a bundled openpyxl script for
  deterministic workbook writes), `google-sheets` (the same manifest contract
  on a Google Sheet, written through the `gws` CLI — refresh clears managed
  tabs in place so formulas on other tabs survive), `gws-connect` (get `gws`
  installed and authorised for Sheets, Docs and Drive), `propose` (raise a write to a connected
  accounting system for human approval instead of performing it), and
  `run-agent` (run a published Dough agent, found by name or by what it does: here,
  inside the current session, so its own instructions and skills take over without
  leaving Claude; or, for an agent in Production, in Dough's cloud, after asking for
  the month's inputs, with a link to the run). Here works in the desktop app; in the
  terminal CLI it fetches the agent and says how to open it. Its scripts fetch their
  own credentials, so nothing lands in the session environment.
- **Commands:** `/dough:status`, and `/dough:propose` — raises a write for
  approval with the session transcript and the files behind it attached, so an
  approver can see what the numbers came from. Evidence is hashed locally and
  uploaded straight to storage; only a reference travels in the tool call.

## Updating

Publishing a change and refreshing clients (CLI first, then the desktop app) is
documented in **[UPDATING.md](./UPDATING.md)**. Note: the desktop app is
version-gated and has no refresh button, so every skill change must bump the
version in `plugin.json` **and** `marketplace.json` — see the runbook.
