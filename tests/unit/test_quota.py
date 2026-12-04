"""Per-agent quota checks (quota.QUOTA_CHECKS) and the call sites that use them."""

from __future__ import annotations

import contextlib
import json
import os
import subprocess
import tempfile
import time
import unittest
from collections.abc import Iterator
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from unittest import mock

from specular import phaselib, quota
from specular import pipelinelib as pl
from specular import schedulerlib as sl

AGENT = "agent-under-test"  # registered with a fake check where a test needs one
UNCHECKED = "agent-without-check"  # never registered
SHORT, LONG = "50", "90"


def window(used: float, *, minutes: int | None = 60, resets_in: float | None = None) -> quota.QuotaWindow:
    resets_at = "" if resets_in is None else datetime.fromtimestamp(time.time() + resets_in, timezone.utc).isoformat()
    return quota.QuotaWindow("w", used, minutes, resets_at)


def fake_check(*statuses: quota.QuotaStatus) -> mock.Mock:
    return mock.Mock(side_effect=list(statuses)) if statuses else mock.Mock(return_value=quota.QuotaStatus())


def wait(agent: str, sleeps: list[float], logs: list[str], **kwargs: object) -> None:
    quota.wait_for_quota(
        usage_script="/nonexistent/usage.sh",
        q5=SHORT,
        q7=LONG,
        max_waits="3",
        claude_alias="claude",
        sleep_fn=sleeps.append,
        log_fn=logs.append,
        agent=agent,
        **kwargs,  # type: ignore[arg-type]
    )


class Sched(sl.Scheduler):
    """A scheduler that records its log and the tasks it starts, and never sleeps."""

    def __init__(self, log_dir: str, *task_flags: str) -> None:
        super().__init__()
        self.log_dir = log_dir
        self.task_flags = list(task_flags)
        self.task_targets = [f"t{i}|g|l|r" for i in range(len(task_flags))]
        self.lines: list[str] = []
        self.started: list[int] = []

    def log(self, msg: str) -> None:
        self.lines.append(msg)

    def _sleep(self, secs: int) -> None:
        pass

    def run_task(self, idx: int) -> None:
        self.started.append(idx)


class TestOverWindows(unittest.TestCase):
    def test_threshold_follows_the_window_length(self) -> None:
        used = (float(SHORT) + float(LONG)) / 2  # over the short threshold only
        limit = quota.SHORT_WINDOW_MAX_MINUTES
        status = quota.QuotaStatus(
            windows=(window(used, minutes=limit), window(used, minutes=limit + 1), window(used, minutes=None))
        )
        self.assertEqual(quota.over_windows(status, SHORT, LONG), [(status.windows[0], SHORT)])


class TestWaitForQuota(unittest.TestCase):
    def test_a_registered_agent_is_gated_by_its_own_check(self) -> None:
        over = window(float(SHORT) + 1)
        check = fake_check(quota.QuotaStatus(windows=(over,)), quota.QuotaStatus(windows=(window(0),)))
        sleeps: list[float] = []
        logs: list[str] = []
        with mock.patch.dict(quota.QUOTA_CHECKS, {AGENT: check}):
            wait(AGENT, sleeps, logs, model="model-under-test")
        self.assertEqual(check.call_count, 2)
        self.assertEqual(check.call_args.args[0].model, "model-under-test")
        self.assertEqual(len(sleeps), 1)
        self.assertIn(quota.describe(over, SHORT), logs[0])

    def test_a_reset_past_the_wait_limit_is_reported_not_waited_for(self) -> None:
        over = window(float(SHORT) + 1, resets_in=quota.MAX_QUOTA_WAIT_SECONDS + 3600)
        sleeps: list[float] = []
        logs: list[str] = []
        with (
            mock.patch.dict(quota.QUOTA_CHECKS, {AGENT: fake_check(quota.QuotaStatus(windows=(over,)))}),
            self.assertRaises(SystemExit),
        ):
            wait(AGENT, sleeps, logs)
        self.assertEqual(sleeps, [])
        self.assertIn(f"{AGENT} is over quota: {quota.describe(over, SHORT)}", logs[0])

    def test_a_check_that_raises_leaves_the_usage_unknown(self) -> None:
        sleeps: list[float] = []
        logs: list[str] = []
        with mock.patch.dict(quota.QUOTA_CHECKS, {AGENT: mock.Mock(side_effect=RuntimeError)}):
            wait(AGENT, sleeps, logs)
        self.assertEqual((sleeps, logs), ([], ["WARN: usage fetch failed, proceeding"]))

    def test_an_agent_without_a_check_waits_only_after_a_rate_limit(self) -> None:
        sleeps: list[float] = []
        logs: list[str] = []
        wait(UNCHECKED, sleeps, logs)
        self.assertEqual((sleeps, logs), ([], []))
        wait(UNCHECKED, sleeps, logs, reactive=True)
        self.assertEqual(sleeps, [quota.RATE_LIMIT_FALLBACK_SECONDS])
        self.assertIn(quota.no_check_reason(UNCHECKED), logs[0])


class TestThresholdAliases(unittest.TestCase):
    def test_thresholds_can_be_named_by_window_length(self) -> None:
        s = sl.Scheduler()
        self.assertIsNone(s.parse_args(["--threshold-short", SHORT, "--threshold-long", LONG]))
        self.assertEqual((s.threshold, s.threshold_7day), (SHORT, LONG))

        env = {"QUOTA_5H": "1", "QUOTA_7D": "2", "QUOTA_SHORT": SHORT, "QUOTA_LONG": LONG}
        with mock.patch.dict(os.environ, env):
            p = pl.Pipeline()
        self.assertEqual((p.quota_5h, p.quota_7d), (SHORT, LONG))


class TestCallSites(unittest.TestCase):
    def test_pipeline_phase_gate_uses_the_phase_agents_check(self) -> None:
        p = pl.Pipeline()
        self.assertIsNone(p.parse_args(["--agent=codex", "t|g|l|r"]))
        agent = p._agent_selection("analyze").agent
        with mock.patch.object(p, "wait_for_quota") as waited:
            with mock.patch.dict(quota.QUOTA_CHECKS, clear=True):
                p.wait_for_phase_quota("analyze")
            waited.assert_not_called()
            with mock.patch.dict(quota.QUOTA_CHECKS, {agent: fake_check()}):
                p.wait_for_phase_quota("analyze")
        self.assertEqual(waited.call_args.kwargs["agent"], agent)

    def test_rate_limit_wait_uses_a_registered_agents_check(self) -> None:
        phase = phaselib.Phase()
        phase._rate_limit_agent = AGENT
        with (
            mock.patch.dict(quota.QUOTA_CHECKS, {AGENT: fake_check()}),
            mock.patch.object(quota, "wait_for_quota") as waited,
            mock.patch("specular.phaselib.time.sleep") as sleep,
        ):
            phase._wait_for_rate_limit()
        self.assertEqual(waited.call_args.kwargs["agent"], AGENT)
        self.assertTrue(waited.call_args.kwargs["reactive"])
        sleep.assert_not_called()

    def test_scheduler_checks_and_reports_every_agent_a_task_runs(self) -> None:
        over = window(float(LONG) + 1, minutes=None, resets_in=3600)
        checks = {AGENT: fake_check(quota.QuotaStatus(windows=(over,))), "other-agent": fake_check()}
        with tempfile.TemporaryDirectory() as tmp:
            s = sl.Scheduler()
            s.log_dir = tmp
            s.log = lambda msg: None  # type: ignore[method-assign]
            s.threshold, s.threshold_7day = SHORT, LONG
            s.task_flags = [f"--agent={AGENT}"]
            with mock.patch.dict(quota.QUOTA_CHECKS, checks):
                self.assertEqual(s.quota_agents(0), [AGENT])
                self.assertFalse(s.check_usage(list(checks)))
            self.assertEqual((Path(tmp) / ".reset_at").read_text(), over.resets_at)
        self.assertEqual(s.over_report, f"{AGENT} {quota.describe(over, LONG)}")
        for check in checks.values():
            check.assert_called_once()

    def test_scheduler_proceeds_when_a_check_raises(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            s = Sched(tmp)
            with mock.patch.dict(quota.QUOTA_CHECKS, {AGENT: mock.Mock(side_effect=RuntimeError)}):
                self.assertTrue(s.check_usage([AGENT]))
        self.assertEqual(s.lines, [f"WARN: usage fetch failed for {AGENT}"])

    def test_scheduler_asks_a_check_once_unless_it_depends_on_the_model(self) -> None:
        models = {AGENT: {"model-a", "model-b"}}
        check = fake_check()
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(quota.QUOTA_CHECKS, {AGENT: check}):
            s = Sched(tmp)
            self.assertTrue(s.check_usage([AGENT], models))
            self.assertEqual([call.args[0].model for call in check.call_args_list], [None])
            check.reset_mock()
            with mock.patch.object(quota, "MODEL_DEPENDENT_CHECKS", {AGENT}):
                self.assertTrue(s.check_usage([AGENT], models))
            self.assertEqual([call.args[0].model for call in check.call_args_list], ["model-a", "model-b"])

    def test_scheduler_gives_a_model_dependent_check_the_models_of_each_task(self) -> None:
        check = fake_check()
        profiles = {
            "a": {"agent": AGENT, "model": "model-a"},
            "b": {"agent": AGENT, "model": "model-b"},
            "c": {"agent": AGENT},
        }
        routing = {
            "version": 1,
            "default_profile": "a",
            "profiles": profiles,
            "phases": {"analyze": "b", "confirm": "c"},
        }
        with (
            tempfile.TemporaryDirectory() as tmp,
            mock.patch.dict(os.environ, {"SPECULAR_MODEL": "model-from-env"}),
            mock.patch.dict(quota.QUOTA_CHECKS, {AGENT: check}, clear=True),
            mock.patch.object(quota, "MODEL_DEPENDENT_CHECKS", {AGENT}),
        ):
            config = Path(tmp) / "agents.json"
            config.write_text(json.dumps(routing))
            s = Sched(tmp, f"--agent={AGENT} --model=model-a", f"--agent={AGENT}", f"--agent-config={config}")
            s.main_loop()
        self.assertEqual(sorted(s.started), [0, 1, 2])
        self.assertEqual(
            [call.args[0].model for call in check.call_args_list],
            ["model-a", "model-from-env", "model-a", "model-b", "model-from-env"],
        )


def cursor_body(**overrides: object) -> dict[str, object]:
    start = 1_000_000_000_000  # milliseconds
    body: dict[str, object] = {
        "billingCycleStart": str(start),
        "billingCycleEnd": str(start + 30 * 24 * 60 * 60 * 1000),
        "planUsage": {"autoPercentUsed": 10.0, "apiPercentUsed": 20.0},
        "autoBucketModels": ["default", "model-in-auto-pool"],
    }
    return {**body, **overrides}


@contextlib.contextmanager
def cursor_home() -> Iterator[Path]:
    """A home directory, with no other Cursor account named in the environment."""
    with (
        tempfile.TemporaryDirectory() as home,
        mock.patch.object(Path, "home", return_value=Path(home)),
        mock.patch.dict(os.environ),
    ):
        for var in ("CURSOR_API_KEY", "CURSOR_CONFIG_DIR"):
            os.environ.pop(var, None)
        yield Path(home)


def cursor_login(home: Path) -> None:
    auth = home / ".config" / "cursor" / "auth.json"
    auth.parent.mkdir(parents=True)
    auth.write_text(json.dumps({"accessToken": "token"}))


class TestCursorQuota(unittest.TestCase):
    def pool(self, model: str | None, cursor_model: str = "") -> str:
        with mock.patch.dict(os.environ, {"CURSOR_MODEL": cursor_model}):
            windows = quota.cursor_windows(json.dumps(cursor_body()).encode(), model)
        assert windows is not None and len(windows) == 1
        return windows[0].name

    def test_the_model_picks_the_pool(self) -> None:
        self.assertEqual(self.pool("model-in-auto-pool"), "cursor-auto")
        self.assertEqual(self.pool("auto"), "cursor-auto")  # the CLI's name for "default"
        self.assertEqual(self.pool(None), "cursor-auto")  # no model: the CLI default
        self.assertEqual(self.pool("named-model"), "cursor-api")
        self.assertEqual(self.pool(None, cursor_model="named-model"), "cursor-api")

    def test_the_billing_cycle_is_the_window(self) -> None:
        body = cursor_body()
        windows = quota.cursor_windows(json.dumps(body).encode(), "named-model")
        assert windows is not None
        start, end = int(str(body["billingCycleStart"])), int(str(body["billingCycleEnd"]))
        self.assertEqual(windows[0].used_percent, body["planUsage"]["apiPercentUsed"])  # type: ignore[index]
        self.assertEqual(windows[0].window_minutes, (end - start) // 60_000)
        self.assertEqual(datetime.fromisoformat(windows[0].resets_at).timestamp(), end / 1000)

    def test_bad_responses_are_parse_failures(self) -> None:
        bodies = [b"not json", cursor_body(planUsage=None), cursor_body(planUsage={"autoPercentUsed": None})]
        for body in bodies:
            with self.subTest(body=body):
                raw = body if isinstance(body, bytes) else json.dumps(body).encode()
                self.assertIsNone(quota.cursor_windows(raw, "model-in-auto-pool"))

    def test_the_cli_login_is_sent_only_to_cursor(self) -> None:
        query = quota.QuotaQuery(usage_script=Path("/nonexistent"))
        with cursor_home() as home:
            self.assertEqual(quota.cursor_quota(query).error, "unavailable")  # not logged in

            cursor_login(home)
            response = mock.MagicMock()
            response.__enter__.return_value.read.return_value = json.dumps(cursor_body()).encode()
            with mock.patch("urllib.request.urlopen", return_value=response) as urlopen:
                self.assertEqual(quota.cursor_quota(query).error, "")
            request = urlopen.call_args.args[0]
            self.assertEqual(
                (request.full_url, request.get_header("Authorization")), (quota.CURSOR_USAGE_URL, "Bearer token")
            )
            self.assertNotIn("Authorization", request.headers)  # not repeated to the target of a redirect

            with mock.patch("urllib.request.urlopen", side_effect=OSError):
                self.assertEqual(quota.cursor_quota(query).error, "fetch")

    def test_a_run_that_may_use_another_account_is_not_checked(self) -> None:
        query = quota.QuotaQuery(usage_script=Path("/nonexistent"))
        for var in ("CURSOR_API_KEY", "CURSOR_CONFIG_DIR"):
            with self.subTest(var=var), cursor_home() as home, mock.patch("urllib.request.urlopen") as urlopen:
                cursor_login(home)
                os.environ[var] = "set"
                self.assertEqual(quota.cursor_quota(query).error, "unavailable")
                urlopen.assert_not_called()

    def test_the_check_runs_only_when_opted_in(self) -> None:
        with mock.patch.dict(os.environ):
            os.environ.pop("SPECULAR_CURSOR_QUOTA", None)
            self.assertIsNone(quota.check_for_agent("cursor-cli"))
            self.assertIn("SPECULAR_CURSOR_QUOTA", quota.no_check_reason("cursor-cli"))
            os.environ["SPECULAR_CURSOR_QUOTA"] = "1"
            self.assertIs(quota.check_for_agent("cursor-cli"), quota.cursor_quota)


def agy_bucket(remaining: object = 0.25, **overrides: object) -> dict[str, object]:
    bucket: dict[str, object] = {
        "id": "bucket-weekly",
        "name": "Weekly Limit Remaining",
        "window": "weekly",
        "remaining_fraction": remaining,
        "reset_time": "2099-01-01T00:00:00Z",
    }
    return {**bucket, **overrides}


def agy_group(models: str, *buckets: dict[str, object]) -> dict[str, object]:
    return {"name": "Group", "description": f"Models within this group: {models}", "buckets": list(buckets)}


def agy_body(*groups: dict[str, object]) -> bytes:
    """The shape of `agy -p /usage --output-format json`, with placeholder names."""
    if not groups:
        groups = (agy_group("Model One", agy_bucket()),)
    data = {"description": "Within each group, models share a weekly limit.", "groups": list(groups)}
    payload = {"conversation_id": "", "status": "SUCCESS", "num_turns": 0, "command": {"name": "usage", "data": data}}
    return json.dumps(payload).encode()


@contextlib.contextmanager
def no_agy_model() -> Iterator[None]:
    with mock.patch.dict(os.environ):
        os.environ.pop("AGY_MODEL", None)
        yield


class TestAgyQuota(unittest.TestCase):
    def windows(self, body: bytes, model: str | None = None) -> tuple[quota.QuotaWindow, ...] | None:
        with no_agy_model():
            return quota.agy_windows(body, model)

    def test_a_bucket_is_a_window_of_the_used_share(self) -> None:
        windows = self.windows(agy_body())
        self.assertEqual(
            windows, (quota.QuotaWindow("agy-bucket-weekly", 75.0, 7 * 24 * 60, "2099-01-01T00:00:00+00:00"),)
        )

    def test_a_reset_time_with_any_fraction_is_waited_for(self) -> None:
        # Python 3.10 parses only 3 or 6 fractional digits; a reset it could
        # not parse was waited for as 60s and the run stopped after the waits.
        resets = datetime.fromtimestamp(time.time() + 3600, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
        for fraction, normalized in ((".123456789", ".123456"), (".5", ".500000"), ("", "")):
            with self.subTest(fraction=fraction):
                body = agy_body(agy_group("Model One", agy_bucket(0.01, reset_time=f"{resets}{fraction}Z")))
                windows = self.windows(body)
                assert windows is not None
                self.assertEqual(windows[0].resets_at, f"{resets}{normalized}+00:00")
                sleeps: list[float] = []
                with (
                    no_agy_model(),
                    mock.patch("specular.quota.subprocess.run", self.completed(0, body)),
                    self.assertRaises(SystemExit),
                ):
                    wait("agy", sleeps, [], model="model-one")
                self.assertTrue(all(3500 < seconds <= 3600 + 120 for seconds in sleeps), sleeps)

    def test_a_used_up_bucket_is_fully_used(self) -> None:
        # agy keeps remaining_fraction as a pointer, so a used-up bucket reports 0.
        windows = self.windows(agy_body(agy_group("Model One", agy_bucket(0))))
        assert windows is not None
        self.assertEqual(windows[0].used_percent, 100.0)

    def test_another_window_counts_as_long(self) -> None:
        windows = self.windows(agy_body(agy_group("Model One", agy_bucket(window="monthly"))))
        assert windows is not None
        self.assertIsNone(windows[0].window_minutes)
        self.assertEqual(quota.over_windows(quota.QuotaStatus(windows=windows), "50", "90"), [])

    def test_the_model_picks_the_group(self) -> None:
        body = agy_body(
            agy_group("Model One", agy_bucket(0.9, id="one")),
            agy_group("Model Two 4.5, Other Model", agy_bucket(0.1, id="two")),
        )
        cases = {
            "model-one-high": ["agy-one"],
            "model-two-4-5": ["agy-two"],
            "other-model-low": ["agy-two"],
            "model-one-x": ["agy-one"],
            "model-onex": [],  # a slug that only shares a prefix
            "unknown-model": [],
            None: [],  # agy's default model: no group is known to apply
        }
        for model, names in cases.items():
            with self.subTest(model=model):
                windows = self.windows(body, model)
                assert windows is not None
                self.assertEqual([window.name for window in windows], names)
        with mock.patch.dict(os.environ, {"AGY_MODEL": "other-model"}):
            self.assertEqual([window.name for window in quota.agy_windows(body, None) or ()], ["agy-two"])

    def test_the_most_specific_group_wins(self) -> None:
        # Only the run's own group counts, so a used-up group whose name is a
        # prefix of the model's does not hold the run back.
        body = agy_body(
            agy_group("Model One, Model Two", agy_bucket(0, id="one")),
            agy_group("Model One Pro", agy_bucket(0.9, id="pro")),
        )
        cases = {"model-one-pro": ["agy-pro"], "model-one-pro-high": ["agy-pro"], "model-one-high": ["agy-one"]}
        for model, names in cases.items():
            with self.subTest(model=model):
                self.assertEqual([window.name for window in self.windows(body, model) or ()], names)

    def test_a_single_group_applies_to_every_model(self) -> None:
        for model in (None, "model-one-high", "unknown-model"):
            with self.subTest(model=model):
                self.assertEqual(len(self.windows(agy_body(), model) or ()), 1)

    def test_bad_payloads_are_parse_failures(self) -> None:
        good = json.loads(agy_body())
        not_usage = {**good, "command": {**good["command"], "name": "credits"}}
        bodies = [
            b"not json",
            json.dumps(not_usage).encode(),
            json.dumps({**good, "command": {"name": "usage", "data": {"groups": None}}}).encode(),
            agy_body({"description": "Models within this group: Model One", "buckets": ["bucket"]}),
            agy_body(agy_group("Model One", {"id": "b", "window": "weekly"})),  # no remaining_fraction
            agy_body(agy_group("Model One", agy_bucket(None))),
            agy_body(agy_group("Model One", agy_bucket(True))),
            agy_body(agy_group("Model One", agy_bucket(1.5))),
            agy_body(agy_group("Model One", agy_bucket(reset_time=12))),
            agy_body(agy_group("Model One", agy_bucket(reset_time="next week"))),
        ]
        for body in bodies:
            with self.subTest(body=body):
                self.assertIsNone(self.windows(body, "model-one"))

    def run_check(self, **result: Any) -> quota.QuotaStatus:
        query = quota.QuotaQuery(usage_script=Path("/nonexistent"), model="model-one")
        with no_agy_model(), mock.patch("specular.quota.subprocess.run", **result) as run:
            status = quota.agy_quota(query)
        self.assertEqual(run.call_args.args[0], quota.AGY_USAGE_COMMAND)
        self.assertIs(run.call_args.kwargs["stdin"], subprocess.DEVNULL)
        self.assertEqual(run.call_args.kwargs["timeout"], quota.AGY_USAGE_TIMEOUT_SECONDS)
        return status

    def completed(self, returncode: int, stdout: bytes) -> mock.Mock:
        return mock.Mock(return_value=subprocess.CompletedProcess([], returncode, stdout, b""))

    def test_the_check_reads_the_usage_command(self) -> None:
        status = self.run_check(new=self.completed(0, agy_body()))
        self.assertEqual((status.error, [window.name for window in status.windows]), ("", ["agy-bucket-weekly"]))
        self.assertEqual(status.raw, agy_body())

    def test_a_failed_usage_command_leaves_the_usage_unknown(self) -> None:
        two_groups = agy_body(agy_group("Model Two", agy_bucket()), agy_group("Model Three", agy_bucket()))
        cases: list[tuple[dict[str, Any], str]] = [
            ({"new": self.completed(0, b"not json")}, "parse"),
            ({"new": self.completed(0, two_groups)}, "unavailable"),  # no group lists the model
            ({"new": self.completed(2, b"")}, "unavailable"),  # signed in with an API key
            ({"new": self.completed(1, b"")}, "fetch"),
            ({"side_effect": FileNotFoundError}, "unavailable"),  # agy not installed
            ({"side_effect": subprocess.TimeoutExpired("agy", 1)}, "fetch"),
            ({"side_effect": PermissionError}, "fetch"),
        ]
        for result, error in cases:
            with self.subTest(error=error, result=result):
                self.assertEqual(self.run_check(**result).error, error)

    def test_the_check_runs_agy_without_input(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, no_agy_model():
            bindir = Path(tmp)
            fake = bindir / "agy"
            fake.write_text(
                "#!/usr/bin/env bash\n"
                'printf "%s\\n" "$@" > "$AGY_ARGS"\n'
                'cat > "$AGY_STDIN"\n'
                f"printf '%s' '{agy_body().decode()}'\n"
            )
            fake.chmod(0o755)
            env = {
                "PATH": f"{bindir}{os.pathsep}{os.environ.get('PATH', '')}",
                "AGY_ARGS": str(bindir / "args"),
                "AGY_STDIN": str(bindir / "stdin"),
            }
            with mock.patch.dict(os.environ, env):
                status = quota.agy_quota(quota.QuotaQuery(usage_script=Path("/nonexistent")))
            self.assertEqual(status.error, "")
            self.assertEqual((bindir / "args").read_text().split("\n")[:-1], list(quota.AGY_USAGE_COMMAND[1:]))
            self.assertEqual((bindir / "stdin").read_text(), "")

    def test_agy_is_checked_without_opting_in(self) -> None:
        with mock.patch.dict(os.environ):
            for var in quota.OPT_IN_CHECKS.values():
                os.environ.pop(var, None)
            self.assertIs(quota.check_for_agent("agy"), quota.agy_quota)
        self.assertNotIn("agy", quota.NO_QUOTA_CHECK)
        self.assertIn("agy", quota.MODEL_DEPENDENT_CHECKS)

    def test_an_over_quota_agy_waits_for_the_reset(self) -> None:
        resets_at = datetime.fromtimestamp(time.time() + 3600, timezone.utc).isoformat()
        over = agy_body(agy_group("Model One", agy_bucket(0.01, reset_time=resets_at)))
        for reactive in (False, True):  # before a phase, and after a rate limit
            with self.subTest(reactive=reactive):
                sleeps: list[float] = []
                logs: list[str] = []
                with (
                    no_agy_model(),
                    mock.patch("specular.quota.subprocess.run", self.completed(0, over)),
                    self.assertRaises(SystemExit),  # still over after the allowed waits
                ):
                    wait("agy", sleeps, logs, model="model-one", reactive=reactive)
                self.assertEqual(len(sleeps), 3)
                self.assertTrue(all(3600 < seconds <= 3600 + 120 for seconds in sleeps), sleeps)
                self.assertIn(f"agy-bucket-weekly=99.0% (limit {LONG}%)", logs[0])
