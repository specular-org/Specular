# Keep a TLA+ model true while the code changes

A model is an abstraction. Every action leaves something out and takes something for granted: that a step happens at once, that no old message arrives late, that only one task is under way. A code change can break one of these facts without touching a line that the model describes. This flow asks for each affected action what it takes for granted, and for the users of the changed code what they rely on. It then tests the answers on the real code and with TLC, updates the model and its properties, and reports the bugs that turn up on the way.

`audit` checks a model against its code once, before the first change. `update` handles one commit or pull request. `specular ci --workflow` runs `update` for every change of a repository.

```text
audit    read what each action claims about the code  ->  settle the claims by running the code
         ->  repair the model  ->  write down what the properties promise

update   does this change need attention?  -- no -->  short update, done
              | yes
         three readers list what has to be settled: the model, the users, the risks
              |
         one session settles every entry, updates model and properties, and reports the bugs
```

Reading decides what to look at, and execution decides what is true. The readers only point at places and situations. The session after them runs the real code and TLC, and can find an entry wrong.

## Start

Use Python 3.10+, a JDK and a signed-in Claude Code or Codex CLI. The sessions run commands on their own, so start them in a container or on a machine meant for this.

```text
case/
  old-source/        only for update
  new-source/
  update.patch       only for update, for example the output of `git show`
  main-source/       only for a pull request if its target branch has changes that were not checked
  model-scope.md     what the model covers and what it leaves out
  spec/base.tla      with its other modules and configurations
  evidence/          only for update, from the run before
```

```sh
export TLA2TOOLS=/path/to/tla2tools.jar
export TLC_COMMUNITY_MODULES=/path/to/CommunityModules.jar   # if the model uses them
python3 run.py audit  case-0 runs/audit
python3 run.py update case-1 runs/1
```

To see one update first, run `python3 run.py update example runs/example`. It is a lease of 30 lines whose new function has a bug.

`--agent codex` uses Codex instead of Claude Code. `--model` and `--effort` apply to all sessions. The default effort is `medium`, which our trials used with Claude Opus 5.6; `default` leaves it to the agent. `--claude-alias NAME` uses the Claude Code configuration in `~/.NAME`.

Claude Code runs through Specular's adapter with a shell and the file tools only, so without subagents and your MCP servers. It may write outside its workspace. Codex runs in its own sandbox: the readers cannot write, and the other sessions write only to their workspace.

For the next change, copy `spec/` and `evidence/` of the finished run into the next case. An update also works without an audit before it, but then errors that are already in the model mostly stay there.

## Read the result

| File | Content |
|---|---|
| `report.md` | The bugs first: what goes wrong, where, whether this change brought it in, and the evidence. Then the changes to the model. |
| `spec/` | The updated model, properties and configurations. |
| `evidence/` | What the properties promise, in a form that a script can check again. |
| `open.json` | What could not be settled. |
| `list.json`, `verdicts.json` | What the readers pointed at, and what an audit decided about it. |

Each session has a directory with its workspace in `work/` and its `report.md`. Each of its turns leaves its prompt, events and answer there, for example `update/05-update.prompt.md`. `run.json` has the settings, the status and the cost. Keep the run directory private.

The exit code is 0 if the run is complete, 2 if it has a [bug record](#keep-a-record-of-the-bugs) whose verdict is not `PASS`, 3 if it stopped at its cost limit, and 130 if it was interrupted.

## Go on with a run that stopped

After a crash, Ctrl-C, a usage limit or a failed session, run the same command again or use:

```sh
python3 run.py resume runs/1
```

Finished sessions are kept. An interrupted one goes on where it stopped, and starts over only if the agent did not save it. The settings stay those of the start. If an agent outlived its runner, wait until it ends.

## Cost

The runner prints the estimated cost of the run at the end. `run.json` has the time, tokens and cost of every turn, also of failed ones. The cost is marked `incomplete` if something is missing, for example because a turn was killed or the LLM has no known price. Codex reports no cost, so the runner prices the requests in its session files at [list prices](../../../docs/agents/codex.md#pricing-updates).

`--cost-limit USD` stops the run when it has cost that much. It then keeps its work, and `resume` with a higher limit, or with `--cost-limit none`, goes on with it. Codex is stopped while it works. Claude Code finishes the turns that are under way, up to three of them while the readers work, so the cost can be higher by what they cost. With a limit, a run also stops if the price of its LLM is unknown.

`python3 stats.py runs --since 2026-12-01 --until 2026-12-31` adds up the runs, time, cost and bugs of a period, for all runs in the folders that it gets. The bugs come from runs with a bug record. Each counts once, on the day a test first reproduced it.

## What happens in an update

1. **Screen** (`screen.md`). One session asks whether the change makes the model wrong, promises something new, could bring in a bug, or adds a component. If all four answers are no, one short session looks at the change and the run ends.
2. **List** (`list.md`). Three sessions read at the same time, each from one point of view.

   | Reader | Question |
   |---|---|
   | `list-model.md` | What does each affected action take for granted about the code, its callers and its environment, and does the new code still grant it? |
   | `list-guarantees.md` | What may a caller, an operator or another node rely on now, also in the special cases? |
   | `list-risks.md` | Who else sees the changed value, message or lock, and what can come in between? |

3. **Update** (`update.md`). One session settles every entry, each with the cheapest evidence that decides it, and adds what the list does not have.

   | The entry says | Evidence |
   |---|---|
   | what the code reads, compares, computes or allows | the line of code that decides it |
   | that something happens at once, in order, completely or only once | a run of the real code that tries to break it, or the line that rules it out |
   | what has to hold from now on | an enabled property that reports a copy of the model broken in just that way |
   | how a changed step of the model behaves | a comparison with a run of the real code |

   A wrong model or property is repaired. If the code breaks a promise, the property stays and the bug is reported, with its origin (`origin.md`): was the failure possible before this change?

The run ends only if the modules parse, every entry has an answer, and TLC confirms every property. What a script finds missing goes back to the session.

## What stays for the next change

- **The model with its rationale.** A section at the head of `base.tla` says what the model rests on, in one line for each aspect: network, storage, clock, processes, concurrency, callers, versions and data. A line `Rationale:` above an action says why it may be written this way, where neither the action nor the code shows it. An update corrects these lines or removes them and does not pile up new ones (`rationale.md`). They help a reader to find a place. They are no evidence.
- **The properties with their sources.** What users rely on is always a property. `evidence/promises.json` names for each promise where it comes from and which configuration checks it, or why it is out of scope.
- **A broken copy for each property.** `evidence/index.json` holds a small edit of the model that the property has to report. It shows that the property notices something.

There is no separate list of assumptions. Each update asks the code again, for the actions that the change affects.

## What happens in an audit

An action claims more about the code than it seems: when and by whom it is taken, what it reads and compares, that it happens at once, that its effect stays, and that nothing else can happen. Several readers share the actions and note the claims that are false or not shown (`audit-read.md`). As many sessions settle them, mostly with runs of the real code (`audit-settle.md`). One session repairs the model and writes its rationale (`audit-repair.md`). The last one writes down what the properties promise and adds those that are missing (`audit-keep.md`). A larger model is shared by more sessions, about 500 lines of `base.tla` each. `--parts` sets their number.

An audit costs about as much as five or six updates that change the model.

## Keep a record of the bugs

Without a record, every report repeats the old bugs that still exist. To tell them apart, give all runs of one target branch the same private directory outside the case and the run:

```sh
python3 run.py audit  case-0 runs/audit --ci-dir record --revision "$OLD"
python3 run.py update case-1 runs/1 --ci-dir record --base "$OLD" --revision "$NEW"
```

Add `--pr NUMBER --pr-base REVISION` for a pull request. If `REVISION` is not the version that was checked last, put its source into `case/main-source/`. The bugs of the changes in between are then not blamed on the pull request. Use fixed IDs for the revisions, such as Git tree IDs. The first run also records the findings of the starting model if `spec/` has the `findings.json` or `bug-report.md` of the Specular run.

The run then writes `bugs.md` instead of `report.md`, and [`ci-bugs.json`](ci-bugs.schema.json) with the verdict. `bugs.md` lists the bugs that are new or that the run has something new about, and counts the others. The session gets the bugs on record as a short list and leaves them alone unless the change touches them.

| Verdict | Meaning |
|---|---|
| `FAIL` | A test reproduced a bug that was not reported before. For a pull request, only if the change introduced the bug or made it reachable, or if this is unclear. |
| `WARNING` | Only older bugs, bugs that were reported before, bugs without a test, or open entries are left. |
| `PASS` | Nothing is left. |
| `INCOMPLETE` | The run did not finish. |

A bug counts as reported before if it was reported on the target branch or in a merged pull request, or ignored on this pull request. It counts as new again if it comes back after a verified fix or is now much easier to trigger. A failed pull request stays failed until a later run verifies the fix with the recorded inputs: silence is no fix. [Incremental CI behavior](../../../docs/CI-behavior.md) lists the cases with their tests.

Run one check at a time for each target branch. If you call the flow yourself instead of through `specular ci`, you also have to check who asks and what was merged:

```sh
# Dismiss a finding of the latest run. ATTEMPT is `ci.attempt` in run.json when the developer read the report.
python3 run.py ignore runs/17 BUG-7ce9ea1112f604ac --actor alice --reason "The server drops duplicates." --attempt "$ATTEMPT"
# Take the result of pull request 17 over to the target branch.
python3 run.py last-complete-check --ci-dir record --pr 17
python3 run.py record-merge --ci-dir record --pr 17 --base "$TARGET" --revision "$MERGED"
```

An ignored bug is not fixed. The decision holds for later versions of the same pull request and, if exactly the checked code is merged, for the target branch. The record keeps who decided it, when and why.

`last-complete-check` prints the run whose result `record-merge` takes, or `null`. `record-merge` prints `reusable` if the target branch needs no check of its own. Otherwise it prints `check the merged code`, and the bugs of the pull request count as reported before in that check. If the merged code is not the checked one, add `--pr-revision` with the checked revision.

## Change it

The prompts are in `prompts/`. Before you add a question to a reader, look at what it costs: in our trials every added question lost other entries, while sharing the same questions between readers found more.

`uv run pytest research/ci-evolution/model-maintenance -n 4` runs the offline tests from the root of the repository. Set `REAL_TLA2TOOLS` to include the checks with the real parser and TLC.
