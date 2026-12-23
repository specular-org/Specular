#!/usr/bin/env python3
"""Check that a styled diagram only draws what TLC recorded.

Usage: check_faithful.py <final.dot> <tool.json> [<tool.json> ...]

<tool.json> is what run_pad.py writes (nodes with name/init/bad, edges with
from/label/to). Several may be given when a picture merges runs.

Every visible box must either carry the text of a recorded node, or be a
visibly marked annotation (dashed border, borderless/note shape, a title/legend/note node, or text starting with
"annotation"/"legend"/"note"/"grouping"/"how to read", case-insensitive).
Every visible arrow between two recorded boxes must be a recorded edge in the
drawn direction (dir=back is honoured), with the recorded label text.
Exit 0 if faithful, 1 otherwise.
"""

import html
import json
import re
import subprocess
import sys

ANNOT = re.compile(r"^\s*(annotation|legend|note|grouping|how to read)", re.I)


def norm(s: str) -> str:
    s = s.replace("<BR/>", " ").replace("<br/>", " ")
    s = re.sub(r"<[^>]+>", " ", s)
    s = html.unescape(s)
    s = re.sub(r"\\[nlr]", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def load_raw(paths):
    nodes, edges = set(), set()
    for p in paths:
        d = json.load(open(p))
        for n in d["nodes"]:
            nodes.add(norm(n["name"] if isinstance(n, dict) else n))
        for e in d["edges"]:
            edges.add((norm(e["from"]), norm(e["label"]), norm(e["to"])))
    return nodes, edges


def node_text(o):
    lab = o.get("label", "\\N")
    return norm(o["name"] if lab in ("\\N", "") else lab)


def edge_parts(e):
    t, h = e["tail"], e["head"]
    if e.get("dir") == "back":
        t, h = h, t
    label = e.get("label") or e.get("xlabel") or e.get("taillabel") or e.get("headlabel") or ""
    return t, norm(label), h


def load_drawn(dot_path):
    src = open(dot_path).read()
    engine = "neato" if re.search(r"layout\s*=\s*neato|neato -n", src) else "dot"
    args = [engine, "-Tjson0", dot_path]
    if engine == "neato":
        args.insert(1, "-n2")
    out = subprocess.run(args, capture_output=True, text=True, check=True).stdout
    g = json.loads(out)
    objs = g.get("objects", [])
    nodes = {}
    for o in objs:
        if "nodes" in o or "subgraphs" in o and "label" not in o:
            continue  # cluster / subgraph
        text = node_text(o)
        style = o.get("style", "")
        shape = o.get("shape", "")
        nodes[o["_gvid"]] = dict(
            text=text,
            invis="invis" in style,
            annot="dashed" in style
            or shape in ("plaintext", "plain", "none", "note")
            or bool(ANNOT.match(text))
            or bool(ANNOT.match(o["name"]) or re.match(r"(title|legend|note|footer|caption)", o["name"], re.I)),
        )
    edges = []
    for e in g.get("edges", []):
        if "invis" in e.get("style", ""):
            continue
        edges.append(edge_parts(e))
    return nodes, edges


def main():
    if len(sys.argv) < 3:
        sys.exit(__doc__)
    rn, re_ = load_raw(sys.argv[2:])
    dn, de = load_drawn(sys.argv[1])
    problems = []
    drawn_nodes = 0
    for n in dn.values():
        if n["invis"] or not n["text"]:
            continue
        if n["text"] in rn:
            drawn_nodes += 1
        elif not n["annot"]:
            problems.append(f"box not recorded by TLC and not marked as annotation: {n['text'][:120]!r}")
    drawn_edges = 0
    for t, lab, h in de:
        a, b = dn[t], dn[h]
        if a["annot"] or b["annot"] or a["invis"] or b["invis"]:
            continue  # pointer from/to an annotation box
        key = (a["text"], lab, b["text"])
        if key in re_:
            drawn_edges += 1
            continue
        same_pair = [x for x in re_ if x[0] == a["text"] and x[2] == b["text"]]
        if not same_pair:
            problems.append(f"arrow not recorded by TLC: {a['text'][:60]!r} -> {b['text'][:60]!r}")
        elif any(x[1] and x[1] in lab for x in same_pair):
            problems.append(f"arrow label has extra text: {lab[:120]!r}")
        else:
            problems.append(f"arrow label differs from TLC's: {lab[:80]!r} vs {[x[1] for x in same_pair]}")
    print(
        f"recorded: {len(rn)} boxes / {len(re_)} arrows; drawn from them: {drawn_nodes} boxes / {drawn_edges} arrows; problems: {len(problems)}"
    )
    for p in problems:
        print("  " + p)
    sys.exit(1 if problems else 0)


if __name__ == "__main__":
    main()
