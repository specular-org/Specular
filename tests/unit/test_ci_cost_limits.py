"""The part of the cost limits that is left for a check."""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from specular import ci_cost_limits


@pytest.mark.parametrize(
    ("now", "week", "month", "year"),
    [
        ("2026-12-30T15:30", "2026-12-28", "2026-12-01", "2026-01-01"),
        ("2027-01-01T00:00", "2026-12-28", "2027-01-01", "2027-01-01"),
        ("2026-06-01T09:00", "2026-06-01", "2026-06-01", "2026-01-01"),  # A Monday
        ("2026-05-31T23:59", "2026-05-25", "2026-05-01", "2026-01-01"),  # A Sunday
    ],
)
def test_periods_start_with_the_calendar(now: str, week: str, month: str, year: str) -> None:
    starts = [ci_cost_limits.period_start(period, datetime.fromisoformat(now)) for period in ci_cost_limits.PERIODS]
    assert starts == [datetime.fromisoformat(day) for day in (week, month, year)]


def add_run(runs: Path, name: str, *turns: tuple[datetime | None, float | None]) -> Path:
    usage = {
        str(number): {"cost_usd": cost, **({"started": started.timestamp()} if started else {})}
        for number, (started, cost) in enumerate(turns)
    }
    (runs / name / "workflow").mkdir(parents=True)
    (runs / name / "workflow/run.json").write_text(json.dumps({"turns": [*usage], "usage": usage}))
    return runs / name


def test_spending_counts_each_turn_since_the_start_once(tmp_path: Path) -> None:
    since = datetime(2026, 12, 28)
    before, after = since - timedelta(seconds=1), since + timedelta(days=1)
    add_run(tmp_path, "a", (before, 1), (since, 2), (after, 4))
    add_run(tmp_path, "b", (after, 8), (after, None), (None, 16))
    (tmp_path / "latest").symlink_to(tmp_path / "b")
    (tmp_path / "agent-conversation").mkdir()
    assert ci_cost_limits.usage_since(tmp_path, since)["cost_usd"] == 14


def test_an_unreadable_run_is_reported(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    now = datetime.now()
    (add_run(tmp_path, "broken", (now, 1)) / "workflow/run.json").write_text("{")
    add_run(tmp_path, "good", (now, 2))
    assert ci_cost_limits.usage_since(tmp_path, now - timedelta(hours=1))["cost_usd"] == 2
    assert "Cost of broken not counted" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("limits", "new", "resumed"),
    [
        ({}, (None, None), (None, None)),
        ({"per_run": 5}, (5, None), (5, None)),
        ({"per_week": 10}, (3, "per_week"), (7, "per_week")),
        ({"per_run": 2, "per_week": 10}, (2, None), (2, None)),
        ({"per_run": 5, "per_week": 10}, (3, "per_week"), (5, None)),
        ({"per_week": 10, "per_month": 9, "per_year": 50}, (2, "per_month"), (6, "per_month")),
        ({"per_week": 7}, (0, "per_week"), (4, "per_week")),
        ({"per_week": 7.005}, (0, "per_week"), (4, "per_week")),
        ({"per_run": 1, "per_week": 6}, (0, "per_week"), (1, None)),
    ],
)
def test_a_check_may_cost_what_every_limit_leaves(
    tmp_path: Path,
    limits: dict[str, float],
    new: tuple[float | None, str | None],
    resumed: tuple[float | None, str | None],
) -> None:
    now = datetime.now()
    add_run(tmp_path, "other", (now, 3))
    run = add_run(tmp_path, "stopped", (now, 4))
    assert ci_cost_limits.allowed(limits, tmp_path) == new
    assert ci_cost_limits.allowed(limits, tmp_path, run) == resumed


def test_a_period_with_an_unmeasured_turn_is_incomplete(tmp_path: Path) -> None:
    now = datetime.now()
    run = add_run(tmp_path, "a", (now, 1), (now, 2))
    since = now - timedelta(hours=1)
    assert ci_cost_limits.usage_since(tmp_path, since) == {"complete": False, "cost_usd": 3}
    state = json.loads((run / "workflow/run.json").read_text())
    for turn in state["usage"].values():
        turn["complete"] = True
    (run / "workflow/run.json").write_text(json.dumps(state))
    assert ci_cost_limits.usage_since(tmp_path, since) == {"complete": True, "cost_usd": 3}
