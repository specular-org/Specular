# Drawing a diagram for one finding

## Goal

Draw what helps a maintainer understand one model-checking finding by showing how the violation comes about in one counterexample. A maintainer who does not read TLA+ should be able to follow it within a minute or two.

How to get there is your call: the abstraction, how many pictures, whether to merge repeated steps into a loop, whether to slice, how much of the counterexample's path to show, how to lay it out. Adapt to the finding; nothing about its kind (liveness, counters, long traces) rules a picture out.

## The two fixed rules

1. Faithful. Every node, edge and highlight comes from the TLC counterexample projected by `replay_trace.py`. Box text is computed from the state, so it says what the state is. An edge label must be true of every step it names. Anything you add by hand (a note, a grouping, an "×N") is visibly marked as an annotation and explained in the caption.
2. Honest about coverage. The caption says which config and bounds the counterexample comes from, what this one behaviour shows, and what the abstraction hides.

## Inputs (in your directory)

The TLA+ model, the config that reproduces the finding, the TLC output with the counterexample, and the bug description (`BUG.md`).

## Tools (in `{{tools_dir}}`)

- Write the mapping in a TLA+ module next to `MC.tla` with `EXTENDS MC, PADSynth`. The tool supplies `PADSynth.tla`. Define `Alpha` (a string computed from the state, `"\\n"` for line breaks), `Labels` and the action formula `AL(l)`. You can use model actions directly. Every matching label is kept. Define `PD_Alias == SynthAlias(Alpha, Labels, AL)`, or `PD_Alias == SynthAliasV(Alpha, V, Labels, AL)` to keep changes of `V` within a node as self-loops.
- In the same module, follow the original config's `SPECIFICATION` (or `INIT` and `NEXT`). Define `PD_Init`, `PD_Next`, `PD_Vars` and `PD_Fair` to reference the initial predicate, next-state relation, state tuple and all fairness conditions, respectively. Use `PD_Fair == TRUE` if the selected behavior has no fairness assumptions.
- `python3 -I "{{tools_dir}}/replay_trace.py" <Module.tla> --config <original.cfg> --trace <tlc.out>` runs TLC on the recorded counterexample only. `diagram/trace.json` contains abstract nodes, labelled edges, ordered `steps` and the `loop` target.
- Use only the saved trace. Do not start a new search, a full exploration or a control run.
- Use `--alias <operator>` if your alias has another name and `--bad <predicate>` to mark bad trace nodes.
- Use `-m` and `-M` for TLC heap and off-heap reservations (default 1G each). Choose memory and workers within the remaining Specular run budget.
- Use `--occurrence N` for a log with multiple counterexamples (1-based).
- Draw the DOT from the JSON. Run `python3 -I "{{tools_dir}}/overlay_trace.py" <styled.dot> diagram/trace.json <final.dot>` before rendering with `dot -Tpng`. Graphviz `gvpr` draws the visible path in bold blue. For a liveness loop, it draws the loop in bold red, including the closing step, and marks the loop nodes in red. Leave trace colouring to the tool.
- Graphviz `dot` is installed; you may restyle the DOT (layout, ranks, clusters, colours, HTML labels, a subset of the recorded graph) as long as rule 1 holds. Mark violating nodes in red. If other colours carry meaning, explain them in a small legend on the picture.
- `python3 -I "{{tools_dir}}/check_faithful.py" <final.dot> <name>.json [...]`: checks rule 1 on a finished picture. Every visible box must carry a recorded node's text or be marked as an annotation (dashed or borderless, or text starting with "annotation"/"legend"/"note"); every arrow between recorded boxes must be a recorded edge with its recorded label. Run it on each delivered DOT; it must report 0 problems.

## Technical notes

- Prefix your definitions (e.g. `PD_`): the models define many names. `\o` needs `Sequences`.
- Under SYMMETRY, `Alpha` must be symmetric (talk about "the thread in release()", not a fixed thread), or drop the SYMMETRY line.
- History variables are cumulative; if `Bad` uses one, reflect it in `Alpha`.

## Deliver

The picture(s) (PNG and DOT), your module(s) and cfg(s), and `CAPTION.md` (for the maintainer, plain language: how to read it, what it shows, what it covers). Report back: the files, the counts, TLC run times, how many TLC runs you made, the `check_faithful.py` output, and anything that could mislead a reader.
