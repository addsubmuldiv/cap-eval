"""Tests use isolated profiles and never launch an installed model CLI."""
from pathlib import Path
import shutil
import subprocess

import pytest


@pytest.fixture(autouse=True)
def isolated_software_config(tmp_path, monkeypatch):
    monkeypatch.setenv("CAP_EVAL_CONFIG", str(tmp_path / "software" / "config.yaml"))
    for name in ("OPENAI_API_KEY", "OPENAI_BASE_URL", "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN",
                 "ANTHROPIC_BASE_URL", "GOOGLE_API_KEY", "GEMINI_API_KEY", "GOOGLE_GEMINI_BASE_URL", "GEMINI_BASE_URL"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("CAP_EVAL_CODEX_AUTH_FILE", str(tmp_path / "missing-codex-auth.json"))
    monkeypatch.setenv("CAP_EVAL_CLAUDE_AUTH_FILE", str(tmp_path / "missing-claude-auth.json"))
    # Fixtures that exercise HTTP use their own loopback servers, never a
    # developer's configured proxy or an external gateway.
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "FTP_PROXY", "NO_PROXY"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.lower(), raising=False)
    monkeypatch.setenv("NO_PROXY", "localhost,127.0.0.1,::1")

    # Native integration tests create local stub executables in tmp_path.
    # Guard against accidentally using a real CLI found on the user's PATH.
    real_popen = subprocess.Popen

    class TestProcess(real_popen):
        def __init__(self, args, *positional, **kwargs):
            executable = kwargs.get("executable") or (args[0] if isinstance(args, (list, tuple)) and args else None)
            if executable is not None:
                binary = Path(executable).name.lower().removesuffix(".exe").removesuffix(".cmd")
                if binary in ("codex", "claude", "benchflow", "bench"):
                    resolved = shutil.which(str(executable))
                    if not resolved or not Path(resolved).resolve().is_relative_to(tmp_path.resolve()):
                        raise AssertionError(f"Test must use a temporary stub for {binary}, not an installed CLI")
            super().__init__(args, *positional, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", TestProcess)
