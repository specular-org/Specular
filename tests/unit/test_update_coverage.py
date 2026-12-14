"""Tests for specular.update_coverage; the last one runs TLC when the TLA+ tools are installed."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from specular import output_contract
from specular import update_coverage as uc

UPDATE = r"""---- MODULE Update ----
EXTENDS MC

Framed(a) == a /\ UNCHANGED faultVars

\* comment between definitions
GroupA ==
    \/ \E n\in Server,id\in RequestId:
          MCInvokeV2(n,id)
    \/ \E n\in Server,t\in Timeouts:MCCampaign(n,t) \/ MCTick(n,t)

GroupB ==
    \E n\in Server:Framed(Original!Ready(n)) \/ Framed(Original!Advance(n))

GroupC ==
    \/ \E m\in DOMAIN wire,t\in Timeouts:
         /\ m.type="MsgSnap"
         /\ Framed(Original!Receive(m,t))

AffectedActions ==
    \/ GroupA
    \/ GroupB
    \/ GroupC
====
"""


def test_affected_actions_expand_named_groups_and_split_quantified_disjunctions(tmp_path: Path) -> None:
    update = tmp_path / "Update.tla"
    update.write_text(UPDATE)
    probes = uc.affected_probes(update)
    assert [(p.index, p.group, p.label) for p in probes] == [
        (1, "GroupA", "MCInvokeV2"),
        (2, "GroupA", "MCCampaign"),
        (3, "GroupA", "MCTick"),
        (4, "GroupB", "Ready"),
        (5, "GroupB", "Advance"),
        (6, "GroupC", "Receive (some message types)"),
    ]
    assert probes[1].formula == r"\E n\in Server,t\in Timeouts:MCCampaign(n,t)"
    assert probes[5].formula.splitlines()[1].strip() == '/\\ m.type="MsgSnap"'


def test_split_quantified_keeps_conjunctions_and_brackets_whole() -> None:
    assert uc.split_quantified(r"\E n\in S:A(n) /\ B(n) \/ C(n)") == [r"\E n\in S:A(n) /\ B(n) \/ C(n)"]
    assert uc.split_quantified(r"\E n\in S:F(A(n) \/ B(n))") == [r"\E n\in S:F(A(n) \/ B(n))"]
    assert uc.split_quantified(r"\E n\in S:x<=n \/ C(n)") == [r"\E n\in S:x<=n", r"\E n\in S:C(n)"]


def test_missing_affected_actions_is_an_error(tmp_path: Path) -> None:
    update = tmp_path / "Update.tla"
    update.write_text("---- MODULE Update ----\nOther == TRUE\n====\n")
    with pytest.raises(SystemExit, match="has no AffectedActions definition"):
        uc.affected_probes(update)


def test_split_config_drops_checks_comments_and_deadlock_but_keeps_constraints() -> None:
    checks, body = uc.split_config(
        "SPECIFICATION Spec\n"
        'CONSTANTS\n    WorkloadKinds = {"V2"}\n'
        "INVARIANTS\n    Safety\n\\* INVARIANT Commented\n    Other\n"
        "(* PROPERTY Hidden *)\n"
        "PROPERTY Progress\n"
        "CONSTRAINT StateConstraint\n"
        "CHECK_DEADLOCK TRUE\n"
    )
    assert checks == {"Safety": "invariant", "Other": "invariant", "Progress": "property"}
    assert body.split() == [
        "SPECIFICATION",
        "Spec",
        "CONSTANTS",
        "WorkloadKinds",
        "=",
        '{"V2"}',
        "CONSTRAINT",
        "StateConstraint",
    ]


SUITE = {
    "base.tla": "---- MODULE base ----\nEXTENDS Naturals\nVARIABLES x, y\nInit == x = 0 /\\ y = 0\n"
    "Next == x' = x + 1 /\\ y' = y\n====\n",
    "MC.tla": "---- MODULE MC ----\nEXTENDS base, TLC\n\\* VARIABLE hidden\nVARIABLE\n    steps\n"
    "MCInit == Init /\\ steps = 0\nMCNext == Next /\\ steps' = steps + 1\nMCSpec == MCInit /\\ [][MCNext]_<<x, y, steps>>\n====\n",
    "Update.tla": "---- MODULE Update ----\nEXTENDS MC\nAffectedActions == MCNext\nUpdateSpec == MCSpec\n====\n",
    "Trace.tla": "---- MODULE Trace ----\nEXTENDS MC\nTraceInit == MCInit\nTraceNext == MCNext\n====\n",
}


def write_suite(spec: Path, configs: dict[str, str]) -> None:
    spec.mkdir(exist_ok=True)
    for name, text in {**SUITE, **configs}.items():
        (spec / name).write_text(text)


def test_checking_configs_are_chosen_by_the_variables_their_behavior_covers(tmp_path: Path) -> None:
    write_suite(
        tmp_path,
        {
            "MC.cfg": "INIT MCInit\nNEXT MCNext\nINVARIANT TypeOK\n",
            "hunt.cfg": "\\* SPECIFICATION Hidden\nSPECIFICATION\n    MCSpec\n",
            "focused.cfg": "SPECIFICATION UpdateSpec\n",
            "base.cfg": "INIT Init\nNEXT Next\n",
            "Trace.cfg": "INIT TraceInit\nNEXT TraceNext\n",
            "mixed.cfg": "INIT Init\nNEXT MCNext\n",
            "constants-only.cfg": "CONSTANT N = 3\n",
        },
    )
    assert uc.checking_configs(tmp_path) == ["MC.cfg", "focused.cfg", "hunt.cfg"]


def test_variables_declared_in_update_itself_are_required(tmp_path: Path) -> None:
    write_suite(tmp_path, {"MC.cfg": "INIT MCInit\nNEXT MCNext\n"})
    (tmp_path / "Update.tla").write_text(
        "---- MODULE Update ----\nEXTENDS MC\nVARIABLE monitor\nAffectedActions == MCNext\n"
        "UpdateInit == MCInit /\\ monitor = 0\nUpdateNext == MCNext /\\ monitor' = 1\n====\n"
    )
    (tmp_path / "Update_full.cfg").write_text("INIT UpdateInit\nNEXT UpdateNext\n")
    assert uc.checking_configs(tmp_path) == ["Update_full.cfg"]


def test_analyse_reports_checks_never_run_with_a_reached_action() -> None:
    probes = [uc.Probe(1, "G", "New", "A"), uc.Probe(2, "G", "Old", "B"), uc.Probe(3, "G", "Never", "C")]
    configs = [
        uc.Config("MC.cfg", {"Inv": "invariant", "Safety": "invariant"}, taken=[2], status="budget used"),
        uc.Config("Update_full.cfg", {"Safety": "invariant"}, taken=[1, 2], status="budget used"),
        uc.Config("Broken.cfg", {"Inv": "invariant"}, taken=[1, 2], status="error: parse"),
    ]
    result = uc.analyse(probes, configs)
    assert result == {
        "unreached": [3],
        "never_enabled": [3],
        "gaps": [{"check": "Inv", "kind": "invariant", "configs": ["MC.cfg"], "missing": [1], "possible": []}],
        "properties": [],
        "liveness": [],
        "errors": [{"config": "Broken.cfg", "status": "error: parse"}],
        "ignored": [],
    }
    ignored = uc.analyse(probes, configs, ignore=r"^Inv$")
    assert (ignored["gaps"], ignored["ignored"]) == ([], ["Inv"])


def test_enabled_but_untaken_actions_are_possible_and_groups_share_missing_actions() -> None:
    probes = [uc.Probe(1, "G", "New", "A"), uc.Probe(2, "G", "Old", "B")]
    configs = [
        uc.Config("MC.cfg", {"I1": "invariant", "I2": "invariant"}, taken=[2], enabled=[1, 2]),
        uc.Config("MC_hunt.cfg", {"I3": "invariant"}, taken=[2], enabled=[2]),
        uc.Config("Update_full.cfg", {}, taken=[1, 2], enabled=[1, 2]),
    ]
    result = uc.analyse(probes, configs)
    assert [(g["check"], g["missing"], g["possible"]) for g in result["gaps"]] == [
        ("I1", [1], [1]),
        ("I2", [1], [1]),
        ("I3", [1], []),
    ]
    assert uc.gap_groups(result) == [
        {"missing": [(1, True)], "checks": ["I1", "I2"]},
        {"missing": [(1, False)], "checks": ["I3"]},
    ]
    text = uc.report("spec", probes, configs, result)
    assert "| 1 New (possible) | 2 | `I1`, `I2` |" in text
    assert "| 1 New (never possible) | 1 | `I3` |" in text
    assert "| `MC_hunt.cfg` | not run | - | None | . | x |" in text


PROPERTIES = r"""---- MODULE MC ----
Step(i) == leader' = i
\* A comment that mentions <> must not count.
ElectOnlyByVoter == [][\A i \in Server : Step(i) => i \in Voters]_vars
EmptyQueue == [](queue = <<>> => <<>> = queue)
Elected == \E i \in Server : leader = i
EventuallyElected == []<>Elected
RequestAnswered == \A r \in Requests : pending(r) ~> answered(r)
Wrapped == EventuallyElected
====
"""


def test_only_properties_that_use_eventually_or_leads_to_are_liveness(tmp_path: Path) -> None:
    (tmp_path / "MC.tla").write_text(PROPERTIES)
    definitions = uc.spec_definitions(tmp_path)
    kinds = uc.classify(
        {
            "ElectOnlyByVoter": "property",
            "EmptyQueue": "property",
            "EventuallyElected": "property",
            "RequestAnswered": "property",
            "Wrapped": "property",
            "Elected": "invariant",
        },
        definitions,
    )
    assert kinds == {
        "ElectOnlyByVoter": "property",
        "EmptyQueue": "property",
        "EventuallyElected": "liveness",
        "RequestAnswered": "liveness",
        "Wrapped": "liveness",
        "Elected": "invariant",
    }


def test_report_warns_when_no_config_checks_liveness() -> None:
    probes = [uc.Probe(1, "G", "New", "A")]
    safety = [uc.Config("MC.cfg", {"ElectOnlyByVoter": "property"}, taken=[1], status="budget used")]
    result = uc.analyse(probes, safety)
    assert (result["properties"], result["liveness"]) == (["ElectOnlyByVoter"], [])
    assert "No config checks a liveness property" in uc.report("spec", probes, safety, result)
    live = [uc.Config("MC.cfg", {"EventuallyElected": "liveness"}, taken=[1], status="budget used")]
    result = uc.analyse(probes, live)
    assert (result["properties"], result["liveness"]) == (["EventuallyElected"], ["EventuallyElected"])
    assert "No config checks a liveness property" not in uc.report("spec", probes, live, result)


def test_comments_inside_a_definition_do_not_hide_its_disjuncts() -> None:
    body = "\n    \\* first family\n    \\/ \\E s \\in S : MCA(s)\n    \\* second family\n    \\/ \\E s \\in S : MCB(s)  \\* tail\n"
    assert uc.disjuncts(body) == [r"\E s \in S : MCA(s)", r"\E s \in S : MCB(s)"]


def test_labels_ignore_quantifier_bounds() -> None:
    assert uc.probe_label(r"\E s, t \in AliveNodes(Server) : MCSendConfig(s, t)") == "MCSendConfig"
    assert uc.probe_label("\\E n\\in Server,\n      t\\in Timeouts:Framed(Original!Restart(n,t))") == "Restart"


def test_main_stops_before_tlc_without_a_checking_config_or_tla_tools(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with pytest.raises(SystemExit, match="has no Update.tla"):
        uc.main([str(tmp_path / "missing")])
    write_suite(tmp_path, {"base.cfg": "INIT Init\nNEXT Next\n"})
    with pytest.raises(SystemExit, match="has no config whose behavior covers every variable of Update.tla"):
        uc.main([str(tmp_path)])

    def unavailable() -> tuple[str, list[Path]]:
        raise output_contract.SanyUnavailable("tla2tools.jar not found in /nowhere/lib")

    monkeypatch.setattr(uc, "sany_tools", unavailable)
    with pytest.raises(SystemExit, match="tla2tools.jar not found"):
        uc.main([str(tmp_path), "--config", "base.cfg"])


def _real_tools() -> tuple[str, list[Path]] | None:
    try:
        return output_contract.sany_tools()
    except output_contract.SanyUnavailable:
        return None


REAL_TOOLS = _real_tools()

COUNTER = {
    "base.tla": "---- MODULE base ----\nEXTENDS Naturals\nVARIABLE x\nInit == x = 0\n"
    "Inc == x < 3 /\\ x' = x + 1\nReset == x = 3 /\\ x' = 0\nSkip == x > 5 /\\ x' = 0\n====\n",
    "MC.tla": "---- MODULE MC ----\nEXTENDS base\nVARIABLE steps\nMCInit == Init /\\ steps = 0\n"
    "MCInc == Inc /\\ steps' = steps + 1\nMCReset == Reset /\\ steps' = steps + 1\n"
    "MCSkip == Skip /\\ steps' = steps + 1\nMCStay == x = 3 /\\ UNCHANGED x /\\ steps' = steps + 1\n"
    "MCNext == MCInc \\/ MCReset\nMCNoReset == MCInc \\/ MCStay\nStepLimit == steps < 20\n"
    "Small == x <= 3\nBound == x <= 3\n====\n",
    "Update.tla": "---- MODULE Update ----\nEXTENDS MC\nAffectedActions ==\n    \\/ MCReset\n    \\/ MCSkip\n====\n",
    "MC.cfg": "INIT MCInit\nNEXT MCNext\nINVARIANT Small\nCONSTRAINT StepLimit\n",
    "MC_noreset.cfg": "INIT MCInit\nNEXT MCNoReset\nINVARIANT Bound\nCONSTRAINT StepLimit\n",
    "base.cfg": "INIT Init\nNEXT Inc\n",
}


@pytest.mark.skipif(REAL_TOOLS is None, reason="no TLA+ tools in this environment")
def test_real_tlc_run_reports_a_check_never_run_while_an_affected_action_happens(tmp_path: Path) -> None:
    spec = tmp_path / "spec"
    spec.mkdir()
    for name, text in COUNTER.items():
        (spec / name).write_text(text)
    out = tmp_path / "out"
    args = [str(spec), "--out", str(out), "--seconds", "3", "--retry-seconds", "0", "--heap", "256m"]
    assert uc.main(args) == 0
    record = json.loads((out / "report.json").read_text())
    configs = {c["name"]: c for c in record["configs"]}
    assert sorted(configs) == ["MC.cfg", "MC_noreset.cfg"]
    assert all(not c["status"].startswith("error") for c in configs.values()), configs
    assert configs["MC.cfg"]["taken"] == [1]
    assert (configs["MC_noreset.cfg"]["taken"], configs["MC_noreset.cfg"]["enabled"]) == ([], [1])
    assert record["gaps"] == [
        {"check": "Bound", "kind": "invariant", "configs": ["MC_noreset.cfg"], "missing": [1], "possible": [1]}
    ]
    assert (record["unreached"], record["never_enabled"]) == ([2], [2])
    assert "| 1 MCReset (possible) | 1 | `Bound` |" in (out / "report.md").read_text()
