# Agent review template

Local development (trusted inputs only): log in to Codex or Claude Code, then `cap-eval check` and `cap-eval run`. Edit `tasks/`, `acceptance.md`, `eval.yaml`; for hybrid also edit `verify.py`. Local review uses a separate session and copies, not a security boundary. Do not use it for untrusted candidates or hidden tests.

For strict evaluation, run CapEval on Linux/WSL or configure a Linux SSH Docker host. Build the reference image with an explicit tested Codex package version (replace VERSION):

```sh
docker build --build-arg CODEX_VERSION=VERSION -t eval-review:v1 .
```

Run `cap-eval config init` once and add a profile with `harness: codex`, `runtime: docker`, `credential_mode: api`, `image: eval-review:v1`. Select it with `cap-eval config use NAME` or `cap-eval check --profile NAME` / `cap-eval run --profile NAME`. Configure `OPENAI_API_KEY` on the launch host, not in the image or YAML. For a remote host, build the image there and configure `machines: [ssh://your-host]` in that profile. The default verifier budget is 600 seconds; adjust it for complex tasks. Run `cap-eval check` again before executing. The image recipe is a starting point; add the dependencies your task requires.
