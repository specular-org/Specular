# Find bugs with the updated model

The model in spec/ and its properties were updated for the change from old-source/ to new-source/ and checked in earlier sessions. known.md holds the reports of those sessions. Use the model to find bugs in new-source/ that nobody has reported yet, then write one list of all bugs. Read model-scope.md and update.patch if present. You may build and run the code, write tests, and run SANY and TLC. TLA2TOOLS holds the path of tla2tools.jar when it is set. Edit files only in this workspace.

Look first at the behavior that the update changes and at how it interacts with the parts that it left alone: failures, restarts, retries, late, lost or repeated messages, two operations at once. Write your own configurations and scenario modules in work/. Give TLC larger bounds, faults and long simulations. TLC time is cheap and your turns are not, so let long searches run and look at them when they end or find something.

For every violation, find out from the code whether it is a bug. If the code cannot do it, or intends it, go on searching. If the model or a property in spec/ is wrong, correct it there and mention it in one line. A correction is complete only when TLC has checked each affected property on the final spec/ in a run that reaches the relevant behavior and every violation is either fixed or listed as a bug. Never change a guard, a bound or a property just to make a check pass. If the code does it, run the real code from a normal start where you can.

Put tests, probes, logs and TLC states in work/. old-spec/, model-scope.md, update.patch and known.md stay unchanged.

## The list

Start the final report with BUGS or NO BUGS on its own line. For BUGS, give counts for all four origins just below that line, then list every bug in new-source/, your own and those in known.md. Reassess the earlier reports rather than adding their counts. One root cause is one entry, even when several properties fail. Put bugs that this update brought in first, then the most serious ones.

Compare old-source/ and new-source/, using update.patch if present. Label each code bug once:

- `PRE_EXISTING`: the same failure was possible before. Note if it became more likely.
- `NEWLY_EXPOSED`: only the path to an unchanged faulty operation is new, for example when a guard no longer blocks the trigger.
- `INTRODUCED`: the update added the faulty operation or broke a required caller obligation, such as a documented precondition.
- `UNKNOWN`: the evidence does not distinguish these cases.

Give a short reason with evidence from the two revisions, or say what is missing. Distinguish a source inference from a test result. A new TLC violation alone does not show that the update caused the bug.

For each bug:

- what goes wrong and how it gets there from a normal start
- file and line
- the origin label and reason
- the evidence: a run of the real code, a TLC trace, or reading only

Leave out missing documentation, behavior that the code intends and states that no execution reaches. Name each problem from known.md that you leave out, with the reason in one line. Do not list checks that found nothing.
