# Drawing a diagram for one finding

## Goal

Draw what helps a maintainer understand one model-checking finding: how the violation comes about, and whatever a single counterexample does not show on its own (other routes, what every route has in common, what the fix or a missing fault removes, the loop a liveness violation is stuck in). A maintainer who does not read TLA+ should be able to follow it within a minute or two.

How to get there is your call: the abstraction, how many pictures, whether to merge repeated steps into a loop, whether to slice, whether a control picture helps, how to lay it out. Adapt to the finding; nothing about its kind (liveness, counters, long traces, big state spaces) rules a picture out.

## The two fixed rules

1. Faithful. Every node, edge and highlight comes from a TLC run: the graph recorded by `PADSynth`, or a TLC trace projected with the same mapping. Box text is computed from the state, so it says what the state is. An edge label must be true of every step it names. Anything you add by hand (a note, a grouping, an "×N") is visibly marked as an annotation and explained in the caption.
2. Honest about coverage. The caption says what the picture covers: which config and bounds, whether the search was exhaustive (all routes within the bounds) or only explored part of the state space (then: "routes seen", not "all routes"), and what the abstraction hides.

## Inputs (in your directory)

The TLA+ model, the config that reproduces the finding, the TLC output with the counterexample, and the bug description (`BUG.md`).

## Tools (in `{{tools_dir}}`)

- Write the mapping in a TLA+ module next to `MC.tla` with `EXTENDS MC, PADSynth`. The tool supplies `PADSynth.tla`. Define `Alpha` (a string computed from the state, `"\\n"` for line breaks), `Labels` and the action formula `AL(l)`. You can use model actions directly. Every matching label is kept. Define `PD_Alias == SynthAlias(Alpha, Labels, AL)`, or `PD_Alias == SynthAliasV(Alpha, V, Labels, AL)` to keep changes of `V` within a node as self-loops.
- In the same module, follow the original config's `SPECIFICATION` (or `INIT` and `NEXT`). Define `PD_Init`, `PD_Next`, `PD_Vars` and `PD_Fair` to reference the initial predicate, next-state relation, state tuple and all fairness conditions, respectively. Use `PD_Fair == TRUE` if the selected behavior has no fairness assumptions.
- For the diagram config, use the same mapping with `PADSynth.tla`. Keep the model bounds and constraints, and omit checks that stop exploration at the finding.
  - `SynthNodes(name, Alpha, Bad)` (CONSTRAINT conjunct): nodes are the values of `Alpha`, a string you compute from the state (`"\\n"` for line breaks); nodes where `Bad` holds are red. Make `Bad` a function of `Alpha`.
  - `SynthEdges(name, Alpha, Labels, AL)` (ACTION_CONSTRAINT conjunct): one edge per step between different nodes, labelled by every label `l` whose action `AL(l)` the step satisfies ("?" if none).
  - `SynthEdgesV(name, Alpha, V, Labels, AL)`: same, but any step that changes `V` (which should contain `Alpha`) is recorded, so a step that changes `V` but not `Alpha` becomes a self-loop. Use it to fold repetition (a counter, an attempt number) into a loop on one node.
  - `SynthWrite(name)` (POSTCONDITION): writes `<name>.dot`, prints node/edge counts and whether the search was exhaustive. Note: a CONSTRAINT that cuts the search still reports exhaustive; say so if you add one.
- `python3 -I "{{tools_dir}}/replay_trace.py" <Module.tla> --config <original.cfg> --trace <tlc.out>` replays the saved counterexample once. Draw and check the counterexample diagram from `diagram/trace.json` first. Save its DOT, PNG and `CAPTION.md` before starting exploration.
- `python3 -I "{{tools_dir}}/replay_trace.py" <Module.tla> --full <diagram.cfg> --from-trace diagram/trace.json` then explores the state space using the same mapping, without replaying the trace again. `diagram/full.json` contains the recorded graph, the counterexample nodes and edges under `trace`, the ordered `steps` and the `loop` target. For a control without a counterexample, use only `--full <control.cfg> --out control` after the module name.
- After exploration, draw and check the state-space diagram from `diagram/full.json`. Update `CAPTION.md` to explain both diagrams and include a relative Markdown link to each final PNG.
- Full exploration is time-limited. If `timed_out` is true, use the partial result without retrying. Mark the picture and caption “Routes seen only (time limit)”, state the bounds and distinguish `trace_only` edges from those reached by exploration. Do not infer that a route or exit is absent.
- Use `--alias <operator>` if your alias has another name and `--bad <predicate>` to mark bad trace nodes.
- Use `-m` and `-M` for TLC heap and off-heap reservations (default 1G each). Choose memory and workers within the remaining Specular run budget.
- Use `--occurrence N` for a log with multiple counterexamples (1-based).
- Draw the DOT from the JSON. For the counterexample diagram and any other picture showing the trace, run `python3 -I "{{tools_dir}}/overlay_trace.py" <styled.dot> <record.json> <final.dot>` before rendering with `dot -Tpng`. Use `diagram/trace.json` for the first picture and `diagram/full.json` for the state-space picture. Graphviz `gvpr` draws the visible path in bold blue. For a liveness loop, it draws the loop in bold red, including the closing step, and marks the loop nodes in red. Leave trace colouring to the tool. An abstract graph can contain loops that no real behaviour takes; the overlaid lasso is a real one.
- Graphviz `dot` is installed; you may restyle the DOT (layout, ranks, clusters, colours, HTML labels, a subset of the recorded graph) as long as rule 1 holds. Mark violating nodes in red. If other colours carry meaning, explain them in a small legend on the picture.
- `python3 -I "{{tools_dir}}/check_faithful.py" <final.dot> <name>.json [...]`: checks rule 1 on a finished picture. Every visible box must carry a recorded node's text or be marked as an annotation (dashed or borderless, or text starting with "annotation"/"legend"/"note"); every arrow between recorded boxes must be a recorded edge with its recorded label. Run it on each delivered DOT; it must report 0 problems.
- `{{example_dir}}`: a worked example for an unrelated bug (mapping only).

## Technical notes

- Prefix your definitions (e.g. `PD_`): the models define many names. `\o` needs `Sequences`.
- Under SYMMETRY, `Alpha` must be symmetric (talk about "the thread in release()", not a fixed thread), or drop the SYMMETRY line.
- History variables are cumulative; if `Bad` uses one, reflect it in `Alpha`.
- Liveness: the diagram run checks no temporal property (use the safety spec, e.g. `MCSpec`).

## Deliver

The picture(s) (PNG and DOT), your module(s) and cfg(s), and `CAPTION.md` (for the maintainer, plain language: how to read it, what it shows, what it covers). Report back: the files, the counts, TLC run times, how many TLC runs you made, the `check_faithful.py` output, and anything that could mislead a reader.
