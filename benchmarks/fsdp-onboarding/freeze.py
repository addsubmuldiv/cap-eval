"""Produce a run manifest bound to staged cases and the MindSpeed source snapshot."""

import argparse
import hashlib
import os
from pathlib import Path
import re
import shutil

import yaml


WORKFLOW_INPUTS = ("catalog", "core", "plugins", "skills", "knowledge", "tools",
                   "benchmark/veomni/schemas", "benchmark/veomni/quick_migration", "benchmark/agents/ops",
                   "docs/migration/v0_7-layout.json", "docs/repo-instructions.template.md", "install.sh",
                   "README.md", "LICENSE", "CLAUDE.md", "AGENTS.md")
GENERATED = {".git", "__pycache__", ".pytest_cache", "node_modules", ".runtime", ".skills-install-backup"}


def workflow_digest(source, destination=None):
    """Fingerprint the same runtime files that the trial stages, including local edits."""
    for required in ("tools/install-unit.py", "core/runner/cli.py",
                     "plugins/model-migration/workflows/fsdp-training-onboarding.yaml"):
        if not (source / required).is_file():
            raise OSError(f"Missing workflow artifact: {required}")
    checksum = hashlib.sha256()
    for name in WORKFLOW_INPUTS:
        root = source / name
        if not root.exists() or root.is_symlink():
            continue
        files = [root] if root.is_file() else []
        if root.is_dir():
            for directory, dirs, names in os.walk(root):
                dirs[:] = sorted(d for d in dirs if d not in GENERATED and not d.startswith(".env")
                                 and not (Path(directory) / d).is_symlink())
                files.extend(Path(directory) / n for n in sorted(names) if not n.startswith(".env"))
        for path in files:
            # The installer regenerates plugin links inside the staged copy.
            if path.is_symlink() or not path.is_file() or path.suffix == ".pyc":
                continue
            relative = path.relative_to(source)
            contents = path.read_bytes()
            checksum.update(relative.as_posix().encode("utf-8") + b"\0")
            checksum.update(bytes([bool(path.stat().st_mode & 0o111)]))
            checksum.update(hashlib.sha256(contents).digest())
            if destination is not None:
                target = destination / relative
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
    if args.candidate_image:
        if not re.fullmatch(r"sha256:[0-9a-f]{64}", args.candidate_image):
            parser.error("Candidate runtime image must be an immutable Docker image ID")
        suite["environment"]["candidate_runtime_image"] = args.candidate_image
    version = workflow_digest(args.workflow_source.resolve(strict=True))
    for item in suite["candidates"]:
        if item["id"] == "mindspeed-workflow":
            item["artifact_ref"] = f"MindSpeed-Agent:sha256:{version}"
    for task in suite["tasks"]:
        case = (args.assets / "cases" / f"{task['id']}.json").resolve(strict=True)
        task["pinned_files"] = [Path(os.path.relpath(case, here)).as_posix()]
    path = here / args.output_name
    path.write_text(yaml.safe_dump(suite, sort_keys=False, allow_unicode=True), encoding="utf-8")
    print(path)


if __name__ == "__main__":
    main()
