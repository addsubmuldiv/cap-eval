from contextlib import nullcontext
from importlib import import_module
import json
import os
from pathlib import Path
import sys
from subprocess import CompletedProcess
from types import SimpleNamespace

import pytest


@pytest.fixture
def verifier(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "benchmarks/fsdp-onboarding"))
    return import_module("verify")


def trial(mode):
    task = {"ranks": 1, "steps": 2, "mode": mode, "model_type": "llama", "layers": 42,
            "modality": "text", "min_relative_drop": 0.01}
    rank = {"rank": 0, "world_size": 1, "model_type": "llama", "layers": 42,
            "official_weights": True, "optimizer_steps": 2, "sharded_modules": 2,
            "metrics": [{"step": 1, "loss": 5.0, "grad_norm": 1.4},
                        {"step": 2, "loss": 4.9, "grad_norm": 1.1}],
            "loss_before": 5.0, "loss_after": 4.8, "probe_batches": ["a" * 64],
            "probe_batches_after": ["a" * 64], "vision_forward": False,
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


def test_fixed_recipe_requires_actual_batch_and_step_evidence(verifier, tmp_path, monkeypatch):
    task, rank = trial("full")
    task["recipe"] = {}
    task["recipe_sha256"] = "c" * 64
    assert {issue["code"] for issue in verifier.judge(task, [rank])} == {"workload_evidence", "step_timing"}
    rank["workload"] = {"training": ["0" * 64, "1" * 64], "probe": ["2" * 64]}
    for metric in rank["metrics"]:
        metric["step_seconds"] = 1.5
    assert verifier.judge(task, [rank]) == []

    # Verify host_verdict seals fixed-recipe rank evidence and stamps recipe_sha256 on pass.
    out, repo = tmp_path / "verdict-pass", tmp_path / "training"
    repo.mkdir()
    monkeypatch.setattr(verifier, "pinned_config", lambda r, t, o: o / "effective.yaml")

    def run_ok(r, t, cfg, o):
        ranks = o / "rank-output"
        ranks.mkdir()
        verifier.json_write(ranks / "rank-0.json", rank)
        return 0

    monkeypatch.setattr(verifier, "train", run_ok)
    verdict = verifier.host_verdict(task, repo, out)
    assert verdict["verdict"] == "pass" and verdict["recipe_sha256"] == "c" * 64

    # Missing/null batch fingerprint still seals cleanly and fails with workload_evidence.
    rank["workload"]["training"][0] = None
    assert [issue["code"] for issue in verifier.judge(task, [rank])] == ["workload_evidence"]
    verdict_fail = verifier.host_verdict(task, repo, tmp_path / "verdict-null-workload")
    assert (verdict_fail["verdict"], verdict_fail["diagnostic"]["code"]) == ("fail", "workload_evidence")

    # Zero/negative step_seconds fails with step_timing.
    rank["workload"]["training"][0] = "0" * 64
    rank["metrics"][0]["step_seconds"] = 0.0
    verdict_step = verifier.host_verdict(task, repo, tmp_path / "verdict-bad-step")
    assert (verdict_step["verdict"], verdict_step["diagnostic"]["code"]) == ("fail", "step_timing")


def test_official_template_rejects_missing_context_even_when_labels_and_loss_pass(verifier, tmp_path, monkeypatch):
    task, rank = trial("full")
    task["official_chat_template"] = True
    assert [issue["code"] for issue in verifier.judge(task, [rank])] == ["official_chat_template"]
    rank["official_chat_template"] = dict(rank["sft_labels"])
    assert verifier.judge(task, [rank]) == []
    rank["official_chat_template"]["first_error"] = "probe batch 1: row 1: masked input through the start of the assistant answer differs"
    issue, = verifier.judge(task, [rank])
    assert issue["code"] == "official_chat_template"
    assert "probe batch 1" in issue["message"]

    # End-to-end host_verdict regression: SFT labels and loss drop look healthy, yet missing template context fails.
    out, repo = tmp_path / "verification", tmp_path / "training"
    repo.mkdir()
    prepared = []
    monkeypatch.setattr(verifier, "pinned_config", lambda r, t, o: o / "effective.yaml")
    monkeypatch.setattr(verifier, "prepare_template_reference", lambda t, o: prepared.append((t, o)))

    def run_training(r, t, cfg, o):
        ranks = o / "rank-output"
        ranks.mkdir()
        verifier.json_write(ranks / "rank-0.json", rank)
        return 0

    monkeypatch.setattr(verifier, "train", run_training)
    verdict = verifier.host_verdict(task, repo, out)
    assert len(prepared) == 1
    assert verdict["verdict"] == "fail"
    assert verdict["diagnostic"]["stage"] == "acceptance"
    assert verdict["diagnostic"]["code"] == "official_chat_template"
    assert "probe batch 1" in verdict["reason"]


def test_official_template_reference_runs_without_npu_backend(verifier, tmp_path, monkeypatch):
    monkeypatch.setenv("TORCH_DEVICE_BACKEND_AUTOLOAD", "1")

    def render(args, *, env, **kwargs):
        assert env["TORCH_DEVICE_BACKEND_AUTOLOAD"] == "0"
        assert env["HF_HUB_OFFLINE"] == "1"
        assert args[:2] == ["/bin/bash", "-c"]
        assert "ascend-toolkit/set_env.sh" in args[2]
        assert Path(args[-1]) == tmp_path / "template-reference.json"
        return verifier.subprocess.CompletedProcess(args, 0)

    monkeypatch.setattr(verifier.subprocess, "run", render)
    verifier.prepare_template_reference({"official_chat_template": True, "python": sys.executable}, tmp_path)


def test_official_template_checks_masked_context_and_allows_only_the_image_slot_to_expand(verifier, tmp_path):
    template_audit = import_module("template_audit")
    matches = template_audit.matches_prefix
    references = [[[11, 12], [21, 22, 31, 32, 33, 34]]]
    prompt = [11, 12, 91, 90, 90, 92, 21, 22, 31, 32, 33, 34]
    for context, expected in ((prompt, True), (prompt[:-4], False), (prompt[1:], False),
                              ([*prompt[:-1], 88], False), ([11, 12, *prompt[6:]], False)):
        tokens = [0, *context, 41, 42]
        labels = [-100] * (len(context) + 1) + [41, 42]
        assert matches(tokens, labels, [0, *([1] * (len(tokens) - 1))], references, 90) is expected
    assert matches([11, 31, 41], [-100, -100, 41], None, [[[11, 31], []]], None)
    assert not matches([11, 41], [-100, 41], None, [[[11, 31], []]], None)

    weights = tmp_path / "weights"
    weights.mkdir()
    assert not template_audit.has_published_template(weights)
    verifier.json_write(weights / "tokenizer_config.json", {"chat_template": "{% for m in messages %}{{ m.content }}{% endfor %}"})
    assert template_audit.has_published_template(weights)
    (weights / "tokenizer_config.json").unlink()
    (weights / "chat_template.jinja").write_text("{{ messages }}", encoding="utf-8")
    assert template_audit.has_published_template(weights)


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
        "candidates": [{"id": "mindspeed-workflow", "artifact_ref": "MindSpeed-Agent:sha256:test"},
                       {"id": "skill", "artifact_ref": "Ascend/FSDPTraining@" + "7" * 40}],
    })
    prompt_file = tmp_path / "prompt.md"
    template = verifier.yaml.safe_load((runner.HERE / "eval.yaml").read_text(encoding="utf-8"))
    suffix = next(c["prompt_suffix"] for c in template["candidates"] if c["kind"] == "skill")
    prompt_file.write_text("Ordinary SFT" + ("\n" + suffix if kind == "skill" else ""), encoding="utf-8")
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
        assert events == (["preflight", "marketplace", "plugin", "runner-check"] if kind == "workflow" else ["preflight"])
        events.append("agent")
        clock[0] += 9
        assert timeout == 1200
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
        assert prompt.count("$fsdp-training-model-integration") == int(kind == "skill")
        return 0

    extracted = []
    events = []
    clock = [0]
    monkeypatch.setattr(runner, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    def preflight(actual, repo, directory, phase):
        assert actual == private_task and repo == work / "training" and phase == "candidate"
        events.append("preflight")
        clock[0] += 13
        return {"training_python_sha256": "1" * 64}

    monkeypatch.setattr(runner, "runtime_preflight", preflight)
    monkeypatch.setattr(runner, "host_verdict", lambda *args: pytest.fail("final verifier ran before delivery"))
    monkeypatch.setattr(runner, "checkout", checkout)
    monkeypatch.setattr(runner, "isolated_home", home)
    monkeypatch.setattr(runner, "codex_wrapper", sandbox)
    monkeypatch.setattr(runner, "cleanup_containers", lambda *_: None)
    monkeypatch.setattr(runner, "extract_skill", lambda *args: extracted.append(args))
    monkeypatch.setattr(runner, "workflow_digest", lambda src, dest: "test")
    def wrap(argv, cwd):
        assert cwd == work
        return ["contained", *argv]

    def install(argv, **kw):
        assert kw["cwd"] == work
        if argv[0] == "contained":
            assert argv[1:3] == [sys.executable, "-c"] and "require_installed" in argv[3]
            events.append("runner-check")
        else:
            assert argv[:2] == [str(attempt / "sandbox-bin/codex"), "plugin"]
            events.append("marketplace" if argv[2] == "marketplace" else "plugin")
        clock[0] += 7
        return CompletedProcess(argv, 0)

    monkeypatch.setattr(runner, "candidate_runtime", lambda *a: nullcontext(wrap))
    monkeypatch.setattr(runner.subprocess, "run", install)
    monkeypatch.setattr(runner, "launch", launch)
    monkeypatch.setattr(runner, "save_usage", lambda *_: None)
    monkeypatch.setattr(runner, "collect_patch", lambda *_: clock.__setitem__(0, clock[0] + 4))

    if not runtime_image_matches:
        with pytest.raises(ValueError, match="runtime image differs from the frozen experiment"):
            runner.candidate(kind, task_path, private_task, attempt, source)
        assert not events and verifier.json_read(attempt / "candidate-timing.json")["agent_wall_seconds"] == 0
        usage = verifier.json_read(attempt / "usage.json")
        assert usage == verifier.json_read(attempt / "fsdp-no-model-call.json")
        assert usage["source"] == "fsdp:no_model_call" and usage["requests"] == 0 and usage["by_model"] == {}
        return
    assert runner.candidate(kind, task_path, private_task, attempt, source) == 0
    assert bool(extracted) is (kind == "skill")
    assert verifier.json_read(attempt / "sandbox-runtime.json")["host_dependencies"]["training_python_sha256"] == "1" * 64
    phases = verifier.json_read(attempt / "candidate-timing.json")
    assert phases == {"setup_seconds": 34 if kind == "workflow" else 13, "agent_wall_seconds": 9,
                      "teardown_seconds": 4, "agent_dispatched": True}
    assert not (work / "training/.cap-eval-self-check").exists()
    assert not (attempt / "self-checks").exists()


def test_fsdp_installs_the_manifest_skill_commit_or_frozen_directory(verifier, tmp_path, monkeypatch):
    runner = import_module("run_trial")
    repo = tmp_path / "repository"
    repo.mkdir()
    runner.git(repo, "init", "-q")
    pkg = repo / runner.SKILL_PATH
    pkg.mkdir(parents=True)
    page = pkg / "SKILL.md"
    commits = []
    for version in ("first", "second"):
        page.write_text("---\nname: fsdp-training-model-integration\n---\n" + version, encoding="utf-8")
        runner.git(repo, "add", ".")
        runner.git(repo, "-c", "user.name=CapEval", "-c", "user.email=test@localhost", "-c", "commit.gpgsign=false", "commit", "-qm", version)
        commits.append(runner.git(repo, "rev-parse", "HEAD", capture_output=True, text=True).stdout.strip())
    receipts = []
    for version, sha in zip(("first", "second"), commits):
        info = runner.extract_skill(repo, tmp_path / version, {"artifact_ref":"Ascend/FSDPTraining@" + sha})
        assert info["source"] == sha and (Path(info["path"]) / "SKILL.md").read_text().endswith(version)
        receipts.append(info["sha256"])
    assert receipts[0] != receipts[1]
    monkeypatch.setenv("CAP_EVAL_ARTIFACT", str(pkg))
    pin = {"sha256": runner.path_digest(pkg)}
    info = runner.extract_skill(repo, tmp_path / "local", {"kind":"skill", "harness":"codex", "artifact":pin})
    assert info["sha256"] == pin["sha256"] and (Path(info["path"]) / "SKILL.md").read_bytes() == page.read_bytes()


def test_standalone_codex_runtime_includes_its_tool_host(verifier, tmp_path):
    isolation = import_module("isolation")
    release = tmp_path / "standalone/releases/version-linux"
    binary = release / "bin/codex"
    binary.parent.mkdir(parents=True)
    binary.touch()
    helper = binary.with_name("codex-code-mode-host")
    helper.touch()
    assert helper.is_relative_to(isolation.codex_runtime(binary))
    assert isolation.codex_runtime(binary) == release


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
    resumed = isolation.sandbox_command(spec, ["exec", "--sandbox", "workspace-write", "resume", "--json"])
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
    for command in (coder, resumed, review):
        position = command.index("exec")
        assert command[position + 1:position + 3] == ["-c", 'web_search="disabled"']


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
    verifier.json_write(case, {"devices": [4, 5], "ranks": 2, "weights": str(tmp_path / "weights"), "turbo": str(tmp_path / "turbo"),
                               "data": str(tmp_path / "public/train.json"), "probe": str(tmp_path / "private/probe.json"),
                               "python": sys.executable})
    info = tmp_path / "install.info"
    info.touch()
    identity_files = (tmp_path / "passwd", tmp_path / "group")
    for path in identity_files:
        path.touch()
    monkeypatch.setattr(isolation, "HOST_IDENTITY_FILES", identity_files, raising=False)
    monkeypatch.setattr(isolation, "CANN_ROOT", tmp_path / "cann")
    monkeypatch.setattr(isolation, "CANN_INSTALL_INFO", info)
    monkeypatch.setattr(isolation.shutil, "which", lambda _: "docker")
    monkeypatch.setattr(isolation, "device_groups", lambda _: [100])
    monkeypatch.setattr(isolation.os, "geteuid", lambda: 1000, raising=False)
    task = verifier.json_read(case)
    ranks = out / "rank-output"
    ranks.mkdir()
    config = out / "effective.yaml"
    config.touch()
    _, _, cmd = isolation.verifier_command(task, repo, attempt, "observe.py", [str(config)], controls=[config], ranks=ranks)
    assert cmd[cmd.index("--network") + 1] == "none" and image in cmd
    assert isolation.bind(repo, repo, True)[1] in cmd and isolation.bind(config, config, True)[1] in cmd
    assert isolation.bind(case, case, True)[1] not in cmd
    mounts = [arg for i, arg in enumerate(cmd) if i and cmd[i - 1] == "--mount"]
    assert [arg for arg in mounts if not arg.endswith(",readonly")] == [isolation.bind(ranks, ranks)[1]]
    assert all("auth.json" not in arg and "model.sock" not in arg for arg in mounts)
    assert isolation.bind(attempt, attempt)[1] not in mounts
    assert isolation.bind(out, out)[1] not in mounts
    support = Path(isolation.__file__).parent
    _, _, preflight = isolation.verifier_command(task, repo, attempt, "preflight.py", [])
    for command in (preflight, cmd):
        assert command[command.index("--user") + 1] == "1000:100"
        for path in identity_files:
            assert isolation.bind(path.resolve(), path, True)[1] in command
        for name in ("observe.py", "observer_support.py", "template_audit.py", "reduce_checkpoint.py", "weights.py"):
            assert isolation.bind(support / name, support / name, True)[1] in command
        assert all("verdict.json" not in arg and "verify.py" not in arg for arg in command)
        assert command[command.index("-m") - 1] == task["python"]
        assert "--nproc-per-node=2" in command and "ASCEND_RT_VISIBLE_DEVICES=0,1" in command
        assert "--read-only" in command and "--network" in command and image in command
    reference = out / "template-reference.json"
    reference.write_text("{}", encoding="utf-8")
    _, _, templated = isolation.verifier_command(
        task, repo, attempt, "observe.py", [str(config)], controls=[config, reference], ranks=ranks,
        extra_env={"FSDP_VERIFY_FIXED_RECIPE": "1", "FSDP_OBSERVE_TEMPLATE_REFERENCE": str(reference)},
    )
    assert isolation.bind(reference, reference, True)[1] in templated
    assert "FSDP_VERIFY_FIXED_RECIPE=1" in templated
    assert f"FSDP_OBSERVE_TEMPLATE_REFERENCE={reference}" in templated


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
    monkeypatch.setattr(isolation.subprocess, "check_output", lambda *args, **kwargs: "docker run [OPTIONS] IMAGE")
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
    assert str(codex) in destinations and str(codex.parent) not in destinations


@pytest.mark.parametrize("exit_code,expected", [(0, "pass"), (1, "fail"), (70, "infra_error")])
def test_host_judges_sealed_ranks_and_container_exit(verifier, tmp_path, monkeypatch, exit_code, expected):
    task, rank = trial("full")
    out = tmp_path / "verification"
    repo = tmp_path / "training"
    repo.mkdir()
    monkeypatch.setattr(verifier, "pinned_config", lambda repo, task, out: out / "effective.yaml")
    def train(repo, task, config, out):
        ranks = out / "rank-output"
        ranks.mkdir()
        verifier.json_write(ranks / "rank-0.json", rank)
        (out / "training.log").write_text("RuntimeError: training stopped", encoding="utf-8")
        return exit_code

    monkeypatch.setattr(verifier, "train", train)
    verdict = verifier.host_verdict(task, repo, out)
    assert verdict["verdict"] == expected and verdict["evidence_trust"] == "cooperative"
    if exit_code == 0:
        assert verdict["ranks"] == [rank]
        sealed = out / "sealed-ranks/rank-0.json"
        assert verifier.json_read(sealed) == rank and not (sealed.stat().st_mode & 0o200)
        verifier.json_write(out / "rank-output/rank-0.json", {})
        assert verifier.json_read(sealed) == rank


@pytest.mark.parametrize("defect", ["missing", "foreign_receipt", "extra_rank", "directory", "hardlink", "malformed",
                                     "duplicate_fields", "oversize", "nonfinite", "bad_metrics", "bad_vector", "bool_count",
                                     "unexpected_field"])
def test_invalid_rank_artifacts_are_submission_failures(verifier, tmp_path, monkeypatch, defect):
    task, rank = trial("full")
    out, repo = tmp_path / "verification", tmp_path / "training"
    repo.mkdir()
    monkeypatch.setattr(verifier, "pinned_config", lambda repo, task, out: out / "effective.yaml")
    def train(repo, task, config, out):
        ranks = out / "rank-output"
        ranks.mkdir()
        path = ranks / "rank-0.json"
        if defect == "missing":
            pass
        elif defect == "directory":
            path.mkdir()
        elif defect == "hardlink":
            source = tmp_path / "other.json"
            verifier.json_write(source, rank)
            os.link(source, path)
        elif defect == "malformed":
            path.write_bytes(b"{")
        elif defect == "duplicate_fields":
            path.write_text('{"rank":0,"rank":0}', encoding="utf-8")
        elif defect == "oversize":
            path.write_bytes(b" " * (verifier.MAX_RANK_BYTES + 1))
        else:
            if defect == "nonfinite":
                rank["loss_after"] = float("nan")
            if defect == "bad_metrics":
                rank["metrics"] = ["unexpected"]
            if defect == "bad_vector":
                rank["probe_batches"] = {"not": "an array"}
            if defect == "bool_count":
                rank["optimizer_steps"] = True
            if defect == "unexpected_field":
                rank["verdict"] = "pass"
            if defect == "foreign_receipt":
                verifier.json_write(ranks / "verdict.json", {"verdict": "pass"})
            if defect == "extra_rank":
                verifier.json_write(ranks / "rank-1.json", rank)
            path.write_text(json.dumps(rank), encoding="utf-8")
        return 0

    monkeypatch.setattr(verifier, "train", train)
    verdict = verifier.host_verdict(task, repo, out)
    assert (verdict["verdict"], verdict["diagnostic"]["code"]) == ("fail", "rank_evidence")
    assert verdict["ranks"] == [] and verdict["evidence_trust"] == "cooperative"


def test_rank_symlink_is_rejected_without_reading_target(verifier, tmp_path):
    task, rank = trial("full")
    outside = tmp_path / "outside.json"
    verifier.json_write(outside, rank)
    ranks = tmp_path / "rank-output"
    ranks.mkdir()
    try:
        (ranks / "rank-0.json").symlink_to(outside)
    except OSError as error:
        pytest.skip(f"Creating filesystem links is unavailable: {error}")
    with pytest.raises(verifier.InvalidRank, match="file type"):
        verifier.sealed_reports(tmp_path, task)


def test_dependency_failure_stops_before_agent_launch(verifier, tmp_path, monkeypatch):
    runner = import_module("run_trial")
    attempt = tmp_path / "runs/trials/task/native/1/attempt-0001"
    attempt.mkdir(parents=True)
    (tmp_path / "auth").touch()
    private = tmp_path / "private"
    private.mkdir()
    case = private / "case.json"
    task, _ = trial("full")
    task.update(probe=str(private / "probe.json"), devices=[0], model="test", turbo="/turbo")
    verifier.json_write(case, task)
    verifier.json_write(attempt.parents[4] / "manifest.json", {"environment": {"candidate_runtime_image": "image"}})
    for key, value in {"CAP_EVAL_ATTEMPT_DIR": attempt, "FSDP_EVAL_ROOT": tmp_path,
                       "CAP_EVAL_TASK_ID": "task", "CAP_EVAL_MODEL": "test", "CAP_EVAL_TIMEOUT_SECONDS": "42",
                       "FSDP_CODEX_AUTH": tmp_path / "auth"}.items():
        monkeypatch.setenv(key, str(value))
    monkeypatch.setattr(sys, "argv", ["run_trial.py", "candidate", "raw"])
    monkeypatch.setattr(runner, "frozen_case", lambda *_: case)
    monkeypatch.setattr(runner, "candidate_task", lambda t: t)
    def checkout(_, repo):
        repo.mkdir()
        return "ab"
    monkeypatch.setattr(runner, "checkout", checkout)
    def sandbox(attempt, *args, **kwargs):
        wrapper = attempt / "sandbox-bin"
        wrapper.mkdir()
        verifier.json_write(wrapper / "mounts.json", {"codex": "codex"})
        verifier.json_write(attempt / "sandbox-runtime.json", {"image": "image"})
        return wrapper

    monkeypatch.setattr(runner, "codex_wrapper", sandbox)
    monkeypatch.setattr(runner, "validate_assets", lambda _: {})
    monkeypatch.setattr(runner, "verifier_command", lambda *a, **kw: ("docker", "preflight", []))
    monkeypatch.setattr(runner, "run_container", lambda *a, **kw: 1)
    monkeypatch.setattr(runner, "launch", lambda *a, **kw: pytest.fail("agent started after broken preflight"))
    assert runner.main() == 70
    assert verifier.json_read(attempt / "candidate-timing.json")["agent_wall_seconds"] == 0
    assert (attempt / "candidate-preflight.log").is_file()


@pytest.mark.parametrize("change", ["training_python_sha256", "fsdp_turbo_sha256", "weights_manifest_sha256",
                                   "codex_sha256", "training_dependencies"])
def test_verifier_rejects_mount_drift_before_applying_patch(verifier, tmp_path, monkeypatch, change):
    runner = import_module("run_trial")
    case = tmp_path / "case.json"
    verifier.json_write(case, {})
    identity = {"training_python_sha256": "1", "fsdp_turbo_sha256": "2", "weights_manifest_sha256": "3",
                "codex_sha256": "4", "training_dependencies": {"torch": {"version": "2", "sha256": "5"}}}
    verifier.json_write(tmp_path / "sandbox-runtime.json", {"engine": "docker", "verifier": "separate-container",
                                                            "host_dependencies": identity})
    monkeypatch.setenv("CAP_EVAL_VERDICT_FILE", str(tmp_path / "receipt.json"))
    monkeypatch.setattr(runner, "checkout", lambda _, repo: repo.mkdir())
    monkeypatch.setattr(runner, "runtime_preflight", lambda *args: {**identity, change: "different"})
    monkeypatch.setattr(runner, "apply_delivery", lambda *a: pytest.fail("submitted code entered a drifting environment"))
    assert runner.independent(case, tmp_path, tmp_path / "git") == 70
    verdict = verifier.json_read(tmp_path / "receipt.json")
    assert verdict["verdict"] == "infra_error" and verdict["diagnostic"]["attribution"] == "infrastructure"
    assert verdict["isolation"]["host_dependencies"] == identity


@pytest.mark.parametrize("problem", [None, "no_identity", "duplicate_identity", "missing_torch", "missing_sha",
                                     "no_devices", "missing_codex_version"])
def test_preflight_rejects_incomplete_runtime_receipts(verifier, tmp_path, monkeypatch, problem):
    runner = import_module("run_trial")
    (tmp_path / "sandbox-bin").mkdir()
    verifier.json_write(tmp_path / "sandbox-bin/mounts.json", {"codex": str(tmp_path / "codex")})
    digest = "b" * 64
    record = dict.fromkeys(("codex_sha256", "codex_runtime_sha256", "training_python_sha256",
                            "fsdp_turbo_sha256", "cann_install_info_sha256"), digest)
    record.update(codex_version="codex-cli 1", training_python_version="3.12", npu_models=["910B3"],
                  training_dependencies={k: {"version": "1", "sha256": digest} for k in runner.PACKAGES})
    if problem == "missing_torch":
        del record["training_dependencies"]["torch-npu"]
    if problem == "missing_sha":
        record["training_dependencies"]["torch"]["sha256"] = "unknown"
    if problem == "no_devices":
        record["npu_models"] = []
    if problem == "missing_codex_version":
        del record["codex_version"]
    line = runner.RECEIPT_PREFIX + json.dumps(record) + "\n"
    def container(*args, log, timeout):
        count = 0 if problem == "no_identity" else 2 if problem == "duplicate_identity" else 1
        log.write((line * count).encode())
        return 0

    weights = {"weights_manifest_sha256": digest, "weight_files_verified": 2}
    monkeypatch.setattr(runner, "validate_assets", lambda _: weights)
    monkeypatch.setattr(runner, "verifier_command", lambda *args, **kwargs: ("docker", "preflight-name", []))
    monkeypatch.setattr(runner, "run_container", container)
    task = {"turbo": "/turbo", "ranks": 1}
    if problem:
        with pytest.raises(OSError, match="runtime identity|fingerprints"):
            runner.runtime_preflight(task, tmp_path / "baseline", tmp_path, "test")
    else:
        assert runner.runtime_preflight(task, tmp_path / "baseline", tmp_path, "test") == {**record, **weights}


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
    assert usage["provenance"] == "native_cli" and usage["native_format"] == "codex"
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
