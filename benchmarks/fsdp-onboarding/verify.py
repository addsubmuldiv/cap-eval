"""Judge cooperative rank observations on the host after the offline trainer exits."""

import argparse
import copy
import json
import math
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile

import yaml
from observer_support import check_sft_labels, json_read, json_write
from recipe import fixed_recipe, public_training_recipe, recipe_fields

from weights import digest


class InvalidSubmission(ValueError):
    def __init__(self, message, *, invalid_fields=()):
        super().__init__(message)
        self.invalid_fields = list(invalid_fields)


OUTPUT_MARKER = ".fsdp-verifier-output"
MAX_RANK_BYTES = 1024 * 1024


def finite(number):
    return (type(number) is int and -(2**63) <= number < 2**63
            or type(number) is float and math.isfinite(number))


def finding(code, message, *, rank=None, expected, observed):
    return {"code": code, "message": message, "rank": rank, "expected": expected, "observed": observed}


def judge(task, reports):
    findings = []
    if len(reports) != task["ranks"]:
        return [finding("rank_reports", f"Expected {task['ranks']} rank reports; received {len(reports)}",
                        expected={"count": task["ranks"]}, observed={"count": len(reports)})]
    for rank, report in enumerate(reports):
        def reject(code, message, expected, observed):
            findings.append(finding(code, f"rank {rank}: {message}", rank=rank,
                                    expected=expected, observed=observed))

        observed_rank, world_size = report.get("rank"), report.get("world_size")
        if type(observed_rank) is not int or observed_rank != rank or type(world_size) is not int or world_size != task["ranks"]:
            reject("topology", "wrong distributed topology", {"rank": rank, "world_size": task["ranks"]},
                   {"rank": report.get("rank"), "world_size": report.get("world_size")})
        if report.get("official_weights") is not True or report.get("model_type") != task["model_type"]:
            reject("checkpoint", "wrong model architecture or missing official weight load",
                   {"official_weights": True, "model_type": task["model_type"]},
                   {"official_weights": report.get("official_weights"), "model_type": report.get("model_type")})
        if report.get("layers") != task["layers"]:
            reject("model_layers", f"expected {task['layers']} model layers",
                   {"layers": task["layers"]}, {"layers": report.get("layers")})
        sharded = report.get("sharded_modules")
        if task["ranks"] > 1 and (type(sharded) is not int or sharded < 1):
            reject("fsdp_sharding", "no FSDP2 modules were actually applied",
                   {"min_sharded_modules": 1}, {"sharded_modules": report.get("sharded_modules")})
        if report.get("optimizer_steps") != task["steps"]:
            reject("optimizer_steps", "optimizer step count differs",
                   {"steps": task["steps"]}, {"steps": report.get("optimizer_steps")})
        batches = report.get("probe_batches")
        audit = report.get("sft_labels")
        audit = audit if isinstance(audit, dict) else {}
        expected = {"probe_batches": len(batches or ()), "training_batches": task["steps"], "first_error": None}
        if audit != expected or not expected["probe_batches"]:
            detail = audit.get("first_error") or "missing or incomplete label audit"
            reject("sft_labels", f"assistant-only SFT labels: {detail}", expected, audit)
        if task.get("official_chat_template") is True:
            template = report.get("official_chat_template")
            template = template if isinstance(template, dict) else {}
            if template != expected or not expected["probe_batches"]:
                detail = template.get("first_error") or "missing or incomplete template audit"
                reject("official_chat_template", f"official chat template: {detail}", expected, template)
        steps = report.get("metrics", [])
        logged_steps = [step.get("step") for step in steps]
        if logged_steps != list(range(1, task["steps"] + 1)):
            reject("step_metrics", "missing or duplicated optimizer step metrics",
                   {"first_step": 1, "last_step": task["steps"]},
                   {"count": len(logged_steps), "steps": logged_steps[:task["steps"]]})
        for step in steps:
            loss, grad_norm = step.get("loss"), step.get("grad_norm")
            if not finite(loss) or not finite(grad_norm) or grad_norm < 0:
                reject("nonfinite_metrics", "invalid loss or gradient norm",
                       {"finite_loss": True, "finite_grad_norm": True, "min_grad_norm": 0},
                       {"step": step.get("step"), "loss": loss if finite(loss) else None,
                        "grad_norm": grad_norm if finite(grad_norm) else None})
                break
        if "recipe" in task:
            workload = report.get("workload")
            expected_counts = {"training": task["steps"], "probe": len(batches or ())}
            if not isinstance(workload, dict) or any(
                not isinstance(ids := workload.get(kind), list) or len(ids) != count
                or any(not isinstance(identity, str) or re.fullmatch(r"[0-9a-f]{64}", identity) is None
                       for identity in ids)
                for kind, count in expected_counts.items()
            ):
                reject("workload_evidence", "missing actual batch fingerprints", expected_counts, {})
            if any(not finite(step.get("step_seconds")) or step["step_seconds"] <= 0 for step in steps):
                reject("step_timing", "missing positive native step times", {"step_seconds": ">0"}, {})
        before, after = report.get("loss_before"), report.get("loss_after")
        drop = (before - after) / before if finite(before) and finite(after) and before > 0 else None
        if not finite(drop) or after < 0 or after >= before or drop < task["min_relative_drop"]:
            reject("probe_loss_drop", "fixed-batch loss did not decrease enough",
                   {"min_relative_drop": task["min_relative_drop"], "loss_must_decrease": True},
                   {"loss_before": before if finite(before) else None,
                    "loss_after": after if finite(after) else None, "relative_drop": drop if finite(drop) else None})
        same_batches = batches == report.get("probe_batches_after")
        if not batches or not same_batches:
            reject("probe_batches", "mismatched fixed-batch probe", {"nonempty": True, "same_batches": True},
                   {"nonempty": bool(batches), "same_batches": same_batches})
        if task["modality"] == "vision" and report.get("vision_forward") is not True:
            reject("vision_forward", "visual branch was not executed during training",
                   {"vision_forward": True}, {"vision_forward": report.get("vision_forward")})
        counts = ("base_trainable", "base_changed") if task["mode"] == "lora" else ("adapters", "frozen_base")
        observed = {key: report.get(key) for key in counts}
        if any(type(count) is not int or count != 0 for count in observed.values()):
            message = ("LoRA run did not freeze base weights" if task["mode"] == "lora"
                       else "full training did not enable all base parameters")
            reject("trainable_parameters", message, dict.fromkeys(counts, 0), observed)
    update = "adapter_changed" if task["mode"] == "lora" else "base_changed"
    updates = [report.get(update) for report in reports]
    if not all(type(count) is int and count >= 0 for count in updates) or not any(updates):
        findings.append(finding("parameter_updates", "No update observed in the required trainable parameters",
                                expected={"parameter_group": update, "min_updated": 1},
                                observed={"parameter_group": update, "counts_by_rank": updates}))
    return findings


def read_submission(path):
    if path.is_symlink() or not path.is_file() or path.stat().st_size > 2_000_000:
        raise InvalidSubmission("Deliver onboarding.yaml at the FSDPTraining repository root",
                                invalid_fields=["onboarding.yaml"])
    try:
        config = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (UnicodeError, yaml.YAMLError, RecursionError) as error:
        raise InvalidSubmission(f"Invalid onboarding.yaml: {error}", invalid_fields=["onboarding.yaml"]) from error
    if not isinstance(config, dict):
        raise InvalidSubmission("onboarding.yaml must contain a configuration mapping",
                                invalid_fields=["onboarding.yaml"])
    invalid = []

    def mapping(parent, key, parent_path="", *, required=True):
        if parent is None or (not required and key not in parent):
            return None
        value = parent.get(key)
        if not isinstance(value, dict):
            invalid.append(f"{parent_path}{key}")
            return None
        return value

    mapping(config, "model")
    training = mapping(config, "training")
    data = mapping(config, "data")
    dataset = mapping(data, "dataset_param", "data.")
    parallel = mapping(config, "parallel")
    plan = mapping(parallel, "fsdp_plan", "parallel.")
    mapping(training, "lora", "training.", required=False)
    mapping(data, "dataloader_param", "data.", required=False)
    for key in ("basic_parameters", "preprocess_parameters"):
        mapping(dataset, key, "data.dataset_param.", required=False)
    if plan is not None:
        modules = plan.get("apply_modules")
        if not isinstance(modules, list) or not modules or not all(
            isinstance(module, str) and module.strip() for module in modules
        ):
            invalid.append("parallel.fsdp_plan.apply_modules")
    if invalid:
        raise InvalidSubmission("Missing or invalid onboarding.yaml fields: " + ", ".join(invalid),
                                invalid_fields=invalid)
    return config


def materialize_visual_probe(source, out):
    """Resolve the frozen probe's image references for loaders with a fixed image root."""
    source = source.resolve(strict=True)
    directory = source.parent
    assets = json_read(directory / "manifest.json")["files"]
    rows = json_read(source)
    if not isinstance(rows, list):
        raise OSError("Expected a list of frozen visual probe samples")
    for row in rows:
        if not isinstance(row, dict):
            raise OSError("Expected each frozen visual probe sample to be a mapping")
        references = row.get("images", [])
        if not isinstance(references, list) or any(not isinstance(name, str) or not name for name in references):
            raise OSError("Expected a list of frozen visual probe image paths")
        resolved = []
        for name in references:
            path = (directory / name).resolve()
            if (not path.is_relative_to(directory) or path.relative_to(directory).as_posix() not in assets
                    or not path.is_file()):
                raise OSError(f"Visual probe image is outside the frozen assets: {name}")
            resolved.append(str(path))
        if "images" in row:
            row["images"] = resolved
    destination = out / "resolved-probe.json"
    json_write(destination, rows)
    return destination


def pinned_config(repo, task, out):
    frozen = fixed_recipe(task)
    supplied = read_submission(repo / "onboarding.yaml")
    if frozen is not None and (fields := recipe_fields(frozen, supplied)):
        raise InvalidSubmission("onboarding.yaml differs from the frozen training recipe: " + ", ".join(fields[:12]),
                                invalid_fields=fields)
    probe_source = Path(task["probe"])
    probe_dataset = materialize_visual_probe(probe_source, out) if task.get("modality") == "vision" else probe_source
    try:
        config = public_training_recipe(frozen if frozen is not None else supplied, task,
                                        cache_dir=f"/tmp/capeval-data-cache/{Path(task['data']).stem}")
        probe = copy.deepcopy(config["data"]["dataset_param"])
        probe["basic_parameters"].update(dataset=str(probe_dataset), dataset_dir=str(probe_source.parent),
                                         cache_dir=f"/tmp/capeval-data-cache/{probe_source.stem}")
        config["data"]["val_dataset_param"] = probe
    except (AttributeError, TypeError) as error:
        raise InvalidSubmission(f"Invalid onboarding.yaml: {error}", invalid_fields=["onboarding.yaml"]) from error
    path = out / "effective.yaml"
    path.write_text(yaml.safe_dump(config, allow_unicode=True), encoding="utf-8")
    return path


def validate_dataset_manifest(manifest, expected):
    if digest(manifest) != expected:
        raise OSError("Dataset manifest changed after task preparation")
    document = json_read(manifest)
    for name, checksum in document["files"].items():
        path = (manifest.parent / name).resolve()
        if not path.is_relative_to(manifest.parent.resolve()) or not path.is_file() or digest(path) != checksum:
            raise OSError(f"Fixed dataset file differs: {name}")
    actual = {p.relative_to(manifest.parent).as_posix() for p in manifest.parent.rglob("*")
              if p.is_file() or p.is_symlink()}
    if actual != {*document["files"], manifest.name}:
        raise OSError("Dataset directory contains files outside the frozen manifest")
    return document


def validate_assets(task):
    weights = Path(task["weights"])
    if not weights.is_absolute() or not (weights / "manifest.json").is_file():
        raise OSError("Official weights are not staged")
    manifest = json_read(weights / "manifest.json")
    if digest(weights / "manifest.json") != task["weights_sha256"]:
        raise OSError("Weight manifest changed after task preparation")
    if manifest["model"] != task["model"] or not manifest["revision"].startswith(task["revision"]):
        raise OSError("Cached model revision differs from the task")
    files = set()
    for row in manifest["files"]:
        relative = Path(row["path"])
        path = weights / relative
        if (relative.is_absolute() or ".." in relative.parts or relative in files or path.is_symlink()
                or path.resolve() != weights.resolve() / relative or not path.is_file()
                or path.stat().st_size != row["size"] or digest(path) != row["sha256"]):
            raise OSError(f"Missing or altered weight file: {relative}")
        files.add(relative)
    actual = {p.relative_to(weights) for p in weights.rglob("*") if p.is_file() or p.is_symlink()}
    if files | {Path("manifest.json")} != actual:
        raise OSError("Weight directory contains files outside the frozen manifest")
    config = json_read(weights / "config.json")
    if config["model_type"] != task["model_type"]:
        raise OSError("Official config has a different architecture than the task")
    for key in ("data", "probe"):
        path = Path(task[key])
        if not path.is_file() or digest(path) != task[f"{key}_sha256"]:
            raise OSError(f"Fixed {key} input is missing or changed")
    data = Path(task["data"]).resolve()
    probe = Path(task["probe"]).resolve()
    public = validate_dataset_manifest(data.with_name("manifest.json"), task["dataset_manifest_sha256"])
    if "probe_manifest_sha256" in task:
        if probe.is_relative_to(data.parent):
            raise OSError("Final verification probes are staged within the candidate data directory")
        private = validate_dataset_manifest(probe.with_name("manifest.json"), task["probe_manifest_sha256"])
        if set(public["row_indices"]).intersection(private["row_indices"]):
            raise OSError("Final verification probe samples overlap candidate training samples")
    return {"weights_manifest_sha256": task["weights_sha256"], "weight_files_verified": len(files)}


def prepare_template_reference(task, out):
    if task.get("official_chat_template") is not True:
        return
    from isolation import CANN_ENV

    script = Path(__file__).with_name("template_audit.py")
    environment = {key: value for key, value in os.environ.items() if key not in {"PYTHONHOME", "PYTHONPATH"}}
    # Rendering the published tokenizer template only needs CPU libraries.
    environment.update(HF_HUB_OFFLINE="1", TORCH_DEVICE_BACKEND_AUTOLOAD="0")
    with tempfile.TemporaryDirectory(prefix="fsdp-template-") as staging:
        task_path = Path(staging) / "task.json"
        json_write(task_path, task)
        try:
            # Transformers may still import torch_npu while resolving the tokenizer's model config.
            command = ["/bin/bash", "-c", CANN_ENV, "template", task["python"], str(script),
                       str(task_path), str(out / "template-reference.json")]
            result = subprocess.run(command,
                                    cwd=script.parent, env=environment, capture_output=True, text=True, timeout=120)
        except subprocess.TimeoutExpired:
            raise ValueError("Timed out rendering the published chat template") from None
    if result.returncode:
        (out / "template-setup.log").write_text(result.stderr, encoding="utf-8")
        raise ValueError("Could not render the published chat template. See template-setup.log")


def train(repo, task, config, out):
    from isolation import run_container, verifier_command

    ranks = out / "rank-output"
    ranks.mkdir()
    controls = [config]
    if task["modality"] == "vision":
        controls.append(out / "resolved-probe.json")
    extra_env = {"FSDP_VERIFY_FIXED_RECIPE": "1" if "recipe" in task else "0",
                 "FSDP_OBSERVE_TEMPLATE_REFERENCE": ""}
    if task.get("official_chat_template") is True:
        reference = out / "template-reference.json"
        controls.append(reference)
        extra_env["FSDP_OBSERVE_TEMPLATE_REFERENCE"] = str(reference)
    docker, name, argv = verifier_command(task, repo, out.parent, "observe.py", [str(config)],
                                          controls=controls, ranks=ranks, extra_env=extra_env)
    with (out / "training.log").open("xb") as log:
        try:
            return run_container(argv, docker, name, log=log, timeout=task["train_timeout"])
        except subprocess.TimeoutExpired:
            raise InvalidSubmission("Native short training ran out of time") from None


class InvalidRank(ValueError):
    pass


def parse_rank(path, task):
    """Open only small regular files from a stopped container, without following links."""
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > MAX_RANK_BYTES:
        raise InvalidRank(f"Invalid rank file type, link count or size: {path.name}")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    with os.fdopen(os.open(path, flags), "rb") as stream:
        opened = os.fstat(stream.fileno())
        if not os.path.samestat(info, opened) or opened.st_nlink != 1:
            raise InvalidRank(f"Rank file changed before sealing: {path.name}")
        raw = stream.read(MAX_RANK_BYTES + 1)
    if len(raw) > MAX_RANK_BYTES:
        raise InvalidRank(f"Rank file exceeds the size limit: {path.name}")

    def unique(pairs):
        value = dict(pairs)
        if len(value) != len(pairs):
            raise InvalidRank(f"Duplicate JSON fields: {path.name}")
        return value

    try:
        report = json.loads(raw.decode("utf-8"), object_pairs_hook=unique)
    except (UnicodeError, ValueError, RecursionError) as error:
        raise InvalidRank(f"Malformed rank JSON: {path.name}") from error
    counters = ("rank", "world_size", "layers", "sharded_modules", "optimizer_steps", "adapters",
                "base_trainable", "frozen_base", "base_changed", "adapter_changed")
    booleans = ("official_weights", "vision_forward")
    scalars = ("loss_before", "loss_after")
    vectors = ("probe_batches", "probe_batches_after")
    fixed_recipe_task = "recipe" in task
    template_task = task.get("official_chat_template") is True
    expected = {*counters, *booleans, *scalars, *vectors, "metrics", "sft_labels", "model_type"}
    if fixed_recipe_task:
        expected.add("workload")
    if template_task:
        expected.add("official_chat_template")

    def counter(value):
        return type(value) is int and 0 <= value < 2**63

    def scalar(value):
        return value is None or finite(value)

    def valid_audit(audit):
        return (isinstance(audit, dict) and audit.keys() == {"probe_batches", "training_batches", "first_error"}
                and counter(audit["probe_batches"]) and counter(audit["training_batches"])
                and (audit["first_error"] is None
                     or isinstance(audit["first_error"], str) and len(audit["first_error"]) <= 2048))

    if not isinstance(report, dict) or report.keys() != expected:
        raise InvalidRank(f"Unexpected rank fields: {path.name}")
    if (not all(counter(report[k]) for k in counters) or not all(type(report[k]) is bool for k in booleans)
            or not all(scalar(report[k]) for k in scalars)
            or not isinstance(report["model_type"], str) or len(report["model_type"]) > 200):
        raise InvalidRank(f"Invalid scalar rank observation: {path.name}")
    for key in vectors:
        values = report[key]
        if (not isinstance(values, list) or len(values) > 4096
                or not all(isinstance(v, str) and re.fullmatch("[0-9a-f]{64}", v) for v in values)):
            raise InvalidRank(f"Invalid fixed-probe digests: {path.name}")
    metric_keys = {"step", "loss", "grad_norm", "step_seconds"} if fixed_recipe_task else {"step", "loss", "grad_norm"}
    metrics = report["metrics"]
    if (not isinstance(metrics, list) or len(metrics) > task["steps"]
            or not all(isinstance(s, dict) and s.keys() == metric_keys
                       and counter(s["step"]) and scalar(s["loss"]) and scalar(s["grad_norm"])
                       and (not fixed_recipe_task or scalar(s["step_seconds"])) for s in metrics)):
        raise InvalidRank(f"Invalid step metrics: {path.name}")
    if not valid_audit(report["sft_labels"]):
        raise InvalidRank(f"Invalid SFT label observations: {path.name}")
    if template_task and not valid_audit(report["official_chat_template"]):
        raise InvalidRank(f"Invalid official chat template observations: {path.name}")
    if fixed_recipe_task:
        workload = report["workload"]
        if (not isinstance(workload, dict) or workload.keys() != {"training", "probe"}
                or any(not isinstance(workload[k], list) or len(workload[k]) > 4096
                       or not all(v is None or (isinstance(v, str) and re.fullmatch("[0-9a-f]{64}", v))
                                  for v in workload[k])
                       for k in ("training", "probe"))):
            raise InvalidRank(f"Invalid workload fingerprints: {path.name}")
    return report


def sealed_reports(out, task):
    supplied = out / "rank-output"
    expected = [f"rank-{rank}.json" for rank in range(task["ranks"])]
    if supplied.is_symlink() or not supplied.is_dir():
        raise InvalidRank("Missing rank output directory")
    with os.scandir(supplied) as entries:
        for entry in entries:
            if entry.name not in expected:
                raise InvalidRank("Unexpected file in rank output")
    sealed = out / "sealed-ranks"
    sealed.mkdir(mode=0o700)
    reports = []
    for name in expected:
        try:
            report = parse_rank(supplied / name, task)
        except FileNotFoundError:
            raise InvalidRank(f"Missing rank output: {name}") from None
        path = sealed / name
        json_write(path, report)
        path.chmod(0o444)
        reports.append(json_read(path))
    return reports


def training_failure(log, returncode):
    rank_prefix = re.compile(r"^\s*\[rank(\d+)\]:\s*")
    stage_marker = re.compile(r"\[fsdp-observe rank=(\d+)\] stage=(\w+)$")
    frame_pattern = re.compile(r'File "([^"]+)", line (\d+), in (.*)$')
    exception = re.compile(r"[\w.]*(?:Error|Exception):\s+.+")
    npu_code = re.compile(r"\b(?:E[A-Z]\d{4}|ERR\d{5})\b")
    unconnected = re.compile(r"unconnected ranks:\s*\"?\[([\d,\s]+)\]", re.IGNORECASE)
    stages, frames = {}, {}
    first = None
    with log.open(encoding="utf-8", errors="replace") as stream:
        for line_number, line in enumerate(stream, 1):
            if first and line_number > first["log_line"] + 5:
                break
            prefix = rank_prefix.match(line)
            rank = int(prefix[1]) if prefix else None
            message = line[prefix.end():].strip() if prefix else line.strip()
            if marker := stage_marker.fullmatch(message):
                stages[int(marker[1])] = marker[2]
                continue
            if message.startswith("Traceback (most recent call last):"):
                frames.pop(rank, None)
                continue
            if frame := frame_pattern.fullmatch(message):
                frames[rank] = {"file": frame[1], "line": int(frame[2]), "function": frame[3]}
                continue
            code = npu_code.search(message)
            if code and code[0] == "ERR99999":
                code = None
            native_exception = exception.fullmatch(message) and not message.startswith("torch.distributed.elastic.")
            if first is None and (native_exception or code):
                first = finding(code[0] if code else "trainer_exit", message[:400], rank=rank,
                                expected={"returncode": 0}, observed={"returncode": returncode})
                first.update(stage=stages.get(rank, "training"), log_line=line_number, frame=frames.get(rank))
                if "hcclCommInit" in message or first["code"] == "EI0015":
                    first["stage"] = "distributed_initialization"
            if first and code and first["rank"] == rank:
                first["code"] = code[0]
                first["observed"]["npu_error"] = message[:400]
                first["observed"]["npu_log_line"] = line_number
                if ranks := unconnected.search(message):
                    first["observed"]["unconnected_ranks"] = [int(value) for value in re.findall(r"\d+", ranks[1])]
                if not code[0].startswith("ERR"):
                    break
    if first is not None:
        return first
    return {"stage": "training", **finding("trainer_exit",
            f"Native trainer exited with code {returncode}; see training.log",
            expected={"returncode": 0}, observed={"returncode": returncode})}


def receipt(verdict, reason, *, diagnostic=None, errors=(), ranks=(), trainer_returncode=None):
    return {"schema_version": 1, "verdict": verdict, "reason": reason,
            "trainer_returncode": trainer_returncode,
            "evidence_trust": "cooperative", "diagnostic": diagnostic, "errors": list(errors), "ranks": list(ranks)}


def setup_failure(error):
    reason = str(error)
    diagnostic = {"stage": "setup", "attribution": "infrastructure", **finding(
        "verification_setup", reason, expected={"ready": True}, observed={"ready": False})}
    return receipt("infra_error", reason, diagnostic=diagnostic, errors=[reason])


def check(task, repo, out):
    config = pinned_config(repo, task, out)
    prepare_template_reference(task, out)
    try:
        returncode = train(repo, task, config, out)
    except InvalidSubmission as error:
        reason = str(error)
        diagnostic = {"stage": "training", "attribution": "unknown", **finding(
            "training_timeout", reason, expected={"timeout_seconds": task["train_timeout"]},
            observed={"timed_out": True})}
        return receipt("fail", reason, diagnostic=diagnostic, errors=[reason])
    if returncode == 70:
        raise OSError("The offline training container could not start; see training.log")
    if returncode:
        diagnostic = {**training_failure(out / "training.log", returncode), "attribution": "unknown"}
        return receipt("fail", diagnostic["message"], diagnostic=diagnostic, errors=[diagnostic["message"]],
                       trainer_returncode=returncode)
    try:
        reports = sealed_reports(out, task)
    except InvalidRank as error:
        reason = str(error)
        diagnostic = {"stage": "acceptance", "attribution": "unknown", **finding(
            "rank_evidence", reason, expected={"ranks": task["ranks"]}, observed={"valid": False})}
        return receipt("fail", reason, diagnostic=diagnostic, errors=[reason], trainer_returncode=returncode)
    findings = judge(task, reports)
    if not findings:
        drop = 100 * min((r["loss_before"] - r["loss_after"]) / r["loss_before"] for r in reports)
        result = {**receipt("pass", "Verified short training", ranks=reports, trainer_returncode=returncode),
                  "metrics": {"min_rank_probe_loss_drop_percent": drop, "optimizer_steps": task["steps"]}}
        if "recipe" in task:
            result["recipe_sha256"] = task["recipe_sha256"]
        return result
    primary = next((issue for issue in findings if issue["code"] in {"sft_labels", "official_chat_template"}),
                   findings[0])
    diagnostic = {"stage": "acceptance", "attribution": "unknown", **primary}
    errors = [item["message"] for item in findings]
    return receipt("fail", diagnostic["message"], diagnostic=diagnostic, errors=errors, ranks=reports,
                   trainer_returncode=returncode)


def host_verdict(task, repo, out):
    if repo.is_relative_to(out):
        raise ValueError("Verification output must not contain the training repository")
    out.mkdir(parents=True, exist_ok=True)
    if out.is_symlink() or any(out.iterdir()):
        raise ValueError("Verification requires an empty host-owned output directory")
    (out / OUTPUT_MARKER).touch(exist_ok=False)
    try:
        result = check(task, repo, out)
    except InvalidSubmission as error:
        reason = str(error)
        diagnostic = {"stage": "submission", "attribution": "submission", **finding(
            "onboarding_config", reason, expected={"path": "onboarding.yaml", "valid": True},
            observed={"exists": (repo / "onboarding.yaml").is_file(), "valid": False,
                      "invalid_fields": error.invalid_fields})}
        result = receipt("fail", reason, diagnostic=diagnostic, errors=[reason])
    except (OSError, KeyError, TypeError, ValueError, subprocess.SubprocessError) as error:
        result = setup_failure(error)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("check",))
    parser.add_argument("--task", required=True, type=Path)
    parser.add_argument("--repo", required=True, type=Path)
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args()
    out = args.out.absolute()
    if out.is_symlink() or out.exists() and (not out.is_dir() or any(out.iterdir())):
        parser.error("Verification requires an empty host-owned output directory")
    out.mkdir(parents=True, exist_ok=True)
    try:
        task = json_read(args.task)
        validate_assets(task)
        result = host_verdict(task, args.repo.resolve(), out)
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
        result = setup_failure(error)
    json_write(out / "verdict.json", result)
    print(result["reason"], flush=True)
    return {"pass": 0, "fail": 1, "infra_error": 70}[result["verdict"]]


if __name__ == "__main__":
    sys.exit(main())
