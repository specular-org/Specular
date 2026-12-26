# Review the properties and check the model

The model and the properties in spec/ were updated in an earlier session. Question them with fresh eyes. The implementation, the model, the properties and the action notes can all be wrong. Use old-spec/, model-scope.md, update.patch if present, and the two source revisions. You may build and run the code. Edit files only in this workspace. Put your own modules, configurations, tests and logs in work/. old-spec/, model-scope.md and update.patch stay unchanged.

First derive what the new code must guarantee, independently of the properties in spec/. Then compare. Add missing guarantees, and correct or disable properties that do not fit the new code, where they are defined and enabled. Check every enabled property, also in configurations far from the change. Settle the open lines in the action notes that concern properties. Then search with TLC for behavior that breaks the guarantees, with a focus on what the update affects and its interactions.

For each violation, decide from the code whether the model, the property or the code is wrong, and say whether the old model has it too. Fix a wrong model or property directly in spec/, together with whatever the fix makes outdated, and run the affected checks again. Base every fix on the code. Never change a guard, a bound or a property just to make a check pass. If the code breaks a promise, keep the model and the property and report it. Reproducing it in the running system is not part of this step.

## Acceptance

Before checking, briefly name the key scenarios and relevant properties. Add new scenarios as you go. For a state scenario, require evidence that TLC returned a value for every relevant invariant in the same matching state. A false result counts as evaluated and violated. A configured name, a match alone, or results from different visits cannot establish this. Report any gaps. Assess temporal obligations separately.

Account for all supplied properties. Group those with the same evidence. Cite the run IDs, bounds, restrictions and whether the search was sampled or exhaustive. Verify counterexamples from the model's original initialization and transitions with the stated bounds. Separate model violations from confirmed implementation behavior. Stop when the intended checks are covered.

Start the final report with CHECKED or NEEDS_REVIEW on its own line. List each fix with its evidence. Use NEEDS_REVIEW for a remaining violation, an unchecked obligation, unsupported evidence or a remaining scenario gap. A completed bounded search only speaks for that scope.

## Tools

Use ./tlc for every run. Read TOOLS.md. Use ./tlc --report for the evidence table and cite it directly. Use --watch to substantiate state scenarios. Choose the search strategy. A short simulation from Init can give quick feedback. If a violation stops a run, save the trace, then check the remaining properties separately. If a scenario is missing, consider the bounds or guide the action order. Validate any intermediate state you start from.
