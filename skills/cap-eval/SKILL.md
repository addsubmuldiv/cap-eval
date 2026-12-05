---
name: cap-eval
description: Create and run paired CapEval V2 evaluations for benign engineering tasks, comparing Agent, Skill and Workflow completion, token usage and time.
---

# CapEval V2 workflow

Use the V2 repository README, `docs/configuration.md`, and `docs/verification.md`. Check that the checkout is V2 (contains `cap_eval/planning/quickstart.py`) before making changes. Do not assume an older checkout has the same schema.

1. Identify the candidate versions, model, comparable execution environment, tasks and measurable completion criteria. Reuse frozen existing tasks where appropriate.
2. Run `cap-eval init <directory> --template <skill|script|agent|hybrid|manual>`. Choose `skill` for a Skill vs native baseline, or `script` for deterministic Workflow comparison. Edit the copied template, not the framework. Place each prompt at `tasks/<id>/prompt.md` with optional `workspace/` and `task.yaml` for per-task overrides.
3. Prefer deterministic acceptance whenever possible. The script writes verdict JSON to `CAP_EVAL_VERDICT_FILE`; trusted local Agent review may use a logged-in CLI; strict independent review requires Docker and host API relay. Never treat local copies as a security boundary. Define criteria before evaluating candidates, keep private reference inputs isolated, and test positive/negative controls.
4. Keep business inputs in one `candidates` list (kind: skill, workflow, agent), `tasks` (directory / entries), and `verifier` (kind: script, agent, manual). Reuse the configured software Profile (`cap-eval config show` / `cap-eval config check`); set `profile: default` or select a named profile. Do not repeatedly put model credentials or runtime infrastructure in project YAML. Use a Workflow's original command and input placeholders. Add optional fields to the same schema for custom conditions or individual task verifiers; see `docs/configuration.md` and `docs/software-profiles.md`. For historical hardware workflows see `examples/fsdp-onboarding/README.md`; do not claim the old adapter is V2-compatible until independently validated.
5. Run `cap-eval check <directory>/eval.yaml`, resolve preflight failures, verify the planned task/candidate count and environment. Confirm costly runs if scope is not already approved.
6. Run `cap-eval run <directory>/eval.yaml -o <output>`. Keep raw evidence, reuse output only for compatible runs and retry infrastructure failures separately. Read the single-run `report-latest.md` and `single_run_decision` in `report.json`; report planned/valid/passed counts, observed per-task contrasts and failure reasons, separate verification cost, token coverage and runtime, and independently comparable metric ranks with evidence limitations. Do not combine metrics, rank overall winners, or recommend which candidate to choose. Do not require cross-run comparisons for a single evaluation. Do not infer savings from missing usage or treat infrastructure failure as task failure.
