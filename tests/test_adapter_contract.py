import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import zipfile

import pytest
import yaml

from cap_eval.adapters import adapter_contract as contract
from cap_eval.planning.config import load_plan
from cap_eval.storage import EvalError


ROOT = Path(__file__).resolve().parents[1]
ENTRIES = {"a2": Path("scripts/a2_adapter.py"), "fsdp-onboarding": Path("benchmarks/fsdp-onboarding/run_trial.py")}


def checkout(target, suites):
    for name in suites:
        dest = target / "benchmarks" / name
        shutil.copytree(ROOT / "benchmarks" / name, dest, ignore=shutil.ignore_patterns("__pycache__", "eval.local*.yaml"))
    shutil.copytree(ROOT / "cap_eval", target / "cap_eval", ignore=shutil.ignore_patterns("__pycache__"))
    (target / "scripts").mkdir()
    for name in ("a2_adapter.py", "a2_adapter_contract.py", "a2-host.sh", "a2_container.py", "a2_runtime.py"):
        shutil.copyfile(ROOT / "scripts" / name, target / "scripts" / name)
    shutil.copyfile(ROOT / "pyproject.toml", target / "pyproject.toml")
    return target


def settings(tmp_path, name):
    root = checkout(tmp_path / "checkout", [name])
    path = root / "benchmarks" / name / "eval.yaml"
    value = yaml.safe_load(path.read_text(encoding="utf-8"))
    value["tasks"] = value["tasks"][:1]
    return root, path, value


def write(path, value):
    path.write_text(yaml.safe_dump(value, sort_keys=False), encoding="utf-8")
    return path


@pytest.mark.parametrize("name", ["a2", "fsdp-onboarding"])
def test_matching_checkout_uses_isolated_external_adapter(tmp_path, name):
    root, path, config = settings(tmp_path, name)
    plan = load_plan(write(path, config))
    argv = plan.manifest["candidates"][0]["entry"]
    script = (root / ENTRIES[name]).resolve()
    expanded = [sys.executable, str(script), *argv[2:]]
    actual = contract.trusted_adapter_argv(name, expanded)
    assert actual == [sys.executable, "-I", str(Path(contract.__file__).resolve()), str(script), *argv[2:]]


@pytest.mark.parametrize("name,meter,gateway,accepted", [
    ("fsdp-onboarding", "openai-relay", None, False), ("a2", "openai-relay", "native", False),
    ("a2", "anthropic-relay", "native", False), ("a2", "gemini-relay", "anthropic-relay", False),
    ("a2", "anthropic-relay", "anthropic-relay", True), ("a2", "anthropic-relay", None, True),
])
def test_specialized_meter_must_observe_the_actual_model_channel(tmp_path, name, meter, gateway, accepted):
    _, path, config = settings(tmp_path, name)
    arm = config["candidates"][0]
    arm.setdefault("usage", {})["metering"] = meter
    if gateway:
        arm.update(kind="native", entry=[*arm["entry"][:3], "--gateway", gateway, "--", "tool"])
    write(path, config)
    if accepted:
        assert load_plan(path).manifest["candidates"][0]["usage"]["metering"] == meter
    else:
        with pytest.raises(EvalError, match="usage.metering"):
            load_plan(path)


@pytest.mark.parametrize("defect", ["interpreter", "file", "phase", "verifier_args", "verifier_file",
                                    "missing_control", "missing_contract_pin", "kind", "env"])
def test_rejects_invalid_fsdp_adapter_contract_at_plan_time(tmp_path, defect):
    root, path, config = settings(tmp_path, "fsdp-onboarding")
    entry = config["candidates"][0]["entry"]
    if defect == "interpreter":
        entry[0] = "python"
    elif defect == "file":
        helper = path.with_name("other.py")
        helper.write_bytes((root / ENTRIES["fsdp-onboarding"]).read_bytes())
        entry[1] = str(helper)
    elif defect == "phase":
        entry[2] = "verify"
    elif defect == "verifier_file":
        config["verifier"][1] = str(path.with_name("observer_support.py"))
    elif defect == "verifier_args":
        config["verifier"].append("raw")
    elif defect == "missing_control":
        config["pinned_files"].remove("isolation.py")
    elif defect == "missing_contract_pin":
        config["pinned_files"].remove("run_trial_contract.py")
    elif defect == "kind":
        config["candidates"][0]["kind"] = "native"
    elif defect == "env":
        config["pass_env"].append("PYTHONPATH")
    with pytest.raises(EvalError):
        load_plan(write(path, config))


@pytest.mark.parametrize("tail,ok", [
    (["--", "codex", "exec", "--sandbox", "workspace-write", "-"], True),
    (["--sandbox", "docker", "--gateway", "native", "--", "custom-agent", "--task", "{a2_prompt}"], True),
    (["--sandbox=docker", "--gateway=native", "--", "custom-agent"], True),
    (["--workflow", "cannbot"], True), (["--sandbox", "host", "--", "custom-agent"], False),
    (["--sandbox=host", "--", "custom-agent"], False), (["--san", "host", "--", "cmd"], False),
    (["--sandbox", "docker", "--sandbox", "host", "--", "cmd"], False),
    (["--workflow", "unknown"], False), (["--gateway", "native", "--"], False),
])
def test_a2_option_boundary_preserves_container_cli_and_rejects_host_execution(tmp_path, tail, ok):
    _, path, config = settings(tmp_path, "a2")
    entry = config["candidates"][0]["entry"]
    entry[3:] = tail
    if ok:
        assert load_plan(write(path, config)).manifest["candidates"][0]["entry"] == entry
    else:
        with pytest.raises(EvalError):
            load_plan(write(path, config))


def test_a2_task_workspace_and_controller_fixture_agree(tmp_path):
    root, path, config = settings(tmp_path, "a2")
    elsewhere = root / "other-input"
    elsewhere.mkdir()
    config["tasks"][0]["workspace"] = str(elsewhere)
    with pytest.raises(EvalError, match="reference fixture"):
        load_plan(write(path, config))


def test_specialized_adapters_only_accept_artifacts_they_deploy(tmp_path):
    _, path, config = settings(tmp_path, "a2")
    config["candidates"][0]["artifact"] = "fixture"
    with pytest.raises(EvalError, match="stages frozen Git"):
        load_plan(write(path, config))
    del config["candidates"][0]["artifact"]
    config["candidates"][0]["kind"] = "skill"
    with pytest.raises(EvalError, match="kind: workflow"):
        load_plan(write(path, config))

    separate = tmp_path / "second"
    separate.mkdir()
    _, path, config = settings(separate, "fsdp-onboarding")
    arm = next(c for c in config["candidates"] if c["kind"] == "skill")
    arm["artifact_ref"] = "branch-name"
    with pytest.raises(EvalError, match="source commit"):
        load_plan(write(path, config))
    pkg = path.parent / "custom-skill"
    pkg.mkdir()
    (pkg / "SKILL.md").write_text("---\nname: custom-skill\n---\nTest")
    arm["artifact"] = "custom-skill"
    plan = load_plan(write(path, config))
    assert next(c for c in plan.manifest["candidates"] if c["kind"] == "skill")["artifact"]["sha256"]


def test_generic_third_party_adapter_plugs_in_without_core_changes(tmp_path):
    suite = tmp_path / "custom-suite"
    fixture = suite / "fixture"
    fixture.mkdir(parents=True)
    (suite / "prompt.md").write_text("Solve a domain task.", encoding="utf-8")
    (suite / "helper.py").write_text("VALUE = 1\n", encoding="utf-8")
    (suite / "controller.py").write_text(
        "import json, os, sys\n"
        "from pathlib import Path\n"
        "phase = sys.argv[1]\n"
        "if phase == 'candidate':\n"
        "    Path(os.environ['CAP_EVAL_ATTEMPT_DIR'], 'candidate-timing.json').write_text(json.dumps({'agent_wall_seconds': 1.5}))\n"
        "    Path(os.environ['CAP_EVAL_USAGE_FILE']).write_text(json.dumps({'source': 'custom:no_model_call', 'provenance': 'custom_controller', 'coverage': 'complete', 'requests': 0, 'by_model': {}}))\n"
        "else:\n"
        "    Path(os.environ['CAP_EVAL_VERDICT_FILE']).write_text(json.dumps({'verdict': 'pass', 'reason': 'ok', 'isolation': {'engine': 'docker', 'image': 'sha256:' + '1'*64, 'verifier': 'separate-container', 'host_dependencies': {'tool_sha256': '2'*64}}}))\n",
        encoding="utf-8",
    )
    (suite / "controller_contract.py").write_text(
        "from cap_eval.storage import EvalError\n"
        "ADAPTER_NAME = 'custom-domain'\n"
        "CONTROLS = ('controller.py', 'controller_contract.py', 'helper.py')\n"
        "PASS_ENV = {'CUSTOM_TOKEN'}\n"
        "CANDIDATE_ONLY_ENV = ('CUSTOM_TOKEN',)\n"
        "def check_arguments(args, phase, candidate=None):\n"
        "    if args != [phase]:\n"
        "        raise EvalError('invalid custom adapter args')\n",
        encoding="utf-8",
    )
    config = {
        "schema_version": 1,
        "adapter": "custom-domain",
        "model": "test-model",
        "timeout_seconds": 30,
        "pass_env": ["CUSTOM_TOKEN"],
        "pinned_files": ["controller.py", "controller_contract.py", "helper.py"],
        "candidates": [{"id": "arm", "artifact_ref": "v1", "entry": ["{python}", "{root}/controller.py", "candidate"]}],
        "tasks": [{"id": "case-1", "prompt": "prompt.md", "workspace": "fixture",
                   "verifier": ["{python}", "{root}/controller.py", "verify"]}],
    }
    plan = load_plan(write(suite / "eval.yaml", config))
    assert plan.manifest["tasks"][0]["adapter"] == "custom-domain"
    script = (suite / "controller.py").resolve()
    argv = contract.trusted_adapter_argv("custom-domain", [sys.executable, str(script), "candidate"])
    assert argv[:3] == [sys.executable, "-I", str(Path(contract.__file__).resolve())]
    assert argv[3:] == [str(script), "candidate"]

    # Reject contract name mismatch.
    config["adapter"] = "wrong-name"
    with pytest.raises(EvalError, match="does not match declared adapter"):
        load_plan(write(suite / "eval.yaml", config))


def test_public_workspace_cannot_include_grader_and_benchflow_uses_native_prompt(tmp_path):
    fixture = tmp_path / "fixtures"
    fixture.mkdir()
    (fixture / "grader.py").write_text("pass")
    (tmp_path / "prompt").write_text("Make an artifact")
    config = {"schema_version": 1, "timeout_seconds": 15, "model": "local",
              "sandbox": {"image": "sha256:" + "a" * 64},
              "candidates": [{"id": "tool", "artifact_ref": "v1", "entry": ["candidate"]}],
              "tasks": [{"id": "case", "prompt": "prompt", "workspace": "fixtures",
                        "verifier": ["{python}", "{root}/fixtures/grader.py"]}]}
    path = tmp_path / "eval.yaml"
    with pytest.raises(EvalError, match="contains a verifier file"):
        load_plan(write(path, config))
    for grader in ("grader.py", "{workspace}/grader.py", "/workspace/grader.py", "./grader.py"):
        config["tasks"][0]["verifier"] = ["{python}", "-B", grader]
        with pytest.raises(EvalError, match="private pinned file"):
            load_plan(write(path, config))
    task = config["tasks"][0]
    task["verifier"] = ["{python}", "-m", "grader"]
    assert load_plan(write(path, config)).manifest["tasks"][0]["verifier"] == ["{python}", "-I", "-m", "grader"]
    (fixture / "grader.py").rename(tmp_path / "grader.py")
    task = config["tasks"][0]
    task["verifier"] = ["{python}", "{root}/grader.py", "{workspace}/submission"]
    assert load_plan(write(path, config)).manifest["tasks"][0]["sandbox"]
    secret = fixture / "expected.json"
    secret.write_text("{}")
    for field in ("pinned_files", "verifier_inputs"):
        task[field] = ["fixtures/expected.json"]
        with pytest.raises(EvalError, match="private control"):
            load_plan(write(path, config))
        del task[field]
    secret.rename(tmp_path / "expected.json")
    task["verifier_inputs"] = ["expected.json"]
    assert any(item["path"] == "expected.json" for item in load_plan(write(path, config)).manifest["tasks"][0]["verifier_files"])
    del task["verifier_inputs"]
    del config["sandbox"], task["verifier"]
    task.update(backend="benchflow", benchflow_target="fixtures")
    config["candidates"][0].update(benchflow_agent="cli", kind="skill", trigger_mode="implicit", trigger="$my-skill")
    (fixture / "task.md").write_text("Explicitly use $my-skill for this task.")
    with pytest.raises(EvalError, match="Implicit trigger"):
        load_plan(write(path, config))


def test_wheel_ships_domain_agnostic_core_and_runs_external_adapters(tmp_path):
    source = checkout(tmp_path / "source", ENTRIES)
    wheels, installed = tmp_path / "wheels", tmp_path / "installed"
    pip = [sys.executable, "-m", "pip", "--disable-pip-version-check"]
    for cmd in ([*pip, "wheel", "--no-index", "--no-deps", "--no-build-isolation", "--wheel-dir", str(wheels), str(source)],
                [*pip, "install", "--no-index", "--no-deps", "--find-links", str(wheels), "--target", str(installed), "cap-eval"]):
        built = subprocess.run(cmd, cwd=tmp_path, capture_output=True, text=True, timeout=90)
        assert built.returncode == 0, built.stderr
    wheel_path, = wheels.glob("cap_eval-*.whl")
    with zipfile.ZipFile(wheel_path) as archive:
        members = archive.namelist()
    assert not any("fsdp" in member.lower() or "a2" in member.lower() for member in members)
    standalone = tmp_path / "standalone"
    (standalone / "input").mkdir(parents=True)
    (standalone / "prompt.md").write_text("Produce result.txt.", encoding="utf-8")
    (standalone / "workflow.py").write_text(
        "from pathlib import Path\nPath('result.txt').write_text('done', encoding='utf-8')\n",
        encoding="utf-8",
    )
    (standalone / "verify.py").write_text(
        "import json, os\nfrom pathlib import Path\n"
        "result = Path('result.txt').read_text(encoding='utf-8')\n"
        "Path(os.environ['CAP_EVAL_VERDICT_FILE']).write_text(json.dumps({"
        "'verdict': 'pass' if result == 'done' else 'fail'}), encoding='utf-8')\n",
        encoding="utf-8",
    )
    config = write(standalone / "eval.yaml", {
        "schema_version": 1, "model": "local", "timeout_seconds": 10,
        "candidates": [{"id": "workflow", "kind": "workflow", "artifact_ref": "v1",
                        "entry": ["{python}", "{root}/workflow.py"]}],
        "tasks": [{"id": "file", "prompt": "prompt.md", "workspace": "input",
                   "verifier": ["{python}", "{root}/verify.py"]}],
    })
    run_dir = standalone / "run"
    run_script = "import sys; sys.path.insert(0, sys.argv[1]); from cap_eval.cli import main; sys.exit(main(sys.argv[2:]))"
    run = subprocess.run([sys.executable, "-I", "-c", run_script, str(installed),
                          "run", str(config), "-o", str(run_dir)], cwd=standalone,
                         capture_output=True, text=True, timeout=30)
    assert run.returncode == 0, run.stderr
    record, = run_dir.glob("trials/*/*/*/*/record.json")
    assert json.loads(record.read_text(encoding="utf-8"))["verdict"] == "pass"

    program = """
import json, os, subprocess, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from cap_eval.adapters import adapter_contract as ac
from cap_eval.planning.config import load_plan
installed, source = map(Path, sys.argv[1:])
entries = {"a2": "scripts/a2_adapter.py", "fsdp-onboarding": "benchmarks/fsdp-onboarding/run_trial.py"}
out = []
for suite, rel in entries.items():
    path = source / "benchmarks" / suite / "eval.yaml"
    plan = load_plan(path)
    candidate = plan.manifest["candidates"][0]["entry"]
    commands = ac.trusted_adapter_argv(suite, [sys.executable, str(source / rel), *candidate[2:]])
    env = {k: v for k, v in os.environ.items() if not k.startswith(("CAP_EVAL_", "FSDP_"))}
    child = subprocess.run(commands, cwd=source, env=env, capture_output=True, text=True, timeout=20)
    assert child.returncode == 70 and "Traceback" not in child.stderr, child.stderr
    out.append(suite)
print(json.dumps(out))
"""
    result = subprocess.run([sys.executable, "-I", "-c", program, str(installed), str(source)],
                            cwd=tmp_path, env={**os.environ, "PIP_NO_INDEX": "1"},
                            capture_output=True, text=True, timeout=90)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == list(ENTRIES)
