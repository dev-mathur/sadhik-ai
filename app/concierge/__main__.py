"""python -m concierge init|check|run <folder>   (run from app/)"""

from __future__ import annotations

import argparse
import csv
import shutil
import sys
from datetime import datetime, timezone
from pathlib import Path

from concierge.prepare import Prepared, inside_git_repo, prepare
from concierge.report import write_reports
from concierge.run import run
from engine.results import RunBlocked

TEMPLATE = Path(__file__).resolve().parent / "template"


def init(folder: Path) -> int:
    repo = inside_git_repo(folder)
    if repo is not None:
        print(f"{folder} is inside the git repository {repo}. Choose a folder outside it, so customer data cannot be committed.")
        return 1
    if folder.exists() and any(folder.iterdir()):
        print(f"{folder} already has files in it. Choose a new folder.")
        return 1
    folder.mkdir(parents=True, exist_ok=True)
    folder.chmod(0o700)
    (folder / "exports").mkdir()
    shutil.copytree(TEMPLATE, folder / "setup")
    print(f"Created {folder}\n  1. Put the customer's files in exports/\n  2. Fill in setup/setup.yaml, setup/contracts.yaml and setup/rules.yaml"
          f"\n  3. python -m concierge check {folder}")
    return 0


def _clear_drafts(folder: Path) -> list[str]:
    """Delete old to_confirm files, except those where someone has started filling in answers."""
    kept = []
    for path in sorted(folder.glob("*.csv")):
        with open(path, newline="", encoding="utf-8-sig") as f:
            rows = list(csv.reader(f))[1:]
        if any(cell.strip() for row in rows for cell in row[1:]):
            kept.append(path.name)
        else:
            path.unlink()
    return kept


def _show(p: Prepared) -> None:
    folder = p.workspace / "to_confirm"
    kept = _clear_drafts(folder)
    if p.to_confirm:
        folder.mkdir(mode=0o700, exist_ok=True)
        for name, rows in p.to_confirm.items():
            if name in kept:
                continue
            with open(TEMPLATE / name, newline="", encoding="utf-8") as f:
                header = next(csv.reader(f))
            with open(folder / name, "w", newline="", encoding="utf-8") as f:
                csv.writer(f).writerows([header, *rows])
    if kept:
        print(f"Left as they are, because you have typed answers in them: {', '.join(f'to_confirm/{n}' for n in kept)}")
    if p.problems:
        print(f"{len(p.problems)} thing(s) to fix before the checks can run:")
        for x in p.problems:
            print(f"  - {x.where}: {x.message}")
    if p.to_confirm:
        print(f"Values found in the exports that still need an answer are listed in {folder}/. "
              "Fill in the blanks and add the rows to the file of the same name in setup/.")
    if p.withheld:
        print("Checks that cannot run on these files:")
        for rule, why in sorted(p.withheld.items()):
            print(f"  - {rule}: {why}")
    if p.caveats:
        print("The report will say:")
        for c in p.caveats:
            print(f"  - {c}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m concierge", description="Run the checks on one customer's exports, on this computer only.")
    parser.add_argument("command", choices=("init", "check", "run"))
    parser.add_argument("folder", type=Path)
    args = parser.parse_args(argv)
    if args.command == "init":
        return init(args.folder)
    p = prepare(args.folder)
    _show(p)
    if p.problems:
        return 1
    if args.command == "check":
        print("Ready to run.")
        return 0
    now = datetime.now(timezone.utc)
    run_id = f"{p.period}-{now:%Y%m%dT%H%M%SZ}"
    try:
        out = run(p, run_id, now.strftime("%Y-%m-%dT%H:%M:%SZ"))
    except RunBlocked as exc:
        print(f"The run stopped: {exc.message}")
        return 1
    target = args.folder / "reports" / run_id
    write_reports(p, out, target)
    print(f"{out.rollup.label}. Exposure ${out.total_exposure_usd:,}. "
          f"{out.rollup.coverage_evaluated} of {out.rollup.coverage_applicable} checks ran.\nReport: {target / 'report.html'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
