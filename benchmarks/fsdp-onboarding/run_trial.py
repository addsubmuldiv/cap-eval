"""Launch an isolated candidate or independently verify its FSDPTraining patch on A2."""

import io
import json
import os
from pathlib import Path
import shlex
import shutil
import signal
import subprocess
import sys
import tarfile

import yaml

from freeze import workflow_digest
from inputs import candidate_task
from isolation import cleanup_containers, codex_wrapper
from verify import OUTPUT_MARKER, json_read, json_write, validate_assets


HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1]))

from cap_eval.native_usage import read_native_usage
from cap_eval.storage import EvalError
from cap_eval.usage import usage_result

TRAINING_REVISION = "4215798dea9e01a45d5ff9b4d0e077a300cd063a"
SKILL_REVISION = "09a55c6091bb5ffea14c6de66a713b971c8f927f"
SKILL_PATH = ".agents/skills/fsdp-training-model-integration"


def git(repo, *args, command="git", **kwargs):
    return subprocess.run([str(command), "-C", str(repo), *map(str, args)], check=True, **kwargs)


def checkout(source, destination):
    destination.mkdir(parents=True)
    # Do not expose repository-hosted skills or a Git object database holding them.
    archive = git(source, "archive", TRAINING_REVISION, "--", ".", ":(exclude).agents", ":(exclude).agent",
                  stdout=subprocess.PIPE).stdout
    with tarfile.open(fileobj=io.BytesIO(archive)) as tree:
        tree.extractall(destination, filter="data")
    git(destination, "init", "-q")
    git(destination, "add", "--all")
    git(destination, "-c", "user.name=CapEval", "-c", "user.email=cap-eval@localhost",
        "-c", "commit.gpgsign=false", "commit", "-qm", "Fixed FSDPTraining task input")
    return git(destination, "rev-parse", "HEAD", capture_output=True, text=True).stdout.strip()


def extract_skill(source, home):
    archive = git(source, "archive", SKILL_REVISION, SKILL_PATH, stdout=subprocess.PIPE).stdout
    target = home / ".agents" / "skills" / Path(SKILL_PATH).name
    target.mkdir(parents=True)
    prefix = SKILL_PATH + "/"
    with tarfile.open(fileobj=io.BytesIO(archive)) as tree:
        for file in tree.getmembers():
            if file.isfile() and file.name.startswith(prefix):
                file.name = file.name.removeprefix(prefix)
                tree.extract(file, target, filter="data")


def isolated_home(attempt):
    home = attempt / "home"
    codex_home = home / ".codex"
    codex_home.mkdir(parents=True, mode=0o700)
    auth = Path(os.environ.get("FSDP_CODEX_AUTH", str(Path.home() / ".codex" / "auth.json"))).resolve()
    if not auth.is_file():
        raise OSError("Codex authentication is missing on the A2 host")
    (codex_home / "auth.json").symlink_to(auth)
    (codex_home / "config.toml").write_text("[sandbox_workspace_write]\nnetwork_access = true\n", encoding="utf-8")
    return home


def plain_path(path, root):
    try:
        return path.resolve() == root.resolve() / path.relative_to(root)
    except (OSError, RuntimeError, ValueError):
        return False


def collect_patch(workspace, attempt, destination, git_wrapper, environment):
    repo = workspace / "training"
    baseline = (attempt / "original-head").read_text(encoding="utf-8").strip()
    git_options = {"command": git_wrapper, "cwd": repo, "env": environment}
    untracked = git(repo, "ls-files", "--others", "--exclude-standard", "-z",
                    capture_output=True, **git_options).stdout
    evidence_dirs = {marker.parent.relative_to(repo).as_posix() for marker in repo.rglob(OUTPUT_MARKER)
                     if marker.parent != repo and plain_path(marker, repo) and marker.is_file()}
    allowed = []
    for entry in untracked.decode("utf-8").split("\0"):
        if entry and Path(entry).suffix in {".py", ".yaml", ".yml", ".json", ".md", ".sh", ".txt", ".toml"}:
            path = repo / entry
            if not any(entry.startswith(directory + "/") for directory in evidence_dirs) and (
                plain_path(path, repo) and path.is_file() and path.stat().st_size <= 2_000_000
            ):
                allowed.append(entry)
    if allowed:
        git(repo, "add", "--intent-to-add", "--", *allowed, **git_options)
    ignored = [f":(exclude,literal){directory}" for directory in sorted(evidence_dirs)]
    diff = git(repo, "diff", "--binary", "--no-ext-diff", baseline, "--", ".", *ignored,
               capture_output=True, **git_options).stdout
    if len(diff) > 20_000_000:
        raise ValueError("FSDPTraining patch exceeds 20 MB")
    destination.write_bytes(diff)


def workflow_usage(work, attempt, model, code, metadata):
    rounds = metadata.get("rounds", [])
    sessions = [entry.get("session_id") for entry in rounds]
    rollout_dir = attempt / "home/.codex/sessions"
    review_dir = work / "checks/reviews"
    rollouts = [path for path in rollout_dir.rglob("rollout-*.jsonl") if plain_path(path, attempt)
                ] if plain_path(rollout_dir, attempt) else []
    reviewers = [folder / "codex.jsonl" for folder in review_dir.glob("*")
                 if plain_path(folder, work) and folder.is_dir()] if plain_path(review_dir, work) else []
    settings = {"format": "codex", "model": model, "billing": "subscription"}
    # Resumed CLI sessions report cumulative totals. Count each request in the persistent
    # rollout once and each ephemeral reviewer once from its own CLI output.
    measurements = []
    for path in (*rollouts, *reviewers):
        if not path.is_symlink() and path.is_file():
            try:
                measurements.append(read_native_usage(path, settings))
            except (EvalError, OSError):
                continue
    complete = (code != 124 and len(sessions) == metadata.get("spawns") and all(sessions)
                and len(rollouts) == len(set(sessions))
                and all(any(path.stem.endswith(f"-{session}") for path in rollouts) for session in set(sessions))
                and len(measurements) == len(rollouts) + len(reviewers)
                and all(item["coverage"] == "complete" for item in measurements))
    return usage_result(
        "mindspeed_codex_native",
        [sample for item in measurements for sample in item["observations"]],
        complete=complete, reason="Some developer or reviewer usage was not recorded",
    )


def save_usage(work, attempt, model, code):
    metadata = work / "run_meta.json"
    spawns = None
    if plain_path(metadata, work) and metadata.is_file():
        data = json_read(metadata)
        spawns = data.get("spawns")
        json_write(attempt / "usage.json", workflow_usage(work, attempt, model, code, data))
    for name in ("run_meta.json", ".runner.jsonl", "state_transitions.jsonl", "checks"):
        source = work / name
        if not plain_path(source, work):
            continue
        if source.is_dir():
            shutil.copytree(source, attempt / name, symlinks=True, ignore=ignore_evidence)
        elif source.is_file():
            shutil.copy2(source, attempt / name)
    if code == 0 and (type(spawns) is not int or spawns < 1):
        raise ValueError("The workflow completed without a developer Codex invocation")


def ignore_evidence(directory, names):
    return [name for name in names if name == "data-cache" or (Path(directory) / name).is_symlink()]


def stop(process):
    if process is not None and process.poll() is None:
        os.killpg(process.pid, signal.SIGTERM)
        try:
            process.wait(8)
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGKILL)


def launch(argv, cwd, environment, prompt, timeout):
    with subprocess.Popen(argv, cwd=cwd, env=environment, stdin=subprocess.PIPE,
                          text=True, encoding="utf-8", start_new_session=True) as process:
        try:
            process.communicate(prompt, timeout=timeout)
            return process.returncode
        except subprocess.TimeoutExpired:
            return 124
        finally:
            stop(process)


def candidate(kind, private_task_path, private_task, attempt, source):
    validate_assets(private_task)
    task = candidate_task(private_task)
    task_path = attempt / "candidate-task.json"
    json_write(task_path, task)
    work = attempt / "candidate"
    work.mkdir()
    repo = work / "training"
    baseline = checkout(source, repo)
    (attempt / "original-head").write_text(baseline, encoding="utf-8")
    public_files = ()
    if "recipe" in task:
        config = repo / "onboarding.yaml"
        if config.is_symlink():
            raise ValueError("The training checkout has a symlink at the recipe path")
        config.write_text(yaml.safe_dump(task["recipe"], sort_keys=False, allow_unicode=True), encoding="utf-8")
        launcher = attempt / "native_launch.py"
        shutil.copyfile(HERE / "native_launch.py", launcher)
        public_files = (launcher,)
    home = isolated_home(attempt)
    model = os.environ["CAP_EVAL_MODEL"]
    extra_env = {
        key: value for key, value in os.environ.items()
        if not key.startswith(("CAP_EVAL_", "FSDP_")) and key not in ("PYTHONHOME", "PYTHONPATH")
    }
    extra_env.update({"HOME": str(home), "CODEX_HOME": str(home / ".codex"), "CAP_EVAL_MODEL": model,
                      "XDG_CONFIG_HOME": str(home / ".config"), "XDG_CACHE_HOME": str(home / ".cache")})
    timeout = max(1, int(os.environ["CAP_EVAL_TIMEOUT_SECONDS"]) - 30)
    logs = work / "training-runs"
    logs.mkdir()
    mindspeed = Path(os.environ["FSDP_MINDSPEED_SOURCE"]).resolve(strict=True) if kind == "workflow" else None
    auth = (home / ".codex/auth.json").resolve(strict=True)
    manifest = json_read(attempt.parents[4] / "manifest.json")
    sandbox_bin = codex_wrapper(
        attempt, task_path, task, mindspeed, auth, physical_devices=private_task["devices"],
        public_files=public_files,
        private_paths=(HERE, private_task_path, Path(private_task["probe"]).parent,
                       attempt / "independent-verification", attempt / "independent-training"),
    )
    expected_image = manifest.get("environment", {}).get("candidate_runtime_image")
    if expected_image and json_read(attempt / "sandbox-runtime.json")["image"] != expected_image:
        raise ValueError("Candidate runtime image differs from the frozen experiment")
    extra_env["PATH"] = os.pathsep.join((str(sandbox_bin), extra_env["PATH"]))

    prompt = Path(os.environ["CAP_EVAL_PROMPT_FILE"]).read_text(encoding="utf-8")
    prompt += (f"\n任务文件: {task_path}\n模型: {task['model']}\n训练方式: {task['mode']}\n"
               f"目标仓: {repo}\n"
               f"训练日志和临时产物可写到 {logs}。\n")
    if public_files:
        public_command = shlex.join((task["python"], str(launcher), "--task", str(task_path),
                                    "--repo", str(repo), "--out", str(logs / "first-run")))
        prompt += ("\n题目已提供冻结的 onboarding.yaml，三种方案使用相同配置和拉起脚本。"
                   "按配置中的注册名和分片计划完成接入，保留配置的所有字段与值。"
                   "在已分配的 NPU 上验证时，运行下面的公共拉起命令，每次使用新的输出目录。\n"
                   f"{public_command}\n")
    else:
        prompt += "可以在当前终端使用任务指定的 Python 和已分配 NPU 执行仓库原生训练命令。\n"
    if kind == "skill":
        extract_skill(source, home)
        prompt += "\n使用 $fsdp-training-model-integration 完成本题。\n"
    try:
        if kind == "workflow":
            selected = next(item for item in manifest["candidates"] if item["id"] == "mindspeed-workflow")
            if selected["artifact_ref"] != f"MindSpeed-Agent:sha256:{workflow_digest(mindspeed)}":
                raise ValueError("MindSpeed workflow source differs from the frozen version")
            subprocess.run([sys.executable, str(mindspeed / "tools/install-unit.py"), "setup", "codex", "model-migration"],
                           cwd=mindspeed, env=extra_env, check=True, timeout=60)
            workflow = mindspeed / "plugins/model-migration/workflows/fsdp-training-onboarding.yaml"
            var = json.dumps({"task_json": str(task_path), "base_head": baseline})
            command = [sys.executable, str(mindspeed / "core/runner/cli.py"), "run", "--workflow", str(workflow),
                       "--workspace", str(work), "--agent-cli", "codex", "--model", model, "--prompt", prompt,
                       "--authorize-external", "--max-wall-minutes", str(timeout / 60), "--variables", var,
                       "--trace-dir", str(attempt / "codex-trace")]
            extra_env["FSDP_WORKFLOW_TRAIN_SANDBOX"] = str(sandbox_bin / "train")
            extra_env["FSDP_EVAL_REQUIRE_TRAIN_SANDBOX"] = "1"
            result = launch(command, work, extra_env, "", timeout)
        else:
            codex = ["codex", "exec", "--ephemeral", "--json", "--skip-git-repo-check",
                     "--sandbox", "workspace-write", "--model", model, "-"]
            result = launch(codex, repo, extra_env, prompt, timeout)
    finally:
        cleanup_containers(sandbox_bin)
    if kind == "workflow":
        save_usage(work, attempt, model, result)
    collect_patch(work, attempt, attempt / "submission.patch", sandbox_bin / "git", extra_env)
    return result


def verification_command(source, task_path, patch, repo, out):
    if not patch.is_file() or patch.stat().st_size == 0:
        raise InvalidPatch("No FSDPTraining patch was delivered")
    checkout(source, repo)
    try:
        git(repo, "apply", "--binary", patch)
    except subprocess.CalledProcessError as error:
        raise InvalidPatch("Patch cannot be applied to the fixed source") from error
    return [sys.executable, str(HERE / "verify.py"), "check", "--task", str(task_path), "--repo", str(repo),
            "--out", str(out)]


class InvalidPatch(ValueError):
    pass


def independent(task_path, attempt, source):
    verdict_path = Path(os.environ["CAP_EVAL_VERDICT_FILE"])
    out = attempt / "independent-verification"
    try:
        command = verification_command(source, task_path, attempt / "submission.patch",
                                       attempt / "independent-training", out)
    except InvalidPatch as error:
        json_write(verdict_path, {"verdict": "fail", "reason": str(error)})
        return 1
    result = subprocess.run(command, check=False)
    shutil.copy2(out / "verdict.json", verdict_path)
    return result.returncode


def main():
    phase = sys.argv[1]
    try:
        attempt = Path(os.environ["CAP_EVAL_ATTEMPT_DIR"]).resolve()
        root = Path(os.environ["FSDP_EVAL_ROOT"]).resolve(strict=True)
        source = root / "sources" / "FSDPTraining.git"
        task_path = (root / "assets" / "cases" / (os.environ["CAP_EVAL_TASK_ID"] + ".json")).resolve(strict=True)
        if phase == "verify":
            return independent(task_path, attempt, source)
        kind, = sys.argv[2:]
        if kind not in {"raw", "skill", "workflow"}:
            raise ValueError("Unknown FSDP candidate kind")
        return candidate(kind, task_path, json_read(task_path), attempt, source)
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
        if phase == "verify":
            json_write(Path(os.environ["CAP_EVAL_VERDICT_FILE"]), {"verdict": "infra_error", "reason": str(error)})
        print(f"FSDP trial setup failed: {error}", file=sys.stderr)
        return 70


if __name__ == "__main__":
    sys.exit(main())
