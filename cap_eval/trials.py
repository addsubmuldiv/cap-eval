from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import NamedTuple

from .native_usage import read_native_usage
from .storage import EvalError, now, read_json, write_json
from .usage import route_usage, validate_usage_details


VERDICTS = {"pass", "fail", "pending", "infra_error"}
VALID_VERDICTS = {"pass", "fail"}
TOKEN_FIELDS = ("input_tokens", "output_tokens")
CACHE_FIELDS = ("measured_input_tokens", "read_input_tokens")
ATTEMPT_NAME = re.compile(r"attempt-(\d{4,})")


class Slot(NamedTuple):
    task_id: str
    candidate_id: str
    repeat: int


@dataclass(frozen=True)
class Attempt:
    path: Path
    record: dict

    @property
    def verdict(self) -> str:
        judgment = self.record.get("judgment")
        return judgment["verdict"] if judgment else self.record["verdict"]


def slots(manifest: dict):
    for task in manifest["tasks"]:
        for repeat in range(1, manifest["repeats"] + 1):
            for candidate in manifest["candidates"]:
                yield Slot(task["id"], candidate["id"], repeat)


def slot_path(run_dir: Path, slot: Slot) -> Path:
    return run_dir / "trials" / slot.task_id / slot.candidate_id / str(slot.repeat)


def attempt_path(run_dir: Path, slot: Slot, number: int) -> Path:
    return slot_path(run_dir, slot) / f"attempt-{number:04d}"


def unknown_usage(reason: str) -> dict:
    return {"coverage": "unknown", "source": "not_reported", "by_model": {}, "reason": reason}


def validate_usage(value) -> dict:
    if not isinstance(value, dict) or value.get("coverage") not in ("complete", "partial", "unknown"):
        raise EvalError("Usage must specify complete, partial, or unknown coverage")
    if not isinstance(value.get("source"), str) or not value["source"].strip():
        raise EvalError("Usage must specify a nonempty source")
    if not isinstance(value.get("by_model"), dict):
        raise EvalError("Usage must contain a by_model mapping")
    for model, counts in value["by_model"].items():
        if not isinstance(model, str) or not model.strip() or not isinstance(counts, dict):
            raise EvalError("Usage model names must be nonempty and contain token counts")
        if any(type(counts.get(key)) is not int or counts[key] < 0 for key in TOKEN_FIELDS):
            raise EvalError(f"Usage counts for {model} must be nonnegative integers")
        if "cache" in counts:
            cache = counts["cache"]
            if not isinstance(cache, dict) or any(type(cache.get(key)) is not int for key in CACHE_FIELDS):
                raise EvalError(f"Cache usage counts for {model} must be integers")
            if not 0 <= cache["read_input_tokens"] <= cache["measured_input_tokens"] <= counts["input_tokens"]:
                raise EvalError(f"Cache use for {model} exceeds the corresponding input count")
    validate_usage_details(value)
    return value


def read_usage(path: Path) -> dict:
    if not path.is_file():
        return unknown_usage(f"No {path.name} was recorded")
    try:
        return validate_usage(read_json(path))
    except EvalError as exc:
        return unknown_usage(f"Invalid {path.name}: {exc}")


def candidate_usage(directory: Path, model: str, settings: dict, *, partial: bool = False) -> dict:
    usage = read_usage(directory / "usage.json")
    log = directory / "candidate.stdout.log"
    if "format" in settings and log.is_file():
        try:
            native = validate_usage(read_native_usage(log, {"model": model, **settings}, partial=partial))
        except (EvalError, OSError, ValueError) as exc:
            native = unknown_usage(f"Invalid native usage log: {exc}")
        if usage["coverage"] == "unknown" and (native["coverage"] != "unknown" or not usage.get("requests")):
            return native
        if native.get("reported_amounts") and not usage.get("reported_amounts"):
            usage = {**usage, "reported_amounts": native["reported_amounts"]}
    usage = route_usage(usage, settings)
    if partial and usage["coverage"] == "complete":
        usage = {
            **usage, "coverage": "partial" if usage["by_model"] else "unknown",
            "reason": "The candidate did not finish before usage coverage could be confirmed",
        }
    return usage


def evidence_path(value) -> PurePosixPath:
    if not isinstance(value, str) or not value or "\\" in value or ":" in value or "\0" in value:
        raise EvalError(f"Evidence must use a relative path: {value!r}")
    path = PurePosixPath(value)
    if path.is_absolute() or not path.parts or ".." in path.parts:
        raise EvalError(f"Evidence must use a relative path: {value!r}")
    return path


def evidence_list(values) -> list[str]:
    if not isinstance(values, list):
        raise EvalError("Evidence must be a list of relative paths")
    return list(dict.fromkeys(evidence_path(value).as_posix() for value in values))


def record_identity(manifest: dict, slot: Slot, number: int) -> dict:
    return {
        "schema_version": 1,
        "manifest_fingerprint": manifest["fingerprint"],
        "task_id": slot.task_id,
        "candidate_id": slot.candidate_id,
        "repeat": slot.repeat,
        "attempt": number,
    }


def interrupted_record(path: Path, identity: dict, manifest: dict) -> dict:
    reason = "Attempt was interrupted before its record was written"
    candidate = next(entry for entry in manifest["candidates"] if entry["id"] == identity["candidate_id"])
    script_usage = path / "verifier-script-usage.json"
    return {
        **identity,
        "source": "interrupted",
        "verdict": "infra_error",
        "reason": reason,
        "usage": candidate_usage(path, manifest["model"], candidate.get("usage", {}), partial=True),
        "verifier_usage": read_usage(path / "verifier-usage.json") if (path / "verifier-usage.json").exists() else None,
        **({"verifier_script_usage": read_usage(script_usage)} if script_usage.exists() else {}),
        "evidence": sorted(entry.name for entry in path.iterdir()),
    }


def read_attempts(run_dir: Path, manifest: dict, slot: Slot, *, finalize_interrupted=False) -> list[Attempt]:
    path = slot_path(run_dir, slot)
    if not path.exists():
        return []
    attempts = []
    for child in sorted(path.iterdir()):
        match = ATTEMPT_NAME.fullmatch(child.name)
        if not match:
            continue
        number = int(match[1])
        if number <= 0 or child.name != f"attempt-{number:04d}" or not child.is_dir():
            raise EvalError(f"Invalid attempt directory: {child}")
        identity = record_identity(manifest, slot, number)
        record_path = child / "record.json"
        if record_path.is_file():
            record = read_json(record_path)
            if not isinstance(record, dict) or any(record.get(key) != value for key, value in identity.items()):
                raise EvalError(f"Attempt identity differs from the manifest: {record_path}")
            if not isinstance(record.get("verdict"), str) or record["verdict"] not in VERDICTS:
                raise EvalError(f"Invalid attempt verdict: {record_path}")
            validate_usage(record.get("usage"))
            if record.get("verifier_usage") is not None:
                validate_usage(record["verifier_usage"])
            if record.get("verifier_script_usage") is not None:
                validate_usage(record["verifier_script_usage"])
            evidence_list(record.get("evidence", []))
        else:
            record = interrupted_record(child, identity, manifest)
            if finalize_interrupted:
                record["finished_at"] = now()
                write_json(record_path, record)
        judgment_path = child / "judgment.json"
        if judgment_path.is_file():
            judgment = read_json(judgment_path)
            if (not isinstance(judgment, dict) or not isinstance(judgment.get("verdict"), str)
                    or judgment["verdict"] not in VALID_VERDICTS
                    or record["verdict"] != "pending"
                    or any(judgment.get(key) != value for key, value in identity.items())):
                raise EvalError(f"Judgment does not match a pending attempt: {judgment_path}")
            evidence_list(judgment.get("evidence"))
            record["judgment"] = judgment
        attempts.append(Attempt(child, record))
    return sorted(attempts, key=lambda attempt: attempt.record["attempt"])


def next_attempt(attempts: list[Attempt]) -> int:
    return attempts[-1].record["attempt"] + 1 if attempts else 1
