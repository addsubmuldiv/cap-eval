from importlib import import_module
import json
import os
from pathlib import Path
import subprocess

import pytest
import yaml


BENCHMARK = Path(__file__).resolve().parents[1] / "benchmarks/fsdp-onboarding"


@pytest.fixture
def public_launch(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(BENCHMARK))
    launcher = import_module("native_launch")
    repo = tmp_path / "repo"
    trainer = repo / "fsdp_training/train/trainer.py"
    trainer.parent.mkdir(parents=True)
    trainer.touch()
    task_path, out = tmp_path / "task.json", tmp_path / "run"
    task = {"recipe": {"training": {"save": "", "enabled": False, "train_iters": 20},
                       "data": {"dataset_param": {"basic_parameters": {"cache_dir": None}}}}}
    task_path.write_text(json.dumps(task), encoding="utf-8")
    (repo / "onboarding.yaml").write_text(yaml.safe_dump(task["recipe"]), encoding="utf-8")
    command = ["--task", str(task_path), "--repo", str(repo), "--out", str(out)]
    return launcher, repo, trainer, out, task, command


def test_public_launcher_preserves_recipe_and_returns_native_status(public_launch, monkeypatch):
    launcher, repo, trainer, out, task, command = public_launch

    def launch(actual_repo, actual_task, config, actual_trainer, actual_out):
        assert (actual_repo, actual_trainer, actual_out) == (repo, trainer, out)
        assert actual_task == task
        assert config == out / "effective.yaml"
        expected = {**task["recipe"], "data": {"dataset_param": {"basic_parameters": {
            "cache_dir": str(out / "data-cache"),
        }}}}
        assert yaml.safe_load(config.read_text(encoding="utf-8")) == expected
        return 7

    monkeypatch.setattr(launcher, "launch_training", launch)
    assert launcher.main(command) == 7


def test_public_launcher_rejects_type_change_before_training(public_launch, monkeypatch, capsys):
    launcher, repo, _, out, task, command = public_launch
    task["recipe"]["training"]["enabled"] = 0  # Equal to False in Python, distinct in YAML.
    (repo / "onboarding.yaml").write_text(yaml.safe_dump(task["recipe"]), encoding="utf-8")
    monkeypatch.setattr(launcher, "launch_training", lambda *args: pytest.fail("training ran"))

    with pytest.raises(SystemExit) as error:
        launcher.main(command)

    assert error.value.code == 2
    assert "differs from the frozen task recipe" in capsys.readouterr().err
    assert not out.exists()


def test_shared_launcher_uses_rank_and_runtime_from_task(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(BENCHMARK))
    launcher = import_module("native_launch")
    repo, out = tmp_path / "repo", tmp_path / "out"
    out.mkdir()
    task = {"python": str(tmp_path / "environment/python"), "ranks": 2,
            "devices": [4, 5], "turbo": str(tmp_path / "turbo"), "train_timeout": 7}
    entrypoint = tmp_path / "observe.py"
    config = out / "effective.yaml"

    class Process:
        pid = 42

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            pass

        def poll(self):
            return None

        def wait(self, *, timeout):
            if timeout == task["train_timeout"]:
                raise subprocess.TimeoutExpired("torchrun", timeout)
            assert timeout == 5
            return -15

    def popen(argv, *, cwd, env, stdout, stderr, start_new_session):
        assert argv == [task["python"], "-m", "torch.distributed.run", "--standalone", "--nnodes=1",
                        "--nproc-per-node=2", str(entrypoint), str(config)]
        assert cwd == repo and start_new_session
        assert env["ASCEND_RT_VISIBLE_DEVICES"] == "4,5"
        assert env["PYTHONPATH"] == os.pathsep.join((str(repo), task["turbo"]))
        assert env["HF_HUB_OFFLINE"] == env["HF_DATASETS_OFFLINE"] == "1"
        assert env["FSDP_OBSERVE_DIR"] == str(out)
        assert Path(stdout.name) == out / "training.log"
        assert stderr == subprocess.STDOUT
        return Process()

    signals = []
    monkeypatch.setattr(launcher.os, "killpg", lambda pid, sig: signals.append((pid, sig)), raising=False)
    monkeypatch.setattr(launcher.subprocess, "Popen", popen)
    with pytest.raises(subprocess.TimeoutExpired):
        launcher.launch_training(repo, task, config, entrypoint, out,
                                 extra_env={"FSDP_OBSERVE_DIR": str(out)})
    assert signals == [(Process.pid, launcher.signal.SIGTERM)]
