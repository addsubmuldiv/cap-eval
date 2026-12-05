# V2 reusable evaluation templates

Use `cap-eval init my-eval --template skill` for a Skill vs same native baseline, `script` for an offline two-Workflow comparison (or `agent`, `hybrid`, `manual`), or copy the corresponding directory. All templates use the same `candidates`, `tasks`, `verifier` YAML structure. The script template uses the real V2 verdict JSON protocol; agent and hybrid default to explicitly trusted local development with a logged-in Codex or Claude Code CLI. This is not container isolation. For strict review, use Docker and host API credentials. Manual uses `verifier.kind: manual` and `cap-eval judge`.

Run `cap-eval check` then `cap-eval run` in the project directory. Read `report-latest.md` from the run output. Add tasks as `tasks/<id>/prompt.md` or customize them through `tasks.entries.<id>`. For native Skill comparisons add `kind: skill` (with `path`) and optional `kind: agent` entries to `candidates`, and switch `profile: none` to `profile: default`. Do not store API credentials in YAML. See [configuration](../../docs/configuration.md) and [verification](../../docs/verification.md) for details.

## Agent review on your laptop

Log in to Codex or Claude Code first, then `cap-eval init my-eval --template agent`, `cd my-eval`, `cap-eval check`, `cap-eval run`. The template uses the default software profile. Select `local-codex` or `local-claude` with `cap-eval config use NAME` (creates the software config if it does not exist); use `cap-eval config init` only if you want to create an editable config without changing the selection. Local copies and subprocesses do not isolate untrusted code or hidden criteria. Subscription token counts are client-observed, not provider-confirmed.

## Strict Docker review

Use Linux/WSL or an SSH Docker machine: when CapEval itself runs on Windows, local Docker relay is not supported. From the copied agent/hybrid project, choose an explicit Codex CLI package version compatible with your evaluation and build the reference image:

```sh
docker build --build-arg CODEX_VERSION=<installed-compatible-version> -t eval-review:v1 .
```

Replace the placeholder version before running. In the software config (see `cap-eval config show` for its path), add a profile with `harness: codex`, `runtime: docker`, `credential_mode: api`, and `image: eval-review:v1`; select it with `cap-eval config use NAME`. Set the host API key in the launch shell, not in the YAML or image. For a remote machine build the image on that machine and set `machines: [ssh://your-host]` in that profile. Run `cap-eval check` before execution. The Dockerfile is a reference, not a prebuilt image; add dependencies as needed. Defaults reserve 600 seconds for the verifier.

## Existing Workflow commands

Point to the real launch command, for example `command: ["python", "../existing-repo/run.py", "--task", "{prompt}", "--output", "{workspace}"]`. The candidate does not need to read any CapEval-specific variable. Use `stdin: prompt`, `prompt_file: task.md`, or `env: {TASK_FILE: "{prompt}"}` if the original workflow expects those interfaces. `path: ./script.py` still works as a shorthand.
