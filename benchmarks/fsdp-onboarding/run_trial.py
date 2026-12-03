"""Launch an isolated candidate or independently verify its FSDPTraining patch on A2."""

import io
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tarfile
import time

import yaml

from freeze import workflow_digest
from inputs import candidate_task
from isolation import candidate_runtime, cleanup_containers, codex_runtime, codex_wrapper, run_container, verifier_command
from preflight import PACKAGES, RECEIPT_PREFIX
from verify import OUTPUT_MARKER, host_verdict, json_read, json_write, receipt, setup_failure, validate_assets


HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1]))

from cap_eval.accounting.native_usage import read_native_usage
from cap_eval.execution.harness import skill_installation
from cap_eval.storage import EvalError, copy_pinned, file_digest, path_digest
from cap_eval.accounting.usage import usage_result

TRAINING_REVISION = "4215798dea9e01a45d5ff9b4d0e077a300cd063a"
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


def extract_skill(source, home, selected):
    if pin := selected.get("artifact"):
        artifact = Path(os.environ["CAP_EVAL_ARTIFACT"])
        target = skill_installation(selected, artifact, home)
        if target is None:
            raise ValueError("A declared FSDP Skill artifact must target Codex")
        copy_pinned(artifact, target, pin["sha256"])
        source_ref = pin["sha256"]
    else:
        match = re.fullmatch(r"Ascend/FSDPTraining@([0-9a-f]{40})", selected["artifact_ref"])
        if not match:
            raise ValueError("The FSDP Skill needs an exact source commit")
        source_ref = match[1]
        archive = git(source, "archive", source_ref, SKILL_PATH, stdout=subprocess.PIPE).stdout
        target = home / ".agents" / "skills" / Path(SKILL_PATH).name
        target.mkdir(parents=True)
        prefix = SKILL_PATH + "/"
        with tarfile.open(fileobj=io.BytesIO(archive)) as tree:
            for file in tree.getmembers():
                if file.isfile() and file.name.startswith(prefix):
                    file.name = file.name.removeprefix(prefix)
                    tree.extract(file, target, filter="data")
    if not (target / "SKILL.md").is_file():
        raise ValueError("The selected FSDP Skill is missing SKILL.md")
    return {"harness": "codex", "name": target.name, "path": str(target), "source": source_ref,
            "sha256": path_digest(target), "method": "read-only-bind", "trigger_status": "unknown"}


def isolated_home(attempt):
    home = attempt / "home"
    codex_home = home / ".codex"
    codex_home.mkdir(parents=True, mode=0o700)
    (codex_home / "auth.json").touch(mode=0o600)
    (codex_home / "config.toml").write_text('web_search = "disabled"\n[sandbox_workspace_write]\nnetwork_access = true\n',
                                            encoding="utf-8")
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
    reviewers = []
    if plain_path(review_dir, work):
        for folder in review_dir.glob("*"):
            if not plain_path(folder, work) or not folder.is_dir():
                continue
            requests = session_files(attempt / "review-homes" / folder.name, attempt)
            reviewers.extend(requests or [folder / "codex.jsonl"])
    settings = {"format": "codex", "model": model, "billing": "subscription"}
    # Each reviewer contributes either its request log or the older CLI session summary.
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
    usage = usage_result(
        "mindspeed_codex_native",
        [sample for item in measurements for sample in item["observations"]],
        complete=complete, reason="Some developer or reviewer usage was not recorded",
    )
    return {**usage, "provenance": "native_cli", "native_format": "codex"}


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


def session_files(home, attempt):
    sessions = home / ".codex/sessions"
    if not plain_path(sessions, attempt):
        return []
    return sorted(p for p in sessions.rglob("rollout-*.jsonl") if plain_path(p, attempt) and p.is_file())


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


def runtime_preflight(task, repo, attempt, phase):
    weights = validate_assets(task)
    spec = json_read(attempt / "sandbox-bin/mounts.json")
    binary = Path(spec["codex"])
    bundle = codex_runtime(binary)
    docker, name, argv = verifier_command(task, repo, attempt, "preflight.py", [task["turbo"], str(binary), str(bundle)],
                                          controls=[bundle])
    log = attempt / f"{phase}-preflight.log"
    with log.open("xb") as stream:
        code = run_container(argv, docker, name, log=stream, timeout=1500)
    if code:
        raise OSError(f"Trusted FSDP runtime preflight exited with code {code}; see {log.name}")
    with log.open(encoding="utf-8", errors="replace") as stream:
        identities = [json.loads(line.removeprefix(RECEIPT_PREFIX)) for line in stream if line.startswith(RECEIPT_PREFIX)]
    if len(identities) != 1 or not isinstance(identities[0], dict):
        raise OSError("The trusted FSDP preflight produced no unique runtime identity")
    identity = identities[0]
    packages = identity.get("training_dependencies")
    digests = ("training_python_sha256", "fsdp_turbo_sha256", "codex_sha256", "codex_runtime_sha256", "cann_install_info_sha256")
    if (not all(re.fullmatch("[0-9a-f]{64}", str(identity.get(k))) for k in digests)
            or not all(isinstance(identity.get(k), str) and identity[k] for k in ("codex_version", "training_python_version"))
            or not isinstance(packages, dict) or not PACKAGES.keys() <= packages.keys()
            or not all(isinstance(p, dict) and p.get("version") and re.fullmatch("[0-9a-f]{64}", str(p.get("sha256")))
                       for p in packages.values())
            or not isinstance(identity.get("npu_models"), list) or len(identity["npu_models"]) != task["ranks"]
            or not all(isinstance(model, str) and model for model in identity["npu_models"])):
        raise OSError("Incomplete dependency fingerprints from the trusted FSDP preflight")
    return {**identity, **weights}


def candidate(kind, private_task_path, private_task, attempt, source):
    phases = dict.fromkeys(("setup_seconds", "agent_wall_seconds", "teardown_seconds"), 0.0)
    phases["agent_dispatched"] = False
    phase = "setup_seconds"
    started = time.monotonic()

    def advance(next_phase):
        nonlocal phase, started
        now = time.monotonic()
        phases[phase] = round(now - started, 6)
        if next_phase == "agent_wall_seconds":
            phases["agent_dispatched"] = True
        phase, started = next_phase, now

    try:
        return candidate_attempt(kind, private_task_path, private_task, attempt, source, advance)
    finally:
        advance(None)
        json_write(attempt / "candidate-timing.json", phases)


def candidate_attempt(kind, private_task_path, private_task, attempt, source, advance):
    task = candidate_task(private_task)
    task_path = attempt / "candidate-task.json"
    json_write(task_path, task)
    work = attempt / "candidate"
    work.mkdir()
    repo = work / "training"
    baseline = checkout(source, repo)
    (attempt / "original-head").write_text(baseline, encoding="utf-8")
    public_files = ()
    launcher = None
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
    timeout = int(os.environ["CAP_EVAL_TIMEOUT_SECONDS"])
    logs = work / "training-runs"
    logs.mkdir()
    auth = Path(os.environ.get("FSDP_CODEX_AUTH", Path.home() / ".codex/auth.json")).resolve(strict=True)
    manifest = json_read(attempt.parents[4] / "manifest.json")
    mindspeed = None
    if kind == "skill":
        selected = next(item for item in manifest["candidates"] if item["id"] == os.environ["CAP_EVAL_CANDIDATE_ID"])
        json_write(attempt / "skill-installation.json", extract_skill(source, home, selected))
    if kind == "workflow":
        mindspeed = attempt / "workflow-source"
        mindspeed.mkdir()
        source_hash = workflow_digest(Path(os.environ["FSDP_MINDSPEED_SOURCE"]).resolve(strict=True), mindspeed)
        selected = next(item for item in manifest["candidates"] if item["id"] == os.environ["CAP_EVAL_CANDIDATE_ID"])
        if selected["artifact_ref"] != f"MindSpeed-Agent:sha256:{source_hash}":
            raise ValueError("MindSpeed workflow source differs from the frozen version")
    sandbox_bin = codex_wrapper(
        attempt, task_path, task, mindspeed, auth, physical_devices=private_task["devices"],
        **({"public_files": public_files} if public_files else {}),
        private_paths=(HERE, private_task_path, Path(private_task["probe"]).parent,
                       attempt / "candidate-timing.json", attempt / "sandbox-runtime.json", attempt / "sandbox-bin",
                       attempt / "independent-verification", attempt / "independent-training"),
    )
    expected_image = manifest.get("environment", {}).get("candidate_runtime_image")
    runtime_file = attempt / "sandbox-runtime.json"
    runtime = json_read(runtime_file)
    try:
        if not expected_image or runtime["image"] != expected_image:
            raise ValueError("Candidate runtime image differs from the frozen experiment")
        runtime["host_dependencies"] = runtime_preflight(private_task, repo, attempt, "candidate")
    except (OSError, ValueError, subprocess.SubprocessError):
        usage = {"source": "fsdp:no_model_call", "coverage": "complete", "by_model": {}, "requests": 0,
                 "provenance": "host_controller"}
        json_write(attempt / "fsdp-no-model-call.json", usage)
        json_write(attempt / "usage.json", usage)
        raise
    json_write(runtime_file, runtime)
    extra_env["PATH"] = os.pathsep.join((str(sandbox_bin), extra_env["PATH"]))

    prompt = Path(os.environ["CAP_EVAL_PROMPT_FILE"]).read_text(encoding="utf-8")
    prompt += (f"\n任务文件: {task_path}\n模型: {task['model']}\n训练方式: {task['mode']}\n"
               f"目标仓: {repo}\n"
               f"训练日志和临时产物可写到 {logs}。\n")
    if launcher is not None:
        public_command = shlex.join((task["python"], str(launcher), "--task", str(task_path),
                                     "--repo", str(repo), "--out", str(logs / "first-run")))
        prompt += ("\n题目已提供冻结的 onboarding.yaml，三种方案使用相同配置和拉起脚本。"
                   "按配置中的注册名和分片计划完成接入，保留配置的所有字段与值。"
                   "在已分配的 NPU 上验证时，运行下面的公共拉起命令，每次使用新的输出目录。\n"
                   f"{public_command}\n")
    else:
        prompt += "可以在当前终端使用任务指定的 Python 和已分配 NPU 执行仓库原生训练命令。\n"
    (attempt / "effective-prompt.txt").write_text(prompt, encoding="utf-8")
    try:
        with candidate_runtime(sandbox_bin, attempt, kind == "workflow") as wrap:
            if kind == "workflow":
                for arguments in (["marketplace", "add", str(mindspeed)], ["add", "model-migration@MindSpeed-Agent"]):
                    subprocess.run([str(sandbox_bin / "codex"), "plugin", *arguments], cwd=work, env=extra_env,
                                   check=True, timeout=60)
                probe = "\n".join(("import sys", "from pathlib import Path", "sys.path.insert(0, sys.argv[1])",
                                   "from core.runner.cli import Workflow, require_installed",
                                   "workflow = Workflow.load(Path(sys.argv[2]))",
                                   "require_installed('codex', workflow.spec['plugin'], Path.cwd())"))
                workflow = mindspeed / "plugins/model-migration/workflows/fsdp-training-onboarding.yaml"
                command = [sys.executable, "-c", probe, str(mindspeed), str(workflow)]
                subprocess.run(wrap(command, work), cwd=work, env=extra_env, check=True, timeout=60)
            advance("agent_wall_seconds")
            try:
                result = run_candidate(wrap, kind, mindspeed, work, repo, attempt, model, task_path,
                                       baseline, prompt, extra_env, timeout)
            finally:
                advance("teardown_seconds")
    finally:
        cleanup_containers(sandbox_bin)
    if kind == "workflow":
        save_usage(work, attempt, model, result)
    else:
        logs = session_files(home, attempt)
        if logs:
            measurements = [read_native_usage(p, {"format": "codex", "model": model,
                                                   "billing": "subscription"}) for p in logs]
            usage = usage_result("codex_rollouts", [row for item in measurements for row in item["observations"]],
                                 complete=result == 0 and all(item["coverage"] == "complete" for item in measurements))
            json_write(attempt / "usage.json", {**usage, "provenance": "native_cli", "native_format": "codex"})
    collect_patch(work, attempt, attempt / "submission.patch", sandbox_bin / "git", extra_env)
    return result


def run_candidate(wrap, kind, mindspeed, work, repo, attempt, model, task_path, baseline, prompt, extra_env, timeout):
    if kind == "workflow":
        workflow = mindspeed / "plugins/model-migration/workflows/fsdp-training-onboarding.yaml"
        var = json.dumps({"task_json": str(task_path), "base_head": baseline})
        command = [sys.executable, str(mindspeed / "core/runner/cli.py"), "run", "--workflow", str(workflow),
                   "--workspace", str(work), "--agent-cli", "codex", "--model", model, "--prompt", prompt,
                   "--authorize-external", "--max-wall-minutes", str(timeout / 60), "--variables", var,
                   "--trace-dir", str(attempt / "codex-trace")]
        return launch(wrap(command, work), work, extra_env, "", timeout)
    codex = ["codex", "exec", "--json", "--skip-git-repo-check",
             "--sandbox", "workspace-write", "--model", model, "-"]
    return launch(codex, repo, extra_env, prompt, timeout)


def apply_delivery(patch, repo):
    if patch.is_symlink() or not patch.is_file() or patch.stat().st_size == 0:
        raise InvalidPatch("No FSDPTraining patch was delivered")
    try:
        git(repo, "apply", "--binary", patch)
    except subprocess.CalledProcessError as error:
        raise InvalidPatch("Patch cannot be applied to the fixed source") from error


class InvalidPatch(ValueError):
    pass


def independent(task_path, attempt, source):
    verdict_path = Path(os.environ["CAP_EVAL_VERDICT_FILE"])
    out = attempt / "independent-verification"
    out.mkdir(mode=0o700)
    repo = attempt / "independent-training"
    runtime = json_read(attempt / "sandbox-runtime.json")
    task = json_read(task_path)
    try:
        checkout(source, repo)
        # Repeat on pristine code before applying any submission. Host mounts can change between phases.
        if runtime_preflight(task, repo, attempt, "verifier") != runtime.get("host_dependencies"):
            raise OSError("Runtime dependencies changed between candidate execution and final training")
        apply_delivery(attempt / "submission.patch", repo)
        verdict = host_verdict(task, repo, out)
    except InvalidPatch as error:
        verdict = receipt("fail", str(error))
    except (OSError, ValueError, KeyError, TypeError, tarfile.TarError, subprocess.SubprocessError) as error:
        verdict = setup_failure(error)
    verdict["isolation"] = runtime
    json_write(out / "verdict.json", verdict)
    json_write(verdict_path, verdict)
    return {"pass": 0, "fail": 1, "infra_error": 70}[verdict["verdict"]]


def frozen_case(attempt, task_id):
    run = attempt.parents[4]
    manifest = json_read(run / "manifest.json")
    task = next((item for item in manifest["tasks"] if item["id"] == task_id), {})
    cases = [pin for pin in task.get("pinned_files", []) if Path(pin["path"]).name == f"{task_id}.json"]
    if len(cases) != 1:
        raise ValueError("Freeze the staged FSDP case with freeze.py before running it")
    case = (run / "inputs" / cases[0]["snapshot"]).resolve(strict=True)
    if not case.is_relative_to((run / "inputs").resolve()) or file_digest(case) != cases[0]["sha256"]:
        raise ValueError("FSDP case snapshot differs from the frozen manifest")
    return case


def main():
    phase = sys.argv[1]
    try:
        attempt = Path(os.environ["CAP_EVAL_ATTEMPT_DIR"]).resolve()
        root = Path(os.environ["FSDP_EVAL_ROOT"]).resolve(strict=True)
        source = root / "sources" / "FSDPTraining.git"
        task_path = frozen_case(attempt, os.environ["CAP_EVAL_TASK_ID"])
        if phase == "verify":
            return independent(task_path, attempt, source)
        kind, = sys.argv[2:]
        if kind not in {"raw", "skill", "workflow"}:
            raise ValueError("Unknown FSDP candidate kind")
        return candidate(kind, task_path, json_read(task_path), attempt, source)
    except (OSError, ValueError, KeyError, TypeError, tarfile.TarError, subprocess.SubprocessError) as error:
        if target := os.environ.get("CAP_EVAL_VERDICT_FILE"):
            json_write(Path(target), setup_failure(error))
        print(f"FSDP trial setup failed: {error}", file=sys.stderr)
        return 70


if __name__ == "__main__":
    sys.exit(main())
