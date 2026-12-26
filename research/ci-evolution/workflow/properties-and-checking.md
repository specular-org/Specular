# Update the properties and check the model

The model in spec/ was updated and compared with the code in earlier sessions. Make its properties say what new-source/ must guarantee, then search with TLC for behavior that breaks them. The implementation, the model, the properties and the action notes can all be wrong. Use old-spec/, model-scope.md, update.patch if present, and the two source revisions. You may build and run the code. Edit files only in this workspace. The configurations that enable the properties belong in spec/; add them if it has none. Put experiments, tests and logs in work/. old-spec/, model-scope.md and update.patch stay unchanged.

## Properties

First derive what the new code must guarantee, independently of the properties in spec/. Then compare. Decide yourself which properties to keep, revise, add, disable or remove, and edit them where they are defined and enabled. Check every enabled property against the new code, also in configurations far from the change. An outdated property must not stay enabled next to its replacement. Settle the open lines in the action notes that concern properties, then correct the note.

## Model checking

Run every enabled property with TLC. Then search for behavior that breaks the guarantees, with a focus on what the update affects and its interactions. What you learn from a counterexample can change the properties, and a changed property needs its checks again.

For each violation, decide from the code whether the model, the property or the code is wrong, and say whether the old model has it too. Fix a wrong model or property directly in spec/, together with whatever the fix makes outdated. Repair the model also when it merges histories that need different outcomes. Base every fix on the code. Never change a guard, a bound or a property just to make a check pass. If the code breaks a promise, keep the model and the property and report it. Reproducing it in the running system is not part of this step.

## Acceptance

Before checking, briefly name the key scenarios and relevant properties. Add new scenarios as you go. For a state scenario, require evidence that TLC returned a value for every relevant invariant in the same matching state. A false result counts as evaluated and violated. A configured name, a match alone, or results from different visits cannot establish this. Report any gaps. Assess temporal obligations separately.

Account for all enabled properties. Group those with the same evidence. Cite the run IDs, bounds, restrictions and whether the search was sampled or exhaustive. Verify counterexamples from the model's original initialization and transitions with the stated bounds. Separate model violations from confirmed implementation behavior. Stop when the intended checks are covered.

Start the final report with CHECKED or NEEDS_REVIEW on its own line. List each property decision with its basis in the source, each fix with its evidence, each violation with its history, and open questions. Use NEEDS_REVIEW for a remaining violation, an unchecked obligation, unsupported evidence or a remaining scenario gap. A completed bounded search only speaks for that scope.

Just below the status, give preliminary counts for all four origins of suspected code bugs. Count each root cause once. Keep model and property mistakes and gaps in checking separate. If you found no code bugs, say so for the scope checked.

Compare old-source/ and new-source/, using update.patch if present. Label each code bug once:

- `PRE_EXISTING`: the same failure was possible before. Note if it became more likely.
- `NEWLY_EXPOSED`: only the path to an unchanged faulty operation is new, for example when a guard no longer blocks the trigger.
- `INTRODUCED`: the update added the faulty operation or broke a required caller obligation, such as a documented precondition.
- `UNKNOWN`: the evidence does not distinguish these cases.

Give a short reason with evidence from the two revisions, or say what is missing. Distinguish a source inference from a test result. A new TLC violation alone does not show that the update caused the bug.

## Tools

Use ./tlc for every run. Read TOOLS.md. Use ./tlc --report for the evidence table and cite it directly. Use --watch to substantiate state scenarios. Choose the search strategy. A short simulation from Init can give quick feedback. If a violation stops a run, save the trace, then check the remaining properties separately. If a scenario is missing, consider the bounds or guide the action order. Validate any intermediate state you start from.
