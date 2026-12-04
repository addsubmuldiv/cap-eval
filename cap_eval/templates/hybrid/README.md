# Agent review template

Local development (trusted inputs only): log in to Codex, then `cap-eval check` and `cap-eval run`. Edit `tasks/`, `acceptance.md`, `eval.yaml`; for hybrid also edit `verify.py`. Local review uses a separate session and copies, not a security boundary. Do not use it for untrusted candidates or hidden tests.

For strict evaluation, run CapEval on Linux/WSL or configure a Linux SSH Docker host. Build the reference image with an explicit tested Codex package version (replace VERSION):

```sh
docker build --build-arg CODEX_VERSION=VERSION -t eval-review:v1 .
```

In `eval.yaml`, enable `image: eval-review:v1`; remove `trusted_local_subscription`, `verifier.runtime: local` and `verifier.usage.billing: subscription`. Configure `OPENAI_API_KEY` on the launch host, not in the image or YAML. For a remote host, build the image there and configure `machines: [ssh://your-host]`. The default verifier budget is 600 seconds; adjust it for complex tasks. Run `cap-eval check` again before executing. The image recipe is a starting point; add the dependencies your task requires.
