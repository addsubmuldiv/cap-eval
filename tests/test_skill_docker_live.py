"""Offline native Skill mount controls using a locally installed Linux image with python3."""

import json
import os
from pathlib import Path
import tempfile
import unittest

from cap_eval.cli import main


@unittest.skipUnless(os.environ.get("CAP_EVAL_TEST_IMAGE"), "requires a local Docker image ID")
class DockerSkillControl(unittest.TestCase):
    def test_only_selected_skill_is_installed_in_each_private_home(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "seed").mkdir()
            (root / "prompt").write_text("Perform the offline control.", encoding="utf-8")
            candidates = []
            for harness in ("codex", "claude-code"):
                package = root / harness
                package.mkdir()
                (package / "SKILL.md").write_text(f"---\nname: {harness}-example\ndescription: Check sample.\n---\n"
                                                  "Read the sample.\n", encoding="utf-8")
                candidates.append({"id": harness, "kind": "skill", "harness": harness, "artifact": harness,
                                   "artifact_ref": "v1", "entry": ["{python}", "{root}/candidate.py"]})
            (root / "candidate.py").write_text(
                "import os\nfrom pathlib import Path\n"
                "name = os.environ['CAP_EVAL_CANDIDATE_ID']\n"
                "parent = Path.home() / ('.agents' if name == 'codex' else '.claude') / 'skills'\n"
                "assert [p.name for p in parent.iterdir()] == [name + '-example']\n"
                "skill = parent / (name + '-example') / 'SKILL.md'\n"
                "assert skill.read_bytes() == Path('/artifact/SKILL.md').read_bytes()\n"
                "try:\n    skill.write_text('changed')\nexcept OSError:\n    Path('seen').touch()\n"
                "else:\n    raise AssertionError('skill mount was writable')\n", encoding="utf-8")
            (root / "verify.py").write_text(
                "import os,json\nfrom pathlib import Path\n"
                "assert not Path('/artifact').exists()\n"
                "assert not any((Path.home()/p/'skills').exists() for p in ('.agents','.claude'))\n"
                "Path(os.environ['CAP_EVAL_VERDICT_FILE']).write_text(json.dumps({'verdict': "
                "'pass' if (Path(os.environ['CAP_EVAL_WORKSPACE'])/'seen').exists() else 'fail'}))\n", encoding="utf-8")
            config = root / "eval.yaml"
            config.write_text(json.dumps({"schema_version": 1, "model": "offline", "timeout_seconds": 45,
                "sandbox": {"image": os.environ["CAP_EVAL_TEST_IMAGE"], "network": "none"}, "candidates": candidates,
                "tasks": [{"id": "fixture", "workspace": "seed", "prompt": "prompt",
                           "verifier": ["{python}", "{root}/verify.py"]}]}), encoding="utf-8")
            output = root / "run"
            self.assertEqual(main(["run", str(config), "-o", str(output)]), 0)
            records = [json.loads(p.read_text(encoding="utf-8")) for p in output.rglob("record.json")]
            self.assertEqual(len(records), 2)
            for record in records:
                self.assertEqual(record["verdict"], "pass", record.get("reason"))
                self.assertEqual(record["execution"]["skill_installation"]["trigger_status"], "unknown")
