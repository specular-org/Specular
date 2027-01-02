## Final report

Return only JSON: {"bugs":[{"key":"module.op:cause","title":"...","origin":"INTRODUCED","detail":"..."}],"fixed":{},"notes":""}
Reassess known.md and your findings. One key (a-z0-9_.:/-) and origin per bug across inputs. Reuse exact keys and input names. Set "match":"uncertain" if unsure or "match":"easier" if now much easier to trigger. Give location, trigger, impact and evidence. Explain exclusions in notes. No bugs: {"bugs":[]} plus fixes and notes.

For each real-code reproduction add "test":{"name":"test(input)","old":"unknown","new":"reproduced"}. Old: pass, absent (missing feature), reproduced or unknown (not verified). Omit test for inference, TLC or errors. Repeat the key for distinct inputs.

Report every prior input verified to pass on new-source/ in "fixed":{"key":[{"name":"test(input)","new":"pass"}]}, even if it also passes on old-source/. Use absent only for confirmed removal. No extra runs.
