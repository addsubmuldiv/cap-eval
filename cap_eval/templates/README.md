# V2 reusable evaluation templates

Use `cap-eval init my-eval --template skill` for a Skill vs same native baseline, `script` for an offline two-Workflow comparison (or `agent`, `hybrid`, `manual`), or copy the corresponding directory. Edit the task, candidate, and acceptance criteria together. The script template uses the real V2 verdict JSON protocol; the agent and hybrid templates default to explicitly trusted local development with a logged-in Codex CLI. This is not container isolation. For strict review, use Docker and host API credentials. Manual uses full V2 YAML and `cap-eval judge`.

Run `cap-eval check` then `cap-eval run` in the project directory. Read `report-latest.md` from the run output. Add additional tasks as `tasks/<id>/prompt.md` in compact mode. For native Skill comparisons add `skills: [./skills/my-skill]`, `baseline: true`, `harness: codex` (or `claude-code`) and the actual model. Do not store API credentials in YAML. See [configuration](../../docs/configuration.md) and [verification](../../docs/verification.md) for details.

## Agent review on your laptop

Run `codex` and log in first, then `cap-eval init my-eval --template agent`, `cd my-eval`, `cap-eval check`, `cap-eval run`. The template declares `verifier.runtime: local` and `trusted_local_subscription: true`. For Claude Code change `verifier.agent` to `claude-code` and log in there. Local copies and subprocesses do not isolate untrusted code or hidden criteria. Subscription token counts are client-observed, not provider-confirmed.

## Strict Docker review

Use Linux/WSL or an SSH Docker machine: when CapEval itself runs on Windows, local Docker relay is not supported. From the copied agent/hybrid project, choose an explicit Codex CLI package version compatible with your evaluation and build the reference image:

```sh
docker build --build-arg CODEX_VERSION=<installed-compatible-version> -t eval-review:v1 .
```

Replace the placeholder version before running. In eval.yaml enable `image: eval-review:v1`, remove `trusted_local_subscription: true`, remove `verifier.runtime: local` (default is Docker), and remove `verifier.usage.billing: subscription`. Set the host API key in the launch shell, not in the YAML or image. For a remote machine build the image on that machine and set `machines: [ssh://your-host]`. Run `cap-eval check` before execution. The Dockerfile is a reference, not a prebuilt image; add dependencies as needed. Defaults reserve 600 seconds for the verifier.
