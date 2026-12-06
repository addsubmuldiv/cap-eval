"""The OpenAI API credential saved by the local CapEval service."""

from pathlib import Path

from ..storage import secrets_directory


OPENAI_KEY_NAME = "OPENAI_API_KEY"


def openai_key_path() -> Path:
    return secrets_directory() / "openai-api-key"


def read_saved_openai_key() -> str:
    try:
        return openai_key_path().read_text(encoding="ascii").strip()
    except FileNotFoundError:
        return ""
