from contextlib import nullcontext
from importlib import import_module
from pathlib import Path
import sys
from subprocess import CompletedProcess

import pytest


@pytest.fixture
def verifier(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "benchmarks/fsdp-onboarding"))
    return import_module("verify")


def trial(mode):
    task = {"ranks": 1, "steps": 2, "mode": mode, "model_type": "llama", "layers": 42,
            "modality": "text", "min_relative_drop": 0.01}
    rank = {"rank": 0, "world_size": 1, "model_type": "llama", "layers": 42,
            "official_weights": True, "optimizer_steps": 2,
            "metrics": [{"step": 1, "loss": 5.0, "grad_norm": 1.4},
                        {"step": 2, "loss": 4.9, "grad_norm": 1.1}],
            "loss_before": 5.0, "loss_after": 4.8, "probe_batches": ["fixed"],
            "probe_batches_after": ["fixed"], "vision_forward": False,
            "sft_labels": {"probe_batches": 1, "training_batches": 2, "first_error": None},
            "base_trainable": 12 if mode == "full" else 0,
            "frozen_base": 0 if mode == "full" else 12,
            "base_changed": 4 if mode == "full" else 0,
            "adapters": 0 if mode == "full" else 4,
            "adapter_changed": 0 if mode == "full" else 4}
    return task, rank


@pytest.mark.parametrize("mode", ["full", "lora"])
def test_accepts_rank_evidence_from_training(verifier, mode):
    task, rank = trial(mode)
    assert verifier.judge(task, [rank]) == []


@pytest.mark.parametrize(("labels", "has_attention_mask", "error"), [
    ([-100, -100, -100, 3, 90, -100], True, None),
    ([1, 91, 2, 3, 90, -100], True, "assistant target"),
    ([-100, 91, -100, 3, 90, -100], True, "context token"),
    ([-100, -100, -100, 3, 90, 90], True, "padding"),
    ([-100, -100, -100, 3, 90, 90], False, "multiple stop tokens"),
    ([-100, -100, -100, -100, -100, -100], True, "no supervised"),
])
def test_checks_supervised_tokens_against_fixed_question_and_answer(verifier, labels, has_attention_mask, error):
    words = {1: "What ", 2: "is shown?", 3: "A cat."}

    def decode(ids):
        return "".join(words.get(token, "") for token in ids)

    mask = [1, 1, 1, 1, 1, 0] if has_attention_mask else None
    result = verifier.check_sft_labels(
        [1, 91, 2, 3, 90, 90], labels, mask, decode=decode,
        examples=[("What is shown?", "A cat.")], stop_ids={90}, context_ids={91},
    )
    assert result is None if error is None else error in result


def test_live_judgment_requires_sft_evidence_for_probe_and_training(verifier):
    task, rank = trial("full")
    audit = rank.pop("sft_labels")
    assert [issue["code"] for issue in verifier.judge(task, [rank])] == ["sft_labels"]
    rank["sft_labels"] = audit
    assert verifier.judge(task, [rank]) == []
    rank["sft_labels"]["first_error"] = "training batch 2: supervised tokens do not match the assistant target"
    rank["loss_after"] = rank["loss_before"]
    issue, loss_issue = verifier.judge(task, [rank])
    assert issue["code"] == "sft_labels"
    assert "training batch 2" in issue["message"]
    assert loss_issue["code"] == "probe_loss_drop"


@pytest.mark.parametrize(("key", "value", "reason"), [
    ("official_weights", False, "official weight"),
    ("layers", 2, "model layers"),
    ("optimizer_steps", 1, "step count"),
    ("loss_after", 5.0, "loss did not decrease"),
    ("probe_batches_after", ["other"], "mismatched"),
    ("base_changed", 0, "No update"),
])
def test_rejects_missing_training_invariants(verifier, key, value, reason):
    task, rank = trial("full")
    rank[key] = value
    assert any(reason in error["message"] for error in verifier.judge(task, [rank]))


def test_rejects_nonfinite_metrics_and_log_only_evidence(verifier):
    task, rank = trial("full")
    rank["metrics"][1]["grad_norm"] = float("inf")
    assert verifier.judge(task, [rank])[0]["observed"] == {"step": 2, "loss": 4.9, "grad_norm": None}
    missing = verifier.judge(task, [])[0]
    assert missing["expected"] == {"count": 1}
    assert missing["observed"] == {"count": 0}


def test_requires_frozen_lora_base_and_visual_forward(verifier):
    task, rank = trial("lora")
    task["modality"] = "vision"
    rank["base_trainable"] = 1
    errors = verifier.judge(task, [rank])
    assert any("visual branch" in error["message"] for error in errors)
    assert any("did not freeze" in error["message"] for error in errors)


def test_failed_probe_reports_expected_threshold_and_actual_loss(verifier):
    task, rank = trial("full")
    rank["loss_after"] = 4.99
    issue, = verifier.judge(task, [rank])
    assert issue["code"] == "probe_loss_drop"
    assert issue["rank"] == 0
    assert issue["expected"]["min_relative_drop"] == 0.01
    assert issue["observed"]["loss_after"] == 4.99
    assert issue["observed"]["relative_drop"] == pytest.approx(0.002)


def test_missing_freeze_evidence_cannot_pass_lora(verifier):
    task, rank = trial("lora")
    del rank["base_trainable"]
    issue, = verifier.judge(task, [rank])
    assert issue["code"] == "trainable_parameters"
    assert issue["expected"]["base_trainable"] == 0
    assert issue["observed"]["base_trainable"] is None


def test_reduced_checkpoint_keeps_attentions_and_visual_layers(verifier):
    reducer = import_module("reduce_checkpoint")
    config = {"text_config": {"num_hidden_layers": 4, "layer_types": ["conv", "global", "conv", "global"]}}
    with pytest.raises(ValueError, match="omit a structural type"):
        reducer.shorten(config, 1)
    assert reducer.shorten(config, 2) == 4
    assert config["text_config"]["layer_types"] == ["conv", "global"]
    assert reducer.retain("model.language_model.layers.1.self_attn.weight", 2)
    assert not reducer.retain("model.language_model.layers.2.self_attn.weight", 2)
    assert reducer.retain("model.vision_tower.layers.5.self_attn.weight", 2)


def test_reports_native_exception_instead_of_elastic_wrapper(verifier, tmp_path):
    log = tmp_path / "training.log"
    log.write_text("[fsdp-observe rank=0] stage=training\n"
                   "[rank0]: Traceback (most recent call last):\n"
                   '[rank0]:   File "/repo/loss.py", line 7, in chunkloss_forward\n'
                   "[rank0]: TypeError: chunkloss_forward needs loss_func\n"
                   "[rank1]: RuntimeError: another rank exited\n"
                   "torch.distributed.elastic.multiprocessing.errors.ChildFailedError: \n", encoding="utf-8")
    failure = verifier.training_failure(log, 1)
    assert failure["message"] == "TypeError: chunkloss_forward needs loss_func"
    assert (failure["stage"], failure["rank"], failure["log_line"]) == ("training", 0, 4)
    assert failure["frame"] == {"file": "/repo/loss.py", "line": 7, "function": "chunkloss_forward"}


def test_keeps_hccl_error_code_and_unconnected_rank(verifier, tmp_path):
    log = tmp_path / "training.log"
    log.write_text("[rank5]: RuntimeError: HCCL function error: hcclCommInitRootInfoConfig\n"
                   "[rank5]: [ERROR] ERR02200 DIST call hccl api failed.\n"
                   '[rank5]: (EI0015): List of unconnected ranks: "[3,]".\n', encoding="utf-8")
    failure = verifier.training_failure(log, 1)
    assert (failure["stage"], failure["rank"], failure["code"]) == ("distributed_initialization", 5, "EI0015")
    assert failure["observed"]["unconnected_ranks"] == [3]


@pytest.mark.parametrize(("recipe", "fields"), [
    (None, ["onboarding.yaml"]),
    ("model: [", ["onboarding.yaml"]),
    ("{model: {}, training: []}", ["training", "data", "parallel"]),
    ("{model: {}, training: {}, data: {}, parallel: {fsdp_plan: {apply_modules: model.layers}}}",
     ["data.dataset_param", "parallel.fsdp_plan.apply_modules"]),
])
def test_rejects_missing_or_invalid_developer_delivery_before_training(verifier, tmp_path, monkeypatch, recipe, fields):
    repo, out = tmp_path / "training", tmp_path / "verification"
    repo.mkdir()
    task = tmp_path / "task.json"
    task.write_text("{}", encoding="utf-8")
    if recipe is not None:
        (repo / "onboarding.yaml").write_text(recipe, encoding="utf-8")
    monkeypatch.setattr(verifier, "validate_assets", lambda _: None)
    monkeypatch.setattr(verifier, "train", lambda *args: pytest.fail("invalid delivery reached training"))
    monkeypatch.setattr(sys, "argv", ["verify.py", "check", "--task", str(task),
                                       "--repo", str(repo), "--out", str(out)])
    assert verifier.main() == 1
    verdict = verifier.json_read(out / "verdict.json")
    assert verdict["schema_version"] == 1
    assert verdict["verdict"] == "fail"
    assert verdict["diagnostic"]["stage"] == "submission"
    assert verdict["diagnostic"]["expected"]["path"] == "onboarding.yaml"
    assert verdict["diagnostic"]["observed"]["exists"] == (recipe is not None)
    assert verdict["diagnostic"]["observed"]["invalid_fields"] == fields


@pytest.mark.parametrize("kind", ["raw", "skill", "workflow"])
@pytest.mark.parametrize("runtime_image_matches", [True, False])
def test_candidate_trains_with_public_inputs_without_final_verifier(
    verifier, tmp_path, monkeypatch, kind, runtime_image_matches,
):
    runner = import_module("run_trial")
    run = tmp_path / "run"
    attempt = run / "trials" / "trial" / kind / "1" / "attempt-0001"
    attempt.mkdir(parents=True)
    work = attempt / "candidate"
    task_path = tmp_path / "private" / "pinned-case.json"
    task = {
        "model": "model", "revision": "revision", "model_type": "test",
        "modality": "vision", "mode": "full", "python": sys.executable,
        "turbo": str(tmp_path / "turbo"), "weights": str(tmp_path / "weights"),
        "data": str(tmp_path / "public/train.json"), "ranks": 2, "devices": [0, 1],
        "seed": 42, "sequence_length": 512, "steps": 20, "train_timeout": 900,
    }
    probe = task_path.parent / "probe.json"
    for data in (Path(task["data"]), probe):
        data.parent.mkdir()
        data.touch()
    private_task = {**task, "devices": [4, 5], "probe": str(probe), "min_relative_drop": 0.1}
    source = tmp_path / "fixed-source.git"
    mindspeed = tmp_path / "mindspeed"
    mindspeed.mkdir()
    verifier.json_write(run / "manifest.json", {
        "environment": {"candidate_runtime_image": "sha256:frozen"},
        "candidates": [{"id": "mindspeed-workflow", "artifact_ref": "MindSpeed-Agent:sha256:test"}],
    })
    prompt_file = tmp_path / "prompt.md"
    prompt_file.write_text("Ordinary SFT", encoding="utf-8")
    auth_file = tmp_path / "auth.json"
    auth_file.touch()
    for key, value in {
        "CAP_EVAL_MODEL": "example",
        "CAP_EVAL_TIMEOUT_SECONDS": "1200",
        "CAP_EVAL_PROMPT_FILE": str(prompt_file),
        "CAP_EVAL_CANDIDATE_ID": "mindspeed-workflow" if kind == "workflow" else kind,
        "FSDP_CODEX_AUTH": str(auth_file),
        "CAP_EVAL_VERDICT_FILE": str(task_path.parent / "verdict.json"),
        "FSDP_EVAL_ROOT": str(task_path.parent),
        "FSDP_MINDSPEED_SOURCE": str(mindspeed),
    }.items():
        monkeypatch.setenv(key, value)

    def checkout(base, repo):
        assert base == source
        repo.mkdir(parents=True)
        return "baseline"

    def home(directory):
        path = directory / "home"
        (path / ".codex").mkdir(parents=True)
        (path / ".codex/auth.json").touch()
        return path

    def sandbox(directory, public, projected, workflow_source, auth, *, private_paths, physical_devices):
        assert directory == attempt
        assert workflow_source == (attempt / "workflow-source" if kind == "workflow" else None)
        assert auth == auth_file
        assert public == attempt / "candidate-task.json"
        assert projected == task == verifier.json_read(public)
        assert physical_devices == [4, 5]
        assert {task_path, probe.parent, runner.HERE} <= set(private_paths)
        verifier.json_write(directory / "sandbox-runtime.json", {
            "image": "sha256:frozen" if runtime_image_matches else "sha256:different",
        })
        return directory / "sandbox-bin"

    def launch(argv, cwd, env, prompt, timeout):
        assert runtime_image_matches
        assert timeout == 1170
        assert "CAP_EVAL_VERDICT_FILE" not in env and "FSDP_EVAL_ROOT" not in env
        if kind == "workflow":
            assert cwd == work
            assert argv[0] == "contained"
            variables = runner.json.loads(argv[argv.index("--variables") + 1])
            assert variables == {"task_json": str(attempt / "candidate-task.json"), "base_head": "baseline"}
            prompt = argv[argv.index("--prompt") + 1]
        else:
            assert cwd == work / "training"
            assert argv[:2] == ["codex", "exec"]
            assert "FSDP_WORKFLOW_TRAIN_SANDBOX" not in env
            assert "FSDP_EVAL_REQUIRE_TRAIN_SANDBOX" not in env
        assert str(task_path) not in prompt and str(probe) not in prompt
        assert "原生训练命令" in prompt and ".cap-eval-self-check" not in prompt
        return 0

    extracted = []
    monkeypatch.setattr(runner, "validate_assets", lambda actual: actual == private_task)
    monkeypatch.setattr(runner, "verification_command", lambda *args: pytest.fail("final verifier ran before delivery"))
    monkeypatch.setattr(runner, "checkout", checkout)
    monkeypatch.setattr(runner, "isolated_home", home)
    monkeypatch.setattr(runner, "codex_wrapper", sandbox)
    monkeypatch.setattr(runner, "cleanup_containers", lambda *_: None)
    monkeypatch.setattr(runner, "extract_skill", lambda *args: extracted.append(args))
    monkeypatch.setattr(runner, "workflow_digest", lambda src, dest: "test")
    def wrap(argv, cwd, *, installing=False):
        assert cwd == work
        return ["install-in-container" if installing else "contained", *argv]

    def install(argv, **kw):
        assert argv[0] == "install-in-container" and kw["cwd"] == work
        return CompletedProcess(argv, 0)

    monkeypatch.setattr(runner, "candidate_runtime", lambda *a: nullcontext(wrap))
    monkeypatch.setattr(runner.subprocess, "run", install)
    monkeypatch.setattr(runner, "launch", launch)
    monkeypatch.setattr(runner, "save_usage", lambda *_: None)
    monkeypatch.setattr(runner, "collect_patch", lambda *_: None)

    if not runtime_image_matches:
        with pytest.raises(ValueError, match="runtime image differs from the frozen experiment"):
            runner.candidate(kind, task_path, private_task, attempt, source)
        return
    assert runner.candidate(kind, task_path, private_task, attempt, source) == 0
    assert bool(extracted) is (kind == "skill")
    assert not (work / "training/.cap-eval-self-check").exists()
    assert not (attempt / "self-checks").exists()


def test_candidate_and_gate_only_receive_assigned_npu_devices(verifier, tmp_path):
    isolation = import_module("isolation")
    reviewed = tmp_path / "checks/reviews/r1"
    reviewed.mkdir(parents=True)
    nodes = isolation.npu_devices([4, 5])
    spec = {
        "docker": "docker", "image": "sha256:test", "groups": [1000], "device_nodes": nodes, "uid": 1001,
        "gid": 1001, "label": "attempt=test", "home": str(tmp_path / "home"), "work": str(tmp_path),
        "readonly": [], "codex": "codex", "pythonpath": "training", "visibility": "0,1",
        "model_socket": str(tmp_path / "model.sock"), "review_homes": str(tmp_path / "reviewers"),
        "auth": str(tmp_path / "login"),
    }
    coder = isolation.sandbox_command(spec, ["exec", "--sandbox", "workspace-write"])
    gate = isolation.training_command(spec, [sys.executable, "/internal-training.py", "check"])
    review = isolation.sandbox_command(spec, ["exec", "--sandbox", "read-only",
                                               "--output-last-message", str(reviewed / "review.json")])
    for command in (coder, gate):
        assert [command[i + 1] for i, param in enumerate(command) if param == "--device"] == nodes
        assert "ASCEND_RT_VISIBLE_DEVICES=0,1" in command
    assert {"/dev/davinci4", "/dev/davinci5"} <= set(nodes)
    assert "/dev/davinci6" not in coder and "--device" not in review
    assert isolation.bind(tmp_path, tmp_path, readonly=True)[1] in review
    assert isolation.bind(reviewed, reviewed)[1] in review
    socket_mount = isolation.bind(spec["model_socket"], isolation.sandbox_network.SOCKET, True)[1]
    assert socket_mount in coder and socket_mount in review and socket_mount not in gate
    assert all(c[c.index("--network") + 1] == "none" for c in (coder, gate, review))
    assert isolation.bind(spec["auth"], reviewed.parents[2] / "reviewers/r1/.codex/auth.json", True)[1] in review


def test_candidate_mount_rejects_private_probe_parent(verifier, tmp_path):
    isolation = import_module("isolation")
    with pytest.raises(ValueError, match="overlaps private CapEval inputs"):
        isolation.check_private_mount(tmp_path / "assets", (tmp_path / "assets/private/probe.json",))


def test_evaluation_reads_the_frozen_private_case(verifier, tmp_path):
    runner = import_module("run_trial")
    attempt = tmp_path / "trials/case/raw/1/attempt-0001"
    attempt.mkdir(parents=True)
    snapshot = tmp_path / "inputs/tasks/case/controls/1/case.json"
    snapshot.parent.mkdir(parents=True)
    verifier.json_write(snapshot, {"steps": 8})
    pin = {"path": "../assets/case.json", "sha256": runner.file_digest(snapshot),
           "snapshot": snapshot.relative_to(tmp_path / "inputs").as_posix()}
    verifier.json_write(tmp_path / "manifest.json", {"tasks": [{"id": "case", "pinned_files": [pin]}]})
    assert runner.frozen_case(attempt, "case") == snapshot
    verifier.json_write(snapshot, {"steps": 2})
    with pytest.raises(ValueError, match="differs"):
        runner.frozen_case(attempt, "case")


def test_verifier_receives_only_delivered_code_private_inputs_and_its_own_output(verifier, tmp_path, monkeypatch):
    isolation = import_module("isolation")
    attempt = tmp_path / "run/attempt"
    repo, out = attempt / "independent-training", attempt / "independent-verification"
    repo.mkdir(parents=True)
    out.mkdir()
    image = "sha256:" + "1" * 64
    verifier.json_write(attempt / "sandbox-runtime.json", {"image": image})
    case = tmp_path / "private.json"
    for name in ("weights", "turbo", "public", "private", "cann"):
        (tmp_path / name).mkdir()
    verifier.json_write(case, {"devices": [4, 5], "weights": str(tmp_path / "weights"), "turbo": str(tmp_path / "turbo"),
                               "data": str(tmp_path / "public/train.json"), "probe": str(tmp_path / "private/probe.json"),
                               "python": sys.executable})
    info = tmp_path / "install.info"
    info.touch()
    monkeypatch.setattr(isolation, "CANN_ROOT", tmp_path / "cann")
    monkeypatch.setattr(isolation, "CANN_INSTALL_INFO", info)
    monkeypatch.setattr(isolation.shutil, "which", lambda _: "docker")
    monkeypatch.setattr(isolation, "device_groups", lambda _: [100])
    monkeypatch.setattr(isolation.os, "geteuid", lambda: 1000, raising=False)
    _, _, cmd = isolation.verifier_command(["python", "verify.py"], case, attempt, out)
    assert cmd[cmd.index("--network") + 1] == "none" and image in cmd
    assert isolation.bind(repo, repo, True)[1] in cmd and isolation.bind(out, out)[1] in cmd
    assert isolation.bind(case, case, True)[1] in cmd
    mounts = [arg for i, arg in enumerate(cmd) if i and cmd[i - 1] == "--mount"]
    assert all("auth.json" not in arg and "model.sock" not in arg for arg in mounts)
    assert isolation.bind(attempt, attempt)[1] not in mounts


def test_candidate_mounts_public_data_and_hides_attempt_siblings(verifier, tmp_path, monkeypatch):
    isolation = import_module("isolation")
    attempt = tmp_path / "current"
    public = attempt / "candidate-task.json"
    train = tmp_path / "data/public/train.json"
    python = tmp_path / "venv/bin/python"
    codex = tmp_path / "tools/bin/codex"
    auth = tmp_path / "auth.json"
    cann = tmp_path / "cann"
    info = tmp_path / "install.info"
    for path in (public, train, python, codex, auth, info):
        path.parent.mkdir(exist_ok=True, parents=True)
        path.touch()
    for path in (attempt / "home", attempt / "candidate", tmp_path / "weights", tmp_path / "turbo", cann):
        path.mkdir()
    task = dict(data=str(train), python=str(python), weights=str(tmp_path / "weights"),
                turbo=str(tmp_path / "turbo"), devices=[0, 1])
    private_paths = (tmp_path / "data/private", attempt / "independent-training",
                     attempt / "independent-verification", tmp_path / "old-attempt")
    monkeypatch.setattr(isolation.shutil, "which", lambda binary: {"codex": str(codex), "docker": "docker"}.get(binary))
    monkeypatch.setattr(isolation, "CANN_ROOT", cann)
    monkeypatch.setattr(isolation, "CANN_INSTALL_INFO", info)
    monkeypatch.setattr(isolation, "image_id", lambda _: "sha256:test")
    monkeypatch.setattr(isolation, "device_groups", lambda _: [1000])
    monkeypatch.setattr(isolation.os, "geteuid", lambda: 1001, raising=False)
    monkeypatch.setattr(isolation.os, "getegid", lambda: 1001, raising=False)
    wrapper = isolation.codex_wrapper(
        attempt, public, task, None, auth, private_paths=private_paths, physical_devices=[4, 5],
    )
    mounts = verifier.json_read(wrapper / "mounts.json")["readonly"]
    destinations = {entry[1] for entry in mounts}
    assert {str(public), str(train.parent)} <= destinations
    for path in (attempt, tmp_path / "data", *private_paths):
        assert str(path) not in destinations


@pytest.mark.parametrize("spawns", [None, 0])
def test_workflow_success_requires_a_developer_invocation(verifier, tmp_path, spawns):
    runner = import_module("run_trial")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    if spawns is not None:
        verifier.json_write(workspace / "run_meta.json", {"spawns": spawns, "rounds": []})
    with pytest.raises(ValueError, match="without a developer Codex invocation"):
        runner.save_usage(workspace, tmp_path, "gpt-6-luna", 0)


@pytest.mark.parametrize("missing_review_receipt", [False, True])
def test_workflow_usage_includes_review_rounds(verifier, tmp_path, missing_review_receipt):
    runner = import_module("run_trial")
    workspace = tmp_path / "workspace"
    review = workspace / "checks/reviews/round"
    review.mkdir(parents=True)
    sessions = tmp_path / "home/.codex/sessions"
    sessions.mkdir(parents=True)
    events = [
        {"type": "token_usage_record", "payload": {
            "response_id": identifier, "usage": {
                "input_tokens": tokens, "output_tokens": 1, "cached_input_tokens": tokens - 2,
            },
        }}
        for identifier, tokens in (("a", 4), ("a", 4), ("b", 6))
    ]
    events.append({"type": "event_msg", "payload": {"type": "task_complete"}})
    (sessions / "rollout-test-session.jsonl").write_text(
        "\n".join(runner.json.dumps(event) for event in events), encoding="utf-8",
    )
    verifier.json_write(workspace / "run_meta.json", {
        "spawns": 2, "rounds": [
            {"session_id": "session", "usage": {"input_tokens": 4, "output_tokens": 1}},
            {"session_id": "session", "usage": {"input_tokens": 10, "output_tokens": 2}},
        ],
    })
    if not missing_review_receipt:
        verifier.json_write(review / "codex.jsonl", {"type": "turn.completed", "usage": {
            "input_tokens": 3, "output_tokens": 1, "cached_input_tokens": 0,
        }})
    runner.save_usage(workspace, tmp_path, "gpt-6-luna", 0)
    usage = verifier.json_read(tmp_path / "usage.json")
    assert usage["source"] == "mindspeed_codex_native"
    assert usage["coverage"] == ("partial" if missing_review_receipt else "complete")
    assert usage["by_model"]["gpt-6-luna"] == (
        {"input_tokens": 10, "output_tokens": 2, "cache": {"measured_input_tokens": 10, "read_input_tokens": 6}}
        if missing_review_receipt else
        {"input_tokens": 13, "output_tokens": 3, "cache": {"measured_input_tokens": 13, "read_input_tokens": 6}}
    )


def test_delivery_report_counts_candidate_validation_only(verifier, tmp_path):
    import os

    report = import_module("report")
    receipts = {
        "self-checks/first/verification/verdict.json": "infra_error",
        "checks/second/verdict.json": "pass",
        "self-checks/third/verification/verdict.json": "fail",
        "checks/reviews/fourth/review.json": "changes_required",
        "independent-verification/verdict.json": "fail",
    }
    for index, (name, verdict) in enumerate(receipts.items(), 1):
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        verifier.json_write(path, {"verdict": verdict})
        os.utime(path, (index, index))
    assert report.verification_counts(tmp_path) == {"returned": 1, "first_pass": 1, "infra": 1}


def test_delivery_report_separates_training_steps_and_fixed_probe_loss(verifier):
    report = import_module("report")
    _, rank = trial("full")
    output = "\n".join(report.loss_report([
        ("Workflow", "model", "全参", rank),
        ("Skill", "model", "全参", {}),
    ]))
    assert "第 1 步 5.0000 → 第 2 步 4.9000 | 5.0000 → 4.8000（-4.0%）" in output
    assert "| Skill | model | 全参 | — | — |" in output
    assert "| 2 | 4.9000 |" in output
