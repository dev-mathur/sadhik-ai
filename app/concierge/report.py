"""The customer deliverable: a printable HTML findings report, plus findings and evidence as CSV.

Every sentence about a finding comes from engine.explain and every figure from the run output. Employee names are
never included. Text from the customer's files is escaped in HTML and defused in CSV.
"""

from __future__ import annotations

import csv
import json
import re
from html import escape
from pathlib import Path
from typing import Any

from concierge.prepare import Prepared
from engine.copy_lint import DISCLAIMER
from engine.explain import explain
from engine.metrics import fmt_money, plural
from engine.results import RunOutput, jsonable
from engine.rules.base import DOMAIN_NAMES, Finding, Result, all_rules

EVIDENCE_SHOWN = 12
HIDDEN_DETAIL = {"name"}  # the report identifies people by ID only

REVIEW_NOTE = (
    "Draft for discussion. The rule definitions and citations in this report have not yet been reviewed by a "
    "government contract accounting expert."
)
SCOPE_NOTE = (
    "Citations assume contracts that follow the FAR cost principles. Some contracts do not, including some newer "
    "Defense Department awards to nontraditional contractors. Confirm which rules apply to each contract."
)
INTRO = (
    "This report compares records you exported from your own systems and lists where they do not agree with each "
    "other or with your contract terms. A finding is a question to resolve, not a conclusion that anything improper happened."
)
EXPOSURE_NOTE = (
    "Exposure is the cost of the records in question, not an expected penalty. Hours that appear in more than one "
    "finding are counted once in the total."
)

CSS = """
:root{--ink:#14262b;--muted:#5b6b70;--line:#d9e0e2;--deep:#0f3b40;--high:#b3261e;--medium:#8a5300;--low:#1f55b5}
*{box-sizing:border-box}
body{margin:0;background:#fff;color:var(--ink);font:15px/1.55 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif}
main{max-width:860px;margin:0 auto;padding:40px 24px 64px}
h1{font-size:30px;line-height:1.2;margin:0 0 4px}
h2{font-size:20px;margin:40px 0 12px;padding-bottom:6px;border-bottom:2px solid var(--deep)}
h3{font-size:17px;line-height:1.35;margin:0 0 6px}
h4{font-size:13px;margin:14px 0 2px;color:var(--muted)}
p{margin:0 0 8px}.muted{color:var(--muted)}.small{font-size:13px}
.note{border:1px solid var(--line);background:#fbf5e6;padding:10px 14px;border-radius:6px;margin:16px 0}
.totals{display:flex;flex-wrap:wrap;gap:12px 40px;margin:20px 0}
.totals div{min-width:140px}.totals b{display:block;font-size:24px;line-height:1.3;font-variant-numeric:tabular-nums}
.finding{border:1px solid var(--line);border-radius:8px;padding:18px 20px;margin:0 0 18px}
.sev{font-weight:600}.sev.high{color:var(--high)}.sev.medium{color:var(--medium)}.sev.low{color:var(--low)}
.scroll{overflow-x:auto}
table{border-collapse:collapse;width:100%;font-size:13px;margin:8px 0}
th,td{text-align:left;padding:6px 10px 6px 0;border-bottom:1px solid var(--line);vertical-align:top;overflow-wrap:break-word}
td.num,th.num,td.key,th{white-space:nowrap}td.num,th.num{text-align:right;font-variant-numeric:tabular-nums}
code{font-size:11px;overflow-wrap:anywhere}
footer{margin-top:40px;padding-top:12px;border-top:1px solid var(--line)}
@media print{main{max-width:none;padding:0}h2,h3,h4{break-after:avoid}tr{break-inside:avoid}body{font-size:11pt}}
@page{margin:18mm}
"""


def _origin(p: Prepared, file: str, row: int | None) -> tuple[str, int | None, str]:
    o = p.origins.get(file)
    if o is None:
        return (f"setup/{file}", row, "")
    return (o.file, None if row is None else row + o.row_offset, o.sha256)


def _detail(detail: dict[str, Any]) -> str:
    shown = {k: v for k, v in jsonable(detail).items() if k not in HIDDEN_DETAIL and v not in (None, "", [], {})}
    return ", ".join(f"{k.replace('_', ' ')}: {json.dumps(v) if isinstance(v, (dict, list)) else v}" for k, v in shown.items())


def _csv_safe(v: Any) -> str:
    """A cell starting with = + - @ runs as a formula when opened in a spreadsheet; plain numbers are left alone."""
    s = str(v)
    if s[:1] in ("=", "+", "-", "@", "\t", "\r") and not re.fullmatch(r"[-+]?[\d.]+", s):
        return "'" + s
    return s


def _numbered(out: RunOutput) -> list[tuple[str, Finding]]:
    return [(f"F-{i:03d}", f) for i, f in enumerate(out.findings, start=1)]


def _evidence_table(p: Prepared, f: Finding) -> str:
    if not f.evidence:
        return ""
    body = []
    for e in f.evidence[:EVIDENCE_SHOWN]:
        file, row, _ = _origin(p, e.source_file, e.row)
        place = file if row is None else f"{file}, row {row}"
        body.append(f"<tr><td>{escape(place)}</td><td>{escape(e.ref_id)}</td><td>{escape(_detail(e.detail))}</td></tr>")
    left = len(f.evidence) - EVIDENCE_SHOWN
    more = f'<p class="small muted">{left} more in evidence.csv.</p>' if left > 0 else ""
    return (
        f"<h4>Evidence ({plural(len(f.evidence), 'record')})</h4><div class=\"scroll\"><table><thead><tr><th>Your file</th>"
        f"<th>Record</th><th>What it says</th></tr></thead><tbody>{''.join(body)}</tbody></table></div>{more}"
    )


def _finding_html(p: Prepared, number: str, f: Finding, spec) -> str:
    x = explain(f, spec)
    sev = f.severity.value
    exposure = fmt_money(f.exposure_usd) if f.exposure_usd else "none calculated"
    return f"""<section class="finding" id="{number}">
<h3>{escape(f.headline)}</h3>
<p class="small"><span class="sev {sev}">{sev.capitalize()}</span> · {number} · {escape(spec.title)} ({f.rule_id}) · exposure {exposure}</p>
<h4>What happened</h4><p>{escape(x.what_happened)}</p>
<h4>Why it matters</h4><p>{escape(x.why_it_matters)}</p>
<h4>Impact</h4><p>{escape(x.impact)}</p>
<h4>What to do next</h4><p>{escape(x.recommended_action)}</p>
{_evidence_table(p, f)}
</section>"""


def render_html(p: Prepared, out: RunOutput) -> str:
    specs = {s.id: s for s in all_rules()}
    numbered = _numbered(out)
    r = out.rollup
    rows = "".join(
        f'<tr><td class="key"><a href="#{n}">{n}</a></td><td class="key sev {f.severity.value}">{f.severity.value.capitalize()}</td>'
        f'<td>{escape(f.headline)}</td><td class="num">{fmt_money(f.exposure_usd) if f.exposure_usd else "none"}</td></tr>'
        for n, f in numbered
    )
    summary = (
        f'<div class="scroll"><table><thead><tr><th>No.</th><th>Severity</th><th>Finding</th><th class="num">Exposure</th></tr></thead>'
        f"<tbody>{rows}</tbody></table></div>"
        if numbered
        else "<p>The checks that ran found no differences above their thresholds. See below for checks that could not run.</p>"
    )
    checks = []
    for res in out.rule_results:
        s = specs[res.rule_id]
        notes = [res.not_evaluated_reason or ""] + ([m.note for m in res.metrics if m.note and m.result != Result.NOT_APPLICABLE] if res.result != Result.NOT_EVALUATED else [])
        checks.append(
            f"<tr><td class=\"key\">{s.id}</td><td>{escape(s.title)}<br><span class=\"muted\">{escape(DOMAIN_NAMES.get(s.domain, s.domain))}</span></td>"
            f"<td class=\"key\">{res.result.value}</td><td>{escape(' '.join(dict.fromkeys(n for n in notes if n)))}</td></tr>"
        )
    caveats = "".join(f"<li>{escape(c)}</li>" for c in p.caveats) or "<li>None.</li>"
    sources = "".join(
        f"<tr><td>{escape(o.file)}</td><td class=\"num\">{o.rows or ''}</td><td>{escape(o.data_as_of or 'not given')}</td><td><code>{o.sha256}</code></td></tr>"
        for o in p.origins.values()
    )
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{escape(p.customer)} labor and cost findings, {p.period}</title><style>{CSS}</style></head><body><main>
<h1>Labor and cost findings</h1>
<p class="muted">{escape(p.customer)} · {p.period} · run {escape(out.run_id)}</p>
<p class="note">{REVIEW_NOTE}</p>
<p>{INTRO}</p>
<div class="totals"><div><b>{escape(r.label)}</b>{r.high} high, {r.medium} medium, {r.low} low</div>
<div><b>{fmt_money(out.total_exposure_usd)}</b>total exposure</div>
<div><b>{r.coverage_evaluated} of {r.coverage_applicable}</b>checks could run</div></div>
<p class="small muted">{EXPOSURE_NOTE}</p>
<h2>Summary</h2>{summary}
<h2>Findings</h2>{''.join(_finding_html(p, n, f, specs[f.rule_id]) for n, f in numbered) or '<p>None.</p>'}
<h2>What was checked</h2><p>"Not evaluated" means the check could not run on the files provided. It is not a pass.</p>
<div class="scroll"><table><thead><tr><th>Check</th><th>Covers</th><th>Result</th><th>Notes</th></tr></thead><tbody>{''.join(checks)}</tbody></table></div>
<h2>Limits of this data</h2><p>{SCOPE_NOTE}</p><ul>{caveats}</ul>
<h2>Files used</h2><div class="scroll"><table><thead><tr><th>File</th><th class="num">Rows used</th><th>Data as of</th><th>SHA-256</th></tr></thead><tbody>{sources}</tbody></table></div>
<footer class="small muted">{DISCLAIMER}</footer>
</main></body></html>
"""


def write_reports(p: Prepared, out: RunOutput, folder: Path) -> None:
    folder.mkdir(parents=True, mode=0o700)
    (folder / "report.html").write_text(render_html(p, out), encoding="utf-8")
    specs = {s.id: s for s in all_rules()}
    numbered = _numbered(out)
    with open(folder / "findings.csv", "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["No.", "Severity", "Rule", "Finding", "Exposure USD", "Employees", "Contracts", "Authorities", "Next step"])
        for n, x in numbered:
            w.writerow([_csv_safe(c) for c in (
                n, x.severity.value, x.rule_id, x.headline, x.exposure_usd, "; ".join(x.employees), "; ".join(x.contracts),
                "; ".join(x.authorities), explain(x, specs[x.rule_id]).recommended_action)])
    with open(folder / "evidence.csv", "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["Finding", "Type", "Record", "File", "Row", "File SHA-256", "Detail"])
        for n, x in numbered:
            for e in x.evidence:
                file, row, sha = _origin(p, e.source_file, e.row)
                w.writerow([_csv_safe(c) for c in (n, e.kind, e.ref_id, file, "" if row is None else row, sha, _detail(e.detail))])
    record = {
        "manifest": out.manifest,
        "original_files": {k: vars(o) for k, o in p.origins.items()},
        "withheld": p.withheld,
        "caveats": p.caveats,
    }
    (folder / "run.json").write_text(json.dumps(jsonable(record), indent=1), encoding="utf-8")
