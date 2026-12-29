## Evidence for attribution

For EVERY reproduced input put "witness" beside "test". Copy the observations. Do not decide if the causes match.
{"file":"queue.py","symbol":"finish","context":"empty queue, capacity 3","trigger":"evicted unfinished job","expected":"held","actual":"ack crossed gap","before":{"reached":false,"actual":"held"}}

Use a relative file and short symbol. Keep fixed settings and starting state in context; put input or event order in test.name. Use comparable short values. Preserve differences such as timeout:queue vs timeout:worker. No secrets or logs.

Only include a witness if the new test reached the trigger. For old-source/, before.reached is true, false or null (not observed), independent of exit status. A passing test can miss the trigger. If no old test ran, set before to "absent" for a missing feature, "unavailable" for a broken build or "unknown" otherwise. Use test.old=unknown for unverified or different failures. Do not guess or run extra tests.

Set test.old per input, not per bug. Use "reproduced" only if the old test reached the same trigger and showed the same failure. Use "pass" if this input passed, even if another one failed.
