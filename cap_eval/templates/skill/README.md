# Skill vs native Agent

Log in to Codex or Claude Code, optionally run `cap-eval config init` / `cap-eval config check` to manage machine-wide infrastructure, then run `cap-eval check` and `cap-eval run` here. The sample evaluates the word-count Skill against the same native CLI without the Skill. Point `skills` directly at existing directories or SKILL.md files (absolute, relative or home paths); no copying is required. Edit `tasks/` and `verify.py` for your scenario. Add a Workflow by uncommenting its entry and pointing at any existing Python script. If `cap-eval` is not on PATH, use `python -m cap_eval` in the installed Python environment.

This is trusted local development, not container-level isolation. To use strict evaluation, configure a Linux Docker image and host API relay per the configuration guide. The script verifier is deterministic; verifier Agent use is optional. The report lists observed completion, tokens, and candidate time. Missing data is not zero.
