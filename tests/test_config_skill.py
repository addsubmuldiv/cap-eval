"""Keep the configuration author's actual YAML examples valid against V2."""

import json
import re
from pathlib import Path

import pytest
import yaml

from cap_eval.cli import main
from cap_eval.native_harness import skill_name
from cap_eval.planning import quickstart


ROOT = Path(__file__).resolve().parents[1]
SKILL = ROOT / "skills" / "cap-eval-config"


def yaml_examples(file):
    return re.findall(r"```yaml\n(.*?)\n```", file.read_text(encoding="utf-8"), re.S)


def test_configuration_skill_is_discoverable_and_self_contained():
    doc = (SKILL / "SKILL.md").read_text(encoding="utf-8")
    metadata = yaml.safe_load(doc.split("---", 2)[1])
    assert metadata["name"] == SKILL.name
    assert skill_name(SKILL) == SKILL.name
    assert "eval.yaml" in metadata["description"]
    assert (SKILL / "references" / "recipes.md").is_file()
    assert "skills/cap-eval-config/SKILL.md" in (ROOT / "README.md").read_text(encoding="utf-8")
    assert "cap-eval-config" in (ROOT / "skills" / "cap-eval" / "SKILL.md").read_text(encoding="utf-8")
    assert len(yaml_examples(SKILL / "SKILL.md")) == 1
    assert len(yaml_examples(SKILL / "references" / "recipes.md")) == 4


@pytest.fixture
def business_files(tmp_path, monkeypatch):
    project = tmp_path / "project"
    for task_id in ("normal", "edge"):
        task = project / "tasks" / task_id
        (task / "workspace").mkdir(parents=True)
        (task / "prompt.md").write_text("Write the expected result.", encoding="utf-8")
        (task / "workspace" / "input.txt").write_text("expected", encoding="utf-8")

    for skill_dir in (tmp_path / "existing-tools" / "my-skill",
                      tmp_path / "skills" / "skill-v1", tmp_path / "skills" / "skill-v2"):
        skill_dir.mkdir(parents=True)
        (skill_dir / "SKILL.md").write_text(
            "---\nname: demo-skill\ndescription: Produce the expected result.\n---\nWrite the result.\n",
            encoding="utf-8",
        )

    (tmp_path / "existing-tools" / "workflow.py").write_text(
        "import argparse\nfrom pathlib import Path\n"
        "p=argparse.ArgumentParser()\np.add_argument('--task')\np.add_argument('--output')\n"
        "a=p.parse_args()\nPath(a.output, 'result.txt').write_text('expected')\n",
        encoding="utf-8",
    )
    workflows = tmp_path / "workflows"
    workflows.mkdir()
    (workflows / "a.py").write_text(
        "from pathlib import Path\nPath('result.txt').write_text(Path('input.txt').read_text())\n",
        encoding="utf-8",
    )
    (workflows / "b.py").write_text(
        "from pathlib import Path\nPath('result.txt').write_text('different')\n",
        encoding="utf-8",
    )
    (workflows / "read_fixed_file.py").write_text(
        "from pathlib import Path\nPath('result.txt').write_text(Path('request.md').read_text())\n",
        encoding="utf-8",
    )
    verifier = (
        "import json, os\nfrom pathlib import Path\n"
        "result=Path(os.environ['CAP_EVAL_WORKSPACE'], 'result.txt')\n"
        "passed=result.is_file() and result.read_text()=='expected'\n"
        "Path(os.environ['CAP_EVAL_VERDICT_FILE']).write_text("
        "json.dumps({'verdict':'pass' if passed else 'fail','reason':'output comparison'}))\n"
    )
    for name in ("verify.py", "verify-edge.py"):
        (project / name).write_text(verifier, encoding="utf-8")
    (project / "acceptance.md").write_text("Check result.txt against the required result.", encoding="utf-8")
    dataset = tmp_path / "dataset"
    (dataset / "input").mkdir(parents=True)
    (dataset / "external.md").write_text("Write the expected result.", encoding="utf-8")
    (dataset / "input" / "input.txt").write_text("expected", encoding="utf-8")

    # Exercise default profile and native-CLI preflight, without real credentials
    # or model executions. The offline workflow examples need neither.
    auth = tmp_path / "mock-auth.json"
    auth.write_text(json.dumps({"tokens": {"access_token": "mock-only"}}), encoding="utf-8")
    monkeypatch.setenv("CAP_EVAL_CODEX_AUTH_FILE", str(auth))
    monkeypatch.setattr(quickstart, "harness_executable",
                        lambda kind, *args: "codex" if kind == "codex" else None)
    monkeypatch.setattr(quickstart, "relay_ready", lambda *args: False)
    return project


@pytest.mark.parametrize(
    "file,index,candidate_ids,verifiers,trials",
    [
        ("SKILL.md", 0, ["my-skill", "my-workflow", "raw-agent"],
         {"normal": "agent", "edge": "agent"}, 6),
        ("references/recipes.md", 0, ["skill-v1", "skill-v2", "raw-agent"],
         {"normal": "agent", "edge": "agent"}, 6),
        ("references/recipes.md", 1, ["workflow-a", "workflow-b"],
         {"normal": "script", "edge": "script"}, 4),
        ("references/recipes.md", 2, ["file-workflow"],
         {"normal": "script", "edge": "script", "external": "manual"}, 6),
        ("references/recipes.md", 3, ["workflow"],
         {"normal": "agent", "edge": "agent"}, 2),
    ],
)
def test_skill_yaml_examples_pass_actual_preflight(business_files, capsys, file, index,
                                                   candidate_ids, verifiers, trials):
    path = business_files / "eval.yaml"
    path.write_text(yaml_examples(SKILL / file)[index] + "\n", encoding="utf-8")
    assert main(["check", str(path), "--json"]) == 0
    check = json.loads(capsys.readouterr().out)
    assert [c["id"] for c in check["candidates"]] == candidate_ids
    assert {t["id"]: t["verifier_kind"] for t in check["tasks"]} == verifiers
    assert check["scale"]["trials"] == trials
    # Authoring/preflight does not create a run or execute either candidate.
    assert not (business_files / "runs").exists()
    assert not list(business_files.rglob("result.txt"))


def test_fixed_file_workflow_recipe_runs_without_framework_aware_candidates(business_files):
    """The pure-Python recipe represents real black-box commands, not invented arguments."""
    path = business_files / "eval.yaml"
    path.write_text(yaml_examples(SKILL / "references" / "recipes.md")[1] + "\n",
                    encoding="utf-8")
    original = (business_files.parent / "workflows" / "a.py").read_bytes()
    out = business_files.parent / "offline-run"
    assert main(["run", str(path), "-o", str(out)]) == 0
    report = json.loads((out / "report.json").read_text(encoding="utf-8"))
    assert {c["id"]: c["passed_runs"] for c in report["candidates"]} == {
        "workflow-a": 2, "workflow-b": 0,
    }
    assert (business_files.parent / "workflows" / "a.py").read_bytes() == original
