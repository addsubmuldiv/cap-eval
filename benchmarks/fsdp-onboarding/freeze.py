"""Produce a run manifest bound to staged cases and the MindSpeed source snapshot."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil

import yaml

from recipe import CONTRACT, fixed_recipe


PLUGIN = Path("plugins/model-migration")
SKILL = Path("skills/model-migration/llm-mm/fsdp-training-onboarding")
MARKETPLACE = Path(".agents/plugins/marketplace.json")
RUNNER_MODULES = (
    "runner/cli", "runner/supervisor", "runner/backends/base", "runner/backends/claude_cli",
    "runner/backends/codex_cli", "runner/backends/dsh_cli", "workflow/campaign", "workflow/gates",
    "workflow/ledger", "workflow/paths", "workflow/recovery", "workflow/state_machine", "workflow/yamlite",
)
PLUGIN_FILES = (
    ".codex-plugin/plugin.json", "workflows/fsdp-training-onboarding.yaml", "agents/fsdp-training-developer/AGENT.md",
    "gates/fsdp_training_onboarding.py", "gates/fsdp_training_development.py", "gates/fsdp_training_development_observe.py",
)


def workflow_digest(source, destination=None):
    """Stage only this workflow's runner, gate, developer and installed skill."""
    source = source.resolve(strict=True)
    checksum = hashlib.sha256()
    files = {Path(f"core/{module}.py"): Path(f"core/{module}.py") for module in RUNNER_MODULES}
    files.update((PLUGIN / name, PLUGIN / name) for name in PLUGIN_FILES)
    for name in ("SKILL.md", "references/development.md", "references/review.md", "references/loop-review.md"):
        if name == "references/loop-review.md" and not (source / SKILL / name).exists():
            continue  # Earlier workflow versions had a single reviewer.
        files[PLUGIN / "skills/fsdp-training-onboarding" / name] = SKILL / name
    for parent in ("core", "core/runner", "core/runner/backends", "core/workflow"):
        init = Path(parent) / "__init__.py"
        if (source / init).is_file():
            files[init] = init
    files[MARKETPLACE] = MARKETPLACE
    for target_name, source_name in sorted(files.items()):
        path = source / source_name
        if not path.is_file() or path.resolve() != path:
            raise OSError(f"Missing or indirect workflow dependency: {source_name}")
        contents = path.read_bytes()
        if target_name == MARKETPLACE:
            market = json.loads(contents)
            entries = [entry for entry in market["plugins"] if entry["name"] == "model-migration"]
            if market["name"] != "MindSpeed-Agent" or len(entries) != 1:
                raise ValueError("The FSDP workflow requires the MindSpeed-Agent model-migration plugin")
            market["plugins"] = [{**entries[0], "source": {"source": "local", "path": "./" + PLUGIN.as_posix()}}]
            contents = json.dumps(market, sort_keys=True).encode()
        checksum.update(target_name.as_posix().encode() + b"\0")
        checksum.update(bytes([bool(path.stat().st_mode & 0o111)]))
        checksum.update(hashlib.sha256(contents).digest())
        if destination is not None:
            target = destination / target_name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(contents)
            shutil.copymode(path, target)
    return checksum.hexdigest()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--assets", type=Path, required=True)
    parser.add_argument("--workflow-source", type=Path, required=True)
    parser.add_argument("--candidate-image", default=os.environ.get("FSDP_CANDIDATE_DOCKER_IMAGE"))
    parser.add_argument("--repeats", type=int, default=1)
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
    tasks = set(args.tasks)
    suite["tasks"] = [task for task in suite["tasks"] if task["id"] in tasks]
    if len(suite["tasks"]) != len(tasks):
        parser.error("Unknown task ID")
    if any(task.startswith("lfm-moe-") for task in tasks):
        if any(not task.startswith("lfm-moe-") for task in tasks) or not args.moe_timeout:
            parser.error("Freeze MoE tasks separately with their calibrated time budget")
        suite["timeout_seconds"] = args.moe_timeout
    suite["repeats"] = args.repeats
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", args.candidate_image or ""):
        parser.error("Supply the immutable Docker image ID in --candidate-image or FSDP_CANDIDATE_DOCKER_IMAGE")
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
        devices = description["devices"]
        if not devices or any(type(index) is not int or index < 0 for index in devices) or len(set(devices)) != len(devices):
            parser.error(f"Invalid physical NPU allocation in {case}")
        fixed.append(fixed_recipe(description) is not None)
        if description.get("official_chat_template") is True:
            template_cases.append(task["id"])
        task["resources"] = [f"npu-{index}" for index in devices]
        task["pinned_files"] = [Path(os.path.relpath(case, here)).as_posix()]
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
