"""Per-agent quota checks (quota.QUOTA_CHECKS) and the call sites that use them."""

from __future__ import annotations

import contextlib
import json
import os
import sys
import tempfile
import time
import unittest
from collections.abc import Iterator
from datetime import datetime, timezone
from pathlib import Path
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


def copilot_snapshot(remaining: float = 75.0, **overrides: object) -> dict[str, object]:
    """An account.getQuota snapshot, with placeholder values."""
    snapshot: dict[str, object] = {
        "isUnlimitedEntitlement": False,
        "entitlementRequests": 300,
        "remainingPercentage": remaining,
        "overageAllowedWithExhaustedQuota": False,
        "resetDate": "2000-01-01T00:00:00.000Z",  # when the snapshot was taken, not a reset
    }
    return {**snapshot, **overrides}


UNLIMITED = copilot_snapshot(100.0, isUnlimitedEntitlement=True, entitlementRequests=0)


def copilot_user(**reset_at: int) -> dict[str, object]:
    """The parts of the Copilot user response the check reads, and the login it must not keep."""
    return {
        "login": "someone",
        "quota_reset_date_utc": "2099-01-01T00:00:00.000Z",
        "quota_snapshots": {name: {"quota_reset_at": value} for name, value in reset_at.items()},
    }


def copilot_replies(user: object = None, **snapshots: object) -> dict[str, object]:
    """The CLI's replies for a login; *user* defaults to copilot_user()."""
    return {
        "connect": {"result": {"ok": True}},
        "account.getQuota": {"result": {"quotaSnapshots": {"chat": UNLIMITED, "completions": UNLIMITED, **snapshots}}},
        "account.getCurrentAuth": {"result": {"authInfo": {"copilotUser": copilot_user() if user is None else user}}},
    }


# A copilot CLI that answers the framed JSON-RPC requests from FAKE_COPILOT_REPLIES
# (method -> reply), records them in FAKE_COPILOT_LOG and starts a child that
# outlives it unless its process group is stopped, as the npm loader's runtime does.
FAKE_COPILOT = """\
import json, os, subprocess, sys, time
log = open(os.environ["FAKE_COPILOT_LOG"], "a")
child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
log.write(json.dumps({"argv": sys.argv[1:], "child": child.pid}) + "\\n"); log.flush()
replies = json.loads(os.environ["FAKE_COPILOT_REPLIES"])
stdin = sys.stdin.buffer
while True:
    header = stdin.readline()
    if not header:
        break
    length = int(header.split(b":")[1])
    stdin.readline()
    request = json.loads(stdin.read(length))
    log.write(json.dumps({"method": request["method"]}) + "\\n"); log.flush()
    reply = replies.get(request["method"], {"result": {}})
    if reply == "hang":
        time.sleep(60)
    body = json.dumps({"jsonrpc": "2.0", "id": request["id"], **reply}).encode()
    sys.stdout.buffer.write(b"Content-Length: %d\\r\\n\\r\\n" % len(body) + body)
    sys.stdout.buffer.flush()
log.write(json.dumps({"stdin": "closed"}) + "\\n"); log.flush()
"""


@contextlib.contextmanager
def fake_copilot(replies: dict[str, object]) -> Iterator[Path]:
    """Put the fake copilot first on PATH; yields its log."""
    with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ):
        script = Path(tmp) / "copilot"
        script.write_text(f"#!{sys.executable}\n{FAKE_COPILOT}")
        script.chmod(0o755)
        log = Path(tmp) / "log"
        log.touch()
        os.environ["PATH"] = f"{tmp}{os.pathsep}{os.environ.get('PATH', '')}"
        os.environ["FAKE_COPILOT_LOG"] = str(log)
        os.environ["FAKE_COPILOT_REPLIES"] = json.dumps(replies)
        for var in ("COPILOT_OFFLINE", "COPILOT_PROVIDER_BASE_URL"):
            os.environ.pop(var, None)
        yield log


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


class TestCopilotQuota(unittest.TestCase):
    query = quota.QuotaQuery(usage_script=Path("/nonexistent"))

    def windows(self, snapshots: object, resets: object = None) -> tuple[quota.QuotaWindow, ...] | None:
        if resets is None:
            resets = {"quota_reset_date_utc": "2099-01-01T00:00:00.000Z", "quota_reset_at": {}}
        return quota.copilot_windows(json.dumps({"quotaSnapshots": snapshots, "resets": resets}).encode())

    def test_a_limited_snapshot_is_a_window_of_the_used_share(self) -> None:
        self.assertEqual(
            self.windows({"premium_interactions": copilot_snapshot(98.3)}),
            (quota.QuotaWindow("copilot-premium_interactions", 1.7, None, "2099-01-01T00:00:00+00:00"),),
        )
        used_up = self.windows({"premium_interactions": copilot_snapshot(0, hasQuota=False)})
        self.assertEqual([window.used_percent for window in used_up or ()], [100.0])

    def test_a_snapshot_with_its_own_reset_time_resets_then(self) -> None:
        reset_at = 4_000_000_000
        resets = {"quota_reset_date_utc": "2099-01-01T00:00:00.000Z", "quota_reset_at": {"weekly": reset_at}}
        self.assertEqual(
            [window.resets_at for window in self.windows({"weekly": copilot_snapshot()}, resets) or ()],
            [datetime.fromtimestamp(reset_at, timezone.utc).isoformat()],
        )
        no_plan_reset: dict[str, object] = {"quota_reset_date_utc": None, "quota_reset_at": {}}
        self.assertEqual([w.resets_at for w in self.windows({"x": copilot_snapshot()}, no_plan_reset) or ()], [""])

    def test_snapshots_that_do_not_stop_the_cli_are_left_out(self) -> None:
        snapshots = {
            "chat": UNLIMITED,
            "completions": copilot_snapshot(0),  # editor code completions
            "premium_interactions": copilot_snapshot(0, overageAllowedWithExhaustedQuota=True),  # paid overage
            "other": None,
        }
        self.assertEqual(self.windows(snapshots), ())
        # A plan without premium requests reads as 0% remaining, yet none were used.
        not_included = copilot_snapshot(0, entitlementRequests=0, hasQuota=False)
        self.assertEqual(self.windows({"premium_interactions": not_included}), ())

    def test_bad_responses_are_parse_failures(self) -> None:
        cases: list[tuple[object, object]] = [
            ("not an object", None),
            (None, None),
            ({"premium_interactions": "many"}, None),
            ({"premium_interactions": copilot_snapshot("98")}, None),  # type: ignore[arg-type]
            ({"premium_interactions": copilot_snapshot(True)}, None),
            ({"premium_interactions": copilot_snapshot(101)}, None),
            (
                {"premium_interactions": copilot_snapshot()},
                {"quota_reset_date_utc": "next month", "quota_reset_at": {}},
            ),
            ({"x": copilot_snapshot()}, {"quota_reset_date_utc": None, "quota_reset_at": {"x": "soon"}}),
            ({"x": copilot_snapshot()}, {"quota_reset_at": {}}),
        ]
        for snapshots, resets in cases:
            with self.subTest(snapshots=snapshots, resets=resets):
                self.assertIsNone(self.windows(snapshots, resets))
        self.assertIsNone(quota.copilot_windows(b"not json"))

    def test_the_check_asks_the_cli_for_its_login(self) -> None:
        replies = copilot_replies(
            copilot_user(premium_interactions=4_000_000_000), premium_interactions=copilot_snapshot(98.3)
        )
        with fake_copilot(replies) as log:
            status = quota.copilot_quota(self.query)
            lines = [json.loads(line) for line in log.read_text().splitlines()]
        self.assertEqual(
            status,
            quota.QuotaStatus(
                windows=(
                    quota.QuotaWindow(
                        "copilot-premium_interactions",
                        1.7,
                        None,
                        datetime.fromtimestamp(4_000_000_000, timezone.utc).isoformat(),
                    ),
                ),
                raw=status.raw,
            ),
        )
        self.assertEqual(lines[0]["argv"], list(quota.COPILOT_QUOTA_COMMAND[1:]))
        self.assertEqual(
            [line["method"] for line in lines[1:] if "method" in line],
            ["connect", "account.getQuota", "account.getCurrentAuth"],
        )
        self.assertNotIn(b"someone", status.raw)  # the login is not kept
        for _ in range(50):  # SIGKILL is delivered asynchronously
            if not alive(lines[0]["child"]):
                break
            time.sleep(0.1)
        self.assertFalse(alive(lines[0]["child"]))  # the whole process group is stopped

    def test_the_cli_may_exit_before_its_process_group_is_killed(self) -> None:
        # A killed CLI leaves its in-use markers in Copilot's package cache.
        with fake_copilot(copilot_replies(premium_interactions=copilot_snapshot())) as log:
            self.assertEqual(quota.copilot_quota(self.query).error, "")
            self.assertEqual(json.loads(log.read_text().splitlines()[-1]), {"stdin": "closed"})

    def test_a_failed_query_leaves_the_usage_unknown(self) -> None:
        signed_in = copilot_replies(premium_interactions=copilot_snapshot())
        not_authenticated = {"error": {"code": -32603, "message": "Not authenticated. Please authenticate first."}}
        cases: list[tuple[dict[str, object], str]] = [
            (
                {**signed_in, "account.getCurrentAuth": {"result": {}}, "account.getQuota": not_authenticated},
                "unavailable",
            ),
            ({**signed_in, "account.getCurrentAuth": {"result": {"authInfo": {"copilotUser": None}}}}, "unavailable"),
            ({**signed_in, "account.getQuota": not_authenticated}, "fetch"),
            ({**signed_in, "account.getCurrentAuth": not_authenticated}, "fetch"),
            ({**signed_in, "account.getQuota": {"result": {"quotaSnapshots": None}}}, "parse"),
            (copilot_replies("not a user"), "parse"),
        ]
        for replies, error in cases:
            with self.subTest(replies=replies), fake_copilot(replies):
                self.assertEqual(quota.copilot_quota(self.query).error, error)

    def test_a_cli_that_does_not_answer_is_a_fetch_failure(self) -> None:
        with (
            fake_copilot({"account.getCurrentAuth": "hang"}) as log,
            mock.patch.object(quota, "COPILOT_QUOTA_TIMEOUT_SECONDS", 1.0),
            mock.patch.object(quota, "COPILOT_QUOTA_STOP_SECONDS", 0.5),
        ):
            self.assertEqual(quota.copilot_quota(self.query).error, "fetch")
            child = json.loads(log.read_text().splitlines()[0])["child"]
        for _ in range(50):
            if not alive(child):
                break
            time.sleep(0.1)
        self.assertFalse(alive(child))

    def test_a_missing_cli_leaves_the_usage_unknown(self) -> None:
        with tempfile.TemporaryDirectory() as empty, mock.patch.dict(os.environ, {"PATH": empty}):
            self.assertEqual(quota.copilot_quota(self.query).error, "unavailable")

    def test_a_run_on_another_model_provider_is_not_checked(self) -> None:
        replies = copilot_replies(premium_interactions=copilot_snapshot())
        for var, value in (("COPILOT_PROVIDER_BASE_URL", "http://localhost:11434/v1"), ("COPILOT_OFFLINE", "True")):
            with self.subTest(var=var), fake_copilot(replies) as log:
                os.environ[var] = value
                self.assertEqual(quota.copilot_quota(self.query).error, "unavailable")
                self.assertEqual(log.read_text(), "")  # the CLI is not started
        with fake_copilot(replies):
            os.environ["COPILOT_OFFLINE"] = "false"
            self.assertEqual(quota.copilot_quota(self.query).error, "")

    def test_the_check_runs_only_when_opted_in(self) -> None:
        with mock.patch.dict(os.environ):
            os.environ.pop("SPECULAR_COPILOT_QUOTA", None)
            self.assertIsNone(quota.check_for_agent("copilot-cli"))
            self.assertIn("SPECULAR_COPILOT_QUOTA", quota.no_check_reason("copilot-cli"))
            os.environ["SPECULAR_COPILOT_QUOTA"] = "1"
            self.assertIs(quota.check_for_agent("copilot-cli"), quota.copilot_quota)
        self.assertNotIn("copilot-cli", quota.MODEL_DEPENDENT_CHECKS)  # one quota for every model
