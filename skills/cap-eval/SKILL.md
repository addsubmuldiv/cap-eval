---
name: cap-eval
description: Create, validate, execute and interpret CapEval evaluations comparing agents, skills, plugins or workflows on completion rate, token consumption and time. Use when the user wants a new benchmark, a regression comparison, a task suite or acceptance rubric for CapEval.
---

# Create a CapEval evaluation

Use the installed `cap-eval` CLI, or `python -m cap_eval` from the repository. Read the CapEval README for advanced options; prefer the convention-based quick start over building new adapters.

1. Identify the capability to compare, candidate versions and intended model, available environment, task inputs, and measurable definition of completion. Reuse existing task suites if applicable. Distinguish a candidate's own internal review from the independent final verifier.
2. Choose a reusable project template (`agent`, `script`, `hybrid`, or `manual`) with `cap-eval init <directory> --template <name>`. Edit the copied example rather than creating a new schema. Never overwrite an existing test suite. For hardware-specific or custom-runtime evaluation, inspect the real `benchmarks/fsdp-onboarding` example and preserve its independent verification and freezing boundaries.
3. Write realistic, independent task prompts under `tasks/<id>.md`, or `tasks/<id>/prompt.md` with optional `workspace/` and task-specific `rubric.md`. Include enough context for the candidate without revealing hidden expected answers. Use varied difficulty and representative cases rather than redundant prompts.
4. Write a common `rubric.md` using explicit required criteria and evidence. Use a script verifier whenever correctness can be determined mechanically; use hybrid for mechanical tests plus semantic review. Test verifier discrimination against known good and bad outputs before expensive runs. Do not let the candidate write or choose its final verdict.
5. Configure candidates using the documented shorthand:

```yaml
tasks: tasks
model: default
verifier: {type: agent, rubric: rubric.md, agent: codex}
candidates:
  baseline: codex
  improved:
    agent: codex
    skill: ./new-skill
```

Use `claude-code` or `opencode` for native candidates, a local Claude Code `plugin` directory, or `command: ./run.py` for a custom Workflow. Use a shared runtime profile when appropriate. Explicitly set the same model and comparable environment for controlled comparisons; avoid counting verifier token use as candidate consumption. Use a separate strict environment for untrusted artifacts or hidden tests; local workspace copies are not an OS security boundary.

6. Run `cap-eval check <directory>`. Show the user the task suite, criteria, candidates, trial count and anticipated run scope before committing an expensive or long-running evaluation. If the user has already approved this scope, proceed. Do not silently change the task suite or scoring criteria after observing candidate results.
7. Run `cap-eval run <directory> -o <new-run-dir>`. Reuse that output directory to continue; retry infrastructure failures only when appropriate. Keep failed valid trials and raw evidence. Changes to frozen inputs require a new run.
8. Interpret the generated `report.md` and `report.json`: report passed/valid/planned trials, regression and improvement by paired task, token and cost coverage, candidate runtime and separate verification cost. Do not claim token savings if usage coverage is incomplete or treat infrastructure errors as task failures. State limitations on reproducibility and any untested environments.

Never fabricate tasks, records, model usage or successful verification. Use deterministic checks where possible, and be explicit when the evaluation is only a local smoke test.
