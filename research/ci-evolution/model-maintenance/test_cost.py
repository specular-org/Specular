"""Offline checks for the time, tokens and cost of a run."""

import json
import os
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import cost

# Two requests of 200,000 tokens. Together they pass the size at which one request costs more.
LARGE = {"input_tokens": 200_000, "cached_input_tokens": 100_000, "output_tokens": 1000}
PRICES = {"input": 2.0, "cached": 0.2, "output": 10.0, "limit": 272_000}
SUCCESS = {"type": "result", "subtype": "success", "is_error": False}


def codex_tokens(count, tokens):
    return {key: count * tokens.get(key, 0) for key in (*cost.TOKENS, cost.CACHE_WRITES)}


def claude_model(usd, **extra):
    return {
        "inputTokens": 10,
        "outputTokens": 5,
        "cacheReadInputTokens": 100,
        "cacheCreationInputTokens": 20,
        "webSearchRequests": 0,
        "costUSD": usd,
        **extra,
    }


class Fixture(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.log = self.root / "turn.jsonl"
        table = {"as_of": "2026-12-01", "models": {"known": PRICES}}
        for patcher in (
            patch.dict(os.environ, CODEX_HOME=str(self.root / "codex"), HOME=str(self.root)),
            patch("specular.adapters.utils.pricing.load_prices", return_value=table),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.started = time.time()

    def write(self, *events):
        self.log.write_text("".join(json.dumps(event) + "\n" for event in events))

    def rollout(self, session, totals, root="main", model="known", age=0, requests=()):
        """The session file of Codex: one running total per request, and in new versions one record too."""
        when = datetime.fromtimestamp(time.time() - age, timezone.utc)
        stamp = when.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
        path = self.root / f"codex/sessions/2026/12/26/rollout-{session}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        records = [] if path.exists() else [("session_meta", {"id": session, "session_id": root})]
        records.append(("turn_context", {"model": model}))
        records += [("token_usage_record", {"model": name, "usage": usage}) for name, usage in requests]
        records += [("event_msg", {"type": "token_count", "info": {"total_token_usage": total}}) for total in totals]
        with path.open("a") as stream:
            for kind, payload in records:
                print(json.dumps({"timestamp": stamp, "type": kind, "payload": payload}), file=stream)

    def codex(self, reported=None, model=None, session=None):
        done = [{"type": "turn.completed", "usage": {"reasoning_output_tokens": 0, **reported}}] if reported else []
        self.write({"type": "thread.started", "thread_id": "main"}, *done)
        return cost.codex_usage(self.log, model, session, self.started)

    def claude(self, result=None, session=None, saved=None, resume="model", **usage):
        for path in self.root.glob("*.json"):
            path.unlink()
        self.adapter(self.root, result, resume, **usage)
        return cost.claude_usage(self.root, {"agent": "claude-code"}, "01-model", session, saved)

    def adapter(self, folder, result=None, resume="model", turn="01-model", **usage):
        (folder / f"{resume}.resume.json").write_text('{"session_id": "main"}')
        (folder / f"{turn}.raw.json").write_text(json.dumps(result) if result else "{}\n{}\n")
        usage = usage or {"error": "parse_failed", "session_id": "main"}
        (folder / f"{turn}.usage.json").write_text(json.dumps(usage))

    def totals(self):
        return cost.claude_totals({}, "main")

    def saved(self, *costs, config=".claude"):
        path = self.root / config / "projects/work/main.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        fields = ("APIDuration", "APIDurationWithoutRetries", "ToolDuration", "LinesAdded", "LinesRemoved", "Duration")
        with path.open("a") as stream:
            for usd in costs:
                record = {"type": "cost-state", "sessionId": "main", "totalCostUSD": usd, "startTime": 1}
                record |= {f"total{field}": 0 for field in fields} | {"modelUsage": {"m": claude_model(usd)}}
                print(json.dumps(record), file=stream)


class CostTest(Fixture):
    def test_codex_prices_each_request(self):
        self.rollout("main", [codex_tokens(1, LARGE), codex_tokens(1, LARGE), codex_tokens(2, LARGE)])
        usage = self.codex(codex_tokens(2, LARGE))
        self.assertAlmostEqual(usage.pop("cost_usd"), 2 * (0.2 + 0.02 + 0.01))
        self.assertEqual(
            usage,
            {"input_tokens": 400_000, "cached_input_tokens": 200_000, "output_tokens": 2000, "complete": True},
        )

    def test_codex_counts_only_the_new_part_of_a_resumed_session(self):
        self.rollout("main", [codex_tokens(1, LARGE)], age=60)
        self.rollout("main", [codex_tokens(2, LARGE)])
        usage = self.codex(codex_tokens(2, LARGE), session="main")
        self.assertEqual((usage["input_tokens"], usage["complete"]), (200_000, True))
        self.assertAlmostEqual(usage["cost_usd"], 0.23)

    def test_codex_counts_requests_that_compact_the_context(self):
        known = ("known", LARGE)
        self.rollout("main", [codex_tokens(1, LARGE)], age=60, requests=[known, known])
        self.rollout("main", [codex_tokens(2, LARGE)], requests=[known, known])
        self.rollout("child", [codex_tokens(1, LARGE)], requests=[known, known, known])
        usage = self.codex(codex_tokens(2, LARGE), session="main")
        self.assertEqual((usage["input_tokens"], usage["complete"]), (1_000_000, True))
        self.assertAlmostEqual(usage["cost_usd"], 5 * 0.23)

    def test_codex_prices_a_request_by_its_own_model(self):
        self.rollout("main", [codex_tokens(2, LARGE)], requests=[("known", LARGE), ("new", LARGE)])
        usage = self.codex(codex_tokens(2, LARGE))
        self.assertEqual((round(usage["cost_usd"], 6), usage["complete"]), (0.23, False))

    def test_codex_killed_before_it_saved_a_total(self):
        self.rollout("main", [], requests=[("known", LARGE)])
        usage = self.codex()
        self.assertEqual((round(usage["cost_usd"], 6), usage["complete"]), (0.23, False))

    def test_codex_adds_its_subagents_but_no_other_session(self):
        self.rollout("main", [codex_tokens(1, LARGE)])
        self.rollout("child", [codex_tokens(1, LARGE)])
        self.rollout("other", [codex_tokens(1, LARGE)], root="other")
        usage = self.codex(codex_tokens(1, LARGE))
        self.assertEqual((usage["input_tokens"], usage["complete"]), (400_000, True))

    def test_codex_prices_cache_writes(self):
        tokens = {"input_tokens": 100_000, "cached_input_tokens": 0, "output_tokens": 0}
        tokens[cost.CACHE_WRITES] = 40_000
        self.rollout("main", [tokens])
        self.assertAlmostEqual(self.codex(tokens)["cost_usd"], (60_000 * 2 + 40_000 * 2.5) / 1e6)

    def test_codex_keeps_the_cost_of_a_killed_turn(self):
        self.rollout("main", [codex_tokens(1, LARGE)])
        with (self.root / "codex/sessions/2026/12/26/rollout-main.jsonl").open("a") as stream:
            stream.write('{"timestamp": "20')
        usage = self.codex()
        self.assertEqual(usage["complete"], False)
        self.assertAlmostEqual(usage["cost_usd"], 0.23)

    def test_codex_marks_what_it_cannot_price(self):
        self.rollout("main", [codex_tokens(1, LARGE)], model="new")
        usage = self.codex(codex_tokens(1, LARGE))
        self.assertEqual((usage["cost_usd"], usage["complete"]), (None, False))
        self.rollout("child", [codex_tokens(1, {**LARGE, "input_tokens": 300_000})])
        self.rollout("priced", [codex_tokens(1, LARGE)])
        usage = self.codex(codex_tokens(1, LARGE))
        self.assertAlmostEqual(usage["cost_usd"], 0.23)
        self.assertFalse(usage["complete"])

    def test_codex_distrusts_a_session_file_that_disagrees(self):
        self.rollout("main", [codex_tokens(1, LARGE)])
        self.assertFalse(self.codex(codex_tokens(2, LARGE))["complete"])

    def test_codex_without_a_session_file(self):
        usage = self.codex(codex_tokens(1, LARGE), model="known")
        self.assertEqual((round(usage["cost_usd"], 6), usage["complete"]), (0.23, False))
        self.assertEqual(self.codex(codex_tokens(1, LARGE))["cost_usd"], None)
        self.assertEqual(self.codex(codex_tokens(2, LARGE), model="known", session="main"), {})
        self.assertEqual(self.codex(), {})

    def test_codex_continues_a_session_that_it_compressed(self):
        self.rollout("main", [codex_tokens(1, LARGE)])
        path = self.root / "codex/sessions/2026/12/26/rollout-main.jsonl"
        path.rename(f"{path}.zst")
        self.assertTrue(cost.session_saved({"agent": "codex"}, "main"))
        self.assertFalse(cost.session_saved({"agent": "codex"}, "other"))

    def test_claude_takes_the_usage_of_the_adapter(self):
        usage = self.claude(SUCCESS, total_cost_usd=0.5, model_usage={"m": claude_model(0.5, costBasis="list")})
        self.assertEqual(
            usage,
            {
                "input_tokens": 130,
                "cached_input_tokens": 100,
                "output_tokens": 5,
                "cost_usd": 0.5,
                "complete": True,
            },
        )

    def test_claude_marks_what_is_uncertain(self):
        known = {"total_cost_usd": 0.5, "model_usage": {"m": claude_model(0.5)}}
        guessed = {"total_cost_usd": 0.5, "model_usage": {"m": claude_model(0.5, costBasis="unknown")}}
        for result, usage, usd in (
            (SUCCESS, guessed, 0.5),
            ({**SUCCESS, "is_error": True}, known, 0.5),
            ({**SUCCESS, "subtype": "error_during_execution"}, known, 0.5),
            (SUCCESS, {"total_cost_usd": None, "model_usage": {}}, None),
        ):
            with self.subTest(result=result, usage=usage):
                usage = self.claude(result, **usage)
                self.assertEqual((usage["cost_usd"], usage["complete"]), (usd, False))

    def test_claude_recovers_the_cost_of_a_stopped_turn(self):
        self.assertEqual(self.claude(), {})
        self.saved(0.5)
        usage = self.claude()
        self.assertEqual((usage["cost_usd"], usage["input_tokens"], usage["complete"]), (0.5, 130, False))

    def test_claude_recovers_only_the_new_part_of_a_resumed_session(self):
        self.saved(0.5)
        saved = self.totals()
        self.assertEqual(self.claude(session="main", saved=saved), {})
        self.saved(0.75)
        self.assertEqual(self.claude(session="main", saved=saved)["cost_usd"], 0.25)
        self.assertEqual(self.claude(session="main"), {})
        usage = cost.claude_usage(self.root, {}, "03-actions", "main", saved)
        self.assertEqual((usage["cost_usd"], usage["complete"]), (0.25, False))

    def test_claude_without_any_file_of_the_adapter(self):
        self.saved(0.5)
        self.assertEqual(cost.claude_usage(self.root, {}, "01-model", None, None), {})

    def test_claude_reads_the_configuration_of_the_run(self):
        self.saved(0.5, config=".wf")
        self.assertIsNone(self.totals())
        self.assertEqual(cost.claude_totals({"claude_alias": "wf"}, "main")["total_cost_usd"], 0.5)

    def test_total(self):
        full, part = {"cost_usd": 1.5, "complete": True}, {"cost_usd": 0.25, "complete": False}
        unknown = {"cost_usd": None, "complete": False}
        for usage, expected, text in (
            ([full, full], {"usd": 3.0, "complete": True}, "Cost: $3.00"),
            ([full, part], {"usd": 1.75, "complete": False}, "Cost: $1.75 (incomplete)"),
            ([full, None], {"usd": 1.5, "complete": False}, "Cost: $1.50 (incomplete)"),
            ([unknown], {"usd": None, "complete": False}, "Cost: unknown"),
        ):
            state = {"turns": [str(i) for i in range(len(usage))]}
            state["usage"] = {str(i): entry for i, entry in enumerate(usage) if entry}
            self.assertEqual(cost.total(state), expected)
            self.assertEqual(cost.describe(expected), text)


if __name__ == "__main__":
    unittest.main()
