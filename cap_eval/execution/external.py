from __future__ import annotations

import tempfile
from pathlib import Path
from uuid import uuid4

from ..accounting.native_usage import read_native_usage
from ..storage import EvalError, copy_pinned, json_digest, now, path_digest, read_json, write_json
from .trials import (
    VERDICTS, Attempt, Slot, attempt_path, evidence_list, next_attempt, read_attempts,
    record_identity,
)
from ..accounting.usage import route_usage, unknown_usage, usage_settings, validate_usage


def known_slot(manifest: dict, task_id, candidate_id, repeat) -> Slot:
    if not isinstance(task_id, str) or not isinstance(candidate_id, str) or type(repeat) is not int:
        raise EvalError("A result needs a task_id, candidate_id, and integer repeat")
    slot = Slot(task_id, candidate_id, repeat)
    if (not 1 <= repeat <= manifest["repeats"]
            or not any(task["id"] == task_id for task in manifest["tasks"])
            or not any(candidate["id"] == candidate_id for candidate in manifest["candidates"])):
        raise EvalError(f"Trial is outside the run manifest: {slot.task_id}/{slot.candidate_id}/{slot.repeat}")
    return slot


def source_evidence(base: Path, names: list[str]) -> list[tuple[str, Path, str]]:
    sources = []
    for name in names:
        path = (base / name).resolve()
        if not path.is_relative_to(base) or not path.exists():
            raise EvalError(f"Import evidence must exist inside the envelope directory: {name}")
        sources.append((name, path, path_digest(path)))
    return sources


def prepare_import(records: list, manifest: dict, run_dir: Path, envelope_dir: Path) -> list:
    planned = []
    by_slot: dict[Slot, list[Attempt]] = {}
    for result in records:
        if (not isinstance(result, dict) or not isinstance(result.get("verdict"), str)
                or result["verdict"] not in VERDICTS):
            raise EvalError("Imported record must contain a verdict of pass, fail, pending, verification_error, or infra_error")
        if result.get("manifest_fingerprint", manifest["fingerprint"]) != manifest["fingerprint"]:
            raise EvalError("Imported record refers to a different manifest")
        slot = known_slot(manifest, result.get("task_id"), result.get("candidate_id"), result.get("repeat"))
        candidate = next(entry for entry in manifest["candidates"] if entry["id"] == slot.candidate_id)
        route = candidate.get("usage", {})
        names = evidence_list(result.get("evidence", []))
        native = None
        if "native_usage" in result:
            if "usage" in result:
                raise EvalError("Specify either usage or native_usage for an imported result")
            native = usage_settings(result["native_usage"], input_file=True)
            names = evidence_list([*names, native["file"]])
        sources = source_evidence(envelope_dir, names)
        digest = json_digest({"record": result, "evidence": [(name, sha256) for name, _, sha256 in sources]})
        if slot not in by_slot:
            by_slot[slot] = read_attempts(run_dir, manifest, slot)
        attempts = by_slot[slot]
        if any(attempt.record.get("import_digest") == digest for attempt in attempts):
            continue
        if attempts and attempts[-1].verdict != "infra_error":
            raise EvalError(f"Cannot replace an existing result for {slot.task_id}/{slot.candidate_id}/{slot.repeat}")
        if native is not None:
            log = (envelope_dir / native["file"]).resolve()
            if not log.is_file():
                raise EvalError("native_usage.file must refer to a file")
            usage = read_native_usage(
                log, {"model": candidate.get("model", manifest["model"]), **route, **native}, partial=native.get("partial", False),
            )
        elif "usage" in result:
            usage = route_usage(validate_usage(result["usage"]), route)
            usage = {key: value for key, value in usage.items() if key != "pricing"}
        else:
            usage = unknown_usage("No imported usage was reported")
        validate_usage(usage)
        verifier_usage = result.get("verifier_usage")
        if verifier_usage is not None:
            validate_usage(verifier_usage)
        number = next_attempt(attempts)
        path = attempt_path(run_dir, slot, number)
        record = {
            **record_identity(manifest, slot, number),
            "source": "import",
            "import_digest": digest,
            "imported_at": now(),
            "verdict": result["verdict"],
            "reason": result.get("reason"),
            "usage": usage,
            "verifier_usage": verifier_usage,
            "evidence": ["source-record.json", *(f"imported/{name}" for name, _, _ in sources)],
        }
        if "isolation" in result and not isinstance(result["isolation"], dict):
            raise EvalError("Imported isolation must be a receipt mapping")
        for key in ("execution", "verification", "isolation", "verifier_execution", "started_at", "finished_at"):
            if key in result:
                record[key] = result[key]
        attempts.append(Attempt(path, record))
        planned.append((path, record, result, sources))
    return planned


def import_results(run_dir: Path, manifest: dict, envelope_path: Path) -> int:
    envelope_path = envelope_path.resolve()
    envelope = read_json(envelope_path)
    if not isinstance(envelope, dict) or envelope.get("manifest_fingerprint") != manifest["fingerprint"]:
        raise EvalError("Import envelope must match the run manifest fingerprint")
    records = envelope.get("records")
    if not isinstance(records, list) or not records:
        raise EvalError("Import envelope needs a nonempty records list")
    planned = prepare_import(records, manifest, run_dir, envelope_path.parent)
    if not planned:
        return 0
    with tempfile.TemporaryDirectory(dir=run_dir, prefix=".import-") as staging:
        staged = []
        for index, (path, record, result, sources) in enumerate(planned):
            attempt = Path(staging) / str(index)
            attempt.mkdir()
            for name, source, digest in sources:
                copy_pinned(source, attempt / "imported" / name, digest)
            write_json(attempt / "source-record.json", result)
            write_json(attempt / "record.json", record)
            staged.append((attempt, path))
        for source, destination in staged:
            destination.parent.mkdir(parents=True, exist_ok=True)
            source.rename(destination)
    return len(planned)


def judge(
    run_dir: Path, manifest: dict, slot: Slot, verdict: str, reason: str | None, files: list[Path],
) -> None:
    attempts = read_attempts(run_dir, manifest, slot)
    if not attempts or attempts[-1].verdict != "pending":
        raise EvalError("Manual judgment requires a pending trial")
    attempt = attempts[-1]
    sources = []
    for path in files:
        path = path.resolve()
        if not path.is_file():
            raise EvalError(f"Judgment evidence must be a file: {path}")
        sources.append((path, path_digest(path)))
    evidence = attempt.path / f"judgment-evidence-{uuid4().hex[:8]}"
    evidence.mkdir()
    names = []
    for index, (path, digest) in enumerate(sources, 1):
        name = evidence / f"{index}-{path.name}"
        copy_pinned(path, name, digest)
        names.append(name.relative_to(attempt.path).as_posix())
    judgment = {
        **record_identity(manifest, slot, attempt.record["attempt"]),
        "source": "manual",
        "verdict": verdict,
        "reason": reason,
        "judged_at": now(),
        "evidence": names,
    }
    write_json(attempt.path / "judgment.json", judgment)
