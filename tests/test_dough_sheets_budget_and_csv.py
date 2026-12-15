"""Offline: how large a request body may go on the command line, and that CSV
line breaks inside quoted cells survive into the grid.

The 800-character budget exists for managed Macs, whose endpoint agent kills
gws past ~910 characters. Linux, where hosted agents run, gets a far larger
one, so the same batch is one call instead of dozens. Callers with their own
gws requests read the number from `arg-budget`.
"""

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parent.parent / "skills" / "google-sheets" / "scripts" / "dough_sheets.py"


def load():
    spec = importlib.util.spec_from_file_location("dough_sheets_budget", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


ds = load()


@pytest.fixture(autouse=True)
def no_override(monkeypatch):
    monkeypatch.delenv("DOUGH_GWS_ARG_BUDGET", raising=False)


@pytest.mark.parametrize("platform, expected", [
    ("darwin", ds.ARG_BUDGET),
    ("win32", ds.ARG_BUDGET),
    ("linux", ds.LINUX_ARG_BUDGET),
])
def test_budget_follows_the_platform(monkeypatch, platform, expected):
    monkeypatch.setattr(ds.sys, "platform", platform)
    assert ds.arg_budget() == expected


def test_the_linux_budget_fits_one_linux_argument():
    # MAX_ARG_STRLEN: one argument may be at most 32 pages (128 KiB).
    assert ds.LINUX_ARG_BUDGET < 131072 and ds.ARG_BUDGET_RANGE[1] < 131072


def test_override_wins_on_any_platform(monkeypatch):
    monkeypatch.setattr(ds.sys, "platform", "linux")
    monkeypatch.setenv("DOUGH_GWS_ARG_BUDGET", "800")
    assert ds.arg_budget() == 800


@pytest.mark.parametrize("value", ["abc", "-5", "199", "120001", "1.5"])
def test_a_bad_override_is_refused(monkeypatch, value):
    monkeypatch.setenv("DOUGH_GWS_ARG_BUDGET", value)
    with pytest.raises(SystemExit) as raised:
        ds.arg_budget()
    assert raised.value.code == 2


class CountingGws:
    def __init__(self):
        self.batches = []

    def call(self, *args, body=None, params=None, **_):
        if args == ("sheets", "spreadsheets", "get"):
            return {"properties": {"title": "Book"}, "sheets": []}
        self.batches.append(body["requests"])
        return {"replies": [{} for _ in body["requests"]]}


def format_requests(n):
    return [{"repeatCell": {"range": {"sheetId": 1, "startRowIndex": i, "endRowIndex": i + 1},
                            "cell": {"userEnteredFormat": {"wrapStrategy": "WRAP"}},
                            "fields": "userEnteredFormat.wrapStrategy"}} for i in range(n)]


@pytest.mark.parametrize("platform, max_calls", [("darwin", None), ("linux", 1)])
def test_batch_splits_by_the_budget_in_force(monkeypatch, platform, max_calls):
    monkeypatch.setattr(ds.sys, "platform", platform)
    gws = CountingGws()
    book = ds.Spreadsheet(gws, "sid")
    requests = format_requests(60)
    book.batch(requests)
    assert [r for batch in gws.batches for r in batch] == requests  # all sent, in order
    if max_calls is None:
        assert len(gws.batches) > 5  # 800 characters hold only a few of these
    else:
        assert len(gws.batches) == max_calls


def test_call_refuses_a_body_over_the_budget(monkeypatch):
    monkeypatch.setenv("DOUGH_GWS_ARG_BUDGET", "200")
    gws = object.__new__(ds.Gws)
    gws.binary = "gws"
    monkeypatch.setattr(ds, "run_gws", lambda *a, **k: pytest.fail("gws must not run"))
    with pytest.raises(SystemExit) as raised:
        gws.call("sheets", "spreadsheets", "batchUpdate", body={"requests": format_requests(5)})
    assert raised.value.code == 2


def test_arg_budget_command_prints_the_budget(monkeypatch):
    env = {"DOUGH_GWS_ARG_BUDGET": "4321", "PATH": "/usr/bin:/bin"}
    out = subprocess.run([sys.executable, str(SCRIPT), "arg-budget"], capture_output=True, text=True, env=env, check=True)
    assert out.stdout.strip() == "4321"


CSV_WITH_BREAKS = 'Item,Flags\r\nA,"duplicate\r\nstale"\r\n\r\nB,"one\ntwo"\r\n'


def test_line_breaks_inside_quoted_cells_survive():
    assert ds.parse_csv(CSV_WITH_BREAKS) == [
        ["Item", "Flags"], ["A", "duplicate\nstale"], [], ["B", "one\ntwo"]]


def test_plain_grid_keeps_breaks_and_blank_rows(tmp_path):
    path = tmp_path / "grid.csv"
    path.write_bytes(CSV_WITH_BREAKS.encode())
    assert ds.read_plain_grid(str(path)) == [["Item", "Flags"], ["A", "duplicate\nstale"], [], ["B", "one\ntwo"]]


def test_data_tab_csv_keeps_breaks(tmp_path):
    path = tmp_path / "data.csv"
    path.write_bytes(CSV_WITH_BREAKS.encode())
    header, rows = ds.read_csv_file(str(path), "Data")
    assert header == ["Item", "Flags"]
    assert rows == [["A", "duplicate\nstale"], ["B", "one\ntwo"]]


def client_mcp_payload(tmp_path, rows="Id,TotalAmt\n101,10.50\n102,20\n", count=2, **extra):
    (tmp_path / "rows.csv").write_text(rows, encoding="utf-8")
    (tmp_path / "rows.meta.json").write_text(json.dumps({
        "clientMcpId": "cm-1", "definitionSha256": "b" * 64, "period": "2026-09", "params": {},
        "sessionId": "s-1", "toolUseIds": ["toolu_01"], "signedInAs": "ap@example.com",
        "claudeCodeVersion": "2.1.336", "collectedAt": "2026-12-04T10:00:00.000Z", "rowCount": count,
        "controlCount": None, "controlSum": None}))
    entry = {"sheet": "QBO Invoices", "queryName": "QBO invoices", "csvPath": str(tmp_path / "rows.csv"),
             "clientMcpMeta": str(tmp_path / "rows.meta.json"), **extra}
    path = tmp_path / "payload.json"
    path.write_text(json.dumps({"entries": [entry]}))
    return str(path)


def test_a_client_mcp_tab_writes_kind_client_mcp_and_the_sha_into_sql_snapshot(tmp_path):
    [entry] = ds.load_payload(client_mcp_payload(tmp_path, refreshNotes="period=2026-09"))
    row = dict(zip(ds.MANIFEST_HEADERS, ds.manifest_values(entry)))
    assert row["query_id"] == "cm-1"
    assert row["query_name"] == "QBO invoices"
    assert json.loads(row["sql_snapshot"]) == {"kind": "client_mcp", "clientMcpId": "cm-1", "definitionSha256": "b" * 64,
                                               "period": "2026-09", "toolUseIds": ["toolu_01"]}
    assert row["last_refreshed"] == "2026-12-04T10:00:00.000Z"
    assert row["row_count"] == 2
    assert row["refresh_notes"] == "client MCP; collected 2026-12-04T10:00:00.000Z. period=2026-09"


def test_a_client_mcp_row_count_mismatch_with_the_meta_is_refused(tmp_path, capsys):
    with pytest.raises(SystemExit) as exit_:
        ds.load_payload(client_mcp_payload(tmp_path, count=5))
    assert exit_.value.code == 2
    assert "2 data rows but its collect meta says 5" in capsys.readouterr().err


def test_a_client_mcp_entry_may_not_set_its_own_manifest_fields(tmp_path, capsys):
    with pytest.raises(SystemExit):
        ds.load_payload(client_mcp_payload(tmp_path, queryId="typed"))
    assert "leave them out" in capsys.readouterr().err


class RecordingBook:
    """Just enough of Spreadsheet for write_data_sheet: one managed tab already there, or none."""

    def __init__(self, tabs):
        self.tabs, self.requests = tabs, []

    def batch(self, requests):
        self.requests += requests

    def reload(self):
        pass


class OneCopyStaging:
    def copy_into(self, book, key):
        return {"sheetId": 99}


@pytest.mark.parametrize("tabs", [{}, {"QBO Payments": {"sheetId": 7}}], ids=["new tab", "existing tab"])
@pytest.mark.parametrize("rows, height, summary", [("", 3, "0 rows"), ("1,5\n", 3, "1 rows"), ("1,5\n2,6\n", 4, "2 rows")])
def test_an_empty_managed_tab_keeps_a_row_for_formulas_to_point_at(tmp_path, tabs, rows, height, summary):
    """Formulas on other tabs read a managed tab from row 3 down ('QBO Payments'!A3:A). On a tab that ends at
    its header row that range is outside the grid, and SUMIFS over it is #REF!."""
    (tmp_path / "p.csv").write_text("Id,Amount\n" + rows, encoding="utf-8")
    entry = {"sheet": "QBO Payments", "csvPath": str(tmp_path / "p.csv"), "refreshedAt": "2026-12-14T00:00:00Z"}
    book = RecordingBook(tabs)
    said = ds.write_data_sheet(book, OneCopyStaging(), "t1", entry, ds.data_grid(entry))
    [resize] = [r["updateSheetProperties"]["properties"]["gridProperties"] for r in book.requests
                if "rowCount" in r.get("updateSheetProperties", {}).get("fields", "")]
    assert resize == {"rowCount": height, "columnCount": 2}
    assert summary in said
    if tabs:                                        # in place: everything is cleared before the smaller paste
        assert "updateCells" in book.requests[0] and book.requests[0]["updateCells"]["fields"] == "*"


@pytest.mark.parametrize("had, warned", [(2, True), (3, False), (214, False)])
def test_growing_a_tab_that_ended_at_its_headers_warns_that_its_formulas_moved(tmp_path, had, warned):
    """Sheets moves 'QBO Payments'!E3:E below the new rows when a 2-row tab grows; a SUM over it then reads 0."""
    (tmp_path / "p.csv").write_text("Id,Amount\n1,5\n", encoding="utf-8")
    entry = {"sheet": "QBO Payments", "csvPath": str(tmp_path / "p.csv"), "refreshedAt": "2026-12-14T00:00:00Z"}
    book = RecordingBook({"QBO Payments": {"sheetId": 7, "gridProperties": {"rowCount": had, "columnCount": 2}}})
    said = ds.write_data_sheet(book, OneCopyStaging(), "t1", entry, ds.data_grid(entry))
    assert ("WARNING" in said and "'QBO Payments'!A3:A" in said) is warned
