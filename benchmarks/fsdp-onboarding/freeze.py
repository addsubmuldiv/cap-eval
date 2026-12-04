"""Produce a run manifest bound to staged cases and the MindSpeed source snapshot."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import re

import yaml

from recipe import CONTRACT, fixed_recipe


MIND_SOURCE_FILES = (
    "core/runner", "core/workflow", "plugins/model-migration/workflows/fsdp-training-onboarding.yaml",
    "plugins/model-migration/agents/fsdp-training-developer", "plugins/model-migration/gates/fsdp_training_onboarding.py",
    "plugins/model-migration/gates/fsdp_training_development.py",
    "plugins/model-migration/gates/fsdp_training_development_observe.py",
    "skills/model-migration/llm-mm/fsdp-training-onboarding", "catalog/plugins.yaml",
)


def workflow_digest(source):
    checksum = hashlib.sha256()
    for name in MIND_SOURCE_FILES:
        item = source / name
        if not item.exists():
            raise OSError(f"Missing workflow artifact: {item}")
        files = sorted(item.rglob("*.py")) if name.startswith("core/") else (
            sorted(path for path in item.rglob("*") if path.is_file()) if item.is_dir() else [item])
        for path in files:
            checksum.update(path.relative_to(source).as_posix().encode("utf-8") + b"\0")
            checksum.update(hashlib.sha256(path.read_bytes()).digest())
    return checksum.hexdigest()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--assets", type=Path, required=True)
    parser.add_argument("--workflow-source", type=Path, required=True)
    parser.add_argument("--candidate-image", default=os.environ.get("FSDP_CANDIDATE_DOCKER_IMAGE"))
    parser.add_argument("--repeats", type=int, default=1)
    parser.add_argument("--candidate", action="append", metavar="ID",
                        help="Freeze only selected candidates when reusing scores from the same tasks")
    parser.add_argument("--moe-timeout", type=int)
    parser.add_argument("--output-name", default="eval.local.yaml")
    parser.add_argument("--allow-legacy-recipe", action="store_true",
                        help="Replay old tasks whose submission supplied its own recipe")
    parser.add_argument("tasks", nargs="+")
    args = parser.parse_args()
    if args.repeats < 1:
        parser.error("Repeat count must be positive")
    if Path(args.output_name).name != args.output_name:
        parser.error("Generated config must be next to eval.yaml")
    here = Path(__file__).resolve().parent
    suite = yaml.safe_load((here / "eval.yaml").read_text(encoding="utf-8"))
    if args.candidate:
        candidates = set(args.candidate)
        suite["candidates"] = [item for item in suite["candidates"] if item["id"] in candidates]
        if len(suite["candidates"]) != len(candidates):
            parser.error("Unknown candidate ID")
    tasks = set(args.tasks)
    suite["tasks"] = [task for task in suite["tasks"] if task["id"] in tasks]
    if len(suite["tasks"]) != len(tasks):
        parser.error("Unknown task ID")
    if any(task.startswith("lfm-moe-") for task in tasks):
        if any(not task.startswith("lfm-moe-") for task in tasks) or not args.moe_timeout:
            parser.error("Freeze MoE tasks separately with their calibrated time budget")
        suite["timeout_seconds"] = args.moe_timeout
    suite["repeats"] = args.repeats
    if args.candidate_image:
        if not re.fullmatch(r"sha256:[0-9a-f]{64}", args.candidate_image):
            parser.error("Candidate runtime image must be an immutable Docker image ID")
        suite["environment"]["candidate_runtime_image"] = args.candidate_image
    version = workflow_digest(args.workflow_source.resolve(strict=True))
    for item in suite["candidates"]:
        if item["id"] == "mindspeed-workflow":
            item["artifact_ref"] = f"MindSpeed-Agent:sha256:{version}"
    fixed = []
    template_cases = []
    for task in suite["tasks"]:
        case = (args.assets / "cases" / f"{task['id']}.json").resolve(strict=True)
        description = json.loads(case.read_text(encoding="utf-8"))
        fixed.append(fixed_recipe(description) is not None)
        if description.get("official_chat_template") is True:
            template_cases.append(task["id"])
        suite["pinned_files"].append(Path(os.path.relpath(case, here)).as_posix())
    if template_cases:
        suite["environment"]["official_chat_template_cases"] = ",".join(template_cases)
    if all(fixed):
        suite["environment"]["training_recipe_contract"] = CONTRACT
    elif any(fixed) or not args.allow_legacy_recipe:
        parser.error("Prepare fixed recipes for all tasks in this run; replay legacy tasks separately")
    path = here / args.output_name
    path.write_text(yaml.safe_dump(suite, sort_keys=False, allow_unicode=True), encoding="utf-8")
    print(path)


if __name__ == "__main__":
    main()
