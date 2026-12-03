import json
import os
from pathlib import Path


delivery = Path(os.environ["CAP_EVAL_WORKSPACE"]) / "result.txt"
passed = delivery.is_file() and delivery.read_text(encoding="utf-8").strip() == "3"
Path(os.environ["CAP_EVAL_VERDICT_FILE"]).write_text(
    json.dumps({"verdict": "pass" if passed else "fail"}), encoding="utf-8",
)
