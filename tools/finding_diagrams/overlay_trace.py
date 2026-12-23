"""Overlay a TLC counterexample on a raw PADSynth DOT diagram.

usage: python3 -I overlay_trace.py <styled.dot> <trace.json|full.json> <out.dot>
usage: python3 -I overlay_trace.py <diagram.dot> <tlc-output-with-ALIAS> <out.dot> [alias-field]

Use ALIAS PD_Alias with PD_Alias == SynthAlias(Alpha, Labels, AL) or
SynthAliasV(Alpha, V, Labels, AL) for SynthEdgesV. The outgoing labels select
the exact edges, including the last step back into a liveness loop. Older
alpha-only traces work when the diagram has no ambiguity along the path.
Blue marks the prefix, red the loop. Missing trace edges are dashed.
"""

import json
import re
import subprocess
import sys
from collections import defaultdict
from pathlib import Path

# TLC can wrap sets over multiple lines. Commas and braces inside strings are data.
STRING = r'"((?:[^"\\]|\\.)*)"'
LABEL_SET = rf"\{{\s*(?:{STRING}(?:\s*,\s*{STRING})*)?\s*\}}"
EDGE = re.compile(rf"\s*{STRING} -> {STRING} \[(.*)\];$")
NODE = re.compile(rf"\s*{STRING} \[.*\];$")
LABEL = re.compile(rf"\blabel\s*=\s*{STRING}")


def unescape(value):
    # Undo TLC quoting, keeping the literal \n used for DOT line breaks.
    return re.sub(r'\\(["\\])', r"\1", value)


def alias_field(block, number, key, pattern):
    start = re.search(rf"(?m)^[ \t]*(?:/\\\s*)?{re.escape(key)}\s*=\s*", block)
    if not start:
        return None
    value = re.match(pattern, block[start.end() :])
    if not value:
        sys.exit(f"state {number}: malformed ALIAS field {key!r}")
    return value


def read_trace(text, field):
    states = []
    match = re.search(r"^(?:State \d+: )?Back to state (\d+)", text, re.M)
    back = int(match[1]) if match else None
    for block in re.split(r"\n(?=State \d+: )", text):
        header = re.match(r"State (\d+): (.*)", block)
        if not header or header[2].startswith("Back to state"):
            continue
        number = int(header[1])
        if header[2].startswith("Stuttering"):
            back = number - 1
            continue
        alpha = alias_field(block, number, field, STRING)
        if not alpha:
            sys.exit(f"state {number}: no field {field!r}; is ALIAS set?")
        labels = alias_field(block, number, "edgeLabels", LABEL_SET)
        dest = alias_field(block, number, "dest", STRING) if labels else None
        # None means legacy trace. An empty set means a hidden step.
        outgoing = {unescape(s) for s in re.findall(STRING, labels[0])} if labels else None
        states.append((unescape(alpha[1]), unescape(dest[1]) if dest else None, outgoing))
    if not states:
        sys.exit("no trace states found")
    if back is not None and not 1 <= back <= len(states):
        sys.exit(f"invalid loop target: state {back}")
    return states, back


def trace_edges(states, back, by_pair):
    """Match outgoing transitions before folding repeated visits into the picture."""
    labeled = any(labels is not None for _, _, labels in states)
    for i, (src, dest, labels) in enumerate(states):
        if i + 1 == len(states) and back is None:
            break  # The last state of a finite trace has no outgoing transition.
        j = i + 1 if i + 1 < len(states) else back - 1
        dst = states[j][0]
        if dest is not None and dest != dst:
            sys.exit(f"state {i + 1}: ALIAS dest disagrees with state {j + 1}")
        if labels is None:
            if labeled:
                sys.exit(f"state {i + 1}: missing edgeLabels in labeled trace")
            if src == dst:
                continue
            labels = by_pair.get((src, dst), {None})
            if len(labels) > 1:
                sys.exit(
                    f"state {i + 1}: ambiguous parallel edges to state {j + 1}. "
                    "Rerun TLC with ALIAS using SynthAlias(Alpha, Labels, AL)."
                )
        if not labels and src != dst:
            sys.exit(f"state {i + 1}: empty edgeLabels for a change of alpha")
        for label in sorted(labels):
            yield (src, label, dst), back is not None and i >= back - 1


def highlights(states, back, by_pair=None):
    loop_nodes = {s[0] for s in states[back - 1 :]} if back else set()
    colors = {}
    missing = []
    for edge, in_loop in trace_edges(states, back, by_pair or {}):
        src, label, dst = edge
        # Loop visits follow prefix visits, so red wins for a shared triple.
        colors[edge] = "red" if in_loop else "blue"
        if by_pair is not None and label not in by_pair.get((src, dst), ()):
            missing.append(edge)
    return loop_nodes, colors, missing


def overlay(lines, states, back):
    by_pair = defaultdict(set)
    edges = {}
    nodes = {}
    for i, line in enumerate(lines):
        if m := EDGE.match(line):
            src, dst, attrs = m.groups()
            label = LABEL.search(attrs)
            if not label:
                sys.exit(f"DOT line {i + 1}: expected a PADSynth edge label")
            edges[i] = (src, label[1], dst)
            by_pair[src, dst].add(label[1])
        elif m := NODE.match(line):
            nodes[i] = m[1]

    alphas = [state[0] for state in states]
    unknown = set(alphas) - set(nodes.values())
    loop_nodes, colors, missing = highlights(states, back, by_pair)

    title = f"; trace: {len(states)} states" + (f", loops back to state {back}" if back else "")
    out = []
    for i, line in enumerate(lines[:-1]):
        if i in edges and edges[i] in colors:
            color = colors[edges[i]]
            line = line[:-2] + f", color={color}, fontcolor={color}, penwidth=3];"
        elif nodes.get(i) in loop_nodes and "color=red" not in line:
            line = line[:-2] + ", color=red, fontcolor=red, penwidth=2];"
        elif line.startswith("labelloc"):
            line = re.sub(r'label="([^"]*)";', lambda m: 'label="' + m[1] + title + '";', line, count=1)
        out.append(line)
    for node in sorted(unknown):
        out.append(f'"{node}" [shape=box, style=dashed];')
    for src, label, dst in dict.fromkeys(missing):
        color = colors[src, label, dst]
        note = "(trace only)" if label is None else f"(trace only) {label}"
        out.append(f'"{src}" -> "{dst}" [label="{note}", style=dashed, color={color}];')
    out.append("}")
    loop = f"states {back}..{len(states)}" if back else "none"
    print(
        f"trace states={len(states)} distinct nodes={len(set(alphas))} loop={loop}"
        f" loop_nodes={len(loop_nodes)} trace_steps_not_in_diagram={len(missing)} trace_nodes_not_in_diagram={len(unknown)}"
    )
    return "\n".join(out) + "\n"


def overlay_mapped(dot, data):
    """Highlight a styled slice without adding omitted nodes or edges."""
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from check_faithful import edge_parts, node_text, norm

    if "steps" not in data:
        sys.exit("no counterexample in the supplied JSON")
    states = [(s["src"], s["dst"], s["labels"]) for s in data["steps"]]
    if states and not data["loop"]:
        states.append((states[-1][1], None, ()))  # finite trace ends without an outgoing step
    loop_nodes, colors, _ = highlights(states, data["loop"])
    red = {norm(s) for s in loop_nodes}
    visible = {}
    for e in data["edges"]:
        key = (e["from"], e["label"], e["to"])
        text = tuple(map(norm, key))
        if text in visible and visible[text] != colors.get(key):
            sys.exit(f"ambiguous edge after formatting: {text}")
        visible[text] = colors.get(key)

    # Visit the same DOT twice. Temporary indices distinguish parallel edges
    # without imposing IDs, layout or label syntax on the drawing.
    tagged = subprocess.check_output(["gvpr", "-c", "BEGIN{int i} N{pad_idx=++i} E{pad_idx=++i}"], input=dot)
    graph = json.loads(subprocess.check_output(["dot", "-Tdot_json"], input=tagged))
    paint = []
    nodes = {}
    for o in graph.get("objects", []):
        if "pad_idx" not in o or "invis" in o.get("style", ""):
            continue
        nodes[o["_gvid"]] = node_text(o)
        if nodes[o["_gvid"]] in red:
            paint.append(f'c[{int(o["pad_idx"])}]="red";')
    for e in graph.get("edges", []):
        if "invis" in e.get("style", ""):
            continue
        t, label, h = edge_parts(e)
        color = visible.get((nodes.get(t), label, nodes.get(h)))
        if color:
            paint.append(f'c[{int(e["pad_idx"])}]="{color}";')
    program = (
        "BEGIN{int i; string c[int];" + "".join(paint) + "}"
        "N[++i in c]{color=fontcolor=c[i];penwidth=2}"
        "E[++i in c]{color=fontcolor=c[i];penwidth=3}"
    )
    result = subprocess.check_output(["gvpr", "-c", program], input=dot)
    if data.get("timed_out"):
        # Append after all graph attributes so a styled graph cannot hide the warning.
        result = result.rstrip().removesuffix(b"}") + (
            b'\nlabelloc=t; label="Routes seen only (time limit) - exploration incomplete";\n}\n'
        )
    return result


if __name__ == "__main__":
    dot_in, tlc_out, dot_out = map(Path, sys.argv[1:4])
    if tlc_out.suffix == ".json":
        result = overlay_mapped(dot_in.read_bytes(), json.loads(tlc_out.read_bytes()))
        dot_out.write_bytes(result)
        sys.exit(0)
    field = sys.argv[4] if len(sys.argv) > 4 else "alpha"
    states, back = read_trace(tlc_out.read_text(encoding="utf-8", errors="replace"), field)
    result = overlay(dot_in.read_text(encoding="utf-8").splitlines(), states, back)
    dot_out.write_text(result, encoding="utf-8")
