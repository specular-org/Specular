## This finding (the ONLY one you handle)
```json
{{finding_json}}
```

## Paths
- Source repo (build/run here): {{repo}}
- Spec dir (counterexamples, bug-report): {{spec_dir}}
- Modeling Brief, if there is one: {{spec_dir}}/../modeling-brief.md (§ 3.4 lists uses that the project rules out)
- Reproduction test → write to: {{repro_dir}}/test_bug{{finding_id}}_<name>.<ext>
- Your finding work dir (notes): {{fdir}}

## Required skill
Use the installed Specular skill {{bug_confirmation_skill}}. Read it in full and follow its
Phase 1 investigation, Phase 2 reproduction, and repair-request format exactly.

## Verdict format
The dispatcher reads the final line automatically. Whatever language you use for
the body, end with exactly one plain-text verdict line. Use the literal ASCII
prefix `VERDICT: ` followed by one exact English status from the instructions.
Do not translate or rephrase this line, wrap it in Markdown, or add commentary.

{{repair_context}}
