"""Run the deterministic engine over a prepared workspace. No rule, threshold or total is computed here."""

from __future__ import annotations

import dataclasses
from pathlib import Path

from concierge.prepare import Prepared
from engine.results import RunOutput
from engine.rules.base import RuleSpec, Tier, all_rules, not_evaluated
from engine.runner import execute_run


def specs_for(p: Prepared) -> list[RuleSpec]:
    """Every rule, with the withheld ones replaced by an evaluator that only says why they could not run.
    They stay in the coverage count, so a thin set of exports can never look like a clean result."""

    def withheld(spec: RuleSpec, reason: str) -> RuleSpec:
        return dataclasses.replace(spec, required_sources=(), evaluate=lambda view, params: not_evaluated(spec.id, reason))

    return [withheld(s, p.withheld[s.id]) if s.id in p.withheld else s for s in all_rules()]


def run(p: Prepared, run_id: str, executed_at: str) -> RunOutput:
    if p.problems:
        raise ValueError("the workspace still has problems; run check first")
    config = (Path(p.workspace) / "setup" / "rules.yaml").read_text(encoding="utf-8")
    return execute_run(p.work, config, p.period, Tier.CLOSE, run_id, executed_at, rules=specs_for(p))
