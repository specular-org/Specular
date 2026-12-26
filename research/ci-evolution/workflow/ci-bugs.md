## Final report

Return only JSON: {"bugs":[{"key":"module.op:cause","title":"...","origin":"INTRODUCED","detail":"..."}],"fixed":{},"notes":""}
Reassess known.md and your findings. One key per reachable unintended code defect (lowercase letters, digits, _.:/-). Reuse prior keys and exact test inputs. Include location, trigger, impact and evidence. Explain exclusions in notes. For no bugs, return {"bugs":[]} and include any applicable fixes and notes in the same object.

Only for reliable real-code comparisons, add "test":{"name":"test(input)","old":"pass","new":"reproduced"}. Old: pass for the same test without the failure, absent for a missing feature, reproduced for PRE_EXISTING. Omit test for inference, TLC or errors. List distinct failing inputs separately under the same key. For verified fixes use "fixed":{"key":[{"name":"test(input)","new":"pass"}]}; absent only for confirmed removal. No extra runs.
