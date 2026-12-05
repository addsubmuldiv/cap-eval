import json
import os
from pathlib import Path


workspace = Path(os.environ["CAP_EVAL_WORKSPACE"])
delivery = workspace / "result.txt"
verdict_path = Path(os.environ["CAP_EVAL_VERDICT_FILE"])

try:
    count = int(delivery.read_text(encoding="utf-8").strip())
except (FileNotFoundError, ValueError):
    verdict = {"verdict": "fail", "reason": "result.txt is missing or is not an integer"}
else:
    verdict = {"verdict": "pass" if count == 3 else "fail", "metrics": {"reported_count": count}}
    if count != 3:
        verdict["reason"] = f"Expected 3 words, got {count}"

verdict_path.write_text(json.dumps(verdict), encoding="utf-8")
