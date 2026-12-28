"""After a client MCP tab is written, the sheets and excel scripts tell Dough
which tab holds the rows by running `dough client-mcp record-sheet`. Best
effort: any failure is one warning line and the script still succeeds."""

import argparse
import importlib.util
import json
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent
SHEETS = ROOT / "skills" / "google-sheets" / "scripts" / "dough_sheets.py"
EXCEL = ROOT / "skills" / "excel" / "scripts" / "dough_excel.py"
FAKE_SID = "1" + "a" * 43
COLLECT_ID = "3ea212c8-0000-4000-8000-000000000001"


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


ds = load("dough_sheets_record", SHEETS)
dx = load("dough_excel_record", EXCEL)
MODULES = [pytest.param(ds, id="sheets"), pytest.param(dx, id="excel")]


def meta_file(tmp_path, rows=2, **extra):
    meta = {
        "clientMcpId": "7b802d42-511a-4b55-9b5c-b37e16a01f69", "definitionSha256": "a" * 64, "period": "2026-09",
        "toolUseIds": ["toolu_01", "toolu_02"], "rowCount": rows, "collectedAt": "2026-12-04T10:00:00.000Z", **extra,
    }
    path = tmp_path / "rows.meta.json"
    path.write_text(json.dumps(meta), encoding="utf-8")
    return str(path)


def client_entry(tmp_path, sheet="QBO Invoices", **meta_extra):
    csv_file = tmp_path / "rows.csv"
    csv_file.write_text("Id,TotalAmt\n101,10.50\n102,20\n", encoding="utf-8")
    return {"sheet": sheet, "queryName": "QBO invoices", "csvPath": str(csv_file),
            "clientMcpMeta": meta_file(tmp_path, **meta_extra)}


class Runs:
    """Stands in for subprocess.run: records each argv, answers as told."""

    def __init__(self, returncode=0, stderr="", raises=None):
        self.calls, self.returncode, self.stderr, self.raises = [], returncode, stderr, raises

    def __call__(self, argv, **kwargs):
        self.calls.append(argv)
        assert kwargs.get("timeout") == 20
        assert kwargs.get("errors") == "replace" and kwargs.get("stdin") == subprocess.DEVNULL
        if self.raises is not None:
            raise self.raises
        return subprocess.CompletedProcess(argv, self.returncode, stdout="", stderr=self.stderr)


@pytest.fixture
def dough(monkeypatch):
    for module in (ds, dx):
        monkeypatch.setattr(module, "find_dough", lambda: "/bin/dough")
    runs = Runs()
    for module in (ds, dx):
        monkeypatch.setattr(module.subprocess, "run", runs)
    return runs


class FakeBook:
    sid = "sheet123"

    def __init__(self, tabs):
        self.tabs = tabs


def test_sheets_records_the_tab_url_with_its_gid(tmp_path, dough, capsys):
    entry = client_entry(tmp_path, collectId=COLLECT_ID)
    ds.record_written_tabs(FakeBook({"QBO Invoices": {"sheetId": 42}}), [entry])
    assert dough.calls == [["/bin/dough", "client-mcp", "record-sheet", entry["clientMcpMeta"], "--tab=QBO Invoices",
                            "--url=https://docs.google.com/spreadsheets/d/sheet123/edit#gid=42"]]
    assert capsys.readouterr().err == ""


def test_excel_records_the_workbook_file_name_only(tmp_path, dough):
    entry = client_entry(tmp_path, collectId=COLLECT_ID)
    dx.record_written_tabs(str(tmp_path / "close" / "AR Roll-forward.xlsx"), [entry])
    assert dough.calls == [["/bin/dough", "client-mcp", "record-sheet", entry["clientMcpMeta"], "--tab=QBO Invoices",
                            "--file=AR Roll-forward.xlsx"]]


@pytest.mark.parametrize("module", MODULES)
def test_no_call_for_an_entry_without_client_mcp_meta(tmp_path, dough, module):
    plain = {"sheet": "Revenue", "queryId": "q-1"}
    if module is ds:
        module.record_written_tabs(FakeBook({"Revenue": {"sheetId": 1}}), [plain])
    else:
        module.record_written_tabs(str(tmp_path / "b.xlsx"), [plain])
    assert dough.calls == []


@pytest.mark.parametrize("module", MODULES)
def test_no_call_for_a_meta_written_before_collect_ids(tmp_path, dough, module, capsys):
    module.record_client_mcp_tab(client_entry(tmp_path), "QBO Invoices", ["--file=b.xlsx"])
    assert dough.calls == []
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize("module", MODULES)
@pytest.mark.parametrize("runs, reason", [
    (Runs(returncode=1, stderr="Couldn't record the worksheet for this collect: Dough has no record of this collect yet.\n"),
     "Couldn't record the worksheet for this collect: Dough has no record of this collect yet"),
    (Runs(returncode=2, stderr="Unknown command: record-sheet\n"), "Unknown command: record-sheet"),
    (Runs(returncode=1), "dough exited 1"),
    (Runs(raises=subprocess.TimeoutExpired(["dough"], 20)), "dough did not answer within 20 seconds"),
    (Runs(raises=FileNotFoundError("no such file: dough")), "no such file: dough"),
    (Runs(raises=UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte")),
     "'utf-8' codec can't decode byte 0xff in position 0: invalid start byte"),
])
def test_a_failure_is_one_warning_line(tmp_path, monkeypatch, capsys, module, runs, reason):
    monkeypatch.setattr(module, "find_dough", lambda: "/bin/dough")
    monkeypatch.setattr(module.subprocess, "run", runs)
    module.record_client_mcp_tab(client_entry(tmp_path, collectId=COLLECT_ID), "QBO Invoices", ["--file=b.xlsx"])
    assert capsys.readouterr().err == f"Couldn't record the worksheet for QBO Invoices on Dough: {reason}. The rows are written.\n"


@pytest.mark.parametrize("module", MODULES)
def test_dough_missing_is_one_warning_line(tmp_path, monkeypatch, capsys, module):
    monkeypatch.setattr(module, "find_dough", lambda: None)
    module.record_client_mcp_tab(client_entry(tmp_path, collectId=COLLECT_ID), "QBO Invoices", ["--file=b.xlsx"])
    assert capsys.readouterr().err == (
        "Couldn't record the worksheet for QBO Invoices on Dough: dough is not installed or not on the PATH. "
        "The rows are written.\n")


@pytest.mark.parametrize("module", MODULES)
def test_dough_bin_override_is_used_and_a_missing_one_counts_as_absent(tmp_path, monkeypatch, module):
    fake = tmp_path / "dough"
    fake.write_text("", encoding="utf-8")
    monkeypatch.setenv("DOUGH_BIN", str(fake))
    assert module.find_dough() == str(fake)
    monkeypatch.setenv("DOUGH_BIN", str(tmp_path / "missing"))
    assert module.find_dough() is None


def test_excel_create_records_after_saving_and_still_exits_zero(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(dx, "find_dough", lambda: "/bin/dough")
    book = tmp_path / "book.xlsx"
    saved_before_call = []

    def runs(argv, **kwargs):
        saved_before_call.append(book.exists())
        return subprocess.CompletedProcess(argv, 1, stdout="", stderr="boom\n")

    monkeypatch.setattr(dx.subprocess, "run", runs)
    payload = tmp_path / "payload.json"
    payload.write_text(json.dumps({"entries": [client_entry(tmp_path, collectId=COLLECT_ID)]}), encoding="utf-8")
    dx.cmd_create(argparse.Namespace(workbook=str(book), payload=str(payload)))
    assert saved_before_call == [True]
    out = capsys.readouterr()
    assert out.err == "Couldn't record the worksheet for QBO Invoices on Dough: boom. The rows are written.\n"
    assert "QBO Invoices" in out.out


def test_excel_records_nothing_when_the_write_fails(tmp_path, dough):
    entry = client_entry(tmp_path, collectId=COLLECT_ID, rows=5)  # the CSV holds 2 rows, so it is refused
    payload = tmp_path / "payload.json"
    payload.write_text(json.dumps({"entries": [entry]}), encoding="utf-8")
    with pytest.raises(SystemExit):
        dx.cmd_create(argparse.Namespace(workbook=str(tmp_path / "book.xlsx"), payload=str(payload)))
    assert dough.calls == []


@pytest.mark.parametrize("command", ["create", "refresh"])
def test_sheets_records_only_after_write_all_succeeds(tmp_path, monkeypatch, command):
    order = []
    entry = client_entry(tmp_path, collectId=COLLECT_ID)
    monkeypatch.setattr(ds, "load_payload", lambda path: [dict(entry, queryId="x", sqlSnapshot="{}", refreshedAt="t",
                                                                rowCount=2)])
    monkeypatch.setattr(ds, "Gws", lambda: None)
    monkeypatch.setattr(ds, "Spreadsheet", lambda gws, sid: FakeBook({"QBO Invoices": {"sheetId": 7}}))
    monkeypatch.setattr(ds, "read_manifest", lambda book: [{"sheet": "QBO Invoices", "row": 4}])
    monkeypatch.setattr(ds, "adopt_legacy_manifest", lambda book: None)
    monkeypatch.setattr(ds, "ensure_manifest_tab", lambda book, drop_default: None)
    monkeypatch.setattr(ds, "write_all", lambda book, entries, rows: order.append("write") or ["ok"])
    monkeypatch.setattr(ds, "record_written_tabs", lambda book, entries: order.append(("record", len(entries))))
    if command == "create":
        ds.cmd_create(argparse.Namespace(payload="p", sheet=FAKE_SID, new=None, folder=None))
    else:
        ds.cmd_refresh(argparse.Namespace(payload="p", sheet=FAKE_SID, sheets="", all=False))
    assert order == ["write", ("record", 1)]


def test_sheets_records_nothing_when_write_all_fails(tmp_path, monkeypatch, dough):
    entry = client_entry(tmp_path, collectId=COLLECT_ID)
    monkeypatch.setattr(ds, "load_payload", lambda path: [entry])
    monkeypatch.setattr(ds, "Gws", lambda: None)
    monkeypatch.setattr(ds, "Spreadsheet", lambda gws, sid: FakeBook({"QBO Invoices": {"sheetId": 7}}))
    monkeypatch.setattr(ds, "read_manifest", lambda book: [{"sheet": "QBO Invoices", "row": 4}])
    monkeypatch.setattr(ds, "adopt_legacy_manifest", lambda book: None)

    def fails(book, entries, rows):
        raise SystemExit(4)

    # Called with the same book, recording would run dough: prove the setup can.
    ds.record_written_tabs(FakeBook({"QBO Invoices": {"sheetId": 7}}), [entry])
    assert len(dough.calls) == 1
    dough.calls.clear()

    monkeypatch.setattr(ds, "write_all", fails)
    with pytest.raises(SystemExit):
        ds.cmd_refresh(argparse.Namespace(payload="p", sheet=FAKE_SID, sheets="", all=False))
    assert dough.calls == []


def test_output_that_is_not_utf8_is_a_warning_not_a_crash(tmp_path, monkeypatch, capsys):
    """Run a real child that writes bytes no UTF-8 decoder accepts and fails."""
    import sys as _sys
    child = tmp_path / "child.py"
    child.write_text("import sys\nsys.stderr.buffer.write(b'bad \\xff\\xfe\\n')\nsys.exit(1)\n", encoding="utf-8")
    real_run = subprocess.run
    monkeypatch.setattr(ds, "find_dough", lambda: _sys.executable)
    monkeypatch.setattr(ds.subprocess, "run", lambda argv, **kw: real_run([argv[0], str(child)], **kw))
    ds.record_client_mcp_tab(client_entry(tmp_path, collectId=COLLECT_ID), "QBO Invoices", ["--file=b.xlsx"])
    err = capsys.readouterr().err
    assert err.startswith("Couldn't record the worksheet for QBO Invoices on Dough: bad ") and err.count("\n") == 1


def test_sheets_a_missing_tab_with_an_old_meta_stays_silent(tmp_path, dough, capsys):
    ds.record_written_tabs(FakeBook({}), [client_entry(tmp_path)])
    assert dough.calls == [] and capsys.readouterr().err == ""


def test_sheets_refresh_with_a_subset_records_only_the_tabs_it_wrote(tmp_path, monkeypatch):
    recorded = []
    entry = dict(client_entry(tmp_path, collectId=COLLECT_ID), queryId="x", sqlSnapshot="{}", refreshedAt="t", rowCount=2)
    other = dict(entry, sheet="Payments")
    monkeypatch.setattr(ds, "load_payload", lambda path: [entry, other])
    monkeypatch.setattr(ds, "Gws", lambda: None)
    monkeypatch.setattr(ds, "Spreadsheet", lambda gws, sid: FakeBook({"QBO Invoices": {"sheetId": 7}, "Payments": {"sheetId": 8}}))
    monkeypatch.setattr(ds, "read_manifest", lambda book: [{"sheet": "QBO Invoices", "row": 4}, {"sheet": "Payments", "row": 5}])
    monkeypatch.setattr(ds, "adopt_legacy_manifest", lambda book: None)
    monkeypatch.setattr(ds, "write_all", lambda book, entries, rows: ["ok"])
    monkeypatch.setattr(ds, "record_written_tabs", lambda book, entries: recorded.extend(e["sheet"] for e in entries))
    ds.cmd_refresh(argparse.Namespace(payload="p", sheet=FAKE_SID, sheets="Payments", all=False))
    assert recorded == ["Payments"]


def test_excel_refresh_with_a_subset_records_only_the_tabs_it_wrote(tmp_path, monkeypatch):
    book = tmp_path / "book.xlsx"
    plain_csv = tmp_path / "plain.csv"
    plain_csv.write_text("month,revenue\n2026-01,100\n", encoding="utf-8")
    plain = {"sheet": "Revenue", "queryId": "q-1", "queryName": "Revenue", "sqlSnapshot": "SELECT 1",
             "refreshedAt": "t", "rowCount": 1, "csvPath": str(plain_csv)}
    payload = tmp_path / "payload.json"
    payload.write_text(json.dumps({"entries": [client_entry(tmp_path, collectId=COLLECT_ID), plain]}), encoding="utf-8")
    calls = []
    monkeypatch.setattr(dx, "find_dough", lambda: "/bin/dough")
    monkeypatch.setattr(dx.subprocess, "run", lambda argv, **kw: calls.append(argv) or subprocess.CompletedProcess(argv, 0, "", ""))
    dx.cmd_create(argparse.Namespace(workbook=str(book), payload=str(payload)))
    assert [c[4] for c in calls] == ["--tab=QBO Invoices"]
    calls.clear()
    dx.cmd_refresh(argparse.Namespace(workbook=str(book), payload=str(payload), sheets="Revenue", all=False))
    assert calls == []
    dx.cmd_refresh(argparse.Namespace(workbook=str(book), payload=str(payload), sheets="QBO Invoices", all=False))
    assert [c[4] for c in calls] == ["--tab=QBO Invoices"]
