"""Behaviour added after the Compliance review of 2026-12-24 (L-01 range, L-02 exempt overtime, C-02 extension, L-09 wording)."""

from __future__ import annotations

import csv
import json
from decimal import Decimal

import pytest

from engine.explain import explain
from engine.results import RunBlocked
from engine.rules.base import Tier, all_rules
from engine.runner import execute_run
from tests.conftest import SHIPPED_CONFIG

SPECS = {s.id: s for s in all_rules()}


def go(data):
    return execute_run(data, SHIPPED_CONFIG.read_text(), "2026-08", Tier.CLOSE, "T")


def found(out, rule):
    return [f for f in out.findings if f.rule_id == rule]


def edit(path, change):
    with open(path, newline="") as f:
        reader = csv.DictReader(f)
        header, rows = list(reader.fieldnames), list(reader)
    header = change(header, rows) or header
    with open(path, "w", newline="") as f:
        w = csv.DictWriter(f, header, restval="")
        w.writeheader()
        w.writerows(rows)


# ---- L-01
def _mismatch(data):
    """E-0001 is a Data Engineer II; have them charge the higher category on the T&M contract."""

    def change(header, rows):
        for r in rows:
            if r["Person Code"] == "E-0001":
                r["PLC"] = "Data Engineer III"

    edit(data / "meridian_time_2026-08.csv", change)


def test_a_category_mismatch_on_an_hourly_contract_shows_both_ends_of_the_range(dcaa_data):
    _mismatch(dcaa_data)
    f = found(go(dcaa_data), "L-01")[0]
    c = f.computed
    assert c["full_billed_value"] == c["charged_rate"] * c["hours"] > f.exposure_usd
    x = explain(f, SPECS["L-01"])
    assert "up to $" in x.impact and "not payable" in x.why_it_matters and "does not show that" in x.why_it_matters
    assert "FAR 52.232-7" in f.authorities


def test_the_hourly_payment_clause_is_not_cited_on_other_contract_types(dcaa_data):
    _mismatch(dcaa_data)
    before = found(go(dcaa_data), "L-01")[0]
    path = dcaa_data / "contracts.json"
    doc = json.loads(path.read_text())
    for c in doc:
        c["type"] = "CPFF"
    path.write_text(json.dumps(doc))
    f = found(go(dcaa_data), "L-01")[0]
    assert "FAR 52.232-7" not in f.authorities and f.computed["full_billed_value"] is None
    assert f.exposure_usd == before.exposure_usd
    x = explain(f, SPECS["L-01"])
    assert "up to $" not in x.impact and "not payable" not in x.why_it_matters


# ---- L-02
def _gap_case(data, status, paid):
    """One employee records 90 hours in the first pay period (a full schedule is 80) and is paid for `paid`."""
    with open(data / "adp_payroll_2026-08.csv", newline="") as f:
        emp = next(r["Associate ID"] for r in csv.DictReader(f) if r["Pay Period"] == "2026-08-A")

    def time(header, rows):
        mine = [r for r in rows if r["Person Code"] == emp and r["TS Date"] <= "2026-08-15"]
        assert mine
        for r in mine:
            r["Hours"] = "0"
        mine[0]["Hours"] = "90"

    def pay(header, rows):
        for r in rows:
            if r["Associate ID"] == emp and r["Pay Period"] == "2026-08-A":
                r["Reg Hrs"], r["OT Hrs"], r["PTO Hrs"] = str(paid), "0", "0"

    def roster(header, rows):
        for r in rows:
            if r["Employee #"] == emp:
                r["FLSA Status"] = status

    edit(data / "meridian_time_2026-08.csv", time)
    edit(data / "adp_payroll_2026-08.csv", pay)
    edit(data / "bamboo_roster_2026-08-01.csv", roster)
    out = go(data)
    raised = [f for f in found(out, "L-02") if f.employees == (emp,) and f.computed.get("pay_period") == "2026-08-A"]
    metrics = {m.metric_id: m for r in out.rule_results if r.rule_id == "L-02" for m in r.metrics}
    return raised, metrics.get("M1.exempt_overtime")


def test_exempt_overtime_is_reported_separately_and_is_not_a_pay_gap(dcaa_data):
    raised, metric = _gap_case(dcaa_data, "Exempt", 80)
    assert not raised
    assert metric.value >= Decimal(10) and "total time accounting" in metric.note


@pytest.mark.parametrize("status, paid", [("Non-Exempt", 80), ("Unknown", 80), ("Exempt", 72), ("Exempt", 100)])
def test_other_gaps_are_still_raised(dcaa_data, status, paid):
    """Hourly staff, an unknown status, an exempt employee paid less than a full schedule, and pay above recorded time."""
    raised, _ = _gap_case(dcaa_data, status, paid)
    assert len(raised) == 1


# ---- C-02
@pytest.fixture()
def unsubmitted(dcaa_data):
    """FY2025 was due 2026-06-30 and has no submission recorded."""

    def change(header, rows):
        for r in rows:
            r["Submitted On"] = ""

    edit(dcaa_data / "ics_submissions.csv", change)
    return dcaa_data


def _extend(data, until, document="CO letter 2026-06-15"):
    def change(header, rows):
        for r in rows:
            r["Extended Due Date"], r["Extension Document"] = until, document
        return [*header, "Extended Due Date", "Extension Document"]

    edit(data / "ics_submissions.csv", change)


def test_a_written_extension_moves_the_submission_deadline(unsubmitted):
    assert found(go(unsubmitted), "C-02")
    _extend(unsubmitted, "2026-09-30")
    assert not found(go(unsubmitted), "C-02")


def test_a_submission_past_its_extension_is_overdue_from_the_extended_date(unsubmitted):
    _extend(unsubmitted, "2026-08-15")
    [f] = found(go(unsubmitted), "C-02")
    assert f.computed["days_overdue"] == 16
    assert "written extension (CO letter 2026-06-15)" in explain(f, SPECS["C-02"]).what_happened


def test_an_extension_needs_its_document(unsubmitted):
    _extend(unsubmitted, "2026-09-30", document="")
    with pytest.raises(RunBlocked, match="Extension Document"):
        go(unsubmitted)


# ---- L-09
def test_the_period_of_performance_action_does_not_suggest_moving_the_cost():
    action = SPECS["L-09"].recommended_action
    assert "Do not move them" in action and "open charge code" not in action
