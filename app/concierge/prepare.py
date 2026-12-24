"""Turn a customer's own exports into the folder the engine reads, and say what is wrong with them.

A workspace is a private folder outside any git repository:

  exports/   the customer's files, untouched
  setup/     setup.yaml plus the reference tables a person confirms
  work/      what this module writes for the engine (rebuilt every time)
  reports/   what a run produces

Three rules shape everything here:
  * Nothing is guessed. A value that cannot be read is a problem with a file and row number.
  * A check whose inputs are missing is withheld with a reason. It never passes by default.
  * Row numbers survive. work/ files keep one record per original row, so evidence points at the customer's file.
"""

from __future__ import annotations

import calendar
import csv
import io
import json
import re
import shutil
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Callable

import yaml

from engine.ingest import MAPPINGS_DIR, RATE_POOLS, _load_mappings, file_sha256

PERIOD_RE = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")
SENSITIVE_RE = re.compile(
    r"\b(ssn|social security|bank|routing|iban|date of birth|dob|birth ?date|home address|street)\b", re.IGNORECASE
)
FREQUENCIES = ("weekly", "biweekly", "semimonthly", "monthly")

# source -> (fields that must be mapped, fields that may be). `amount` and `period` have alternatives, checked below.
FIELDS: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {
    "timekeeping": (
        ("employee_id", "work_date", "hours", "charge_code"),
        ("entry_id", "labor_category", "entered_at", "submitted_at"),
    ),
    "time_edits": (("entry_id", "edited_at", "editor_id"), ("reason", "old_value", "new_value")),
    "payroll": (
        ("employee_id", "pay_period_end"),
        ("pay_period_start", "regular_hours", "overtime_hours", "pto_hours", "gross_pay"),
    ),
    "gl": (("account",), ("period", "date", "amount", "debit", "credit", "project")),
    "hris": (("employee_id", "title"), ("exempt_status",)),
}
FILE_OPTIONS = {
    "file", "sheet", "header_row", "date_format", "datetime_format", "skip_rows", "columns", "data_as_of",
    "pay_frequency", "zero_if_absent",
}


@dataclass(frozen=True)
class Problem:
    """Something a person must fix before the checks can run."""

    where: str
    message: str


@dataclass(frozen=True)
class Origin:
    """Where a work/ file came from, to translate evidence back to the customer's own file."""

    file: str
    sha256: str
    row_offset: int
    rows: int
    data_as_of: str | None = None


@dataclass
class Prepared:
    workspace: Path
    customer: str = ""
    period: str = ""
    problems: list[Problem] = field(default_factory=list)
    caveats: list[str] = field(default_factory=list)  # true statements the report must carry
    withheld: dict[str, str] = field(default_factory=dict)  # rule id -> why it cannot be evaluated
    origins: dict[str, Origin] = field(default_factory=dict)  # work/ file name -> original
    to_confirm: dict[str, list[list[str]]] = field(default_factory=dict)  # setup table -> rows still to fill in

    @property
    def work(self) -> Path:
        return self.workspace / "work"

    def problem(self, where: str, message: str) -> None:
        self.problems.append(Problem(where, message))

    def withhold(self, rule_id: str, reason: str) -> None:
        self.withheld.setdefault(rule_id, reason)


class _Unreadable(Exception):
    pass


# --------------------------------------------------------------------------- #
# Reading a customer file
# --------------------------------------------------------------------------- #
@dataclass
class _Table:
    name: str
    header_row: int
    rows: list[tuple[int, dict[str, Any]]]  # (row number in the customer's file, field -> raw cell)
    total: int  # data rows in the file, blank rows excluded
    last_row: int


def _text(v: Any) -> str:
    if v is None:
        return ""
    if isinstance(v, float) and v.is_integer():
        return str(int(v))  # a spreadsheet stores the ID 1042 as 1042.0
    return str(v).strip()


def _read_cells(path: Path, sheet: str | None) -> list[list[Any]]:
    suffix = path.suffix.lower()
    if suffix in (".xlsx", ".xlsm"):
        from openpyxl import load_workbook

        book = load_workbook(path, read_only=True, data_only=True)
        try:
            if sheet is not None and sheet not in book.sheetnames:
                raise _Unreadable(f"has no sheet {sheet!r}; it has {', '.join(book.sheetnames)}")
            ws = book[sheet] if sheet is not None else book[book.sheetnames[0]]
            ws.reset_dimensions()  # some exporters write a wrong size, which would silently cut rows off
            return [list(r) for r in ws.iter_rows(values_only=True)]
        finally:
            book.close()
    if suffix != ".csv":
        raise _Unreadable(f"is a {suffix or 'file with no extension'}; save it as .csv or .xlsx")
    raw = path.read_bytes()
    try:
        content = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        content = raw.decode("cp1252", errors="replace")  # what Excel on Windows writes for "CSV"
    return [list(r) for r in csv.reader(io.StringIO(content, newline=""))]


def _read_table(p: Prepared, source: str, spec: dict[str, Any]) -> _Table | None:
    name = str(spec.get("file") or "")
    where = name or f"setup.yaml: files.{source}"
    unknown = sorted(set(spec) - FILE_OPTIONS)
    if unknown:
        p.problem(f"setup.yaml: files.{source}", f"unknown option(s): {', '.join(unknown)}")
    columns = spec.get("columns")
    if not name or not isinstance(columns, dict):
        p.problem(f"setup.yaml: files.{source}", "needs `file` and `columns`")
        return None
    required, optional = FIELDS[source]
    bad = sorted(set(columns) - set(required) - set(optional))
    if bad:
        p.problem(f"setup.yaml: files.{source}", f"unknown field(s): {', '.join(bad)}")
    unmapped = [f for f in required if f not in columns]
    if unmapped:
        p.problem(f"setup.yaml: files.{source}", f"map these required field(s): {', '.join(unmapped)}")
        return None
    path = p.workspace / "exports" / name
    if not path.is_file():
        p.problem(where, "is not in exports/")
        return None
    try:
        cells = _read_cells(path, spec.get("sheet"))
    except _Unreadable as exc:
        p.problem(where, str(exc))
        return None
    except Exception as exc:  # a damaged or password-protected workbook raises many different types
        p.problem(where, f"could not be opened ({type(exc).__name__}: {exc})")
        return None

    header_row = spec.get("header_row", 1)
    if not isinstance(header_row, int) or not 1 <= header_row <= len(cells):
        p.problem(where, f"has no row {header_row} to read column headings from")
        return None
    header = [_text(h) for h in cells[header_row - 1]]
    sensitive = [h for h in header if SENSITIVE_RE.search(h.replace("_", " "))]
    if sensitive:
        p.caveats.append(
            f"{name} contains column(s) that are not needed and may be sensitive ({', '.join(sensitive)}). They were not read."
        )
    skip = spec.get("skip_rows") or {}
    wanted = [str(c) for c in columns.values()] + [str(c) for c in skip]
    missing = sorted({c for c in wanted if c not in header})
    if missing:
        p.problem(
            where,
            f"row {header_row} has no column named {', '.join(repr(m) for m in missing)}. "
            f"It has: {', '.join(h for h in header if h)}",
        )
        return None
    repeated = sorted({c for c in wanted if header.count(c) > 1})
    if repeated:
        p.problem(where, f"has more than one column named {', '.join(repr(r) for r in repeated)}")
        return None

    index = {h: i for i, h in enumerate(header)}
    try:
        skip_re = {index[str(c)]: re.compile(str(rx)) for c, rx in skip.items()}
    except re.error as exc:
        p.problem(f"setup.yaml: files.{source}", f"skip_rows is not a valid pattern ({exc})")
        return None
    rows: list[tuple[int, dict[str, Any]]] = []
    total = skipped = 0
    for number, raw in enumerate(cells[header_row:], start=header_row + 1):
        if not any(_text(c) for c in raw):
            continue
        total += 1
        cell = lambda i, raw=raw: raw[i] if i < len(raw) else None  # noqa: E731
        if any(rx.search(_text(cell(i))) for i, rx in skip_re.items()):
            skipped += 1
            continue
        rows.append((number, {f: cell(index[str(c)]) for f, c in columns.items()}))
    if skipped:
        p.caveats.append(f"{name}: {skipped} subtotal or footer row(s) were left out.")
    if not rows:
        p.problem(where, "has no data rows")
        return None
    return _Table(name, header_row, rows, total, len(cells))


# --------------------------------------------------------------------------- #
# Reading one value
# --------------------------------------------------------------------------- #
def _number(v: Any) -> Decimal:
    """Accounting formats included: $1,234.50, (123.45) and 123.45- are numbers."""
    s = _text(v)
    t = s.replace("$", "").replace(",", "").replace(" ", "")
    negative = (t.startswith("(") and t.endswith(")")) or t.endswith("-")
    t = t.strip("()").rstrip("-")
    try:
        d = Decimal(t)
    except InvalidOperation:
        raise _Unreadable(f"{s!r} is not a number") from None
    if not d.is_finite():
        raise _Unreadable(f"{s!r} is not a number")
    return -d if negative else d


def _moment(v: Any, fmt: str | None) -> datetime:
    if isinstance(v, datetime):
        return v.replace(tzinfo=None)
    if isinstance(v, date):
        return datetime.combine(v, time.min)
    s = _text(v)
    try:
        parsed = datetime.strptime(s, fmt) if fmt else datetime.fromisoformat(s)
    except ValueError:
        hint = f"does not match {fmt}" if fmt else "is not YYYY-MM-DD; set date_format or datetime_format"
        raise _Unreadable(f"{s!r} {hint}") from None
    return parsed.replace(tzinfo=None)  # local wall-clock time is what the timing checks need


def _exempt_status(v: Any) -> str:
    s = re.sub(r"[\s_-]", "", _text(v)).lower()
    if s in ("exempt", "e", "ex"):
        return "Exempt"
    if s in ("nonexempt", "ne", "n", "nonex"):
        return "Non-Exempt"
    raise _Unreadable(f"{_text(v)!r} is not Exempt or Non-Exempt")


class _Rows:
    """Reads every row of one table, grouping bad cells into one problem per field instead of one per row."""

    def __init__(self, p: Prepared, table: _Table, spec: dict[str, Any]):
        self.p, self.table, self.spec = p, table, spec
        self.bad: dict[str, list[tuple[int, str]]] = {}

    def read(self, row: int, fields: dict[str, Any], name: str, parse: Callable[[Any], Any], *, blank: Any = ...) -> Any:
        raw = fields.get(name)
        if _text(raw) == "":
            if blank is not ...:
                return blank
            self.bad.setdefault(name, []).append((row, "is blank"))
            return None
        try:
            return parse(raw)
        except _Unreadable as exc:
            self.bad.setdefault(name, []).append((row, str(exc)))
            return None

    def day(self, v: Any) -> date:
        return _moment(v, self.spec.get("date_format")).date()

    def moment(self, v: Any) -> datetime:
        return _moment(v, self.spec.get("datetime_format"))

    def finish(self) -> bool:
        for name, items in self.bad.items():
            column = self.spec["columns"][name]
            shown = "; ".join(f"row {r} {m}" for r, m in items[:3])
            more = f" (and {len(items) - 3} more)" if len(items) > 3 else ""
            self.p.problem(self.table.name, f"column {column!r}: {shown}{more}")
        return not self.bad


# --------------------------------------------------------------------------- #
# Setup tables
# --------------------------------------------------------------------------- #
def _setup_rows(p: Prepared, name: str, columns: tuple[str, ...]) -> list[tuple[int, dict[str, str]]]:
    path = p.workspace / "setup" / name
    if not path.is_file():
        return []
    with open(path, newline="", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        missing = [c for c in columns if c not in (reader.fieldnames or [])]
        if missing:
            p.problem(f"setup/{name}", f"is missing column(s) {', '.join(missing)}")
            return []
        return [
            (i, {c: (r[c] or "").strip() for c in columns})
            for i, r in enumerate(reader, start=2)
            if any((r[c] or "").strip() for c in columns)
        ]


def _write_csv(path: Path, header: list[str], rows: list[list[str]]) -> None:
    with open(path, "w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(header)
        writer.writerows(rows)


class _Builder:
    def __init__(self, p: Prepared, setup: dict[str, Any]):
        self.p, self.setup = p, setup
        self.files: dict[str, dict[str, Any]] = setup.get("files") or {}
        self.mappings = _load_mappings(MAPPINGS_DIR)
        self.sources: dict[str, dict[str, Any]] = {}
        self.first, self.last = _month_bounds(p.period)
        self.id_map = {
            (r["Source"], r["ID In Source"]): r["Employee #"]
            for _, r in _setup_rows(p, "employee_ids.csv", ("Source", "ID In Source", "Employee #"))
        }
        unknown = sorted({s for s, _ in self.id_map} - set(FIELDS))
        if unknown:
            p.problem("setup/employee_ids.csv", f"Source must be one of {', '.join(FIELDS)}; found {', '.join(unknown)}")

    # ---- shared
    def employee(self, source: str) -> Callable[[Any], str]:
        return lambda v: self.id_map.get((source, _text(v)), _text(v))

    def emit(self, source: str, table: _Table, records: dict[int, dict[str, str]]) -> None:
        """Write work/<source>.csv with the engine's own headings. A left-out row becomes a blank line, which the
        engine skips, so every other row keeps its place."""
        header = {canon: col for col, canon in self.mappings[source].columns.items()}
        fields = list(header)
        name = f"{source}.csv"
        rows = [
            [records[n].get(f, "") for f in fields] if n in records else []
            for n in range(table.header_row + 1, table.last_row + 1)
        ]
        _write_csv(self.p.work / name, [header[f] for f in fields], rows)
        spec = self.files[source]
        as_of = _text(spec.get("data_as_of")) or None
        self.sources[source] = {"file": name, "data_as_of": as_of}
        self.p.origins[name] = Origin(
            table.name, file_sha256(self.p.workspace / "exports" / table.name), table.header_row - 1, len(records), as_of
        )

    def open(self, source: str) -> tuple[_Table, dict[str, Any], _Rows] | None:
        spec = self.files.get(source)
        if spec is None:
            return None
        if not isinstance(spec, dict):
            self.p.problem(f"setup.yaml: files.{source}", "must be a block with `file` and `columns`")
            return None
        table = _read_table(self.p, source, spec)
        return (table, spec, _Rows(self.p, table, spec)) if table else None

    # ---- timekeeping and its audit log
    def timekeeping(self) -> dict[str, dict[str, Any]]:
        """entry id -> {hours, code, employee, category, submitted}, for entries inside the month."""
        p = self.p
        if "timekeeping" not in self.files:
            p.problem("setup.yaml", "files.timekeeping is required")
            return {}
        opened = self.open("timekeeping")
        if opened is None:
            return {}
        table, spec, rows = opened
        mapped = spec["columns"]
        records: dict[int, dict[str, str]] = {}
        entries: dict[str, dict[str, Any]] = {}
        ids: Counter[str] = Counter()
        outside = 0
        timed = False
        for n, f in table.rows:
            worked = rows.read(n, f, "work_date", rows.day)
            hours = rows.read(n, f, "hours", _number, blank=Decimal(0))
            employee = rows.read(n, f, "employee_id", self.employee("timekeeping"))
            code = rows.read(n, f, "charge_code", _text)
            entered = rows.read(n, f, "entered_at", rows.moment) if "entered_at" in mapped else None
            submitted = rows.read(n, f, "submitted_at", rows.moment, blank=None)
            entry_id = rows.read(n, f, "entry_id", _text) if "entry_id" in mapped else f"row-{n}"
            category = rows.read(n, f, "labor_category", _text, blank="")
            if worked is None or None in (hours, employee, code, entry_id):
                continue
            if not self.first <= worked <= self.last:
                outside += 1
                continue
            if hours == 0:
                continue  # an empty timesheet cell, not an entry
            ids[entry_id] += 1
            timed = timed or (entered is not None and entered.time() != time.min)
            records[n] = {
                "entry_id": entry_id,
                "employee_id": employee,
                "work_date": worked.isoformat(),
                "hours": str(hours),
                "charge_code": code,
                "labor_category": category or "(none)",
                # Placeholder only when the export has no entry time; L-05, the one rule that reads it, is withheld.
                "entered_at": (entered or datetime.combine(worked, time.min)).isoformat(),
                "submitted_at": submitted.isoformat() if submitted else "",
                "approved_by": "",
                "approved_at": "",
            }
            entries[entry_id] = {"hours": hours, "code": code, "employee": employee, "category": category,
                                 "submitted": submitted}
        ok = rows.finish()
        repeated = sorted(i for i, c in ids.items() if c > 1)
        if repeated:
            p.problem(table.name, f"{len(repeated)} entry ID(s) appear more than once, for example {', '.join(repeated[:3])}")
        if ok and not entries:
            p.problem(table.name, f"has no hours worked in {p.period}")
        if outside:
            p.caveats.append(f"{table.name}: {outside} row(s) dated outside {p.period} were left out.")
        if "entry_id" not in mapped:
            p.caveats.append(f"{table.name} has no entry ID, so entries are identified by their row number.")
        if "labor_category" not in mapped:
            p.withhold("L-01", "The timekeeping export has no labor category column")
        elif any(not e["category"] for e in entries.values()):
            blank = sum(1 for e in entries.values() if not e["category"])
            p.caveats.append(f"{table.name}: {blank} entries have no labor category. On contract work they show as \"(none)\".")
        if "entered_at" not in mapped:
            p.withhold("L-05", "The timekeeping export does not show when each entry was made")
        elif entries and not timed:
            p.withhold("L-05", "The timekeeping export gives the date of each entry but not the time of day")
        self.emit("timekeeping", table, records)
        return entries

    def time_edits(self, entries: dict[str, dict[str, Any]]) -> None:
        p = self.p
        opened = self.open("time_edits")
        if opened is None:
            return
        table, spec, rows = opened
        mapped = (self.files.get("timekeeping") or {}).get("columns") or {}
        if "entry_id" not in mapped:
            p.withhold("L-06", "Edits cannot be matched to timesheet entries because the timekeeping export has no entry ID")
        if "reason" not in spec["columns"]:
            p.withhold("L-06", "The edit log does not show the reason for each edit")
        records: dict[int, dict[str, str]] = {}
        unmatched = early = 0
        for n, f in table.rows:
            entry_id = rows.read(n, f, "entry_id", _text)
            edited = rows.read(n, f, "edited_at", rows.moment)
            editor = rows.read(n, f, "editor_id", _text)
            if None in (entry_id, edited, editor):
                continue
            entry = entries.get(entry_id)
            if entry is None:
                unmatched += 1
                continue
            if entry["submitted"] and edited < entry["submitted"]:
                early += 1
                continue
            records[n] = {
                "edit_id": f"row-{n}", "entry_id": entry_id, "edited_at": edited.isoformat(), "editor_id": editor,
                "old_value": _text(f.get("old_value")), "new_value": _text(f.get("new_value")),
                "reason": _text(f.get("reason")),
            }
        rows.finish()
        if unmatched:
            p.caveats.append(f"{table.name}: {unmatched} edit(s) refer to entries not in the {p.period} timesheets and were left out.")
        if early:
            p.caveats.append(f"{table.name}: {early} edit(s) made before the timesheet was submitted were left out.")
        if "submitted_at" not in mapped and "L-06" not in p.withheld:
            p.caveats.append("Timesheet submission times were not provided, so the edit check counts every edit in the log.")
        self.emit("time_edits", table, records)

    # ---- payroll
    def payroll(self) -> None:
        p = self.p
        opened = self.open("payroll")
        if opened is None:
            return
        table, spec, rows = opened
        mapped = spec["columns"]
        frequency = spec.get("pay_frequency")
        if "pay_period_start" not in mapped and frequency not in FREQUENCIES:
            p.problem("setup.yaml: files.payroll", f"pay_frequency must be one of {', '.join(FREQUENCIES)}")
            return
        zero = spec.get("zero_if_absent") or []
        for hours_field, label in (("regular_hours", "regular hours"), ("overtime_hours", "overtime hours"), ("pto_hours", "PTO hours")):
            if hours_field not in mapped and hours_field not in zero:
                p.withhold("L-02", f"The payroll export has no {label} column")
        if "gross_pay" not in mapped:
            p.withhold("L-03", "The payroll export has no gross pay column")
        records: dict[int, dict[str, str]] = {}
        periods: set[tuple[date, date]] = set()
        outside = 0
        for n, f in table.rows:
            employee = rows.read(n, f, "employee_id", self.employee("payroll"))
            end = rows.read(n, f, "pay_period_end", rows.day)
            if "pay_period_start" in mapped:
                start = rows.read(n, f, "pay_period_start", rows.day)
            else:
                start = _period_start(end, frequency) if end else None
            amounts = {
                k: rows.read(n, f, k, _number, blank=Decimal(0))
                for k in ("regular_hours", "overtime_hours", "pto_hours", "gross_pay")
            }
            if None in (employee, start, end) or None in amounts.values():
                continue
            if start > end:
                rows.bad.setdefault("pay_period_end", []).append((n, "is before the period starts"))
                continue
            if end < self.first or start > self.last:
                outside += 1
                continue
            periods.add((start, end))
            records[n] = {"employee_id": employee, "pay_period": f"{start.isoformat()} to {end.isoformat()}",
                          **{k: str(v) for k, v in amounts.items()}}
        if not rows.finish():
            return
        if outside:
            p.caveats.append(f"{table.name}: {outside} row(s) for pay periods outside {p.period} were left out.")
        if not periods:
            p.problem(table.name, f"has no pay periods in {p.period}")
            return
        self._pay_calendar(sorted(periods))
        self.emit("payroll", table, records)

    def _pay_calendar(self, periods: list[tuple[date, date]]) -> None:
        p = self.p
        whole = [(s, e) for s, e in periods if s >= self.first and e <= self.last]
        split = [(s, e) for s, e in periods if (s, e) not in whole]
        overlap = any(a[1] >= b[0] for a, b in zip(periods, periods[1:]))
        text = lambda items: ", ".join(f"{s.isoformat()} to {e.isoformat()}" for s, e in items)  # noqa: E731
        if overlap:
            p.withhold("L-02", "Payroll contains overlapping pay periods, so hours cannot be assigned to one of them")
        elif not whole:
            p.withhold("L-02", f"No pay period falls wholly inside {p.period}")
        else:
            _write_csv(p.work / "pay_calendar.csv", ["Pay Period", "Start", "End"],
                       [[f"{s.isoformat()} to {e.isoformat()}", s.isoformat(), e.isoformat()] for s, e in whole])
            covered = sum((e - s).days + 1 for s, e in whole)
            if covered < (self.last - self.first).days + 1:
                p.caveats.append(
                    f"Timekeeping and paid hours were compared only for pay periods wholly inside {p.period}: {text(whole)}."
                    + (f" Not compared: {text(split)}." if split else "")
                )
        if split or overlap or sum((e - s).days + 1 for s, e in whole) != (self.last - self.first).days + 1:
            p.withhold("L-03", f"The pay periods provided do not line up with the month of {p.period}, so payroll dollars "
                               "cannot be tied to the general ledger without accruals")

    # ---- general ledger
    def gl(self) -> None:
        p = self.p
        columns = ("Account", "Category", "Cost Type", "Pool", "Allowability", "Citation")
        accounts: dict[str, dict[str, str]] = {}
        for n, r in _setup_rows(p, "accounts.csv", columns):
            where = f"setup/accounts.csv row {n}"
            r["Cost Type"], r["Pool"] = r["Cost Type"].lower(), r["Pool"].lower()
            if not r["Account"] or r["Account"] in accounts:
                p.problem(where, "Account is blank or listed twice")
            elif r["Category"] not in ("labor", "non_labor") or r["Cost Type"] not in ("direct", "indirect"):
                p.problem(where, "Category must be labor or non_labor, and Cost Type direct or indirect")
            elif r["Cost Type"] == "indirect" and r["Pool"] not in RATE_POOLS:
                p.problem(where, f"an indirect account needs a Pool: {', '.join(RATE_POOLS)}")
            elif r["Allowability"] not in ("", "allowable", "unallowable", "conditional"):
                p.problem(where, "Allowability must be allowable, unallowable, conditional or blank")
            else:
                accounts[r["Account"]] = r
        opened = self.open("gl")
        if opened is None:
            return
        table, spec, rows = opened
        mapped = spec["columns"]
        if ("period" in mapped) == ("date" in mapped):
            p.problem("setup.yaml: files.gl", "map either `date` or `period`, not both")
            return
        if ("amount" in mapped) == ("debit" in mapped and "credit" in mapped):
            p.problem("setup.yaml: files.gl", "map either `amount`, or both `debit` and `credit`")
            return
        records: dict[int, dict[str, str]] = {}
        used: Counter[str] = Counter()
        outside = 0
        for n, f in table.rows:
            account = rows.read(n, f, "account", _text)
            if "date" in mapped:
                day = rows.read(n, f, "date", rows.day)
                period = f"{day:%Y-%m}" if day else None
            else:
                period = rows.read(n, f, "period", _gl_period)
            if "amount" in mapped:
                amount = rows.read(n, f, "amount", _number, blank=Decimal(0))
            else:
                debit, credit = (rows.read(n, f, k, _number, blank=Decimal(0)) for k in ("debit", "credit"))
                amount = None if None in (debit, credit) else debit - credit
            if None in (account, period, amount):
                continue
            if period != p.period:
                outside += 1
                continue
            used[account] += 1
            known = accounts.get(account)
            if known is None:
                continue  # reported once per account below
            records[n] = {
                "account": account,
                "project": _text(f.get("project")) or ("INDIRECT" if known["Cost Type"] == "indirect" else "(none)"),
                "period": period, "amount": str(amount), "cost_type": known["Cost Type"],
                "pool": known["Pool"] if known["Cost Type"] == "indirect" else "",
            }
        rows.finish()
        unknown = sorted(set(used) - set(accounts))
        if unknown:
            p.to_confirm["accounts.csv"] = [[a, "", "", "", "", ""] for a in unknown]
            p.problem("setup/accounts.csv", f"{len(unknown)} account(s) in {table.name} still need a row: {_some(unknown)}")
        if outside:
            p.caveats.append(f"{table.name}: {outside} row(s) outside {p.period} were left out.")
        if not used:
            p.problem(table.name, f"has no lines in {p.period}")
        _write_csv(p.work / "account_categories.csv", ["Account", "Category"], [[a, r["Category"]] for a, r in accounts.items()])
        unclassified = sorted(a for a in used if a in accounts and accounts[a]["Cost Type"] == "indirect" and not accounts[a]["Allowability"])
        if unclassified:
            p.withhold("C-01", f"{len(unclassified)} indirect account(s) have not been classified as allowable or unallowable: {_some(unclassified)}")
        classified = [[a, r["Allowability"], r["Citation"]] for a, r in accounts.items() if r["Allowability"]]
        if classified:
            _write_csv(p.work / "account_allowability.csv", ["Account", "Allowability", "Citation"], classified)
        self.emit("gl", table, records)

    # ---- roster
    def hris(self) -> dict[str, str]:
        opened = self.open("hris")
        if opened is None:
            return {}
        table, _, rows = opened
        records: dict[int, dict[str, str]] = {}
        titles: dict[str, str] = {}
        unknown = 0
        for n, f in table.rows:
            employee = rows.read(n, f, "employee_id", self.employee("hris"))
            title = rows.read(n, f, "title", _text)
            status = rows.read(n, f, "exempt_status", _exempt_status, blank="Unknown")
            if employee is None or title is None:
                continue
            if employee in titles:
                self.p.problem(table.name, f"row {n}: employee {employee} is listed twice")
            titles[employee] = title
            unknown += status == "Unknown"
            # The engine's roster format requires a hire date, but no rule reads it and it never reaches evidence.
            # Names are never copied out of the customer's file.
            records[n] = {"employee_id": employee, "title": title, "hire_date": "1900-01-01", "exempt_status": status or ""}
        rows.finish()
        if unknown and "payroll" in self.files:
            self.p.caveats.append(
                f"{table.name} does not say whether {unknown} employee(s) are exempt from overtime. Unpaid overtime by "
                "salaried staff may show as a gap between recorded and paid hours."
            )
        self.emit("hris", table, records)
        return titles

    # ---- tables a person confirms
    def contracts(self) -> set[str]:
        p = self.p
        path = p.workspace / "setup" / "contracts.yaml"
        doc = _yaml(p, path) if path.is_file() else None
        if doc is not None and not isinstance(doc, list):
            p.problem("setup/contracts.yaml", "must be a list of contracts")
            return set()
        codes: dict[str, list[str]] = {}
        for code, r in self.charge_codes.items():
            codes.setdefault(r["Contract"], []).append(code)
        out = []
        for i, c in enumerate(doc or [], start=1):
            where = f"setup/contracts.yaml entry {i}"
            missing = [k for k in ("contract_id", "type", "pop_start", "pop_end") if not (isinstance(c, dict) and c.get(k))]
            if missing:
                p.problem(where, f"needs {', '.join(missing)}")
                continue
            try:
                start, end = (_moment(c[k], None).date() for k in ("pop_start", "pop_end"))
                categories = [
                    {"name": str(lc["name"]), "ceiling_rate": str(_number(lc["ceiling_rate"]))}
                    for lc in c.get("labor_categories") or []
                ]
            except _Unreadable as exc:
                p.problem(where, str(exc))
                continue
            except (KeyError, TypeError):
                p.problem(where, "each labor category needs a name and a ceiling_rate")
                continue
            out.append({
                "contract_id": str(c["contract_id"]), "name": str(c.get("name") or c["contract_id"]), "type": str(c["type"]),
                "pop_start": start.isoformat(), "pop_end": end.isoformat(),
                "ceiling": "0", "funded_value": "0",  # required by the file format; no rule reads them
                "labor_categories": categories, "charge_codes": sorted(codes.get(str(c["contract_id"]), [])),
            })
        if out:
            (p.work / "contracts.json").write_text(json.dumps(out, indent=1), encoding="utf-8")
            self.sources["contracts"] = {"file": "contracts.json", "data_as_of": None}
            p.origins["contracts.json"] = Origin("setup/contracts.yaml", file_sha256(path), 0, len(out))
        return {c["contract_id"] for c in out}

    def confirm_charge_codes(self, entries: dict[str, dict[str, Any]]) -> None:
        p = self.p
        used = {e["code"] for e in entries.values()}
        new = sorted(used - set(self.charge_codes))
        if new:
            p.to_confirm["charge_codes.csv"] = [[c, "", "", ""] for c in new]
            p.problem("setup/charge_codes.csv", f"{len(new)} charge code(s) in the timesheets still need a row: {_some(new)}")

    def load_charge_codes(self) -> None:
        self.charge_codes: dict[str, dict[str, str]] = {}
        for n, r in _setup_rows(self.p, "charge_codes.csv", ("Charge", "Contract", "Cost Type", "Pool")):
            r["Cost Type"], r["Pool"] = r["Cost Type"].lower(), r["Pool"].lower()
            where = f"setup/charge_codes.csv row {n}"
            if not r["Charge"] or r["Charge"] in self.charge_codes:
                self.p.problem(where, "Charge is blank or listed twice")
            elif r["Cost Type"] == "direct" and not r["Contract"]:
                self.p.problem(where, "a direct charge code needs a Contract")
            elif r["Cost Type"] == "indirect" and (r["Contract"] or r["Pool"] not in RATE_POOLS):
                self.p.problem(where, f"an indirect charge code needs a Pool ({', '.join(RATE_POOLS)}) and no Contract")
            elif r["Cost Type"] not in ("direct", "indirect"):
                self.p.problem(where, "Cost Type must be direct or indirect")
            else:
                self.charge_codes[r["Charge"]] = r
        _write_csv(self.p.work / "charge_codes.csv", ["Charge", "Contract", "Cost Type", "Pool"],
                   [[r["Charge"], r["Contract"], r["Cost Type"], r["Pool"]] for r in self.charge_codes.values()])

    def crosswalk(self, entries: dict[str, dict[str, Any]], titles: dict[str, str]) -> None:
        p = self.p
        rows = _setup_rows(p, "labor_category_crosswalk.csv", ("HRIS Title", "Contract Category"))
        table = {r["HRIS Title"]: r["Contract Category"] for _, r in rows if r["Contract Category"]}
        if len({r["HRIS Title"] for _, r in rows}) != len(rows):
            p.problem("setup/labor_category_crosswalk.csv", "a job title is listed twice")
        _write_csv(p.work / "labor_category_crosswalk.csv", ["HRIS Title", "Contract Category"], [list(kv) for kv in table.items()])
        if not titles or "L-01" in p.withheld:
            return
        direct = {e["employee"] for e in entries.values() if self.charge_codes.get(e["code"], {}).get("Contract")}
        needed = sorted({titles[e] for e in direct if e in titles} - set(table))
        checkable = {e for e in direct if titles.get(e) in table}
        if needed:
            p.to_confirm["labor_category_crosswalk.csv"] = [[t, ""] for t in needed]
        if direct and not checkable:
            p.withhold("L-01", "No job title has been matched to a contract labor category yet")
        elif len(checkable) < len(direct):
            p.caveats.append(
                f"Labor categories were checked for {len(checkable)} of the {len(direct)} employees who charged contracts. "
                "The others have no job title matched to a contract category."
            )

    def loaded_rates(self, entries: dict[str, dict[str, Any]]) -> None:
        p = self.p
        rates: dict[str, str] = {}
        for n, r in _setup_rows(p, "loaded_rates.csv", ("Employee #", "Loaded Rate")):
            try:
                if r["Employee #"] in rates:
                    raise _Unreadable("employee is listed twice")
                rates[r["Employee #"]] = str(_number(r["Loaded Rate"]))
            except _Unreadable as exc:
                p.problem(f"setup/loaded_rates.csv row {n}", str(exc))
        _write_csv(p.work / "loaded_rates.csv", ["Employee #", "Loaded Rate"], [list(kv) for kv in rates.items()])
        missing = sorted({e["employee"] for e in entries.values()} - set(rates))
        if not missing:
            return
        p.to_confirm["loaded_rates.csv"] = [[e, ""] for e in missing]
        if self.setup.get("allow_missing_loaded_rates") is True:
            p.caveats.append(f"No loaded rate was provided for {len(missing)} employee(s), so dollar exposure leaves out their hours: {_some(missing)}.")
        else:
            p.problem("setup/loaded_rates.csv", f"{len(missing)} employee(s) have no loaded rate, which would understate exposure: {_some(missing)}")

    def copy_optional(self) -> None:
        """Tables already in the engine's own format. A template with no rows counts as not provided."""
        setup = self.p.workspace / "setup"
        for source_name, target in (("rates.csv", "rate_data.csv"), ("ics_submissions.csv", "ics_submissions.csv")):
            path = setup / source_name
            if not path.is_file():
                continue
            rows = [r for r in csv.reader(path.read_text(encoding="utf-8-sig").splitlines()) if any(c.strip() for c in r)]
            if len(rows) < 2:
                continue
            shutil.copyfile(path, self.p.work / target)
            self.p.origins[target] = Origin(f"setup/{source_name}", file_sha256(path), 0, len(rows) - 1)
            if source_name == "rates.csv":
                self.sources["rate_data"] = {"file": target, "data_as_of": None}
        for name in ("metric_history.json", "classification_history.json"):
            if (setup / name).is_file():
                shutil.copyfile(setup / name, self.p.work / name)
                self.p.origins[name] = Origin(f"setup/{name}", file_sha256(setup / name), 0, 0)

    def build(self) -> None:
        p = self.p
        unknown = sorted(set(self.files) - set(FIELDS))
        if unknown:
            p.problem("setup.yaml", f"unknown file block(s): {', '.join(unknown)}")
        self.load_charge_codes()
        entries = self.timekeeping()
        self.time_edits(entries)
        self.payroll()
        self.gl()
        titles = self.hris()
        self.confirm_charge_codes(entries)
        known = self.contracts()
        orphans = sorted({r["Contract"] for r in self.charge_codes.values() if r["Contract"]} - known)
        if orphans:
            p.problem("setup/contracts.yaml", f"has no entry for contract(s) used in charge_codes.csv: {_some(orphans)}")
        self.crosswalk(entries, titles)
        self.loaded_rates(entries)
        self.copy_optional()
        absent = [s for s in (*FIELDS, "contracts", "rate_data") if s not in self.sources]
        (p.work / "sources.json").write_text(
            json.dumps({"period": p.period, "customer": p.customer, "sources": self.sources, "absent": absent}, indent=1),
            encoding="utf-8",
        )


def _some(items: list[str], n: int = 8) -> str:
    return ", ".join(items[:n]) + (f" and {len(items) - n} more" if len(items) > n else "")


def _month_bounds(period: str) -> tuple[date, date]:
    y, m = int(period[:4]), int(period[5:])
    return date(y, m, 1), date(y, m, calendar.monthrange(y, m)[1])


def _period_start(end: date, frequency: str) -> date:
    if frequency == "weekly":
        return end - timedelta(days=6)
    if frequency == "biweekly":
        return end - timedelta(days=13)
    if frequency == "semimonthly" and end.day > 15:
        return end.replace(day=16)
    return end.replace(day=1)


def _gl_period(v: Any) -> str:
    if isinstance(v, (date, datetime)):
        return f"{v:%Y-%m}"
    s = _text(v)
    if not PERIOD_RE.match(s):
        raise _Unreadable(f"{s!r} is not YYYY-MM; map `date` instead if the export has transaction dates")
    return s


def _yaml(p: Prepared, path: Path) -> Any:
    try:
        return yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        p.problem(f"setup/{path.name}", f"is not valid YAML{f' (line {mark.line + 1})' if mark else ''}")
        return None


def inside_git_repo(path: Path) -> Path | None:
    path = path.resolve()
    return next((d for d in (path, *path.parents) if (d / ".git").exists()), None)


def prepare(workspace: Path) -> Prepared:
    """Read setup/ and exports/, rebuild work/, and report everything a person still has to fix."""
    workspace = Path(workspace)
    p = Prepared(workspace)
    repo = inside_git_repo(workspace)
    if repo is not None:
        p.problem(str(workspace), f"is inside the git repository {repo}. Move it out so customer data cannot be committed")
        return p
    path = workspace / "setup" / "setup.yaml"
    if not path.is_file():
        p.problem("setup/setup.yaml", "not found. Create the workspace with: python -m concierge init <folder>")
        return p
    setup = _yaml(p, path)
    if not isinstance(setup, dict):
        if not p.problems:
            p.problem("setup/setup.yaml", "is empty")
        return p
    p.customer, p.period = _text(setup.get("customer")), _text(setup.get("period"))
    if not p.customer or p.customer == "CHANGE-ME":
        p.problem("setup.yaml", "set `customer`")
    if not PERIOD_RE.match(p.period):
        p.problem("setup.yaml", "`period` must look like \"2026-08\"")
        return p
    if not isinstance(setup.get("files"), dict):
        p.problem("setup.yaml", "`files` must list the customer's exports")
        return p
    if p.work.exists():
        shutil.rmtree(p.work)  # only ever holds files this function wrote
    p.work.mkdir(mode=0o700)
    _Builder(p, setup).build()
    return p
