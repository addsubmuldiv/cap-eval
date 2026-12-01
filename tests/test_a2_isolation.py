from pathlib import Path
import json
import pytest

from scripts import a2_container


def test_worker_never_receives_golden_answers_or_verdict_path(tmp_path, monkeypatch):
    submission = tmp_path / "submission.py"
    submission.write_text("raise RuntimeError('host must never import the submission')")
    verdict = tmp_path / "precision.json"
    image = "sha256:" + "1" * 64
    phases = []

    def run(root, trial, device, pinned_image, role, args, command, timeout):
        assert pinned_image == image
        mounts = {}
        for arg in args[1::2]:
            fields = dict(item.split("=", 1) for item in arg.split(",") if "=" in item)
            mounts[fields["dst"]] = (Path(fields["src"]), arg.endswith(",readonly"))
        phases.append(role)
        if role == "prepare":
            assert set(mounts) == {"/opt/suite/verify.py", "/opt/suite/fixture", "/inputs", "/expected", "/results"}
        elif role == "worker":
            assert set(mounts) == {"/opt/worker.py", "/delivery/submission.py", "/inputs", "/outputs"}
            assert mounts["/delivery/submission.py"] == (submission, True)
            assert mounts["/inputs"][1] and not mounts["/outputs"][1]
            (mounts["/outputs"][0] / "verdict.json").write_text('{"verdict":"pass"}')
            return 1
        else:
            assert role == "grade"
            assert set(mounts) == {"/opt/suite/verify.py", "/expected", "/outputs", "/results"}
            assert mounts["/outputs"][1]
            assert "--worker-code" in command and command[command.index("--worker-code") + 1] == "1"
            (mounts["/results"][0] / "verdict.json").write_text('{"verdict":"fail"}')
            return 1
        return 0

    monkeypatch.setattr(a2_container, "run_offline", run)
    monkeypatch.setattr(a2_container, "measure_runtime", lambda *_: {"coverage": "partial"})
    assert a2_container.run_verifier(tmp_path, "trial", "0", image, submission, verdict) == 1
    assert json.loads(verdict.read_text()) == {"verdict": "fail", "host_dependencies": {"coverage": "partial"}}
    assert phases == ["prepare", "worker", "grade"]


def test_staged_runtime_directory_cannot_expose_peer_trials_or_private_sources(tmp_path):
    for name in ("trials", "payload", "sources"):
        private = tmp_path / name
        private.mkdir()
        with pytest.raises(ValueError, match="overlaps private A2 data"):
            a2_container.runtime_source(tmp_path, private)
    with pytest.raises(ValueError, match="overlaps private A2 data"):
        a2_container.runtime_source(tmp_path, tmp_path)
    runtime = tmp_path / "venv"
    runtime.mkdir()
    assert a2_container.runtime_source(tmp_path, runtime) == runtime.resolve()
