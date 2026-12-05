import json
from pathlib import Path
import subprocess
import unittest
from unittest.mock import patch
from tempfile import TemporaryDirectory

from cap_eval.adapters.benchflow_backend import run_benchflow


class BenchFlowBackendTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.task = self.root / "orders"
        self.task.mkdir()
        (self.task / "task.md").write_text(
            '---\nschema_version: "1.3"\nagent:\n  timeout_sec: 30\n---\nMake a file.\n',
            encoding="utf-8",
        )
        self.attempt = self.root / "attempt"
        self.attempt.mkdir()

    def run_trial(self, agent, result, *, reward_text=None, jobs_exit=0, version="0.9.3"):
        def run_cli(args, **kwargs):
            if args[1:] == ["--version"]:
                return subprocess.CompletedProcess(args, 0, stdout=f"benchflow {version}\n")
            self.assertEqual(args[1], "run")
            self.assertEqual(Path(args[2]), self.task.resolve())
            self.assertEqual(args[args.index("--agent") + 1], agent)
            self.assertEqual(args[args.index("--verifier-sandbox") + 1], "separate")
            self.assertEqual(args[args.index("--retry-attempts") + 1], "0")
            self.assertEqual(
                json.loads(args[args.index("--config-override") + 1]),
                {"agent": {"timeout_sec": 90}},
            )
            self.assertIn("--freeze-workspace", args)
            if agent in {"oracle", "nop"}:
                self.assertNotIn("--model", args)
            else:
                self.assertEqual(args[args.index("--model") + 1], "demo-model")
            args_jobs = Path(args[args.index("--jobs-dir") + 1])
            job = args[args.index("--job") + 1]
            trial = args_jobs / job / "orders__trial-1"
            (trial / "verifier").mkdir(parents=True)
            (trial / "evidence" / "workspace").mkdir(parents=True)
            (trial / "result.json").write_text(json.dumps(result), encoding="utf-8")
            if reward_text is not None:
                (trial / "verifier" / "reward.txt").write_text(reward_text, encoding="utf-8")
            return subprocess.CompletedProcess(args, jobs_exit)

        with patch("cap_eval.adapters.benchflow_backend.shutil.which", return_value="benchflow"), patch(
            "cap_eval.adapters.benchflow_backend.subprocess.run", side_effect=run_cli
        ):
            return run_benchflow(
                task={"id": "orders", "benchflow_target": str(self.task)},
                candidate={"id": agent, "benchflow_agent": agent},
                attempt_dir=self.attempt,
                model="demo-model",
                timeout_seconds=90,
                config_dir=self.root,
            )

    @staticmethod
    def native_control(agent, reward):
        return {
            "task_name": "orders",
            "agent": agent,
            "agent_name": agent,
            "model": None,
            "rewards": {"reward": reward},
            "verifier_isolation": "separate",
            "error": None,
            "verifier_error": None,
            "agent_result": {"no_usage_reason": "no_model_call"},
            "final_metrics": {"total_prompt_tokens": None, "total_completion_tokens": None},
        }

    def test_oracle_requires_independent_reward_and_records_confirmed_no_model_usage(self):
        result = self.run_trial("oracle", self.native_control("oracle", 1.0), reward_text="1\n")
        self.assertEqual(result["verdict"], "pass")
        self.assertEqual(result["usage"]["coverage"], "complete")
        self.assertEqual(result["usage"]["by_model"], {})
        self.assertTrue(any(path.endswith("/result.json") for path in result["evidence"]))
        self.assertTrue(any(path.endswith("/evidence/workspace") for path in result["evidence"]))

    def test_nop_records_failed_delivery_with_zero_reward(self):
        result = self.run_trial("nop", self.native_control("nop", 0.0), reward_text="0\n")
        self.assertEqual(result["verdict"], "fail")
        self.assertEqual(result["usage"]["coverage"], "complete")

    def test_synthetic_zero_without_a_verifier_reward_is_an_infrastructure_error(self):
        result = self.run_trial("nop", self.native_control("nop", 0.0))
        self.assertEqual(result["verdict"], "infra_error")

    def test_shared_verifier_result_cannot_count_as_a_pass(self):
        native = self.native_control("oracle", 1.0)
        native["verifier_isolation"] = "shared"
        result = self.run_trial("oracle", native, reward_text="1\n")
        self.assertEqual(result["verdict"], "infra_error")

    def test_timing_comes_from_distinct_native_phases(self):
        native = self.native_control("oracle", 1.0)
        native["timing"] = {"agent_execution": 0.5, "verifier": 4.0, "verifier_sandbox_total": 12.0}
        result = self.run_trial("oracle", native, reward_text="1\n")
        self.assertEqual(result["execution"]["duration_seconds"], 0.5)
        self.assertEqual(result["verifier_execution"]["duration_seconds"], 4.0)
        self.assertEqual(result["execution"]["status"], "completed")
        self.assertIsNone(result["execution"]["returncode"])
        self.assertGreaterEqual(result["execution"]["backend_wall_seconds"], 0)

    def test_scored_agent_timeout_uses_the_verifier_reward_and_partial_usage(self):
        native = self.native_control("codex-acp", 0.0)
        native["model"] = "demo-model"
        native["error"] = "Agent exceeded wall-clock budget"
        native["error_category"] = "timeout"
        native["agent_result"] = {
            "usage_source": "proxy",
            "usage_incomplete": True,
            "n_input_tokens": 100,
            "n_cache_read_tokens": 25,
            "n_cache_write_tokens": 4,
            "n_output_tokens": 15,
        }
        native["final_metrics"] = {
            "total_prompt_tokens": 129,
            "total_completion_tokens": 15,
        }
        result = self.run_trial("codex-acp", native, reward_text="0\n", jobs_exit=1)
        self.assertEqual(result["verdict"], "fail")
        self.assertEqual(result["usage"]["coverage"], "partial")
        self.assertEqual(result["usage"]["by_model"]["demo-model"], {
            "input_tokens": 129, "output_tokens": 15, "cache": {"measured_input_tokens": 129, "read_input_tokens": 25}})
        self.assertEqual(result["usage"]["observations"][0]["uncached_input_tokens"], 100)
        self.assertEqual(result["execution"]["status"], "timeout")
        self.assertEqual(result["execution"]["backend_returncode"], 1)

    def test_missing_model_telemetry_stays_unknown(self):
        native = self.native_control("codex-acp", 1.0)
        native["model"] = "demo-model"
        native["agent_result"] = {"usage_source": "unavailable", "no_usage_reason": None}
        result = self.run_trial("codex-acp", native, reward_text="1\n")
        self.assertEqual(result["verdict"], "pass")
        self.assertEqual(result["usage"]["coverage"], "unknown")
        self.assertEqual(result["usage"]["by_model"], {})

    def test_wrong_benchflow_version_is_reported_before_any_trial(self):
        result = self.run_trial("oracle", self.native_control("oracle", 1.0), version="0.10.4")
        self.assertEqual(result["verdict"], "infra_error")
        self.assertFalse((self.attempt / "benchflow" / "cap-eval").exists())
