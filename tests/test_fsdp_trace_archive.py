import json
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
        (attempt / "candidate.stdout.log").write_text(name, encoding="utf-8")
        (attempt / "candidate-timing.json").write_text('{"agent_wall_seconds": 12.5}', encoding="utf-8")
        sealed = attempt / "independent-verification/sealed-ranks"
        sealed.mkdir(parents=True)
        (sealed / "rank-0.json").write_text('{"rank": 0}', encoding="utf-8")
        # Sensitive or private verifier files must never be archived.
        (attempt / "independent-verification/template-reference.json").write_text("{}", encoding="utf-8")
        (attempt / "independent-verification/resolved-probe.json").write_text("[]", encoding="utf-8")
        expected[name] = fingerprint
        subprocess.run([sys.executable, SCRIPT, reports, archive, "--recorded-only"], check=True)

    subprocess.run([sys.executable, SCRIPT, reports, archive, "--recorded-only"], check=True)
    inventory = json.loads((archive / "inventory.json").read_text(encoding="utf-8"))
    assert len(inventory) == len(expected)

    archived = {}
    for entry in inventory.values():
        with tarfile.open(archive / entry["archive"]) as bundle:
            names = set(bundle.getnames())
            assert "candidate-timing.json" in names
            assert "independent-verification/sealed-ranks/rank-0.json" in names
            assert "independent-verification/template-reference.json" not in names
            assert "independent-verification/resolved-probe.json" not in names
            record = json.load(bundle.extractfile("record.json"))
            assert bundle.extractfile("candidate.stdout.log").read().decode() == record["started_at"]
            archived[record["started_at"]] = record["manifest_fingerprint"]
    assert archived == expected
