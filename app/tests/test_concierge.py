"""The concierge path must find in a customer's own messy exports exactly what the engine finds in clean ones."""

from __future__ import annotations

import csv
import json
import re
from datetime import date, datetime, timedelta
from pathlib import Path

import pytest
import yaml

from concierge import report as report_module
from concierge.__main__ import main
from concierge.prepare import _number, _Unreadable, prepare
from concierge.report import render_html, write_reports
from concierge.run import run
from engine.copy_lint import find_restricted
from engine.rules.base import Result, Tier
from engine.runner import execute_run
from tests.conftest import SHIPPED_CONFIG

PERIOD = "2026-08"


def _read(path: Path) -> list[dict[str, str]]:
    with open(path, newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def _write(path: Path, header, rows, encoding="utf-8") -> None:
    with open(path, "w", newline="", encoding=encoding) as f:
        csv.writer(f).writerows([header, *rows])


def _us(iso: str) -> str:
    return datetime.fromisoformat(iso).strftime("%m/%d/%Y")


def _us_time(iso: str) -> str:
    return datetime.fromisoformat(iso).strftime("%m/%d/%Y %I:%M:%S %p") if iso else ""


def _setup(ws: Path) -> dict:
    return yaml.safe_load((ws / "setup/setup.yaml").read_text())


def _save(ws: Path, doc: dict) -> None:
    (ws / "setup/setup.yaml").write_text(yaml.safe_dump(doc))


@pytest.fixture()
def workspace(tmp_path, dcaa_data) -> Path:
    """The clean fixture, re-exported the way customers send it: other headings, US dates, a title block, an .xlsx,
    dollar signs, a subtotal row, debit and credit columns, no cost type in the ledger, and rows from other months."""
    from openpyxl import Workbook

    ws, src = tmp_path / "acme", dcaa_data
    assert main(["init", str(ws)]) == 0
    ex, su = ws / "exports", ws / "setup"

    book = Workbook()
    sheet = book.active
    sheet.append(["Time Detail Report"])
    sheet.append([])
    sheet.append(["Ref", "Worker", "Day", "Qty", "Job", "LCAT", "Keyed", "Sent"])
    for r in _read(src / "meridian_time_2026-08.csv"):
        sheet.append([r["Entry ID"], r["Person Code"], datetime.fromisoformat(r["TS Date"]), float(r["Hours"]), r["Charge"],
                      r["PLC"], datetime.fromisoformat(r["Created On"]), datetime.fromisoformat(r["Sub Dt"]) if r["Sub Dt"] else None])
    sheet.append(["OLD-1", "E-0116", datetime(2026, 7, 31), 8.0, "C8841-DEV", "x", datetime(2026, 7, 31, 17), None])
    book.save(ex / "time.xlsx")

    edits = _read(src / "meridian_time_edits_2026-08.csv")
    _write(ex / "edits.csv", ["Ref", "When", "Who", "Why"],
           [[r["Entry ID"], _us_time(r["Mod On"]), r["Mod By"], r["Reason"]] for r in edits])

    ends = {"A": "08/15/2026", "B": "08/31/2026"}
    pay = []
    for r in _read(src / "adp_payroll_2026-08.csv"):
        pay.append(["ADP" + r["Associate ID"], ends[r["Pay Period"][-1]], r["Reg Hrs"], r["OT Hrs"], r["PTO Hrs"], f"${float(r['Gross Pay']):,.2f}"])
    pay.append(["Total", "", "", "", "", "$1.00"])
    _write(ex / "pay.csv", ["File No", "Period End", "Reg", "OT", "PTO", "Gross"], pay, encoding="cp1252")

    gl = _read(src / "qb_gl_2026-08.csv")
    _write(ex / "gl.csv", ["Acct", "Posted", "Dr", "Cr", "Class"],
           [[r["Account"], _us(r["Period"] + "-20"), r["Amount"] if float(r["Amount"]) >= 0 else "",
             r["Amount"].lstrip("-") if float(r["Amount"]) < 0 else "", r["Class"]] for r in gl]
           + [["5010 Direct Labor", "07/31/2026", "999.00", "", "C-8841"]])
    roster = _read(src / "bamboo_roster_2026-08-01.csv")
    _write(ex / "people.csv", ["ID", "Name", "Role", "SSN"], [[r["Employee #"], r["Name"], r["Job Title"], "000-00-0000"] for r in roster])

    category = {r["Account"]: r["Category"] for r in _read(src / "account_categories.csv")}
    allowed = {r["Account"]: r for r in _read(src / "account_allowability.csv")}
    accounts = {}
    for r in gl:
        accounts[r["Account"]] = [r["Account"], category[r["Account"]], r["Cost Type"], r["Pool"],
                                  allowed[r["Account"]]["Allowability"], allowed[r["Account"]]["Citation"]]
    _write(su / "accounts.csv", ["Account", "Category", "Cost Type", "Pool", "Allowability", "Citation"], accounts.values())
    for name in ("charge_codes.csv", "labor_category_crosswalk.csv", "loaded_rates.csv", "ics_submissions.csv",
                 "metric_history.json", "classification_history.json"):
        (su / name).write_bytes((src / name).read_bytes())
    (su / "rates.csv").write_bytes((src / "meridian_rates_2026-08.csv").read_bytes())
    _write(su / "employee_ids.csv", ["Source", "ID In Source", "Employee #"],
           [["payroll", a, a[3:]] for a in sorted({row[0] for row in pay[:-1]})])
    contracts = json.loads((src / "contracts.json").read_text())
    (su / "contracts.yaml").write_text(yaml.safe_dump(contracts))
    (su / "rules.yaml").write_text(SHIPPED_CONFIG.read_text())
    _save(ws, {
        "customer": "acme", "period": PERIOD,
        "files": {
            "timekeeping": {"file": "time.xlsx", "header_row": 3, "columns": {
                "entry_id": "Ref", "employee_id": "Worker", "work_date": "Day", "hours": "Qty", "charge_code": "Job",
                "labor_category": "LCAT", "entered_at": "Keyed", "submitted_at": "Sent"}},
            "time_edits": {"file": "edits.csv", "datetime_format": "%m/%d/%Y %I:%M:%S %p", "columns": {
                "entry_id": "Ref", "edited_at": "When", "editor_id": "Who", "reason": "Why"}},
            "payroll": {"file": "pay.csv", "date_format": "%m/%d/%Y", "pay_frequency": "semimonthly",
                        "skip_rows": {"File No": "^Total"}, "columns": {
                "employee_id": "File No", "pay_period_end": "Period End", "regular_hours": "Reg", "overtime_hours": "OT",
                "pto_hours": "PTO", "gross_pay": "Gross"}},
            "gl": {"file": "gl.csv", "date_format": "%m/%d/%Y", "columns": {
                "account": "Acct", "date": "Posted", "debit": "Dr", "credit": "Cr", "project": "Class"}},
            "hris": {"file": "people.csv", "columns": {"employee_id": "ID", "title": "Role"}},
        },
    })
    return ws


def _go(ws: Path):
    p = prepare(ws)
    assert not p.problems, p.problems
    return p, run(p, "T-1", "2026-09-05T00:00:00Z")


def _results(out) -> dict[str, Result]:
    return {r.rule_id: r.result for r in out.rule_results}


def _reasons(out) -> dict[str, str]:
    return {r.rule_id: r.not_evaluated_reason for r in out.rule_results if r.result == Result.NOT_EVALUATED}


# --------------------------------------------------------------------------- #
# Same data, same answer
# --------------------------------------------------------------------------- #
def test_messy_exports_give_the_same_findings_as_clean_ones(workspace, dcaa_data):
    clean = execute_run(dcaa_data, SHIPPED_CONFIG.read_text(), PERIOD, Tier.CLOSE, "T-0")
    p, out = _go(workspace)
    assert clean.findings, "the comparison needs findings to compare"
    norm = lambda o: sorted((f.rule_id, f.severity, f.exposure_usd, f.metric_value, len(f.evidence)) for f in o.findings)  # noqa: E731
    assert norm(out) == norm(clean)
    assert out.total_exposure_usd == clean.total_exposure_usd
    assert _results(out) == _results(clean)
    assert not p.withheld


def test_evidence_points_at_the_customers_own_rows(workspace, tmp_path):
    from openpyxl import load_workbook

    p, out = _go(workspace)
    write_reports(p, out, tmp_path / "r")
    sheet = load_workbook(workspace / "exports/time.xlsx").active
    rows = [r for r in csv.DictReader(open(tmp_path / "r/evidence.csv", encoding="utf-8-sig")) if r["Type"] == "time_entry"]
    assert rows
    for r in rows:
        assert r["File"] == "time.xlsx"
        assert sheet.cell(int(r["Row"]), 1).value == r["Record"]


# --------------------------------------------------------------------------- #
# Missing data is never a pass
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    "source, column, rule",
    [("timekeeping", "entered_at", "L-05"), ("timekeeping", "labor_category", "L-01"), ("time_edits", "reason", "L-06"),
     ("payroll", "pto_hours", "L-02"), ("payroll", "gross_pay", "L-03")],
)
def test_a_missing_column_withholds_the_check_that_needs_it(workspace, source, column, rule):
    doc = _setup(workspace)
    del doc["files"][source]["columns"][column]
    _save(workspace, doc)
    _, out = _go(workspace)
    assert rule in _reasons(out)
    assert out.rollup.coverage_evaluated < out.rollup.coverage_applicable


@pytest.mark.parametrize("source, rules", [("payroll", {"L-02", "L-03"}), ("gl", {"L-03", "L-11", "C-01", "C-03"}),
                                           ("hris", {"L-01", "DQ-01"}), ("time_edits", {"L-06"})])
def test_a_missing_file_withholds_its_checks(workspace, source, rules):
    doc = _setup(workspace)
    del doc["files"][source]
    _save(workspace, doc)
    _, out = _go(workspace)
    assert rules <= set(_reasons(out))


def test_entry_dates_without_times_cannot_support_the_timing_check(workspace):
    doc = _setup(workspace)
    doc["files"]["timekeeping"]["columns"]["entered_at"] = "Day"
    _save(workspace, doc)
    _, out = _go(workspace)
    assert "time of day" in _reasons(out)["L-05"]


def test_unclassified_indirect_accounts_withhold_the_unallowable_check(workspace):
    path = workspace / "setup/accounts.csv"
    rows = _read(path)
    for r in rows:
        if r["Cost Type"] == "indirect":
            r["Allowability"] = ""
    _write(path, list(rows[0]), [list(r.values()) for r in rows])
    _, out = _go(workspace)
    assert "C-01" in _reasons(out)


def test_exempt_status_is_read_when_given_and_disclosed_when_not(workspace):
    p, _ = _go(workspace)
    assert any("exempt from overtime" in c for c in p.caveats)
    path = workspace / "exports/people.csv"
    rows = _read(path)
    _write(path, [*rows[0], "FLSA"], [[*r.values(), "E" if i % 2 else "non-exempt"] for i, r in enumerate(rows)])
    doc = _setup(workspace)
    doc["files"]["hris"]["columns"]["exempt_status"] = "FLSA"
    _save(workspace, doc)
    p, _ = _go(workspace)
    assert not any("exempt from overtime" in c for c in p.caveats)
    assert {r["FLSA Status"] for r in _read(workspace / "work/hris.csv") if r["Employee #"]} == {"Exempt", "Non-Exempt"}


def test_an_empty_crosswalk_withholds_the_category_check(workspace):
    _write(workspace / "setup/labor_category_crosswalk.csv", ["HRIS Title", "Contract Category"], [])
    p, out = _go(workspace)
    assert "L-01" in _reasons(out)
    assert p.to_confirm["labor_category_crosswalk.csv"]


# --------------------------------------------------------------------------- #
# Biweekly payroll
# --------------------------------------------------------------------------- #
def test_biweekly_payroll_compares_only_whole_pay_periods(workspace):
    """Pay periods Jul 27-Aug 9, Aug 10-23 and Aug 24-Sep 6: only the middle one is wholly in August."""
    from openpyxl import load_workbook

    hours: dict[str, float] = {}
    for r in load_workbook(workspace / "exports/time.xlsx").active.iter_rows(min_row=4, values_only=True):
        if date(2026, 8, 10) <= r[2].date() <= date(2026, 8, 23):
            hours[r[1]] = hours.get(r[1], 0) + r[3]
    short = sorted(hours)[0]
    rows = []
    for end in (date(2026, 8, 9), date(2026, 8, 23), date(2026, 9, 6)):
        for e, h in hours.items():
            paid = h - 10 if e == short and end.day == 23 else h
            rows.append([e, end.strftime("%m/%d/%Y"), paid, 0, 0, "100.00"])
    _write(workspace / "exports/pay.csv", ["File No", "Period End", "Reg", "OT", "PTO", "Gross"], rows)
    doc = _setup(workspace)
    doc["files"]["payroll"]["pay_frequency"] = "biweekly"
    _save(workspace, doc)
    p, out = _go(workspace)
    found = [f for f in out.findings if f.rule_id == "L-02"]
    assert [(f.employees, f.computed["pay_period"], f.computed["abs_gap"]) for f in found] == [
        ((short,), "2026-08-10 to 2026-08-23", 10)]
    assert "accruals" in _reasons(out)["L-03"]
    assert any("2026-08-24 to 2026-09-06" in c for c in p.caveats)


# --------------------------------------------------------------------------- #
# Problems are reported, not guessed around
# --------------------------------------------------------------------------- #
def _messages(ws: Path) -> str:
    return "\n".join(f"{x.where}: {x.message}" for x in prepare(ws).problems)


def test_ambiguous_dates_are_refused_until_a_format_is_given(workspace):
    doc = _setup(workspace)
    del doc["files"]["payroll"]["date_format"]
    _save(workspace, doc)
    assert "set date_format" in _messages(workspace)


def test_a_renamed_column_names_what_the_file_has(workspace):
    doc = _setup(workspace)
    doc["files"]["gl"]["columns"]["account"] = "Account Name"
    _save(workspace, doc)
    text = _messages(workspace)
    assert "'Account Name'" in text and "Acct" in text


def test_unconfirmed_values_are_listed_for_a_person(workspace, capsys):
    for name in ("charge_codes.csv", "loaded_rates.csv", "accounts.csv"):
        path = workspace / "setup" / name
        path.write_text(path.read_text().splitlines()[0] + "\n")
    assert main(["run", str(workspace)]) == 1
    assert not (workspace / "reports").exists()
    for name in ("charge_codes.csv", "loaded_rates.csv", "accounts.csv"):
        assert len(_read(workspace / "to_confirm" / name)) > 0


def test_answers_typed_into_the_to_confirm_file_are_not_overwritten(workspace, capsys):
    path = workspace / "setup/loaded_rates.csv"
    path.write_text("Employee #,Loaded Rate\n")
    assert main(["check", str(workspace)]) == 1
    draft = workspace / "to_confirm/loaded_rates.csv"
    rows = _read(draft)
    rows[0]["Loaded Rate"] = "91.30"
    _write(draft, list(rows[0]), [list(r.values()) for r in rows])
    assert main(["check", str(workspace)]) == 1
    assert _read(draft)[0]["Loaded Rate"] == "91.30"


def test_missing_loaded_rates_can_be_accepted_and_are_disclosed(workspace):
    path = workspace / "setup/loaded_rates.csv"
    lines = path.read_text().splitlines()
    path.write_text("\n".join(lines[:1] + lines[2:]) + "\n")
    assert "no loaded rate" in _messages(workspace)
    doc = _setup(workspace)
    doc["allow_missing_loaded_rates"] = True
    _save(workspace, doc)
    p, _ = _go(workspace)
    assert any("exposure leaves out" in c for c in p.caveats)


def test_duplicate_entry_ids_are_refused(workspace):
    doc = _setup(workspace)
    doc["files"]["timekeeping"]["columns"]["entry_id"] = "Worker"
    _save(workspace, doc)
    assert "more than once" in _messages(workspace)


@pytest.mark.parametrize("raw, value", [("$1,234.50", "1234.50"), ("(12.5)", "-12.5"), ("40-", "-40"), (8.0, "8"), ("-3", "-3")])
def test_accounting_numbers(raw, value):
    assert str(_number(raw)) == value


@pytest.mark.parametrize("raw", ["n/a", "1.2.3", "NaN", "8h"])
def test_text_is_not_a_number(raw):
    with pytest.raises(_Unreadable):
        _number(raw)


# --------------------------------------------------------------------------- #
# Privacy and wording
# --------------------------------------------------------------------------- #
def test_customer_data_cannot_be_kept_inside_a_git_repository(tmp_path, workspace):
    (tmp_path / "repo/.git").mkdir(parents=True)
    assert main(["init", str(tmp_path / "repo/acme")]) == 1
    assert not (tmp_path / "repo/acme").exists()
    (workspace / ".git").mkdir()
    assert "git repository" in _messages(workspace)


def test_names_and_sensitive_columns_never_leave_the_export(workspace, tmp_path):
    p, out = _go(workspace)
    write_reports(p, out, tmp_path / "r")
    names = {r["Name"] for r in _read(workspace / "exports/people.csv")}
    for path in [*(tmp_path / "r").iterdir(), *(workspace / "work").iterdir()]:
        text = path.read_text(encoding="utf-8")
        assert not [n for n in names if n in text], path
        assert "000-00-0000" not in text, path
    assert "1900-01-01" not in "".join(f.read_text(encoding="utf-8") for f in (tmp_path / "r").iterdir())
    assert any("SSN" in c for c in p.caveats)


def test_customer_text_is_escaped(workspace, tmp_path):
    p, out = _go(workspace)
    p.caveats.append("<script>alert(1)</script>")
    assert "<script>" not in render_html(p, out)
    assert report_module._csv_safe("=1+1") == "'=1+1"
    assert report_module._csv_safe("-12.50") == "-12.50"


def test_the_report_uses_no_restricted_terms(workspace):
    p, out = _go(workspace)
    text = re.sub(r"<style>.*?</style>|<[^>]+>", " ", render_html(p, out), flags=re.S)
    assert find_restricted(text) == []


def test_the_command_writes_a_report(workspace, capsys):
    assert main(["run", str(workspace)]) == 0
    [folder] = (workspace / "reports").iterdir()
    assert {f.name for f in folder.iterdir()} == {"report.html", "findings.csv", "evidence.csv", "run.json"}
