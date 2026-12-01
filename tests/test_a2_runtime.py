import hashlib
import json
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

import pytest

from scripts import a2_container as container, a2_runtime as runtime


IMAGE = "sha256:" + "a" * 64


def test_selected_files_distinguish_installs_with_the_same_version(tmp_path):
    entry = tmp_path / "package.json"
    entry.write_bytes(b'{"version":"1.2.3"}')
    assert runtime.fingerprint(entry)["sha256"] == hashlib.sha256(entry.read_bytes()).hexdigest()
    library = tmp_path / "libtorch_npu.so"
    library.write_bytes(b"a" * (10 * runtime.CHUNK))
    before = runtime.fingerprint(library)
    assert before["size"] == 10 * runtime.CHUNK and "sha256" not in before
    with library.open("r+b") as stream:
        stream.seek(before["size"] // 2)
        stream.write(b"b")
    assert runtime.fingerprint(library)["sample_sha256"] != before["sample_sha256"]
    # Equal bytes outside the five windows cannot be inferred from this digest.
    with library.open("r+b") as stream:
        stream.seek(before["size"] // 2)
        stream.write(b"a")
        stream.seek(runtime.CHUNK + 10)
        stream.write(b"c")
    assert runtime.fingerprint(library) == before


def test_missing_driver_blocks_candidate_before_agent_and_preserves_error(tmp_path, monkeypatch):
    job = tmp_path / "trials/trial"
    job.mkdir(parents=True)
    def unavailable(*_):
        raise RuntimeError("ACL 507033: device already occupied")
    monkeypatch.setattr(container, "measure_runtime", unavailable)
    monkeypatch.setattr(container, "run_candidate", lambda *_: pytest.fail("Agent was started"))
    with pytest.raises(RuntimeError, match="507033"):
        container.main(["candidate", str(tmp_path), "trial", "0", IMAGE, "", "model", "0", "30", "", "{}", "codex"])
    record = json.loads((job / "candidate-runtime.json").read_text())
    assert record["status"] == "failed" and "507033" in record["reason"] and "after" not in record
    timing = json.loads((job / "candidate-timing.json").read_text())
    assert timing["trial"] == "trial" and timing["image"] == IMAGE and timing["device"] == "0"
    assert timing["agent_dispatched"] is False and timing["model_channel_exposed"] is False
    assert timing["agent_wall_seconds"] == 0 and timing["setup_seconds"] >= record["before_seconds"]


def test_postflight_probe_failure_keeps_time_after_agent_was_dispatched(tmp_path, monkeypatch):
    job = tmp_path / "trials/trial"
    job.mkdir(parents=True)
    now = [0.0]
    monkeypatch.setattr(container, "time", SimpleNamespace(monotonic=lambda: now[0]))
    def probe(root, trial, *_):
        if trial.endswith("-before"):
            now[0] += 5
            return {"coverage": "partial"}
        now[0] += 7
        raise RuntimeError("postflight: EL0005")
    def candidate(root, trial, device, image, args, clock):
        now[0] += 2
        clock.model_channel_exposed = True
        clock.agent_start = now[0]
        now[0] += 3
        clock.agent_end = now[0]
        now[0] += 1
        return 0
    monkeypatch.setattr(container, "measure_runtime", probe)
    monkeypatch.setattr(container, "run_candidate", candidate)
    with pytest.raises(RuntimeError, match="postflight: EL0005"):
        container.main(["candidate", str(tmp_path), "trial", "0", IMAGE, "", "model", "0", "30", "", "{}", "codex"])
    timing = json.loads((job / "candidate-timing.json").read_text())
    assert timing["agent_dispatched"] and timing["model_channel_exposed"]
    assert [timing[k] for k in ("setup_seconds", "agent_wall_seconds", "teardown_seconds")] == [7, 3, 8]


def test_preflight_has_priority_over_missing_submission_and_workflow_collection(tmp_path, monkeypatch):
    job = tmp_path / "trials/trial"
    job.mkdir(parents=True)
    def broken(*_):
        raise RuntimeError("torch_npu cannot load drv.so")
    monkeypatch.setattr(container, "collect", lambda *_: pytest.fail("Collected before checking the runtime"))
    monkeypatch.setattr(container, "measure_runtime", broken)
    assert container.main(["verify", str(tmp_path), "trial", "0", IMAGE, "mindspeed"]) == 2
    verdict = json.loads((job / "precision.json").read_text())
    assert verdict["verdict"] == "infra_error" and "drv.so" in verdict["reason"]


def test_missing_submission_is_a_candidate_failure_when_both_probes_pass(tmp_path, monkeypatch):
    verdict = tmp_path / "precision.json"
    phases = []
    def healthy(root, trial, device, image, launcher):
        phases.append(trial)
        return {"coverage": "partial"}
    monkeypatch.setattr(container, "measure_runtime", healthy)
    assert container.run_verifier(tmp_path, "trial", "0", IMAGE, tmp_path / "missing.py", verdict) == 1
    assert phases == ["trial-verifier-before", "trial-verifier-after"]
    assert json.loads(verdict.read_text())["violations"][0]["code"] == "missing_submission"


@pytest.mark.parametrize("phase", ["between", "during"])
def test_different_device_host_or_install_overrides_candidate_verdict(tmp_path, monkeypatch, phase):
    before = {"device": {"device_number": "236:0"}, "host": {"machine_id_sha256": "a" * 64},
              "runtime": {"torch_npu": {"version": "2.1.0", "sample_sha256": "b" * 64}}}
    changed = {**before, "runtime": {"torch_npu": {"version": "2.1.0", "sample_sha256": "c" * 64}}}
    measures = iter([changed] if phase == "between" else [before, changed])
    monkeypatch.setattr(container, "measure_runtime", lambda *_: next(measures))
    if phase == "between":
        monkeypatch.setattr(container, "grade_submission", lambda *_: pytest.fail("Drift wasn't checked before grading"))
    verdict = tmp_path / "precision.json"
    assert container.run_verifier(tmp_path, "trial", "0", IMAGE, tmp_path / "missing", verdict,
                                  runtime.identity_digest(before)) == 2
    assert "changed" in json.loads(verdict.read_text())["reason"]
    assert json.loads(verdict.with_suffix(".runtime.json").read_text())["status"] == "failed"


def test_probe_uses_candidate_image_devices_and_readonly_runtime_without_workspace_or_credentials(tmp_path, monkeypatch):
    monkeypatch.setattr(runtime, "host_device", lambda device: ({"kernel": "6.1"}, {"physical_index": device}))
    def bindings(root, role):
        paths = [root / "venv", root / "host-libs"] + ([root / "node"] if role == "candidate" else [])
        return [(p, p) for p in paths]
    monkeypatch.setattr(container, "runtime_bindings", bindings)
    def create(root, trial, device, image, role):
        assert (root, device, image, role) == (tmp_path, "2", IMAGE, "candidate")
        return "probe", ["docker", "create", "--network", "none", "--read-only", "--device", "/dev/davinci2",
                         *container.mount(root / "venv", root / "venv")]
    monkeypatch.setattr(container, "container_command", create)
    def execute(argv, **options):
        assert argv[:3] == ["docker", "run", "--rm"] and argv[argv.index("--network") + 1] == "none"
        assert argv[argv.index("--device") + 1] == "/dev/davinci2" and "--read-only" in argv
        bindings = [argv[i + 1] for i, arg in enumerate(argv) if arg == "--mount"]
        assert all(item.endswith(",readonly") for item in bindings)
        assert any("a2_runtime.py" in item for item in bindings) and any("verify.py" in item for item in bindings)
        assert not any(name in str(argv) for name in ("auth.json", "model.sock", "prompt.md", "submission.py"))
        assert argv[argv.index("--entrypoint") + 2] == IMAGE and container.BOOTSTRAP in argv
        value = {"device_name": "Ascend910B3", "tensor_check": "pass", "triton_backend": "ascend"}
        return subprocess.CompletedProcess(argv, 0, "CANN log\n" + runtime.PREFIX + json.dumps(value) + "\n")
    monkeypatch.setattr(subprocess, "run", execute)
    measured = container.measure_runtime(tmp_path, "trial", "2", IMAGE)
    assert measured["coverage"] == "partial" and measured["image"] == IMAGE and measured["method"] == runtime.METHOD
    assert [row["used_by_verifier"] for row in measured["mounts"]] == [True, True, False]


def test_legacy_docker_checks_local_immutable_image_before_create(tmp_path, monkeypatch):
    monkeypatch.setattr(container.os, "getuid", lambda: 1000, raising=False)
    monkeypatch.setattr(container.os, "getgid", lambda: 1000, raising=False)
    monkeypatch.setattr(container, "runtime_bindings", lambda *_: [])
    seen = []
    def inspect(command, **kwargs):
        seen.append(command)
        return subprocess.CompletedProcess(command, 0, IMAGE + "\n", "")
    monkeypatch.setattr(subprocess, "run", inspect)
    _, argv = container.container_command(tmp_path, "trial", "2", IMAGE, "grade")
    assert seen == [["docker", "image", "inspect", "--format", "{{.Id}}", IMAGE]]
    assert argv[:2] == ["docker", "create"] and not {"--init", "--pull=never", "--pull"}.intersection(argv)
    monkeypatch.setattr(subprocess, "run", lambda *_args, **_kwargs: SimpleNamespace(
        returncode=1, stderr="No such image", stdout=""))
    with pytest.raises(RuntimeError, match="No such image"):
        container.container_command(tmp_path, "trial", "2", IMAGE, "grade")


@pytest.mark.parametrize(("launcher", "number", "expected_error"), [
    ("codex", 2, None), ("/opt/tools/my-cli", 2, None), ("missing-cli", 2, "unavailable"),
    ("claude", 2, "version check"), ("codex", 1, "small tensor check")])
def test_probe_exercises_the_tensor_and_checks_the_actual_configured_cli(monkeypatch, launcher, number, expected_error):
    observed = []
    class Tensor:
        def __add__(self, value):
            observed.append(("add", value))
            return self
        def cpu(self):
            observed.append("cpu")
            return self
        def item(self):
            return number
    def ones(count, *, dtype, device):
        observed.append((count, dtype, device))
        return Tensor()
    npu = SimpleNamespace(synchronize=lambda device: observed.append(("sync", device)), get_device_name=lambda _: "910B3")
    torch = SimpleNamespace(ones=ones, int32="int32", npu=npu)
    def load(index):
        observed.append(("load_runtime", index))
        return SimpleNamespace(torch=torch, device="npu:0")
    module = SimpleNamespace(load_runtime=load)
    spec = SimpleNamespace(loader=SimpleNamespace(exec_module=lambda m: None))
    monkeypatch.setattr(runtime, "util", SimpleNamespace(spec_from_file_location=lambda *_: spec,
                                                       module_from_spec=lambda _: module))
    target = SimpleNamespace(backend="ascend", arch="Ascend910B3")
    driver = SimpleNamespace(active=SimpleNamespace(get_current_target=lambda: target))
    monkeypatch.setitem(sys.modules, "triton.runtime", SimpleNamespace(driver=driver))
    monkeypatch.setattr(runtime, "loaded_libraries", lambda: [])
    monkeypatch.setattr(runtime, "package_identity", lambda *_: {"version": "1.0"})
    monkeypatch.setattr(runtime, "fingerprint", lambda *_: {"sha256": "c" * 64})
    def installed(name):
        if name == "missing-cli":
            return None
        if name == "claude":
            return {"entry": {}, "version_exit": 1}
        return {"entry": {"path": name, "sample_sha256": "a" * 64}}
    monkeypatch.setattr(runtime, "tool_identity", installed)
    if expected_error:
        with pytest.raises(RuntimeError, match=expected_error):
            runtime.probe(launcher)
    else:
        record = runtime.probe(launcher)
        assert record["tensor_check"] == "pass" and record["triton_backend"] == "ascend"
        if launcher not in runtime.TOOLS:
            assert record["configured_command"] == {"command": launcher, "tool": installed(launcher)}
        else:
            assert "configured_command" not in record
    assert observed == [("load_runtime", 0), (1, "int32", "npu:0"), ("add", 1), "cpu", ("sync", "npu:0")]
