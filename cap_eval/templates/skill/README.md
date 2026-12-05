# Skill vs native Agent

Log in to Codex or Claude Code, optionally run `cap-eval config use local-codex` (or local-claude) to select machine-wide infrastructure, then `cap-eval check` and `cap-eval run` here. The sample evaluates the word-count Skill against the same native CLI without the Skill. Set the Skill candidate's `path` directly to an existing directory or SKILL.md (absolute, relative or home paths); no copying is required. Edit `tasks/` and `verify.py` for your scenario. Add a `kind: workflow` candidate with its original command if desired. If `cap-eval` is not on PATH, use `python -m cap_eval` in the installed Python environment.

This is trusted local development, not container-level isolation. To use strict evaluation, configure a Linux Docker image and host API relay per the configuration guide. The script verifier is deterministic; verifier Agent use is optional. The report lists observed completion, tokens, and candidate time. Missing data is not zero.
