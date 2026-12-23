"""Run TLC on a PADSynth diagram module, then render the full and sliced diagrams.

Writes <name>.dot (full), <name>-slice.dot, and PNGs next to them; prints TLC's summary.
"""

import argparse
import os
import re
import subprocess
import sys
import time
from pathlib import Path

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("directory")
parser.add_argument("module")
parser.add_argument("config")
parser.add_argument("name")
workers = parser.add_mutually_exclusive_group()
workers.add_argument("workers", nargs="?", help="worker count (legacy positional form)")
workers.add_argument("-w", dest="worker_count", default="4", help="TLC workers (default: %(default)s)")
parser.add_argument("-m", dest="heap", default="1G", help="heap reservation (default: %(default)s)")
parser.add_argument("-M", dest="offheap", default="1G", help="off-heap reservation (default: %(default)s)")
parser.add_argument("-t", dest="minutes", default="30", help="timeout in minutes (default: %(default)s)")
args = parser.parse_args()
if os.environ.get("SPECULAR_DIAGRAM_MODE"):
    parser.error("Use replay_trace.py in managed diagram runs")
d, name = args.directory, args.name
here = Path(__file__).resolve().parent
runner = here.parents[1] / "scripts/tlc/run_model_check.sh"
dot = os.path.join(d, name + ".dot")
previous_mtime_ns = os.stat(dot).st_mtime_ns if os.path.exists(dot) else None
t0 = time.time()
# Keep plain TLC's deadlock checking enabled. The wrapper owns the log and metadir.
r = subprocess.run(
    [
        "bash",
        runner,
        "-s",
        args.module,
        "-c",
        args.config,
        "-o",
        name + ".tlc.out",
        "-m",
        args.heap,
        "-M",
        args.offheap,
        "-w",
        args.workers or args.worker_count,
        "-t",
        args.minutes,
        "-D",
    ],
    cwd=d,
    env={**os.environ, "SPECULAR_TLC_BACKEND": "tlc"},
    capture_output=True,
    text=True,
    errors="replace",
)
out = r.stdout + r.stderr
keep = [
    line
    for line in out.splitlines()
    if not line.startswith(
        (
            "\x1b[",
            "java ",
            "Linting",
            "Semantic",
            "Parsing",
            "Progress",
            "Starting",
            "Running",
            "Implied",
            "Checking",
            "Computing",
            "Finished computing",
            "TLC2 ",
            "  Estimates",
            "  because",
            "  calculated",
            "The average",
            "Model checking completed",
        )
    )
]
print("\n".join(keep[-40:]))
print(f"[TLC {time.time() - t0:.1f}s, exit {r.returncode}]")
if not os.path.exists(dot):
    if r.returncode:
        sys.exit(r.returncode)
    sys.exit(f"[no {name}.dot: <diagram-name> must be the name passed to SynthWrite in the module]")
elif os.stat(dot).st_mtime_ns == previous_mtime_ns:
    sys.exit(f"[TLC did not update {name}.dot, refusing to render the previous run]")
else:
    subprocess.run(["dot", "-Tpng", "-Gdpi=90", dot, "-o", dot[:-4] + ".png"], check=True)
    s = subprocess.run(
        [sys.executable, "-I", here / "slice_dot.py", dot, dot[:-4] + "-slice.dot"],
        capture_output=True,
        text=True,
    )
    print("[slice]", s.stdout.strip(), s.stderr.strip())
    subprocess.run(["dot", "-Tpng", "-Gdpi=90", dot[:-4] + "-slice.dot", "-o", dot[:-4] + "-slice.png"], check=True)
    print("[png]", dot[:-4] + ".png", dot[:-4] + "-slice.png")
    import json

    er = re.compile(r'"(.*)" -> "(.*)" \[label="([^"]*)"')
    nr = re.compile(r'"(.*)" \[(.*)\];$')
    g = {"nodes": [], "edges": []}
    for line in open(dot, encoding="utf-8"):
        line = line.rstrip("\n")
        if m := er.match(line):
            g["edges"].append({"from": m.group(1), "label": m.group(3), "to": m.group(2)})
        elif m := nr.match(line):
            g["nodes"].append(
                {"name": m.group(1), "init": "peripheries=2" in m.group(2), "bad": "color=red" in m.group(2)}
            )
    json.dump(g, open(dot[:-4] + ".json", "w"), indent=1)
    print("[json]", dot[:-4] + ".json")
