"""Replay a complete TLC error trace with the diagram module's TLA+ ALIAS.

Run from the model directory. Use --full with a PADSynth diagram config to
also collect the state space. Use --from-trace to continue a saved replay.
"""

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from collections import defaultdict
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.dont_write_bytecode = True
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parents[1] / "src"))
from overlay_trace import EDGE, LABEL, NODE, read_trace, trace_edges  # noqa: E402

from specular.diagram_trace import ModelValue, assignments, parse_states, search_mode, select  # noqa: E402


def model_values(value):
    if isinstance(value, ModelValue):
        yield str(value)
    elif isinstance(value, dict):
        for key, item in value.items():
            yield from model_values(key)
            yield from model_values(item)
    elif isinstance(value, (list, tuple, frozenset)):
        for item in value:
            yield from model_values(item)


def without_comments(text):
    return re.sub(r"\\\*[^\n]*", "", re.sub(r"\(\*.*?\*\)", " ", text, flags=re.S))


def model_sources(work):
    """Follow local EXTENDS/INSTANCE references, excluding unrelated diagram modules."""
    pending = ["MC"]
    seen = set()
    while pending:
        name = pending.pop()
        path = work / (name + ".tla")
        if name in seen or not path.is_file():
            continue
        seen.add(name)
        source = without_comments(path.read_text())
        yield source
        for decl in re.findall(r"\bEXTENDS\s+(\w+(?:\s*,\s*\w+)*)", source):
            pending.extend(re.findall(r"\w+", decl))
        pending.extend(re.findall(r"\bINSTANCE\s+(\w+)", source))


def strict_spec(trace, cfg, sources):
    """Bind recorded values and let TLC evaluate the mapping's behavior references."""
    states = parse_states(trace)
    names = sorted(states[0])
    declarations = {"VARIABLE": set(), "CONSTANT": set()}
    reserved = set()
    for text in sources:
        reserved.update(re.findall(r"\b\w+", text))
        for kind, decl in re.findall(r"\b(VARIABLE|CONSTANT)S?\s+(\w+(?:\s*,\s*\w+)*)", without_comments(text)):
            declarations[kind].update(re.findall(r"\w+", decl))
    variables = declarations["VARIABLE"]
    if variables != set(names):
        raise ValueError(f"Trace and model variables differ: {sorted(variables ^ set(names))}")

    config = without_comments(cfg)
    directives = re.findall(r"(?m)^[ \t]*(SPECIFICATION|INIT|NEXT)\s+\w+", config)
    if directives == ["SPECIFICATION"]:
        cfg = re.sub(r"(?m)^[ \t]*SPECIFICATION\s+\w+", "SPECIFICATION PADSpec", cfg)
    elif sorted(directives) == ["INIT", "NEXT"]:
        cfg = re.sub(r"(?m)^[ \t]*INIT\s+\w+", "INIT PADStart", cfg)
        cfg = re.sub(r"(?m)^[ \t]*NEXT\s+\w+", "NEXT PADAdvance", cfg)
    else:
        raise ValueError("Expected SPECIFICATION or INIT and NEXT")

    # A model value can be assigned in the config but not declared in MC.
    # The replay literal needs both, without duplicating either.
    values = set(model_values(states))
    extra = sorted(values - declarations["CONSTANT"])
    constants = "CONSTANTS " + ", ".join(extra) + "\n" if extra else ""
    assigned = set(re.findall(r"\b(\w+)\s*=\s*\1\b", config))
    missing = sorted(values - assigned)
    if missing:
        cfg += "\nCONSTANTS\n" + "\n".join(f"    {x} = {x}" for x in missing) + "\n"

    # Avoid SANY's expensive field-name clash checks on long traces.
    reserved.update(values)
    prefix = "PAD_f_"
    while any(prefix + v in reserved for v in names):
        prefix += "_"
    records = ["[" + ",\n".join(f"{prefix}{v} |-> {raw}" for v, raw in row.items()) + "]" for row in assignments(trace)]
    literal = ",\n".join(records)
    start = "\n".join(f"    /\\ {v} = PADRecorded[1].{prefix}{v}" for v in names)
    advance = "\n".join(f"    /\\ {v}' = PADRecorded[PADIndex'].{prefix}{v}" for v in names)
    guard = "PADIndex < Len(PADRecorded)"
    target = "PADIndex + 1"
    if trace.back is not None and trace.headers[-1] != "<Stuttering>":
        guard = "TRUE"
        target = f"IF PADIndex = Len(PADRecorded) THEN {trace.back} ELSE PADIndex + 1"
    body = (
        constants
        + rf"""
VARIABLE PADIndex
PADRecorded == <<
{literal}
>>
PADStart ==
    /\ PADIndex = 1
{start}
    /\ PADView!PD_Init
PADAdvance ==
    /\ {guard}
    /\ PADIndex' = {target}
{advance}
    /\ PADView!PD_Next
PADSpec == PADStart /\ [][PADAdvance]_<<PADView!PD_Vars, PADIndex>> /\ PADView!PD_Fair
"""
    )
    return body, cfg


def wrapper(module, alias, bad):
    # Keep the original MC module first, including its model value declarations.
    head = f"""---- MODULE PADReplay ----
EXTENDS MC
LOCAL INSTANCE Naturals
LOCAL INSTANCE Sequences
PADView == INSTANCE {module}
"""
    if not bad:
        return head + f"PADShow == PADView!{alias}\n"
    return (
        head
        + f"""PADShow ==
    LET a == PADView!{alias}
    IN [alpha |-> a.alpha, dest |-> a.dest, edgeLabels |-> a.edgeLabels, padBad |-> PADView!{bad}]
"""
    )


def record(trace, aliases, marks):
    groups, edges, steps = defaultdict(list), {}, []
    n = len(aliases)
    if len(trace.headers) != n - 1 + int(trace.back is not None):
        raise ValueError("TLC state count does not match trace headers")
    for i, (src, dst, labels) in enumerate(aliases, 1):
        groups[src].append(i)
        if i == n and not trace.back:
            break
        j = i + 1 if i < n else trace.back
        if dst != aliases[j - 1][0] or (not labels and src != dst):
            raise ValueError(f"Invalid projected step S{i} -> S{j}")
        if "?" in labels:
            raise ValueError(f"Unmapped visible edge S{i} -> S{j}: {src!r} -> {dst!r}")
        loop = trace.back is not None and i >= trace.back
        steps.append(
            dict(source=i, target=j, src=src, dst=dst, labels=sorted(labels), header=trace.headers[i - 1], in_loop=loop)
        )
        for label in sorted(labels):
            edge = edges.setdefault(
                (src, label, dst),
                {
                    "from": src,
                    "to": dst,
                    "label": label,
                    "visits": [],
                    "loop": False,
                },
            )
            edge["loop"] |= loop
            edge["visits"].append([i, j])
    nodes = [
        dict(
            name=name,
            states=ids,
            init=ids[0] == 1,
            bad=any(marks[i - 1] for i in ids) if marks[0] is not None else None,
            loop=bool(trace.back and ids[-1] >= trace.back),
        )
        for name, ids in groups.items()
    ]
    return dict(
        property=trace.prop,
        state_count=n,
        loop=trace.back,
        output_line=trace.line,
        nodes=nodes,
        edges=list(edges.values()),
        steps=steps,
    )


def graph(lines):
    nodes, edges = [], []
    for line in lines:
        if m := EDGE.match(line):
            src, dst, attrs = m.groups()
            edges.append({"from": src, "to": dst, "label": LABEL.search(attrs)[1]})
        elif m := NODE.match(line):
            nodes.append(dict(name=m[1], init="peripheries=2" in line, bad="color=red" in line))
    if not nodes:
        raise ValueError("No recorded full graph")
    return dict(nodes=nodes, edges=edges)


def validate_overlay(data, aliases, back):
    unknown = {s for s, _, _ in aliases} - {n["name"] for n in data["nodes"]}
    missing = {k for k, _ in trace_edges(aliases, back, {})} - {(e["from"], e["label"], e["to"]) for e in data["edges"]}
    if missing or unknown:
        raise ValueError(f"Trace absent from full graph: {sorted(unknown)}, {sorted(missing)}")


def projection(log, original=None):
    """Keep incoming headers from the source log, outgoing labels from TLC."""
    result = select(log)
    if original and (result.prop, result.deadlock, result.back, len(result.headers)) != (
        original.prop,
        original.deadlock,
        original.back,
        len(original.headers),
    ):
        raise ValueError("Replay changed the violation, trace length or loop target")
    aliases, back = read_trace(result.body, "alpha")
    if back != result.back or any(dst is None or labels is None for _, dst, labels in aliases):
        raise ValueError("Expected SynthAlias or SynthAliasV with alpha, dest and edgeLabels")
    flags = re.findall(r"(?m)^/\\ padBad = (TRUE|FALSE)[ \t]*$", result.body)
    if flags and len(flags) != len(aliases):
        raise ValueError("Inconsistent bad-state predicate")
    marks = [v == "TRUE" for v in flags] if flags else [None] * len(aliases)
    return record(original or result, aliases, marks), aliases


# End the BFS cooperatively. TLC runs POSTCONDITION on this path, whereas
# killing the JVM loses the per-worker sets accumulated by PADSynth.
LIMIT_MARK = "PAD exploration time limit"
COVERAGE = "Routes seen only (time limit) - exploration incomplete"


def timed_module(work, module, seconds):
    (work / "PADTimed.tla").write_text(
        f"""---- MODULE PADTimed ----
EXTENDS {module}
LOCAL INSTANCE TLC
LOCAL INSTANCE Naturals
PADTime == IF TLCGet("duration") >= {seconds}
           THEN PrintT("{LIMIT_MARK}") /\\ TLCSet("exit", TRUE)
           ELSE TRUE
====
"""
    )
    with (work / "full.cfg").open("a") as f:
        f.write("\nCONSTRAINT PADTime\n")


def with_witness(explored, trace):
    """Add the saved witness even if BFS stopped short of its last state."""
    nodes = {n["name"]: n for n in explored["nodes"]}

    def key(e):
        return e["from"], e["label"], e["to"]

    edges = {key(e): e for e in explored["edges"]}
    for n in trace["nodes"]:
        nodes.setdefault(n["name"], dict(n, trace_only=True))
    for e in trace["edges"]:
        edges.setdefault(key(e), dict(e, trace_only=True))
    return dict(nodes=list(nodes.values()), edges=list(edges.values()))


def budget(requested):
    deadline = os.environ.get("SPECULAR_DIAGRAM_DEADLINE")
    if deadline is None:
        return requested if requested is not None else 480
    left = float(deadline) - time.monotonic()
    # Reserve time for the postcondition, rendering, caption and validation.
    seconds = int(left - min(90, max(4, left / 4)))
    if requested is not None:
        seconds = min(seconds, requested)
    if seconds < 1:
        raise ValueError("Diagram deadline too close to start another TLC run")
    return seconds


def tlc(work, module, stem, workers, timeout, args, *, deadlock=False):
    # Specular owns resource admission, the metadir and JVM cleanup. Leave
    # headroom after the cooperative cutoff for TLC to run POSTCONDITION.
    log = work / (stem + ".tlc.out")
    runner = HERE.parents[1] / "scripts/tlc/run_model_check.sh"
    cmd = [
        "bash",
        runner,
        "-s",
        module + ".tla",
        "-c",
        stem + ".cfg",
        "-o",
        log.name,
        "-m",
        args.heap,
        "-M",
        args.offheap,
        "-w",
        str(workers),
        "-t",
        str((timeout + 15 + 59) // 60),
    ]
    # Terminal states are expected in Full and at the end of a stuttering trace.
    if deadlock:
        cmd.append("-D")
    start = time.monotonic()
    proc = subprocess.run(
        cmd,
        cwd=work,
        env={**os.environ, "SPECULAR_TLC_BACKEND": "tlc"},
        capture_output=True,
        text=True,
        errors="replace",
    )
    seconds = round(time.monotonic() - start, 3)
    text = log.read_text() if log.is_file() else ""
    print(f"{stem}: TLC {seconds:.3f}s, exit {proc.returncode}", flush=True)
    if stem == "full":
        ok = proc.returncode == 0 and "Model checking completed. No error has been found." in text
    else:
        ok = proc.returncode in (11, 12, 13) and "Error:" in text
    if not ok:
        # The runner can reject a resource request before TLC writes to the log.
        output = text.strip() or proc.stdout.strip()
        details = f"{output}\n{proc.stderr}".strip()[-1200:]
        expected = "a complete graph" if stem == "full" else "a counterexample"
        raise ValueError(f"{stem}: expected {expected} (exit {proc.returncode})\n{details}")
    return text, seconds


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def load_replay(path, module, modules):
    """Read the checked projection without running TLC again."""
    saved = json.loads(path.read_text())
    if not isinstance(saved, dict) or saved.get("source") != "saved" or saved.get("search_mode") != "bfs":
        raise ValueError("Full requires a finding from a BFS run")
    if saved.get("module") != module or saved.get("modules") != modules:
        raise ValueError("Model or mapping changed. Replay the counterexample again before exploration.")
    replay, aliases = projection(path.with_name("trace.tlc.out").read_text())
    # The saved steps use the original action headers. The replay log uses PADAdvance.
    steps = saved.get("steps", [])
    if not isinstance(steps, list) or len(steps) != len(replay["steps"]):
        raise ValueError("Incomplete trace projection")
    for step, recorded in zip(replay["steps"], steps, strict=True):
        if not isinstance(recorded, dict) or not isinstance(recorded.get("header"), str):
            raise ValueError("Missing trace action header")
        step["header"] = recorded["header"]
    if any(saved.get(k) != v for k, v in replay.items() if k != "output_line"):
        raise ValueError("Trace projection does not match trace.tlc.out")
    return saved, aliases


def run(args):
    text = args.trace.read_text() if args.trace else None
    if args.full and not args.trace and not args.from_trace and os.environ.get("SPECULAR_DIAGRAM_MODE") != "full":
        raise ValueError("A control requires a Full diagram run")
    if args.full and (
        os.environ.get("SPECULAR_DIAGRAM_MODE") == "trace" or (text is not None and search_mode(text) != "bfs")
    ):
        raise ValueError("Full requires a finding from a BFS run")
    original = select(text, args.occurrence) if text is not None else None
    stem = "full" if args.full else "trace"
    args.out.mkdir(parents=True, exist_ok=True)
    files = sorted(f for f in Path.cwd().glob("*.tla") if f.name != "PADSynth.tla")
    files.append(HERE / "PADSynth.tla")
    timings = {}
    with tempfile.TemporaryDirectory(dir=args.out) as tmp:
        work = Path(tmp)
        for f in files:
            shutil.copyfile(f, work / f.name)
        modules = {p.name: digest(work / p.name) for p in files}
        data = {}
        outputs = []
        if args.from_trace:
            data, aliases = load_replay(args.from_trace, args.module.name, modules)
        elif original:
            module = wrapper(args.module.stem, args.alias, args.bad)
            cfg = args.config.read_text()
            if re.search(r"(?m)^[ \t]*(ALIAS|POSTCONDITION)\b", without_comments(cfg)):
                raise ValueError("Use the finding's original config without ALIAS or POSTCONDITION")
            extra, cfg = strict_spec(original, cfg, model_sources(work))
            module += extra
            (work / "PADReplay.tla").write_text(module + "====\n")
            (work / "trace.cfg").write_text(cfg.rstrip() + "\nALIAS PADShow\n")
            log, timings["trace"] = tlc(
                work, "PADReplay", "trace", 1, budget(args.timeout), args, deadlock=original.deadlock
            )
            data, aliases = projection(log, original)
            if args.bad and any(n["bad"] is None for n in data["nodes"]):
                raise ValueError("Expected a Boolean bad-state predicate")
            data.update(source="saved", occurrence=args.occurrence or 1)
            data["search_mode"] = search_mode(text) if text is not None else "unknown"
            outputs += ["PADReplay.tla", "trace.cfg", "trace.tlc.out"]
        if args.full:
            shutil.copyfile(args.full, work / "full.cfg")
            limit = budget(args.timeout)
            timed_module(work, args.module.stem, limit)
            log, timings["full"] = tlc(work, "PADTimed", "full", args.workers, limit, args)
            timed_out = f'"{LIMIT_MARK}"' in log.splitlines()
            outputs.append("PADTimed.tla")
            dots = list(work.glob("*.dot"))
            if len(dots) != 1:
                raise ValueError("Expected one PADSynth DOT from the diagram config")
            raw = dots[0].read_text()
            complete = graph(raw.splitlines())
            if data:
                data["trace"] = {k: data[k] for k in ("nodes", "edges")}
                if timed_out:
                    complete = with_witness(complete, data["trace"])
                validate_overlay(complete, aliases, data["loop"])
            data.update(complete)
            data.update(
                exploration_limit_seconds=limit,
                timed_out=timed_out,
                exhaustive=not timed_out and bool(re.search(r"exhaustive\s*\|->\s*TRUE", log)),
                coverage=COVERAGE if timed_out else "Within the diagram configuration and constraints",
            )
            counts = re.search(r"([\d,]+) distinct states found, ([\d,]+) states left on queue", log)
            if counts:
                data["distinct_states"], data["queued_states"] = (int(v.replace(",", "")) for v in counts.groups())
            if timed_out:
                print(COVERAGE, flush=True)
                raw = raw.replace("labelloc=t; label=", f'labelloc=t; label="{COVERAGE}"; tooltip=', 1)
            (work / "full.dot").write_text(raw)
            outputs += ["full.cfg", "full.dot", "full.tlc.out"]
        data.update(module=args.module.name, tlc_runs=len(timings), seconds=timings, modules=modules)
        path = work / (stem + ".json")
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n")
        for name in [*outputs, path.name]:
            (work / name).replace(args.out / name)
        print(args.out / path.name, len(data["nodes"]), "nodes,", len(data["edges"]), "edges")


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("module", type=Path, help="Diagram module in the current directory")
    p.add_argument("--config", type=Path, help="Original finding configuration")
    p.add_argument("--trace", type=Path, help="Original full-state TLC output")
    p.add_argument("-m", dest="heap", default="1G", help="TLC heap reservation (default: 1G)")
    p.add_argument("-M", dest="offheap", default="1G", help="TLC off-heap reservation (default: 1G)")
    p.add_argument("--from-trace", type=Path, help="Use an existing trace.json and its TLC log for --full")
    p.add_argument("--occurrence", type=int, help="1-based counterexample number in the original log")
    p.add_argument("--full", type=Path, metavar="DIAGRAM.cfg", help="Also collect the graph using this PADSynth config")
    p.add_argument("--alias", default="PD_Alias")
    p.add_argument("--bad", help="Optional state predicate for marking trace nodes")
    p.add_argument("--out", type=Path, default=Path("diagram"))
    p.add_argument("--workers", type=int, default=4, help="Workers for full exploration")
    p.add_argument(
        "--timeout",
        type=int,
        help="Optional cap in seconds within the batch deadline (480 when run standalone)",
    )
    args = p.parse_args()
    if args.from_trace and (not args.full or args.trace or args.config):
        p.error("Use --from-trace with --full and no replay arguments")
    if not args.trace and not args.full:
        p.error("Choose --trace or --full for a graph without a witness")
    if args.trace and not args.config:
        p.error("Pass the original --config for replay")
    if args.occurrence is not None and not args.trace:
        p.error("--occurrence needs --trace")
    if args.module.parent != Path(".") or args.module.suffix != ".tla" or not args.module.is_file():
        p.error("Expected a .tla file in the model directory")
    if args.workers < 1 or (args.timeout is not None and args.timeout < 1):
        p.error("--workers and --timeout must be positive")
    if not all(re.fullmatch(r"[a-zA-Z_]\w*", x) for x in (args.alias, args.bad or "Bad", args.module.stem)):
        p.error("Invalid TLA+ identifier")
    try:
        run(args)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        p.exit(1, str(exc) + "\n")


if __name__ == "__main__":
    main()
