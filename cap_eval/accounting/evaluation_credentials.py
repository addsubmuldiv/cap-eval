"""The OpenAI API credential saved by the local CapEval service."""

import os
from pathlib import Path


OPENAI_KEY_NAME = "OPENAI_API_KEY"


def openai_key_path() -> Path:
    directory = os.environ.get("CAP_EVAL_SECRETS_DIR")
    root = Path(directory).expanduser() if directory else Path.home() / ".cap-eval" / "secrets"
    return root / "openai-api-key"


def read_saved_openai_key() -> str:
    try:
        return openai_key_path().read_text(encoding="ascii").strip()
    except FileNotFoundError:
        return ""
