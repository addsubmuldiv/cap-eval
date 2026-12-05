import json
from pathlib import Path
from queue import SimpleQueue
import shutil
import subprocess
import sys
from threading import Thread
from urllib.request import urlopen
import zipfile

import pytest
import yaml

from cap_eval.adapters import adapter_contract as contract
from cap_eval.planning.config import load_plan
from cap_eval.storage import EvalError


ROOT = Path(__file__).resolve().parents[1]


def write(path, value):
    path.write_text(yaml.safe_dump(value, sort_keys=False), encoding="utf-8")
    return path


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
    unified = {"profile": "none", "adapter": "custom-domain",
               "defaults": {"timeout_seconds": 30}, "pass_env": config["pass_env"],
               "pinned_files": config["pinned_files"],
               "candidates": [{"id": "arm", "kind": "workflow", "command": ["{python}", "{root}/controller.py", "candidate"]}],
               "tasks": {"entries": {"case-1": {"prompt": "prompt.md", "workspace": "fixture"}}},
               "verifier": {"kind": "script", "command": ["{python}", "{root}/controller.py", "verify"]}}
    assert load_plan(write(suite / "unified.yaml", unified)).manifest["tasks"][0]["adapter"] == "custom-domain"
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


def test_wheel_runs_repository_example_and_serves_ui_from_standalone_install(tmp_path):
    source = tmp_path / "source"
    shutil.copytree(ROOT / "cap_eval", source / "cap_eval", ignore=shutil.ignore_patterns("__pycache__"))
    skill = Path("skills") / "cap-eval-config"
    shutil.copytree(ROOT / skill, source / skill)
    shutil.copyfile(ROOT / "pyproject.toml", source / "pyproject.toml")
    wheels, installed = tmp_path / "wheels", tmp_path / "installed"
    pip = [sys.executable, "-m", "pip", "--disable-pip-version-check"]
    for cmd in ([*pip, "wheel", "--no-index", "--no-deps", "--no-build-isolation", "--wheel-dir", str(wheels), str(source)],
                [*pip, "install", "--no-index", "--no-deps", "--find-links", str(wheels), "--target", str(installed), "cap-eval"]):
        built = subprocess.run(cmd, cwd=tmp_path, capture_output=True, text=True, timeout=90)
        assert built.returncode == 0, built.stderr
    wheel_path, = wheels.glob("cap_eval-*.whl")
    with zipfile.ZipFile(wheel_path) as archive:
        paths = set(archive.namelist())
        data_files = {path for path in paths if ".data/data/" in path}
        assert {path.split(".data/data/", 1)[1] for path in data_files} == {
            "share/cap-eval/skills/cap-eval-config/SKILL.md",
            "share/cap-eval/skills/cap-eval-config/references/recipes.md",
        }
        assert all(path.startswith("cap_eval/") or ".dist-info/" in path for path in paths - data_files)
        assert {f"cap_eval/ui/static/{asset}" for asset in ("index.html", "app.js", "styles.css")} <= paths

    inspect_skill = ("import sys; sys.path.insert(0, sys.argv[1]); "
                     "from cap_eval.ui.config_assistant import _skill_text; "
                     "assert 'cap-eval-config' in _skill_text()")
    bundled_skill = subprocess.run([sys.executable, "-I", "-c", inspect_skill, str(installed)], cwd=tmp_path,
                                   capture_output=True, text=True, timeout=10)
    assert bundled_skill.returncode == 0, bundled_skill.stderr

    standalone = tmp_path / "standalone"
    shutil.copytree(ROOT / "examples" / "workflow", standalone)
    run_dir = standalone / "run"
    run_script = "import sys; sys.path.insert(0, sys.argv[1]); from cap_eval.cli import main; sys.exit(main(sys.argv[2:]))"
    run = subprocess.run([sys.executable, "-I", "-c", run_script, str(installed),
                          "run", str(standalone / "eval.yaml"), "-o", str(run_dir)], cwd=standalone,
                         capture_output=True, text=True, timeout=30)
    assert run.returncode == 0, run.stderr
    outcomes = {}
    for record in run_dir.glob("trials/*/*/*/*/record.json"):
        result = json.loads(record.read_text(encoding="utf-8"))
        outcomes[result["candidate_id"]] = result["verdict"]
    assert outcomes == {"workflow": "pass", "baseline": "fail"}
    assert (run_dir / "report.md").is_file()

    with subprocess.Popen(
        [sys.executable, "-I", "-u", "-c", run_script, str(installed), "ui", str(standalone),
         "--runs-dir", str(standalone), "--port", "0", "--no-browser"],
        cwd=standalone, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8",
    ) as server:
        assert server.stdout is not None
        startup = SimpleQueue()
        Thread(target=lambda: startup.put(server.stdout.readline()), daemon=True).start()
        try:
            banner = startup.get(timeout=20).strip()
            prefix = "CapEval Web UI running at "
            assert banner.startswith(prefix), banner
            base = banner.removeprefix(prefix)
            with urlopen(base, timeout=5) as response:
                assert response.status == 200 and "CapEval" in response.read().decode("utf-8")
            with urlopen(base + "static/app.js", timeout=5) as response:
                javascript = response.read().decode("utf-8")
                assert "function renderResults" in javascript and "renderManualJudge" not in javascript
            with urlopen(base + "api/project-config", timeout=5) as response:
                assert json.load(response)["exists"]
            with urlopen(base + "api/runs/run", timeout=5) as response:
                results = json.load(response)["report"]["matrix"][0]["results"]
                assert {name: entry["verdict"] for name, entry in results.items()} == outcomes
        finally:
            if server.poll() is None:
                server.terminate()
            server.communicate(timeout=10)
