"""Offline two-arm control. Set CAP_EVAL_TEST_IMAGE to an installed immutable Linux image with python3."""

import json
import os
from pathlib import Path
import tempfile
import unittest

import yaml

from cap_eval.cli import main


@unittest.skipUnless(os.environ.get("CAP_EVAL_TEST_IMAGE"), "requires a local Docker image ID")
class DockerControl(unittest.TestCase):
    def test_two_candidates_and_repeats(self):
        image = os.environ["CAP_EVAL_TEST_IMAGE"]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "fixture").mkdir()
            (root / "fixture/helper.py").write_text("owner = 'public'\n", encoding="utf-8")
            (root / "helper.py").write_text("owner = 'verifier'\n", encoding="utf-8")
            (root / "prompt.txt").write_text("Deliver a file", encoding="utf-8")
            (root / "candidate.py").write_text(
                "from pathlib import Path\nimport os\n"
                "assert not (Path.home()/'round-marker').exists()\n"
                "(Path.home()/'round-marker').write_text('this phase')\n"
                "assert not Path('delivery.txt').exists()\n"
                "assert not Path('/opt/capeval/entry/verifier.py').exists()\n"
                "if os.environ['CAP_EVAL_CANDIDATE_ID'] == 'correct':\n"
                "    Path('delivery.txt').write_text('ready')\n", encoding="utf-8")
            (root / "verifier.py").write_text(
                "from pathlib import Path\nimport json,os\n"
                "import helper\n"
                "assert helper.owner == 'verifier'\n"
                "assert not (Path.home()/'round-marker').exists()\n"
                "assert not Path('/opt/capeval/entry/candidate.py').exists()\n"
                "assert Path.cwd() != Path(os.environ['CAP_EVAL_WORKSPACE'])\n"
                "verdict = 'pass' if (Path(os.environ['CAP_EVAL_WORKSPACE'])/'delivery.txt').is_file() else 'fail'\n"
                "Path(os.environ['CAP_EVAL_VERDICT_FILE']).write_text(json.dumps({'verdict':verdict}))\n", encoding="utf-8")
            config = {"schema_version": 1, "model": "offline-control", "repeats": 2, "timeout_seconds": 40,
                      "sandbox": {"image": image, "network": "none"},
                      "candidates": [{"id": name, "artifact_ref": name, "entry": ["{python}", "{root}/candidate.py"]}
                                     for name in ("correct", "empty")],
                      "tasks": [{"id": "delivery", "workspace": "fixture", "prompt": "prompt.txt", "resources": [],
                                 "verifier_inputs": ["helper.py"], "verifier": ["{python}", "{root}/verifier.py"]}]}
            path = root / "eval.yaml"
            path.write_text(yaml.safe_dump(config), encoding="utf-8")
            run = root / "run"
            self.assertEqual(main(["run", str(path), "-o", str(run), "--jobs", "2"]), 0)
            report = json.loads((run / "report.json").read_text(encoding="utf-8"))
            hosts = []
            for row in report["matrix"]:
                for name, expected in (("correct", "pass"), ("empty", "fail")):
                    observed = row["results"][name]
                    self.assertEqual(observed["verdict"], expected, observed.get("reason"))
                    self.assertEqual(observed["timing"]["candidate_returncode"], 0)
                    self.assertEqual(observed["isolation"]["image"], image)
                    self.assertEqual(observed["isolation"]["forwarded_env"], [])
                    host = observed["isolation"]["docker_host"]
                    self.assertRegex(host["daemon_id_sha256"], r"^[0-9a-f]{64}$")
                    self.assertGreater(host["cpus"], 0)
                    self.assertGreater(host["memory_bytes"], 0)
                    self.assertTrue(host["kernel"] and host["architecture"])
                    hosts.append(host)
            self.assertTrue(all(host == hosts[0] for host in hosts))
            self.assertEqual(report["comparisons"][0]["evidence_grade"], "controlled")
