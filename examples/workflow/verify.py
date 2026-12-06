import json
import os
from pathlib import Path


delivery = Path(os.environ["CAP_EVAL_WORKSPACE"]) / "result.txt"
try:
    passed = not delivery.is_symlink() and delivery.is_file() and delivery.read_text(encoding="utf-8").strip() == "3"
except (FileNotFoundError, IsADirectoryError, PermissionError, UnicodeError):
    passed = False
Path(os.environ["CAP_EVAL_VERDICT_FILE"]).write_text(
    json.dumps({"verdict": "pass" if passed else "fail"}), encoding="utf-8",
)
