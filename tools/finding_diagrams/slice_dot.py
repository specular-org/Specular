"""Keep only nodes on some init->bad path of a PADSynth DOT graph."""

import re
import sys

src, dst = sys.argv[1], sys.argv[2]
lines = open(src, encoding="utf-8").read().splitlines()
nodes, edges, init, bad = {}, [], set(), set()
for line in lines:
    m = re.match(r'"(.*)" -> "(.*)" \[(.*)\];$', line)
    if m:
        edges.append((m.group(1), m.group(2), line))
        continue
    m = re.match(r'"(.*)" \[(.*)\];$', line)
    if m:
        nodes[m.group(1)] = line
        if "peripheries=2" in m.group(2):
            init.add(m.group(1))
        if "color=red" in m.group(2):
            bad.add(m.group(1))


def reach(start, fwd):
    seen, todo = set(start), list(start)
    while todo:
        n = todo.pop()
        for a, b, _ in edges:
            x, y = (a, b) if fwd else (b, a)
            if x == n and y not in seen:
                seen.add(y)
                todo.append(y)
    return seen


keep = reach(init, True) & reach(bad, False) if bad else set(nodes)
out = [line for line in lines if not re.match(r'"', line)][:-1]
out += [nodes[n] for n in nodes if n in keep]
out += [line for a, b, line in edges if a in keep and b in keep]
out.append("}")
open(dst, "w", encoding="utf-8").write("\n".join(out) + "\n")
print(
    f"{len(nodes)} nodes/{len(edges)} edges -> {len(keep)} nodes/"
    f"{sum(1 for a, b, _ in edges if a in keep and b in keep)} edges"
)
