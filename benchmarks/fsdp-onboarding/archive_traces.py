"""Archive the native evidence of each FSDPTraining trial without archiving its HOME."""

import argparse
import hashlib
import io
import json
import os
from pathlib import Path
import re
import tarfile
from tempfile import NamedTemporaryFile


ROOT_FILES = (
    "record.json", "verdict.json", "usage.json", "run_meta.json", "original-head", "prompt", "submission.patch",
    "candidate-task.json", "candidate.stdout.log", "candidate.stderr.log", "verifier.stdout.log", "verifier.stderr.log",
    "state_transitions.jsonl", ".runner.jsonl", "sandbox-runtime.json",
)
RAW_TREES = (
    "codex-trace", "checks", "self-checks", "imported", "candidate/checks", "candidate/training-runs",
    "candidate/training/training-runs",
)
TRACE_SUFFIXES = {".jsonl", ".log", ".json", ".diff", ".patch", ".txt", ".md", ".yaml"}
IGNORED_DIRS = {".git", "home", "data-cache", "checkpoints", "__pycache__", "weights"}
EXCLUDED_FILES = {"auth.json", "resolved-probe.json", "template-reference.json"}
TRACE_FORMAT_VERSION = 2


def suites(root):
    for directory, subdirs, _ in os.walk(root):
        if "trials" in subdirs:
            subdirs.remove("trials")
            yield Path(directory)


def ordinary_file(attempt, path):
    return path.is_relative_to(attempt) and path.is_file() and path.resolve() == path


def evidence_files(attempt):
    candidates = {attempt / name for name in ROOT_FILES}
    candidates.update(attempt / "candidate" / name for name in (".runner.jsonl", "state_transitions.jsonl", "run_meta.json"))
    for tree in RAW_TREES:
        root = attempt / tree
        if root.resolve() != root:
            continue
        for directory, subdirs, files in os.walk(root):
            subdirs[:] = [name for name in subdirs if name not in IGNORED_DIRS]
            candidates.update(Path(directory) / name for name in files
                              if Path(name).suffix in TRACE_SUFFIXES and name not in EXCLUDED_FILES)
    candidates.update((attempt / "home/.codex/sessions").rglob("rollout-*.jsonl"))
    final = attempt / "independent-verification"
    candidates.update(final / name for name in ("training.log", "effective.yaml", "verdict.json", "template-setup.log"))
    candidates.update(path for path in final.glob("rank-*.json") if re.fullmatch(r"rank-\d+\.json", path.name))
    return sorted(path for path in candidates if ordinary_file(attempt, path))


def capture_kind(path):
    if path.startswith("home/.codex/sessions/"):
        return "codex_rollout"
    if path.startswith("codex-trace/") and path.endswith(".jsonl"):
        return "developer_events"
    if path.endswith("/codex.jsonl") and "/reviews/" in path:
        return "reviewer_events"
    if path == "candidate.stdout.log":
        return "candidate_events"
    return None


def add_bytes(archive, name, content, *, mtime=0):
    item = tarfile.TarInfo(name)
    item.size = len(content)
    item.mode = 0o600
    item.mtime = mtime
    archive.addfile(item, io.BytesIO(content))


def write_bundle(attempt, target, run):
    files = evidence_files(attempt)
    if not files:
        return None
    target.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=target.parent, delete=False) as stream:
        pending = Path(stream.name)
    try:
        members = []
        with tarfile.open(pending, "w:gz", compresslevel=3) as bundle:
            evidence = [(path.relative_to(attempt).as_posix(), path) for path in files]
            evidence.extend((f"run/{name}", run / name) for name in ("manifest.json", "report.json")
                            if ordinary_file(run, run / name))
            for name, path in evidence:
                content = path.read_bytes()
                mtime = path.stat().st_mtime
                add_bytes(bundle, name, content, mtime=mtime)
                members.append({"path": name, "bytes": len(content), "sha256": hashlib.sha256(content).hexdigest(),
                                "mtime": mtime, "capture": capture_kind(name)})
            index = {"schema_version": TRACE_FORMAT_VERSION, "members": members,
                     "score_record": (attempt / "record.json").is_file()}
            add_bytes(bundle, "trace-index.json", (json.dumps(index, indent=2) + "\n").encode())
        with tarfile.open(pending, "r:gz") as bundle:
            for member in members:
                saved = bundle.extractfile(member["path"]).read()
                if (hashlib.sha256(saved).hexdigest() != member["sha256"]
                        or bundle.getmember(member["path"]).mtime != member["mtime"]):
                    raise OSError(f"Archive verification failed for {member['path']}")
        pending.replace(target)
        return index
    finally:
        pending.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("reports", type=Path)
    parser.add_argument("archive", type=Path)
    parser.add_argument("--baseline", default="fixed-recipe-matrix-v1")
    parser.add_argument("--only-baseline", action="store_true")
    parser.add_argument("--recorded-only", action="store_true", help="Skip attempts still awaiting a score record")
    parser.add_argument("--require-complete", action="store_true")
    args = parser.parse_args()
    reports, archive = args.reports.resolve(strict=True), args.archive.resolve()
    if archive.is_relative_to(reports) or reports.is_relative_to(archive):
        parser.error("Trace archive must be outside the run tree")
    archive.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(archive, 0o700)
    inventory_path = archive / "inventory.json"
    inventory = json.loads(inventory_path.read_text()) if inventory_path.is_file() else {}
    baseline_plan = set()
    baseline_scores = set()
    for run in sorted(suites(reports)):
        baseline = run.relative_to(reports).parts[:1] == (args.baseline,)
        if args.only_baseline and not baseline:
            continue
        if baseline and (run / "manifest.json").is_file():
            manifest = json.loads((run / "manifest.json").read_text())
            baseline_plan.update((task["id"], candidate["id"], repeat)
                                 for task in manifest["tasks"] for candidate in manifest["candidates"]
                                 for repeat in range(1, manifest["repeats"] + 1))
        for attempt in sorted((run / "trials").glob("*/*/*/attempt-*")):
            if not attempt.is_dir() or attempt.resolve() != attempt:
                continue
            record = attempt / "record.json"
            recorded = ordinary_file(attempt, record)
            if (baseline or args.recorded_only) and not recorded:
                continue
            relative = attempt.relative_to(reports)
            # Different report roots can reuse the same task and attempt paths.
            identity = hashlib.sha256(f"{TRACE_FORMAT_VERSION}\0".encode() + os.fsencode(attempt))
            if recorded:
                identity.update(b"\0")
                identity.update(record.read_bytes())
            namespace = identity.hexdigest()
            target = archive / namespace / relative.with_suffix(".tar.gz").name
            key = f"{namespace}/{relative.as_posix()}"
            if key not in inventory or not target.is_file():
                if (result := write_bundle(attempt, target, run)) is not None:
                    inventory[key] = {"archive": target.relative_to(archive).as_posix(),
                                      "files": len(result["members"]), "recorded": result["score_record"],
                                      "captures": sorted({row["capture"] for row in result["members"] if row["capture"]})}
            if baseline and recorded and key in inventory:
                info = json.loads(record.read_text())
                baseline_scores.add((info["task_id"], info["candidate_id"], info["repeat"]))
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=archive, delete=False) as stream:
        json.dump(inventory, stream, indent=2)
        stream.write("\n")
        temporary = Path(stream.name)
    temporary.replace(inventory_path)
    print(f"Archived {len(inventory)} attempts. Baseline {len(baseline_scores)}/24.")
    if args.require_complete and (len(baseline_plan) != 24 or baseline_scores != baseline_plan):
        raise SystemExit(f"Expected 24 matching archived baseline trials, found {len(baseline_scores)}")


if __name__ == "__main__":
    main()
