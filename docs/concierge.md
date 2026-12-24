# Running the checks on a customer's own exports

`python -m concierge` is the manual review from the build plan: one customer, one month, run by a person on their own
computer. It uses the same engine as the demo. Nothing is uploaded and no model is called.

Customer data must live outside any git repository. The commands refuse to work inside one.

## Steps

Run these from `app/`, after the one-time setup in [how-to-run.md](how-to-run.md).

1. **Create a folder for the customer.**
   `.venv/bin/python -m concierge init ~/sadhik-customers/acme-2026-08`
2. **Put their files in `exports/`** exactly as received (`.csv` or `.xlsx`).
3. **Describe the files in `setup/setup.yaml`.** For each file, say which of their columns holds which value. The template
   explains every option: title rows, US dates, subtotal rows, debit and credit columns, pay frequency.
4. **Check.** `.venv/bin/python -m concierge check ~/sadhik-customers/acme-2026-08`
   It lists what to fix, with file and row numbers, and which checks cannot run. Values that need an answer, such as
   new charge codes, are written to `to_confirm/`. Fill in the blanks and add the rows to the same file in `setup/`.
5. **Run.** `.venv/bin/python -m concierge run ~/sadhik-customers/acme-2026-08`
   Open `reports/<run>/report.html` and print it to PDF. `findings.csv` and `evidence.csv` hold the full detail.
   `run.json` records file hashes, rule versions and thresholds.

## What to ask the customer for

| Need | Used for | Without it |
|---|---|---|
| Timesheet detail, ideally with entry ID, labor category, and date and time of entry | Everything | Required |
| Timesheet audit log with reasons | L-06 | L-06 not evaluated |
| Payroll register with hours and gross pay | L-02, L-03 | Not evaluated |
| General ledger detail for the month | L-03, L-11, C-01, C-03 | Not evaluated |
| Employee roster with job titles, and exempt status if they have it | L-01, DQ-01, and unpaid overtime in L-02 | Not evaluated. Without exempt status, unpaid overtime may show as a pay gap |
| Contracts: dates, labor categories and rates (`contracts.yaml`) | L-01, L-09 | Required for every contract charged |
| Loaded hourly rate per employee (`loaded_rates.csv`) | Dollar exposure | Must be accepted explicitly, and the report says so |
| Provisional billing rates and ceilings (`rates.csv`) | L-11, C-03 | Not evaluated |
| Incurred cost submission dates, and any written extension (`ics_submissions.csv`) | C-02 | Not evaluated |

Ask them to leave out Social Security numbers, bank details, birth dates and home addresses. Such columns are never
read, but the original file still holds them.

`accounts.csv` needs a person's judgment for each ledger account: labor or not, direct or indirect, which pool, and
whether the cost is allowable. A blank allowability is reported as unclassified, never assumed allowable.

## Limits

- **First month:** L-08 needs three earlier months of history, so it is not evaluated on a first run. L-05 falls back to
  comparing teams with the company as a whole.
- **Weekly and biweekly payroll:** L-02 compares only pay periods wholly inside the month. L-03 is not evaluated unless
  the pay periods line up with the month, because the difference would mostly be accruals.
- **Payroll exports with one row per earnings code** need to be pivoted to one hours column each first.
- **Contract type and applicability:** apart from L-01, the rules do not decide which regulations apply to a contract.
  Confirm that before relying on a citation, especially for newer DoD awards to nontraditional contractors.
- **All rules are still unreviewed** by a government contract accounting expert. The report says so on page one.
