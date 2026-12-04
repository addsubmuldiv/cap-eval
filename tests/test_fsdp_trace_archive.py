import json
import os
from pathlib import Path
import subprocess
import sys
import tarfile


SCRIPT = Path(__file__).resolve().parents[1] / "benchmarks/fsdp-onboarding/archive_traces.py"
ATTEMPT = Path("moe/trials/lfm-moe-full/mindspeed-workflow/1/attempt-0001")


def test_shared_archive_keeps_trials_at_the_same_relative_path(tmp_path):
    archive = tmp_path / "archive"
    expected = {}
    for name, fingerprint in (("v125", "a" * 64), ("v126", "b" * 64), ("rerun-v126", "b" * 64)):
        reports = tmp_path / name
        attempt = reports / ATTEMPT
        attempt.mkdir(parents=True)
        (attempt / "record.json").write_text(json.dumps({
            "manifest_fingerprint": fingerprint,
            "started_at": name,
        }), encoding="utf-8")
        trace = attempt / "candidate.stdout.log"
        trace.write_text(name, encoding="utf-8")
        os.utime(trace, (126.5, 126.5))
        expected[name] = fingerprint
        subprocess.run([sys.executable, SCRIPT, reports, archive, "--recorded-only"], check=True)

    subprocess.run([sys.executable, SCRIPT, reports, archive, "--recorded-only"], check=True)
    inventory = json.loads((archive / "inventory.json").read_text(encoding="utf-8"))
    assert len(inventory) == len(expected)

    archived = {}
    for entry in inventory.values():
        with tarfile.open(archive / entry["archive"]) as bundle:
            record = json.load(bundle.extractfile("record.json"))
            assert bundle.extractfile("candidate.stdout.log").read().decode() == record["started_at"]
            assert bundle.getmember("candidate.stdout.log").mtime == 126.5
            archived[record["started_at"]] = record["manifest_fingerprint"]
    assert archived == expected
