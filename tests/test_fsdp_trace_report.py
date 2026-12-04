from datetime import datetime, timezone
from importlib import import_module
import json
import os
from pathlib import Path
import subprocess
import sys
import tarfile


def put(path, text, timestamp=1):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    os.utime(path, (timestamp, timestamp))


def put_json(path, value, timestamp=1):
    put(path, json.dumps(value), timestamp)


def test_only_counts_unchanged_rounds_after_a_runner_device_failure(tmp_path, monkeypatch):
    benchmark = Path(__file__).resolve().parents[1] / "benchmarks/fsdp-onboarding"
    monkeypatch.syspath_prepend(str(benchmark))
    trace_report = import_module("trace_report")
    reports = tmp_path / "reports"
    relative = Path("trials/model-full/mindspeed-workflow/1/attempt-0001")
    attempt = reports / relative
    put_json(attempt / "record.json", {"verdict": "pass"})
    results, transitions = [], []
    for i, patch in enumerate(("a", "a", "b")):
        start = 20 * i + 10
        stamp = datetime.fromtimestamp(start, timezone.utc).isoformat()
        transitions.append({"from": "develop", "handoff": "PATCH", "timestamp": stamp})
        results.append({"event": "result", "status": "completed", "handoff": "PATCH",
                        "wall_ms": 2000 + 1000 * i,
                        "usage": {"input_tokens": 30, "cache_read_tokens": 20, "output_tokens": 5}})
        review = attempt / "checks/reviews" / str(i)
        put(review / "patch.diff", patch, start + 1)
        put_json(review / "changed-loops.json", [], start + 1)
        put_json(review / "schema.json", {}, start + 1)
        put_json(review / "review.json", {"verdict": "approve"}, start + 4)
        put_json(review / "codex.jsonl", {"type": "turn.completed", "usage": {
            "input_tokens": 40, "cached_input_tokens": 25, "output_tokens": 6,
        }}, start + 4)
        gate = attempt / "checks" / str(i)
        busy = {"code": "EL0005", "message": "aclInit failed", "observed": {
            "npu_error": "Resource_Busy(EL0005): The resources are busy.",
        }}
        put_json(gate / "verdict.json", {"verdict": "fail", "diagnostic": busy}, start + 7)
        put(gate / "verifier.log", "", start + 8)
        put(gate / "training.log", "", start + 6)

    put(attempt / ".runner.jsonl", "\n".join(map(json.dumps, results)))
    put(attempt / "state_transitions.jsonl", "\n".join(map(json.dumps, transitions)))
    self_check = attempt / "checks/optional"
    put_json(self_check / "verdict.json", {"verdict": "pass"}, 34)
    put(self_check / "training.log", "", 34)

    rework = trace_report.summarize(attempt)["unchanged_after_device_busy"]
    assert rework["paired_rounds"] == rework["patch_handoffs"] == 3
    assert rework["repeated_rounds"] == 1
    assert rework["developer"] == {
        "seconds": 3, "input_tokens": 30, "cached_input_tokens": 20, "output_tokens": 5,
    }
    assert rework["review"] == {
        "seconds": 3, "input_tokens": 40, "cached_input_tokens": 25, "output_tokens": 6,
    }

    archive = tmp_path / "archive"
    subprocess.run([sys.executable, benchmark / "archive_traces.py", reports, archive,
                    "--recorded-only"], check=True)
    restored = tmp_path / "restored" / relative
    with tarfile.open(next(archive.rglob("*.tar.gz"))) as bundle:
        bundle.extractall(restored, filter="data")
    assert trace_report.summarize(restored)["unchanged_after_device_busy"] == rework
