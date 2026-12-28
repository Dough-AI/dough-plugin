#!/usr/bin/env python3
"""Deterministic reader/writer for Dough-managed Google Sheets (dough-manifest v1).

Talks to Google through the `gws` CLI the gws-connect skill installs. Standard
library only — no install, no virtualenv.

  macOS:    python3 dough_sheets.py <command> ...
  Windows:  py -3 dough_sheets.py <command> ...     (or: python dough_sheets.py ...)

  dough_sheets.py list    <sheet>
  dough_sheets.py create  <sheet> --payload payload.json
  dough_sheets.py create  --new "Title" [--folder <driveFolderId>] --payload payload.json
  dough_sheets.py refresh <sheet> --payload payload.json [--sheets A,B | --all]
  dough_sheets.py put-tab <sheet> --tab "Name" --csv grid.csv [--start-row N] [--index N]
  dough_sheets.py put-tab <sheet> --payload tabs.json
  dough_sheets.py arg-budget       (largest --json body to put on this machine's command line)

<sheet> is a Google Sheets URL or a bare spreadsheet id. `create --new` makes
the spreadsheet (in the given Drive folder, which must be one this app can see)
and prints its URL on the first line of output.

`put-tab` writes a CSV's values into an ordinary tab — one an agent or a person
owns, not a managed data tab: no banner, no manifest row. The CSV is the grid
as it should appear, row for row (blank lines are blank rows), starting at
--start-row (default 1, so rows above it are left alone). The tab is created if
it does not exist (at --index, when given), at least 1000 rows × 26 columns
so formulas fit beside it. Several tabs go in one staging upload with
--payload {"tabs": [{"tab", "csvPath", "startRow", "index"}]}. It is refused
for the manifest tab and for any managed tab. Formulas are not written: values only. Write formulas
afterwards with a direct `values update` (USER_ENTERED) — cells outside the
pasted range are never touched, and rows below a shorter paste are cleared only
in the columns the CSV covers.

The payload JSON is assembled by the caller after running the saved query
(queries.get + integrations.query) and writing the result to a local CSV:
  {"entries": [{"sheet", "queryId", "queryName", "sqlSnapshot", "refreshedAt",
                "rowCount", "csvPath", "refreshNotes"}]}

A tab filled from rows `dough client-mcp collect` wrote replaces queryId,
sqlSnapshot, rowCount and refreshedAt with the meta file collect wrote beside
the CSV:
  {"sheet", "queryName", "csvPath", "clientMcpMeta", "refreshNotes"}
queryName is the client MCP's name. The manifest row then records the client
MCP id, a JSON sql_snapshot {"kind": "client_mcp", "definitionSha256",
"period", "toolUseIds", ...} and collect's row count and time; a CSV whose row
count differs from the meta is refused.

How content reaches Google: `gws --json` takes a request body only inline, as
one command-line argument, and on managed machines an endpoint-security agent
kills any process whose argument is longer than ~900 characters (Windows caps
the whole command line at 32K regardless). So cell contents never travel on the
command line. The script builds a typed .xlsx, uploads it through Drive as a
staging spreadsheet, copies each tab into the target, and pastes values into
the managed tab IN PLACE — which also keeps the tab's sheetId, so formulas on
other tabs that reference it keep working. Every request body the script does
put on the command line stays under the arg budget (800 characters, more on
Linux; see arg_budget), which `arg-budget` prints for callers' own requests.

Exit codes: 0 success · 2 usage/validation error · 3 manifest drift or version
mismatch · 4 gws failure (binary missing, not authorised, API error).
"""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import zipfile
from pathlib import Path
from xml.sax.saxutils import escape

# ---------------------------------------------------------------------------
# Contract constants. These are shared with skills/excel/scripts/dough_excel.py
# and a test pins them equal: the manifest is one contract, whichever host it
# lives in.
# ---------------------------------------------------------------------------
MANIFEST_SHEET = "Dough Manifest"
# What the manifest tab was called before plugin 0.31.0. Still read; renamed to
# MANIFEST_SHEET in place on the next create/refresh, never deleted.
LEGACY_MANIFEST_SHEET = "Dough"
MANIFEST_VERSION = 1
VERSION_MARKER = f"dough-manifest v{MANIFEST_VERSION}"
MANIFEST_HEADERS = ["sheet", "query_id", "query_name", "sql_snapshot", "last_refreshed", "row_count", "refresh_notes"]
TITLE_TEXT = (
    "This workbook has components that are managed by Dough. Claude: read this sheet "
    "before modifying any managed data sheet. Humans: edit Notes freely; don't edit ids."
)
BANNER_TEMPLATE = (
    "⚡ Managed by Dough · refreshed {date} · this sheet is replaced wholesale on refresh — "
    "build formulas on other sheets; details on the 'Dough Manifest' sheet."
)
DARK_FILL = "111827"
HEADER_FILL = "E5E7EB"
BAND_FILL = "F3F4F6"
TAB_COLOR = "2563EB"
GRAY_TEXT = "6B7280"
COL_WIDTHS = {"A": 24, "B": 38, "C": 28, "D": 30, "E": 22, "F": 10, "G": 48}
# Practical ceiling on what we will write into one managed tab. A workbook-size
# guardrail, NOT an API limit: the fetch layer pages, and a spreadsheet holds
# ten million cells. Same number as Excel so the two skills give one answer.
ROW_CAP = 20_000
# Strict decimal only — see dough_excel.py for why int()/float() are too eager.
NUMERIC_PATTERN = re.compile(r"-?(0|[1-9]\d{0,14})(\.\d+)?")

# ---------------------------------------------------------------------------
# gws mechanics
# ---------------------------------------------------------------------------
# Largest request body the script will put on a command line. Measured: on a
# machine running an endpoint-security agent, gws is killed (SIGKILL, exit 137)
# once a single argument passes ~910 characters. Bodies here are formatting
# and structure requests; cell contents go through the staging upload instead.
# That kill is an endpoint agent on managed Macs (and Windows caps the whole
# command line at 32K); Linux, where hosted agents run, allows one argument of
# 128 KiB, so it gets a far larger budget and a build makes a fraction of the
# calls. DOUGH_GWS_ARG_BUDGET overrides both; `arg-budget` prints the one in force.
ARG_BUDGET = 800
LINUX_ARG_BUDGET = 100_000
ARG_BUDGET_RANGE = (200, 120_000)
MANIFEST_ROWS = 100  # initial grid height of the manifest tab; grown on demand
RETRY_DELAYS = (1, 2, 4, 8, 16)
SPREADSHEET_MIME = "application/vnd.google-apps.spreadsheet"
URL_PATTERN = re.compile(r"docs\.google\.com/spreadsheets/d/([A-Za-z0-9_-]+)")


def fail(code: int, message: str) -> None:
    print(f"dough-sheets: {message}", file=sys.stderr)
    sys.exit(code)


def arg_budget() -> int:
    override = os.environ.get("DOUGH_GWS_ARG_BUDGET", "").strip()
    if override:
        low, high = ARG_BUDGET_RANGE
        if not override.isdigit() or not low <= int(override) <= high:
            fail(2, f"DOUGH_GWS_ARG_BUDGET={override} must be a whole number from {low} to {high}")
        return int(override)
    return LINUX_ARG_BUDGET if sys.platform.startswith("linux") else ARG_BUDGET


def find_gws() -> str:
    """GWS_BIN, then PATH, then where the Dough installer puts it — a binary can
    be present while absent from the PATH a non-interactive shell inherits."""
    override = os.environ.get("GWS_BIN")
    if override:
        if Path(override).is_file():
            return override
        fail(4, f"GWS_BIN={override} is not a file — run the gws-connect skill")
    found = shutil.which("gws")
    if found:
        return found
    home = Path.home()
    local_app_data = Path(os.environ.get("LOCALAPPDATA") or home / "AppData" / "Local")
    for candidate in (
        # install.sh uses /usr/local/bin, or ~/.local/bin when that is not
        # writable; install.ps1 uses %LOCALAPPDATA%\dough\bin.
        Path("/usr/local/bin/gws"),
        home / ".local" / "bin" / "gws",
        local_app_data / "dough" / "bin" / "gws.exe",
    ):
        if candidate.is_file():
            return str(candidate)
    fail(4, "gws is not installed or not on the PATH — run the gws-connect skill first")
    raise AssertionError  # unreachable; keeps type checkers calm


def run_gws(argv: list[str], cwd: str | None = None) -> subprocess.CompletedProcess:
    """Run gws in `cwd`, or in a throwaway folder when there is none. gws saves a
    response that isn't JSON as download.<ext> in its working folder, and Drive
    answers a delete with an empty one, so run from the caller's folder it would
    leave a download.html there (in an agent, that is the agent's own folder)."""
    if cwd is not None:
        return subprocess.run(argv, capture_output=True, text=True, encoding="utf-8", check=False, cwd=cwd)
    scratch = tempfile.mkdtemp(prefix="dough-gws-")
    try:
        return subprocess.run(argv, capture_output=True, text=True, encoding="utf-8", check=False, cwd=scratch)
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


class Gws:
    def __init__(self) -> None:
        self.binary = find_gws()

    def call(self, *args: str, body: dict | None = None, params: dict | None = None,
             upload: str | None = None, cwd: str | None = None) -> dict:
        """One gws invocation. `upload` is a path RELATIVE to `cwd`: gws refuses
        to upload a file from outside its working directory. With no `cwd`, gws
        runs in a throwaway folder (see run_gws)."""
        argv = [self.binary, *args]
        if params is not None:
            argv += ["--params", json.dumps(params, separators=(",", ":"))]
        if body is not None:
            encoded = json.dumps(body, separators=(",", ":"), ensure_ascii=False)
            if len(encoded) > arg_budget():
                fail(2, f"internal: request body for gws {' '.join(args)} is {len(encoded)} chars, over the arg budget")
            argv += ["--json", encoded]
        if upload is not None:
            argv += ["--upload", upload]
        for delay in (*RETRY_DELAYS, None):
            try:
                proc = run_gws(argv, cwd)
            except OSError as error:
                fail(4, f"cannot run gws: {error}")
            if proc.returncode == 0:
                # Every call prints `Using keyring backend: …` on stderr, and may
                # print other noise before the JSON — take stdout from the first brace.
                out = proc.stdout
                start = out.find("{")
                if start < 0:
                    return {}
                try:
                    return json.loads(out[start:])
                except json.JSONDecodeError as error:
                    fail(4, f"gws {' '.join(args)}: unparseable response: {error}")
            if proc.returncode in (-9, 137):
                fail(4, f"gws {' '.join(args)} was killed (exit 137) — on managed machines an endpoint-security "
                        "agent kills long command lines; this is a bug in the script's sizing, please report it")
            stderr = proc.stderr.strip()
            rate_limited = "429" in stderr or "RESOURCE_EXHAUSTED" in stderr or "Quota exceeded" in stderr
            if rate_limited and delay is not None:
                print(f"note: rate limited by the Sheets API; retrying in {delay}s", file=sys.stderr)
                time.sleep(delay)
                continue
            tail = "\n".join(line for line in stderr.splitlines() if "keyring" not in line)[-800:]
            if "401" in stderr or "invalid_grant" in stderr or "unauthorized" in stderr.lower():
                tail += "\n(not authorised — run the gws-connect skill)"
            fail(4, f"gws {' '.join(args)} exited {proc.returncode}:\n{tail}")
        raise AssertionError  # unreachable


def spreadsheet_id(ref: str) -> str:
    match = URL_PATTERN.search(ref)
    if match:
        return match.group(1)
    if re.fullmatch(r"[A-Za-z0-9_-]{20,}", ref):
        return ref
    fail(2, f"not a Google Sheets URL or spreadsheet id: {ref!r}")
    raise AssertionError


def url_of(sid: str) -> str:
    return f"https://docs.google.com/spreadsheets/d/{sid}/edit"


def quote_tab(title: str) -> str:
    return "'" + title.replace("'", "''") + "'"


def column_letter(index: int) -> str:
    """1-based column index → A1 letters."""
    letters = ""
    while index > 0:
        index, remainder = divmod(index - 1, 26)
        letters = chr(65 + remainder) + letters
    return letters


def rgb(hex_color: str) -> dict:
    """Full-precision channels: Google floors to 8-bit, so a rounded 0.3882
    for 0x63 comes back as 0x62."""
    r, g, b = (int(hex_color[i : i + 2], 16) / 255 for i in (0, 2, 4))
    return {"red": r, "green": g, "blue": b}


def pixels(char_width: int) -> int:
    return char_width * 7 + 5


# ---------------------------------------------------------------------------
# Spreadsheet: structure and small writes
# ---------------------------------------------------------------------------
class Spreadsheet:
    def __init__(self, gws: Gws, sid: str) -> None:
        self.gws, self.sid = gws, sid
        self.title = ""
        self.tabs: dict[str, dict] = {}
        self.reload()

    def reload(self) -> None:
        body = self.gws.call(
            "sheets", "spreadsheets", "get",
            params={"spreadsheetId": self.sid, "fields": "properties.title,sheets.properties"},
        )
        self.title = body.get("properties", {}).get("title", "")
        self.tabs = {s["properties"]["title"]: s["properties"] for s in body.get("sheets", [])}

    def batch(self, requests: list[dict]) -> list[dict]:
        """batchUpdate, split into as many calls as arg_budget() requires, in order.

        A Sheets batch is atomic; a split one is not. Requests are ordered so
        that a failure leaves the spreadsheet in a state the next run repairs
        (a tab cleared but unformatted, never a manifest row without its tab).
        """
        replies: list[dict] = []
        group: list[dict] = []
        budget = arg_budget()
        for request in requests:
            candidate = group + [request]
            if group and len(json.dumps({"requests": candidate}, separators=(",", ":"), ensure_ascii=False)) > budget:
                replies += self._batch(group)
                group = []
            group.append(request)
        if group:
            replies += self._batch(group)
        return replies

    def _batch(self, requests: list[dict]) -> list[dict]:
        reply = self.gws.call(
            "sheets", "spreadsheets", "batchUpdate",
            params={"spreadsheetId": self.sid}, body={"requests": requests},
        )
        return reply.get("replies", [])

    def read(self, a1_range: str) -> list[list]:
        body = self.gws.call(
            "sheets", "spreadsheets", "values", "get",
            params={"spreadsheetId": self.sid, "range": a1_range, "valueRenderOption": "UNFORMATTED_VALUE"},
        )
        return body.get("values", [])

    def write_small(self, tab: str, first_row: int, rows: list[list]) -> None:
        """RAW values for the few fixed cells that are known to be short (the
        manifest's title rows). Everything else goes through Staging."""
        ncols = max((len(r) for r in rows), default=1)
        a1 = f"{quote_tab(tab)}!A{first_row}:{column_letter(ncols)}{first_row + len(rows) - 1}"
        self.gws.call(
            "sheets", "spreadsheets", "values", "update",
            params={"spreadsheetId": self.sid, "range": a1, "valueInputOption": "RAW"},
            body={"values": rows},
        )


# ---------------------------------------------------------------------------
# Staging: cell contents travel as a typed .xlsx, never on the command line
# ---------------------------------------------------------------------------
def sheet_xml(rows: list[list]) -> str:
    """One worksheet. Strings are inline (no shared-strings part), numbers are
    numbers, so Google's importer keeps '0100' as text and 100 as a number."""
    out = [
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>',
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData>',
    ]
    for r, row in enumerate(rows, 1):
        cells = []
        for c, value in enumerate(row, 1):
            if value is None or value == "":
                continue
            ref = f"{column_letter(c)}{r}"
            if isinstance(value, bool):
                cells.append(f'<c r="{ref}" t="b"><v>{int(value)}</v></c>')
            elif isinstance(value, (int, float)):
                cells.append(f'<c r="{ref}"><v>{value!r}</v></c>')
            else:
                cells.append(f'<c r="{ref}" t="inlineStr"><is><t xml:space="preserve">{escape(str(value))}</t></is></c>')
        out.append(f'<row r="{r}">{"".join(cells)}</row>')
    out.append("</sheetData></worksheet>")
    return "".join(out)


def build_xlsx(path: str, sheets: dict[str, list[list]]) -> None:
    names = list(sheets)
    content_types = [
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>',
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">',
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>',
        '<Default Extension="xml" ContentType="application/xml"/>',
        '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>',
    ]
    workbook = [
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>',
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheets>',
    ]
    workbook_rels = [
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>',
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">',
    ]
    for i, name in enumerate(names, 1):
        content_types.append(f'<Override PartName="/xl/worksheets/sheet{i}.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>')
        workbook.append(f'<sheet name="{escape(name)}" sheetId="{i}" r:id="rId{i}"/>')
        workbook_rels.append(f'<Relationship Id="rId{i}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet{i}.xml"/>')
    content_types.append("</Types>")
    workbook.append("</sheets></workbook>")
    workbook_rels.append("</Relationships>")
    root_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>'
        "</Relationships>"
    )
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml", "".join(content_types))
        z.writestr("_rels/.rels", root_rels)
        z.writestr("xl/workbook.xml", "".join(workbook))
        z.writestr("xl/_rels/workbook.xml.rels", "".join(workbook_rels))
        for i, name in enumerate(names, 1):
            z.writestr(f"xl/worksheets/sheet{i}.xml", sheet_xml(sheets[name]))


class Staging:
    """A temporary spreadsheet holding every tab this run will write.

    Built as an .xlsx on disk, uploaded once through Drive (which converts it
    to a Google Sheet), then each tab is copied into the target spreadsheet
    with `sheets.copyTo`. Deleted when the run ends, whatever happened.
    """

    def __init__(self, gws: Gws, sheets: dict[str, list[list]]) -> None:
        self.gws = gws
        self.sid: str | None = None
        stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%d-%H%M%S")
        with tempfile.TemporaryDirectory() as tmp:
            build_xlsx(os.path.join(tmp, "staging.xlsx"), sheets)
            self.sid = gws.call(
                "drive", "files", "create",
                body={"name": f"dough-sheets staging {stamp}", "mimeType": SPREADSHEET_MIME},
                params={"fields": "id"}, upload="staging.xlsx", cwd=tmp,
            )["id"]
        body = gws.call("sheets", "spreadsheets", "get", params={"spreadsheetId": self.sid, "fields": "sheets.properties(sheetId,title)"})
        self.tabs = {s["properties"]["title"]: s["properties"]["sheetId"] for s in body.get("sheets", [])}
        missing = set(sheets) - set(self.tabs)
        if missing:
            self.close()
            fail(4, f"staging upload lost tabs {sorted(missing)}")

    def copy_into(self, book: Spreadsheet, name: str) -> dict:
        """Copy a staged tab into `book`; returns the copy's properties (its
        sheetId and whatever title Google gave it)."""
        return self.gws.call(
            "sheets", "spreadsheets", "sheets", "copyTo",
            params={"spreadsheetId": self.sid, "sheetId": self.tabs[name]},
            body={"destinationSpreadsheetId": book.sid},
        )

    def close(self) -> None:
        if not self.sid:
            return
        # Not Gws.call: a failed delete is a note, never a failed run.
        try:
            code = run_gws([self.gws.binary, "drive", "files", "delete", "--params", json.dumps({"fileId": self.sid})]).returncode
        except OSError:
            code = -1
        if code != 0:
            print(f"note: could not delete the staging spreadsheet {self.sid}; delete it from Drive by hand", file=sys.stderr)
        self.sid = None


# ---------------------------------------------------------------------------
# Formatting requests
# ---------------------------------------------------------------------------
def band_requests(sheet_id: int, ncols: int) -> list[dict]:
    """Row 1 as a dark band: fill and white bold text applied cell by cell
    across the width, text in A1 overflowing across it. Never merged — merged
    ranges break sorting, filtering, and programmatic reads."""
    return [{
        "repeatCell": {
            "range": {"sheetId": sheet_id, "startRowIndex": 0, "endRowIndex": 1, "startColumnIndex": 0, "endColumnIndex": max(1, ncols)},
            "cell": {"userEnteredFormat": {
                "backgroundColor": rgb(DARK_FILL),
                "textFormat": {"bold": True, "foregroundColor": rgb("FFFFFF")},
                "verticalAlignment": "TOP",
                "wrapStrategy": "OVERFLOW_CELL",
            }},
            "fields": "userEnteredFormat(backgroundColor,textFormat,verticalAlignment,wrapStrategy)",
        }
    }]


def manifest_tab_requests(sheet_id: int) -> list[dict]:
    """Formatting for a freshly added manifest tab (values are written separately)."""
    requests = band_requests(sheet_id, len(MANIFEST_HEADERS))
    requests += [
        {"updateDimensionProperties": {
            "range": {"sheetId": sheet_id, "dimension": "ROWS", "startIndex": 0, "endIndex": 1},
            "properties": {"pixelSize": 40}, "fields": "pixelSize"}},
        {"repeatCell": {
            "range": {"sheetId": sheet_id, "startRowIndex": 1, "endRowIndex": 2, "startColumnIndex": 0, "endColumnIndex": 1},
            "cell": {"userEnteredFormat": {"textFormat": {"fontSize": 9, "foregroundColor": rgb(GRAY_TEXT)}}},
            "fields": "userEnteredFormat.textFormat"}},
        {"repeatCell": {
            "range": {"sheetId": sheet_id, "startRowIndex": 2, "endRowIndex": 3, "startColumnIndex": 0, "endColumnIndex": len(MANIFEST_HEADERS)},
            "cell": {"userEnteredFormat": {"backgroundColor": rgb(HEADER_FILL), "textFormat": {"bold": True}}},
            "fields": "userEnteredFormat(backgroundColor,textFormat)"}},
        {"setBasicFilter": {"filter": {"range": {
            "sheetId": sheet_id, "startRowIndex": 2, "endRowIndex": 3, "startColumnIndex": 0, "endColumnIndex": len(MANIFEST_HEADERS)}}}},
    ]
    for i, letter in enumerate(COL_WIDTHS):
        requests.append({"updateDimensionProperties": {
            "range": {"sheetId": sheet_id, "dimension": "COLUMNS", "startIndex": i, "endIndex": i + 1},
            "properties": {"pixelSize": pixels(COL_WIDTHS[letter])}, "fields": "pixelSize"}})
    return requests


def manifest_row_requests(sheet_id: int, row: int) -> list[dict]:
    """Wrap + top-align the row; monospace sql_snapshot; band even rows."""
    r0 = row - 1
    fmt = {"wrapStrategy": "WRAP", "verticalAlignment": "TOP"}
    if row % 2 == 0:
        fmt["backgroundColor"] = rgb(BAND_FILL)
    return [
        {"repeatCell": {
            "range": {"sheetId": sheet_id, "startRowIndex": r0, "endRowIndex": r0 + 1, "startColumnIndex": 0, "endColumnIndex": len(MANIFEST_HEADERS)},
            "cell": {"userEnteredFormat": fmt},
            "fields": "userEnteredFormat(" + ",".join(fmt) + ")"}},
        {"repeatCell": {
            "range": {"sheetId": sheet_id, "startRowIndex": r0, "endRowIndex": r0 + 1, "startColumnIndex": 3, "endColumnIndex": 4},
            "cell": {"userEnteredFormat": {"textFormat": {"fontFamily": "Courier New", "fontSize": 9}}},
            "fields": "userEnteredFormat.textFormat"}},
    ]


def data_tab_requests(sheet_id: int, ncols: int) -> list[dict]:
    return band_requests(sheet_id, ncols) + [
        {"repeatCell": {
            "range": {"sheetId": sheet_id, "startRowIndex": 1, "endRowIndex": 2, "startColumnIndex": 0, "endColumnIndex": max(1, ncols)},
            "cell": {"userEnteredFormat": {"textFormat": {"bold": True}}},
            "fields": "userEnteredFormat.textFormat"}},
        {"updateSheetProperties": {
            "properties": {"sheetId": sheet_id, "tabColor": rgb(TAB_COLOR)},
            "fields": "tabColor"}},
    ]


def resize_request(sheet_id: int, nrows: int, ncols: int, title: str | None = None) -> dict:
    properties: dict = {"sheetId": sheet_id, "gridProperties": {"rowCount": max(1, nrows), "columnCount": max(1, ncols)}}
    fields = "gridProperties.rowCount,gridProperties.columnCount"
    if title is not None:
        properties["title"] = title
        fields = "title," + fields
    return {"updateSheetProperties": {"properties": properties, "fields": fields}}


def copy_paste_request(source_id: int, nrows: int, ncols: int, target_id: int, row0: int, source_row0: int = 0) -> dict:
    """Destination bounded exactly: an open-ended destination makes Sheets
    repeat the source to fill the rest of the grid."""
    return {"copyPaste": {
        "source": {"sheetId": source_id, "startRowIndex": source_row0, "endRowIndex": source_row0 + nrows, "startColumnIndex": 0, "endColumnIndex": ncols},
        "destination": {"sheetId": target_id, "startRowIndex": row0, "endRowIndex": row0 + nrows, "startColumnIndex": 0, "endColumnIndex": ncols},
        "pasteType": "PASTE_VALUES",
    }}


# ---------------------------------------------------------------------------
# Manifest
# ---------------------------------------------------------------------------
def manifest_tab_name(tabs) -> str | None:
    """The manifest tab's title in this spreadsheet: the current name, else the
    legacy one, else None. When both exist the current one wins."""
    if MANIFEST_SHEET in tabs:
        if LEGACY_MANIFEST_SHEET in tabs:
            print(f"note: both '{MANIFEST_SHEET}' and '{LEGACY_MANIFEST_SHEET}' tabs exist; "
                  f"reading '{MANIFEST_SHEET}'", file=sys.stderr)
        return MANIFEST_SHEET
    if LEGACY_MANIFEST_SHEET in tabs:
        return LEGACY_MANIFEST_SHEET
    return None


def read_manifest(book: Spreadsheet) -> list[dict]:
    """Manifest rows (with their spreadsheet row numbers), or fail(3)."""
    name = manifest_tab_name(book.tabs)
    if name is None:
        fail(3, f"no '{MANIFEST_SHEET}' sheet — not a Dough-managed spreadsheet")
    grid = book.read(f"{quote_tab(name)}!A1:{column_letter(len(MANIFEST_HEADERS))}")

    def cell(r: int, c: int) -> str:
        return str(grid[r][c]) if r < len(grid) and c < len(grid[r]) and grid[r][c] is not None else ""

    marker = cell(1, 0).strip()
    if not marker.startswith("dough-manifest"):
        fail(3, f"'{name}'!A2 is not a dough-manifest marker: {marker!r}")
    match = re.fullmatch(r"dough-manifest v(\d+)", marker)
    if not match:
        fail(3, f"unrecognized manifest marker {marker!r}; expected {VERSION_MARKER!r}")
    version = int(match.group(1))
    if version > MANIFEST_VERSION:
        fail(3, f"manifest version v{version} is newer than this script ({VERSION_MARKER}); update the Dough plugin")
    if version < MANIFEST_VERSION:
        fail(3, f"manifest version v{version} predates this script ({VERSION_MARKER}); re-create the spreadsheet or migrate it to {VERSION_MARKER}")
    headers = [cell(2, i) for i in range(len(MANIFEST_HEADERS))]
    if headers != MANIFEST_HEADERS:
        fail(3, f"manifest headers drifted: {headers}")
    rows = []
    for r in range(3, len(grid)):
        raw = [grid[r][c] if c < len(grid[r]) else "" for c in range(len(MANIFEST_HEADERS))]
        if not any(v not in (None, "") for v in raw):
            continue
        values = ["" if v is None else v for v in raw]
        rows.append({"row": r + 1, **dict(zip(MANIFEST_HEADERS, values))})
    return rows


def adopt_legacy_manifest(book: Spreadsheet) -> None:
    """Rename a legacy-named manifest tab to MANIFEST_SHEET in place. Call only
    after read_manifest has validated it. Same sheetId, so its position,
    formatting, rows and every reference to it survive; old spreadsheets
    converge on the new name on their next write instead of growing a second
    manifest."""
    if MANIFEST_SHEET in book.tabs or LEGACY_MANIFEST_SHEET not in book.tabs:
        return
    sheet_id = book.tabs[LEGACY_MANIFEST_SHEET]["sheetId"]
    book.batch([{"updateSheetProperties": {
        "properties": {"sheetId": sheet_id, "title": MANIFEST_SHEET}, "fields": "title"}}])
    book.reload()
    print(f"note: renamed the '{LEGACY_MANIFEST_SHEET}' tab to '{MANIFEST_SHEET}'", file=sys.stderr)


def ensure_manifest_tab(book: Spreadsheet, drop_default: bool = False) -> None:
    if MANIFEST_SHEET in book.tabs or LEGACY_MANIFEST_SHEET in book.tabs:
        return
    reply = book.batch([{"addSheet": {"properties": {
        "title": MANIFEST_SHEET, "index": 0,
        "gridProperties": {"rowCount": MANIFEST_ROWS, "columnCount": len(MANIFEST_HEADERS), "frozenRowCount": 3},
    }}}])
    sheet_id = reply[0]["addSheet"]["properties"]["sheetId"]
    book.write_small(MANIFEST_SHEET, 1, [[TITLE_TEXT], [VERSION_MARKER], list(MANIFEST_HEADERS)])
    requests = manifest_tab_requests(sheet_id)
    if drop_default:
        # A spreadsheet is born with `Sheet1`; on a spreadsheet WE created it
        # is noise, on one the user handed us it is theirs.
        for title, props in book.tabs.items():
            if title != MANIFEST_SHEET:
                requests.append({"deleteSheet": {"sheetId": props["sheetId"]}})
    book.batch(requests)
    book.reload()


def manifest_values(entry: dict) -> list:
    row_count = entry["rowCount"]
    if not isinstance(row_count, (int, float)):
        row_count = int(str(row_count)) if str(row_count).isdigit() else str(row_count)
    return [entry["sheet"], entry["queryId"], entry["queryName"], entry["sqlSnapshot"], entry["refreshedAt"], row_count, entry.get("refreshNotes", "")]


def write_manifest_rows(book: Spreadsheet, staging: Staging, manifest_rows: list[dict], entries: list[dict]) -> None:
    """Upsert one manifest row per entry, keyed by sheet name, from the staged
    `manifest` tab (row i of it is entry i)."""
    sheet = book.tabs[MANIFEST_SHEET]
    targets = []
    for entry in entries:
        target = next((row["row"] for row in manifest_rows if str(row["sheet"]) == entry["sheet"]), None)
        if target is None:
            target = max([row["row"] for row in manifest_rows] + [r for r in targets] + [3]) + 1
            manifest_rows.append({"row": target, **dict(zip(MANIFEST_HEADERS, manifest_values(entry)))})
        targets.append(target)
    copy = staging.copy_into(book, "manifest")
    requests = []
    if max(targets) > sheet["gridProperties"]["rowCount"]:
        requests.append(resize_request(sheet["sheetId"], max(targets) + MANIFEST_ROWS, len(MANIFEST_HEADERS)))
    for i, target in enumerate(targets):
        requests.append(copy_paste_request(copy["sheetId"], 1, len(MANIFEST_HEADERS), sheet["sheetId"], target - 1, source_row0=i))
        requests += manifest_row_requests(sheet["sheetId"], target)
    requests.append({"deleteSheet": {"sheetId": copy["sheetId"]}})
    book.batch(requests)


# ---------------------------------------------------------------------------
# Data tabs
# ---------------------------------------------------------------------------
def parse_csv(text: str) -> list[list[str]]:
    """Rows of a CSV, keeping line breaks inside quoted cells (as \\n). Parsing
    text.splitlines() would drop them: the reader only sees line ends it is given."""
    return [[cell.replace("\r\n", "\n") for cell in row] for row in csv.reader(io.StringIO(text, newline=""))]


def read_csv_file(path: str, sheet: str):
    try:
        text = Path(path).read_text(encoding="utf-8-sig")
    except OSError as error:
        fail(2, f"{sheet}: cannot read csvPath {path}: {error}")
    parsed = [row for row in parse_csv(text) if row]
    if not parsed:
        fail(2, f"{sheet}: csvPath {path} is empty")
    return parsed[0], parsed[1:]


def coerce(value: str):
    """CSV gives strings; stage unambiguous decimals as numbers so formulas work."""
    if value == "":
        return ""
    if not NUMERIC_PATTERN.fullmatch(value):
        return value
    return float(value) if "." in value else int(value)


def data_grid(entry: dict) -> list[list]:
    headers, rows = read_csv_file(entry["csvPath"], entry["sheet"])
    if len(rows) > ROW_CAP:
        fail(2, f"{entry['sheet']}: {len(rows)} rows exceeds the {ROW_CAP} cap — use a lower grain")
    banner = BANNER_TEMPLATE.format(date=entry["refreshedAt"][:10])
    return [[banner], list(headers)] + [[coerce(v) for v in row] for row in rows]


# Banner, headers, and one row under them even when the result is empty: formulas on other tabs read a data tab
# from row 3 down, and on a tab that ends at its headers that range is outside the grid. SUMIFS gives #REF!, and
# however the tab later grows, Sheets moves the range below the new rows: a SUM then reads 0 with no error.
MIN_DATA_TAB_ROWS = 3


def write_data_sheet(book: Spreadsheet, staging: Staging, key: str, entry: dict, grid: list[list]) -> str:
    nrows = len(grid)
    tab_rows = max(nrows, MIN_DATA_TAB_ROWS)
    ncols = max(len(r) for r in grid)
    title = entry["sheet"]
    copy = staging.copy_into(book, key)
    warning = ""
    if title in book.tabs:
        if book.tabs[title].get("gridProperties", {}).get("rowCount", MIN_DATA_TAB_ROWS) < MIN_DATA_TAB_ROWS:
            # Left by a version before 0.36.1. Nothing grows it without the shift, so say what it broke.
            warning = (f"\nWARNING: {title!r} had no row under its headers, so formulas that read it now point below its "
                       f"data and may show 0 or #REF!. Enter them again, reading from row 3 ({quote_tab(title)}!A3:A).")
        # Wholesale replace, per contract — but IN PLACE. Deleting the tab
        # would turn every formula that references it into an error,
        # permanently; clearing keeps the sheetId and every reference to it.
        target = book.tabs[title]["sheetId"]
        requests = [
            {"updateCells": {"range": {"sheetId": target}, "fields": "*"}},
            resize_request(target, tab_rows, ncols),
            copy_paste_request(copy["sheetId"], nrows, ncols, target, 0),
            {"deleteSheet": {"sheetId": copy["sheetId"]}},
        ]
    else:
        target = copy["sheetId"]
        requests = [resize_request(target, tab_rows, ncols, title=title)]
    book.batch(requests + data_tab_requests(target, ncols))
    book.reload()
    return f"{title}: {nrows - 2} rows · refreshed {entry['refreshedAt']}{warning}"


def write_all(book: Spreadsheet, entries: list[dict], manifest_rows: list[dict]) -> list[str]:
    """Stage every tab once, then land each in the target. Validation (CSV
    readable, under the cap) happens before anything touches Google."""
    grids = {f"t{i}": data_grid(entry) for i, entry in enumerate(entries, 1)}
    staged = dict(grids)
    staged["manifest"] = [manifest_values(entry) for entry in entries]
    staging = Staging(book.gws, staged)
    try:
        summaries = [write_data_sheet(book, staging, key, entry, grids[key]) for key, entry in zip(grids, entries)]
        write_manifest_rows(book, staging, manifest_rows, entries)
    finally:
        staging.close()
    return summaries


# ---------------------------------------------------------------------------
# Plain tabs (put-tab)
# ---------------------------------------------------------------------------
BANNER_PREFIX = BANNER_TEMPLATE.split("{date}")[0].split(" · ")[0]


def read_plain_grid(path: str) -> list[list]:
    """The CSV as the grid it describes: every line a row, blank lines kept as
    blank rows (a caller's layout uses them), trailing blank lines dropped.
    Values typed as `create` types them."""
    try:
        text = Path(path).read_text(encoding="utf-8-sig")
    except OSError as error:
        fail(2, f"cannot read --csv {path}: {error}")
    rows = [[coerce(v) for v in row] for row in parse_csv(text)]
    while rows and not any(v != "" for v in rows[-1]):
        rows.pop()
    if not rows:
        fail(2, f"--csv {path} is empty")
    if len(rows) > ROW_CAP:
        fail(2, f"--csv {path}: {len(rows)} rows exceeds the {ROW_CAP} cap")
    return rows


def refuse_managed(book: Spreadsheet, title: str) -> None:
    """put-tab must never become a way to write around the managed-tab contract."""
    if title in (MANIFEST_SHEET, LEGACY_MANIFEST_SHEET):
        fail(2, f"{title!r} is the manifest tab — put-tab writes ordinary tabs only")
    if manifest_tab_name(book.tabs) is not None:
        managed = {str(row["sheet"]) for row in read_manifest(book)}
        if title in managed:
            fail(2, f"{title!r} is a Dough-managed tab — refresh it from its saved query instead")
    if title in book.tabs:
        a1 = book.read(f"{quote_tab(title)}!A1")
        if a1 and a1[0] and str(a1[0][0]).startswith(BANNER_PREFIX):
            fail(2, f"{title!r} carries the managed-tab banner but is not in the manifest — "
                    "that is drift; reconcile it before writing here")


# A tab put-tab creates is at least Google's default size, so the caller can
# write formulas beside and below the values it pasted.
NEW_TAB_ROWS, NEW_TAB_COLS = 1000, 26


def put_tabs(book: Spreadsheet, tabs: list[dict]) -> list[str]:
    """Values into each `tabs[i]["tab"]` IN PLACE, through ONE staging upload.
    A tab keeps its sheetId (so formulas that reference it survive), and nothing
    outside its written rows × CSV columns changes, except stale values below a
    shorter paste in those columns. Grids grow, never shrink: shrinking would
    delete cells someone else put there."""
    missing = [t for t in tabs if t["tab"] not in book.tabs]
    if missing:
        book.batch([{"addSheet": {"properties": {
            "title": t["tab"],
            **({"index": t["index"]} if t["index"] is not None else {}),
            "gridProperties": {"rowCount": max(NEW_TAB_ROWS, t["startRow"] - 1 + len(t["grid"])),
                               "columnCount": max(NEW_TAB_COLS, max(len(r) for r in t["grid"]))},
        }}} for t in missing])
        book.reload()
    staging = Staging(book.gws, {f"g{i}": t["grid"] for i, t in enumerate(tabs, 1)})
    summaries = []
    try:
        for i, t in enumerate(tabs, 1):
            grid, row0 = t["grid"], t["startRow"] - 1
            nrows, ncols = len(grid), max(len(r) for r in grid)
            target = book.tabs[t["tab"]]
            target_id = target["sheetId"]
            have_rows = target["gridProperties"]["rowCount"]
            have_cols = target["gridProperties"]["columnCount"]
            copy = staging.copy_into(book, f"g{i}")
            requests = []
            if row0 + nrows > have_rows or ncols > have_cols:
                requests.append(resize_request(target_id, max(have_rows, row0 + nrows), max(have_cols, ncols)))
            requests.append(copy_paste_request(copy["sheetId"], nrows, ncols, target_id, row0))
            if have_rows > row0 + nrows:
                requests.append({"updateCells": {
                    "range": {"sheetId": target_id, "startRowIndex": row0 + nrows, "endRowIndex": have_rows,
                              "startColumnIndex": 0, "endColumnIndex": ncols},
                    "fields": "userEnteredValue"}})
            requests.append({"deleteSheet": {"sheetId": copy["sheetId"]}})
            book.batch(requests)
            summaries.append(f"{t['tab']}: {nrows} rows × {ncols} columns written to rows {row0 + 1}–{row0 + nrows}")
    finally:
        staging.close()
    book.reload()
    return summaries


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# Client MCPs
# ---------------------------------------------------------------------------
# A managed tab filled from rows `dough client-mcp collect` wrote. Its manifest
# row comes from collect's meta file, never from the caller: the gym's scorer
# reads `sql_snapshot` to prove the tab holds the rows collect checked, not rows
# Claude typed from an MCP response.
CLIENT_MCP_META_FIELDS = ("clientMcpId", "definitionSha256", "period", "toolUseIds", "rowCount", "collectedAt")
CLIENT_MCP_SET_FIELDS = ("queryId", "sqlSnapshot", "rowCount", "refreshedAt")


def client_mcp_entry(entry: dict) -> dict:
    """Fill a `clientMcpMeta` entry's manifest fields from collect's meta file."""
    sheet = entry.get("sheet", "?")
    given = sorted(set(CLIENT_MCP_SET_FIELDS) & set(entry))
    if given:
        fail(2, f"payload entry for {sheet!r}: clientMcpMeta sets {given} from the collected rows; leave them out")
    if "csvPath" not in entry:
        fail(2, f"payload entry for {sheet!r}: clientMcpMeta needs csvPath, the CSV collect wrote beside it")
    path = entry["clientMcpMeta"]
    try:
        meta = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError) as error:
        fail(2, f"{sheet}: cannot read clientMcpMeta {path}: {error}")
    if not isinstance(meta, dict):
        fail(2, f"{sheet}: clientMcpMeta {path} is not collect's meta file")
    missing = [f for f in CLIENT_MCP_META_FIELDS if f not in meta]
    if missing:
        fail(2, f"{sheet}: clientMcpMeta {path} is missing {missing}: use the .meta.json dough client-mcp collect wrote")
    ids, count = meta["toolUseIds"], meta["rowCount"]
    if not isinstance(ids, list) or not all(isinstance(i, str) for i in ids) or isinstance(count, bool) or not isinstance(count, int):
        fail(2, f"{sheet}: clientMcpMeta {path} is malformed (toolUseIds must be a list of ids, rowCount a whole number)")
    _, rows = read_csv_file(entry["csvPath"], sheet)
    if len(rows) != count:
        fail(2, f"{sheet}: the CSV has {len(rows)} data rows but its collect meta says {count}. "
                "Fill the tab from the CSV dough client-mcp collect wrote, unedited, or collect again.")
    snapshot = json.dumps({"kind": "client_mcp", "clientMcpId": meta["clientMcpId"],
                           "definitionSha256": meta["definitionSha256"], "period": meta["period"],
                           "toolUseIds": ids}, separators=(",", ":"))
    notes = f"client MCP; collected {meta['collectedAt']}"
    if entry.get("refreshNotes"):
        notes += f". {entry['refreshNotes']}"
    return {**entry, "queryId": meta["clientMcpId"], "sqlSnapshot": snapshot, "rowCount": count,
            "refreshedAt": meta["collectedAt"], "refreshNotes": notes}


# After a client MCP tab is written, tell Dough which sheet and tab hold the
# rows, so the MCP call's page can link each month to them. Best effort: the
# rows are already written and nothing depends on the link, so a failure is one
# warning line, never an exit code. Always through the dough CLI, which holds
# the person's login; this script never talks to Dough itself.
RECORD_SHEET_TIMEOUT_SECONDS = 20


def find_dough() -> str | None:
    """DOUGH_BIN, then PATH, then where the Dough installer puts it."""
    override = os.environ.get("DOUGH_BIN")
    if override:
        return override if Path(override).is_file() else None
    found = shutil.which("dough")
    if found:
        return found
    home = Path.home()
    local_app_data = Path(os.environ.get("LOCALAPPDATA") or home / "AppData" / "Local")
    for candidate in (
        Path("/usr/local/bin/dough"),
        home / ".local" / "bin" / "dough",
        local_app_data / "dough" / "bin" / "dough.exe",
    ):
        if candidate.is_file():
            return str(candidate)
    return None


def collect_id_of(meta_path: str) -> str | None:
    """The collect's id, or None for a meta written before CLI 0.3.29."""
    try:
        meta = json.loads(Path(meta_path).read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return None
    collect_id = meta.get("collectId") if isinstance(meta, dict) else None
    return collect_id if isinstance(collect_id, str) and collect_id else None


def record_sheet_failure(tab: str, target: list[str], meta_path: str) -> str | None:
    """Run `dough client-mcp record-sheet`; the reason it failed, or None."""
    dough = find_dough()
    if dough is None:
        return "dough is not installed or not on the PATH"
    # --tab=<name>: a tab named like a flag stays a value. stdin closed: a
    # prompt (say, to log in) fails at once instead of waiting out the timeout.
    argv = [dough, "client-mcp", "record-sheet", meta_path, f"--tab={tab}", *target]
    try:
        done = subprocess.run(argv, capture_output=True, text=True, encoding="utf-8", errors="replace",
                              stdin=subprocess.DEVNULL, check=False, timeout=RECORD_SHEET_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        return f"dough did not answer within {RECORD_SHEET_TIMEOUT_SECONDS} seconds"
    except (OSError, ValueError) as error:
        return str(error)
    if done.returncode == 0:
        return None
    lines = [line.strip() for line in (done.stderr or done.stdout or "").splitlines() if line.strip()]
    return lines[-1].rstrip(".") if lines else f"dough exited {done.returncode}"


def record_client_mcp_tab(entry: dict, tab: str, target: list[str]) -> None:
    """Record where a client MCP entry's rows were written. `target` is
    ["--url=<url>"] or ["--file=<name>"]."""
    meta_path = entry.get("clientMcpMeta")
    if not meta_path or collect_id_of(meta_path) is None:
        return
    reason = record_sheet_failure(tab, target, meta_path)
    if reason is not None:
        print(f"Couldn't record the worksheet for {tab} on Dough: {reason}. The rows are written.", file=sys.stderr)


def record_written_tabs(book: Spreadsheet, entries: list[dict]) -> None:
    """After write_all: record each client MCP tab's link on its collect.
    write_data_sheet reloads the book after each tab, so book.tabs is current."""
    for entry in entries:
        if not entry.get("clientMcpMeta") or collect_id_of(entry["clientMcpMeta"]) is None:
            continue
        tab = entry["sheet"]
        props = book.tabs.get(tab)
        if props is None:
            print(f"Couldn't record the worksheet for {tab} on Dough: the tab is not in the spreadsheet. The rows are written.",
                  file=sys.stderr)
            continue
        record_client_mcp_tab(entry, tab, [f"--url={url_of(book.sid)}#gid={props['sheetId']}"])

def load_payload(path: str) -> list:
    try:
        with open(path, encoding="utf-8") as f:
            payload = json.load(f)
    except (OSError, json.JSONDecodeError) as error:
        fail(2, f"cannot read payload {path}: {error}")
    entries = payload.get("entries")
    if not isinstance(entries, list) or not entries:
        fail(2, "payload must contain a non-empty 'entries' list")
    entries = [client_mcp_entry(e) if isinstance(e, dict) and "clientMcpMeta" in e else e for e in entries]
    required = {"sheet", "queryId", "queryName", "sqlSnapshot", "refreshedAt", "rowCount"}
    for entry in entries:
        missing = required - set(entry)
        if missing:
            fail(2, f"payload entry for {entry.get('sheet', '?')!r} missing {sorted(missing)}")
        if entry["sheet"] in (MANIFEST_SHEET, LEGACY_MANIFEST_SHEET):
            fail(2, f"{entry['sheet']!r} is reserved for the manifest — name the data tab something else")
    if len({e["sheet"] for e in entries}) != len(entries):
        fail(2, "payload names the same sheet twice")
    return entries


def cmd_list(args) -> None:
    book = Spreadsheet(Gws(), spreadsheet_id(args.sheet))
    rows = read_manifest(book)
    entries = [{k: v for k, v in row.items() if k != "row"} for row in rows]
    print(json.dumps({"version": VERSION_MARKER, "title": book.title, "url": url_of(book.sid), "entries": entries}, indent=2, ensure_ascii=False))


def create_spreadsheet(gws: Gws, title: str, folder: str | None) -> str:
    body = {"name": title, "mimeType": SPREADSHEET_MIME}
    if folder:
        body["parents"] = [folder]
    return gws.call("drive", "files", "create", body=body, params={"fields": "id"})["id"]


def cmd_create(args) -> None:
    entries = load_payload(args.payload)
    if bool(args.sheet) == bool(args.new):
        fail(2, "create takes either <sheet> or --new \"Title\", not both and not neither")
    for entry in entries:
        if "csvPath" not in entry:
            fail(2, f"create requires csvPath for {entry['sheet']!r}")
    gws = Gws()
    fresh = bool(args.new)
    sid = create_spreadsheet(gws, args.new, args.folder) if fresh else spreadsheet_id(args.sheet)
    book = Spreadsheet(gws, sid)
    ensure_manifest_tab(book, drop_default=fresh)
    manifest_rows = read_manifest(book)
    adopt_legacy_manifest(book)
    summaries = write_all(book, entries, manifest_rows)
    record_written_tabs(book, entries)
    if fresh:
        print(url_of(sid))
    print("\n".join(summaries))


def cmd_refresh(args) -> None:
    entries = load_payload(args.payload)
    book = Spreadsheet(Gws(), spreadsheet_id(args.sheet))
    manifest_rows = read_manifest(book)
    adopt_legacy_manifest(book)
    known = {str(row["sheet"]) for row in manifest_rows}
    wanted = {e["sheet"] for e in entries} if args.all or not args.sheets else set(args.sheets.split(","))
    unknown = wanted - known
    if unknown:
        fail(3, f"payload/--sheets name sheets not in the manifest: {sorted(unknown)} — reconcile first")
    missing = [str(row["sheet"]) for row in manifest_rows if row["sheet"] in wanted and row["sheet"] not in book.tabs]
    if missing:
        print(f"note: manifest rows whose sheets were deleted (recreating): {missing}", file=sys.stderr)
    selected = [e for e in entries if e["sheet"] in wanted]
    for entry in selected:
        if "csvPath" not in entry:
            fail(2, f"refresh requires csvPath for {entry['sheet']!r}")
    summaries = write_all(book, selected, manifest_rows) if selected else []
    record_written_tabs(book, selected)
    print("\n".join(summaries) if summaries else "nothing to refresh")


def put_tab_entries(args) -> list[dict]:
    """--payload {"tabs": [{"tab", "csvPath", "startRow"?, "index"?}]}, or the
    single-tab flags. Validated before anything touches Google."""
    if bool(args.payload) == bool(args.tab):
        fail(2, "put-tab takes either --payload or --tab with --csv, not both and not neither")
    if args.payload:
        try:
            with open(args.payload, encoding="utf-8") as f:
                raw = json.load(f).get("tabs")
        except (OSError, json.JSONDecodeError, AttributeError) as error:
            fail(2, f"cannot read payload {args.payload}: {error}")
        if not isinstance(raw, list) or not raw:
            fail(2, "payload must contain a non-empty 'tabs' list")
    else:
        if not args.csv:
            fail(2, "--tab needs --csv")
        raw = [{"tab": args.tab, "csvPath": args.csv, "startRow": args.start_row, "index": args.index}]
    entries = []
    for item in raw:
        title = str(item.get("tab", "")).strip()
        start_row, index = item.get("startRow", 1), item.get("index")
        if not title or "csvPath" not in item:
            fail(2, f"each tab needs a name and a csvPath: {item!r}")
        if not isinstance(start_row, int) or start_row < 1:
            fail(2, f"{title}: startRow is 1 or more")
        if index is not None and (not isinstance(index, int) or index < 0):
            fail(2, f"{title}: index is 0 or more")
        entries.append({"tab": title, "grid": read_plain_grid(item["csvPath"]), "startRow": start_row, "index": index})
    if len({e["tab"] for e in entries}) != len(entries):
        fail(2, "put-tab names the same tab twice")
    return entries


def cmd_put_tab(args) -> None:
    entries = put_tab_entries(args)
    book = Spreadsheet(Gws(), spreadsheet_id(args.sheet))
    for entry in entries:
        refuse_managed(book, entry["tab"])
    print("\n".join(put_tabs(book, entries)))


def cmd_arg_budget(args) -> None:
    print(arg_budget())


def main() -> None:
    # The banner carries a non-ASCII character; a Windows console defaulting to
    # cp1252 would otherwise crash on printing a summary line.
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(
        prog="dough_sheets.py",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sub = parser.add_subparsers(dest="command", required=True)
    for name, handler in (("list", cmd_list), ("create", cmd_create), ("refresh", cmd_refresh)):
        p = sub.add_parser(name)
        p.add_argument("sheet", nargs="?" if name == "create" else None, help="Google Sheets URL or spreadsheet id")
        if name != "list":
            p.add_argument("--payload", required=True)
        if name == "create":
            p.add_argument("--new", metavar="TITLE", help="create a new spreadsheet with this title")
            p.add_argument("--folder", metavar="FOLDER_ID", help="Drive folder id for --new (must be app-visible)")
        if name == "refresh":
            p.add_argument("--sheets", default="")
            p.add_argument("--all", action="store_true")
        p.set_defaults(handler=handler)
    p = sub.add_parser("put-tab", help="write a CSV's values into an ordinary (non-managed) tab")
    p.add_argument("sheet", help="Google Sheets URL or spreadsheet id")
    p.add_argument("--payload", help='several tabs, one upload: {"tabs": [{"tab", "csvPath", "startRow", "index"}]}')
    p.add_argument("--tab", help="the tab to write; created if missing")
    p.add_argument("--csv", help="the grid, row for row")
    p.add_argument("--start-row", type=int, default=1, help="first row written (default 1)")
    p.add_argument("--index", type=int, default=None, help="position for a tab this creates (0 = first)")
    p.set_defaults(handler=cmd_put_tab)
    p = sub.add_parser("arg-budget", help="print the largest --json body to put on this machine's command line")
    p.set_defaults(handler=cmd_arg_budget)
    args = parser.parse_args()
    args.handler(args)


if __name__ == "__main__":
    main()
