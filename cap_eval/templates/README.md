# V2 reusable evaluation templates

Use `cap-eval init my-eval --template script` (or `agent`, `hybrid`, `manual`), or copy the corresponding directory. Edit the task, candidate, and acceptance criteria together. The script template uses the real V2 verdict JSON protocol; the agent and hybrid templates require a compatible Docker image and host API credentials. Manual uses full V2 YAML and `cap-eval judge`.

Run `cap-eval check my-eval/eval.yaml` before `cap-eval run my-eval/eval.yaml -o runs/my-eval`. Add additional tasks as `tasks/<id>/prompt.md` in compact mode. For native Skill comparisons add `skills: [./skills/my-skill]`, `baseline: true`, `harness: codex` (or `claude-code`) and the actual model. Do not store API credentials in YAML. See [configuration](../../docs/configuration.md) and [verification](../../docs/verification.md) for details.
