"""Launch native FSDPTraining with a task's public frozen training recipe."""

import argparse
from contextlib import suppress
import copy
import json
import os
from pathlib import Path
import signal
import subprocess
import sys

import yaml


def canonical_recipe(recipe):
    return json.dumps(recipe, sort_keys=True, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def launch_training(repo, task, config, entrypoint, out, *, extra_env=None):
    """Use the same distributed launch and process cleanup for each training entrypoint."""
    argv = [task["python"], "-m", "torch.distributed.run", "--standalone", "--nnodes=1",
            f"--nproc-per-node={task['ranks']}", str(entrypoint), str(config)]
    environment = {**os.environ, **(extra_env or {}),
                   "ASCEND_RT_VISIBLE_DEVICES": ",".join(map(str, task["devices"])),
                   "PYTHONPATH": os.pathsep.join((str(repo), task["turbo"])),
                   "PYTHONDONTWRITEBYTECODE": "1", "HF_HUB_OFFLINE": "1", "HF_DATASETS_OFFLINE": "1"}
    environment.setdefault("HCCL_CONNECT_TIMEOUT", "120")

    def interrupted(signum, frame):
        raise InterruptedError("Host stopped native training")

    previous = signal.signal(signal.SIGTERM, interrupted)
    try:
        with (out / "training.log").open("w", encoding="utf-8") as log:
            with subprocess.Popen(argv, cwd=repo, env=environment, stdout=log, stderr=subprocess.STDOUT,
                                  start_new_session=True) as process:
                try:
                    return process.wait(timeout=task["train_timeout"])
                finally:
                    if process.poll() is None:
                        with suppress(ProcessLookupError):
                            os.killpg(process.pid, signal.SIGTERM)
                        try:
                            process.wait(timeout=5)
                        except subprocess.TimeoutExpired:
                            with suppress(ProcessLookupError):
                                os.killpg(process.pid, signal.SIGKILL)
    finally:
        signal.signal(signal.SIGTERM, previous)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--task", type=Path, required=True)
    parser.add_argument("--repo", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)

    try:
        task = json.loads(args.task.read_text(encoding="utf-8"))
        recipe = task.get("recipe") if isinstance(task, dict) else None
        if not isinstance(recipe, dict) or not recipe:
            raise ValueError("Task has no frozen training recipe")

        repo, out = args.repo.resolve(strict=True), args.out.resolve()
        if out.is_relative_to(repo) or repo.is_relative_to(out):
            raise ValueError("Training output directory must be separate from the repository")
        submitted = repo / "onboarding.yaml"
        if not submitted.is_file() or submitted.is_symlink():
            raise ValueError("Deliver onboarding.yaml at the FSDPTraining repository root")
        if canonical_recipe(yaml.safe_load(submitted.read_text(encoding="utf-8"))) != canonical_recipe(recipe):
            raise ValueError("onboarding.yaml differs from the frozen task recipe")
        trainer = (repo / "fsdp_training/train/trainer.py").resolve(strict=True)
        if not trainer.is_relative_to(repo) or not trainer.is_file():
            raise ValueError("Native FSDPTraining entrypoint must be a file within the repository")

        effective = copy.deepcopy(recipe)
        effective["data"]["dataset_param"]["basic_parameters"]["cache_dir"] = str(out / "data-cache")
        out.mkdir(parents=True, exist_ok=True)
        if any(out.iterdir()):
            raise ValueError("Training requires an empty output directory")
        config = out / "effective.yaml"
        with config.open("x", encoding="utf-8") as stream:
            yaml.safe_dump(effective, stream, allow_unicode=True)
        exit_code = launch_training(repo, task, config, trainer, out)
    except subprocess.TimeoutExpired:
        print("Native training timed out. See training.log in the output directory.", file=sys.stderr)
        return 124
    except (OSError, KeyError, TypeError, ValueError, yaml.YAMLError) as error:
        parser.error(str(error))
    return exit_code if exit_code >= 0 else 128 - exit_code


if __name__ == "__main__":
    sys.exit(main())
