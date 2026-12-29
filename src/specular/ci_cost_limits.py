"""What a check may cost under the limits in .specular/ci.yml."""

from __future__ import annotations

import math
import sys
from collections.abc import Mapping
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from specular import update_workflow
from specular.ci_store import CIError

PERIODS = ("per_week", "per_month", "per_year")
MINIMUM = 0.01  # USD, as in the update workflow


def period_start(period: str, now: datetime) -> datetime:
    day = now.replace(hour=0, minute=0, second=0, microsecond=0)
    if period == "per_week":
        return day - timedelta(days=day.weekday())
    return day.replace(day=1) if period == "per_month" else day.replace(month=1, day=1)


def usage_since(runs: Path, since: datetime) -> dict[str, Any]:
    """What the turns that started since then cost, in all update workflow runs of a CI directory."""
    found = []
    for run in runs.iterdir():
        if run.is_symlink():  # runs/latest
            continue
        try:
            turns = update_workflow.turns(update_workflow.load(run / "workflow"))
        except (OSError, ValueError, CIError) as error:
            print(f"Cost of {run.name} not counted: {error}", file=sys.stderr)
            continue
        found += [turn for turn in turns if turn.get("started", 0) >= since.timestamp()]
    return {
        "complete": all(turn.get("complete") for turn in found),
        "cost_usd": math.fsum(turn.get("cost_usd") or 0 for turn in found),
    }


def allowed(limits: Mapping[str, float], runs: Path, run: Path | None = None) -> tuple[float | None, str | None]:
    """The total that a new or resumed run may cost, and the period that sets it, if it is not per_run."""
    total, reason = limits.get("per_run"), None
    usage = update_workflow.usage(run / "workflow") if run is not None else None
    cost = (usage or {}).get("cost_usd") or 0
    now = datetime.now()
    for period in PERIODS:
        if period in limits:
            left = limits[period] - usage_since(runs, period_start(period, now))["cost_usd"]
            most = cost + (left if left >= MINIMUM else 0)
            if total is None or most < total:
                total, reason = most, period
    return total, reason
