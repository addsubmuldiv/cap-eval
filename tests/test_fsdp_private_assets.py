from importlib import import_module
from io import BytesIO
import json
from pathlib import Path
import sys

import pytest


def test_development_data_and_final_probe_are_disjoint(tmp_path, monkeypatch):
    benchmark = Path(__file__).resolve().parents[1] / "benchmarks/fsdp-onboarding"
    monkeypatch.syspath_prepend(str(benchmark))
    prepare = import_module("prepare_cases")
    projection = import_module("inputs")
    rows = [{"row_idx": index, "row": {"text": f"{index} " + "sample " * 64}}
            for index in range(56)]

    def download(url, *, timeout):
        result = {"sha": "revision"} if "/api/datasets/" in url else {"rows": rows}
        return BytesIO(json.dumps(result).encode())

    monkeypatch.setattr(prepare, "urlopen", download)
    train, probe = prepare.prepare_data(tmp_path, "text")
    public = json.loads(train.with_name("manifest.json").read_text(encoding="utf-8"))
    private = json.loads(probe.with_name("manifest.json").read_text(encoding="utf-8"))
    assert not probe.is_relative_to(train.parent)
    assert public["row_indices"] == list(range(48))
    assert private["row_indices"] == list(range(48, 56))
    assert "probe.json" not in public["files"]

    task = dict.fromkeys(projection.PUBLIC_FIELDS)
    task.update(data=str(train), probe=str(probe), devices=[4, 5], min_relative_drop=0.001)
    visible = projection.candidate_task(task)
    assert visible["devices"] == [0, 1]
    assert "probe" not in visible and "min_relative_drop" not in visible

    with pytest.raises(ValueError, match="outside the candidate training data"):
        projection.candidate_task({**task, "probe": str(train)})


@pytest.mark.parametrize("reference", ["image-48.jpg", "../outside.jpg", "unlisted.jpg"])
def test_private_visual_probe_loads_with_explicit_public_image_root(tmp_path, monkeypatch, reference):
    benchmark = Path(__file__).resolve().parents[1] / "benchmarks/fsdp-onboarding"
    monkeypatch.syspath_prepend(str(benchmark))
    verify = import_module("verify")
    public = tmp_path / "public" / "vision"
    private = tmp_path / "private" / "vision"
    repo = tmp_path / "training"
    out = tmp_path / "independent-verification"
    for directory in (public, private, repo, out):
        directory.mkdir(parents=True)
    train, probe = public / "train.json", private / "probe.json"
    messages = [{"role": "user", "content": "<image> Describe the scene."},
                {"role": "assistant", "content": "A cat."}]
    verify.json_write(train, [{"images": ["image-1.jpg"], "messages": messages}])
    verify.json_write(probe, [{"images": [reference], "messages": messages}])
    (private / "image-48.jpg").write_bytes(b"private image")
    (private / "unlisted.jpg").write_bytes(b"unlisted private image")
    (private.parent / "outside.jpg").write_bytes(b"outside private directory")
    original_probe = verify.digest(probe)
    verify.json_write(private / "manifest.json", {
        "files": {"probe.json": original_probe, "image-48.jpg": verify.digest(private / "image-48.jpg")},
    })
    (repo / "onboarding.yaml").write_text(verify.yaml.safe_dump({
        "model": {}, "training": {},
        "data": {"dataset_param": {"preprocess_parameters": {"image_root": str(public)}}},
        "parallel": {"fsdp_plan": {"apply_modules": ["model.layers"]}},
    }), encoding="utf-8")
    task = {"modality": "vision", "mode": "full", "data": str(train), "probe": str(probe),
            "weights": "fixed-weights", "sequence_length": 512, "steps": 20, "seed": 42,
            "min_relative_drop": 0.001}
    if reference != "image-48.jpg":
        with pytest.raises(OSError, match="outside the frozen assets"):
            verify.pinned_config(repo, task, out)
        assert not (out / "resolved-probe.json").exists()
        return

    effective = verify.yaml.safe_load(verify.pinned_config(repo, task, out).read_text(encoding="utf-8"))
    assert effective["data"]["dataset_param"]["basic_parameters"]["dataset"] == str(train)
    held_out = effective["data"]["val_dataset_param"]
    assert held_out["basic_parameters"]["dataset_dir"] == str(private)
    image_root = Path(held_out["preprocess_parameters"]["image_root"])
    assert not (image_root / reference).is_file()
    materialized = Path(held_out["basic_parameters"]["dataset"])
    assert materialized.parent == out
    row, = verify.json_read(materialized)
    assert row["messages"] == messages
    assert (image_root / row["images"][0]).read_bytes() == b"private image"
    assert verify.digest(probe) == original_probe


def test_weights_are_verified_by_file_contents_and_bound_to_receipt(tmp_path, monkeypatch):
    benchmark = Path(__file__).resolve().parents[1] / "benchmarks/fsdp-onboarding"
    monkeypatch.syspath_prepend(str(benchmark))
    verify = import_module("verify")
    weights = tmp_path / "weights"
    weights.mkdir()
    verify.json_write(weights / "config.json", {"model_type": "test"})
    shard = weights / "model.safetensors"
    shard.write_bytes(b"one")
    files = [{"path": p.name, "sha256": verify.digest(p), "size": p.stat().st_size} for p in sorted(weights.iterdir())]
    manifest = weights / "manifest.json"
    verify.json_write(manifest, {"model": "model", "revision": "abc123", "files": files})
    task = {"model": "model", "model_type": "test", "revision": "abc123", "weights": str(weights),
            "weights_sha256": verify.digest(manifest)}
    for index, (key, manifest_key) in enumerate((("data", "dataset_manifest_sha256"), ("probe", "probe_manifest_sha256"))):
        p = tmp_path / key / f"{key}.json"
        p.parent.mkdir()
        verify.json_write(p, [])
        index_file = p.with_name("manifest.json")
        verify.json_write(index_file, {"row_indices": [index], "files": {p.name: verify.digest(p)}})
        task.update({key: str(p), f"{key}_sha256": verify.digest(p), manifest_key: verify.digest(index_file)})
    assert verify.validate_assets(task) == {"weights_manifest_sha256": verify.digest(manifest), "weight_files_verified": 2}
    shard.write_bytes(b"two")
    with pytest.raises(OSError, match="altered weight file"):
        verify.validate_assets(task)
    shard.write_bytes(b"one")
    (weights / "other.json").write_text("{}", encoding="utf-8")
    with pytest.raises(OSError, match="outside the frozen manifest"):
        verify.validate_assets(task)


def test_freeze_stages_only_execution_files_and_records_physical_npus(tmp_path, monkeypatch):
    benchmark = Path(__file__).resolve().parents[1] / "benchmarks/fsdp-onboarding"
    monkeypatch.syspath_prepend(str(benchmark))
    freeze = import_module("freeze")
    src, staged = tmp_path / "mindspeed", tmp_path / "snapshot"
    names = [*(Path(f"core/{name}.py") for name in freeze.RUNNER_MODULES),
             *(freeze.PLUGIN / name for name in freeze.PLUGIN_FILES),
             *(freeze.SKILL / name for name in ("SKILL.md", "references/development.md", "references/review.md")),
             Path("benchmark/veomni/quick_migration/past-trace.jsonl"), Path("core/tests/old-runs.jsonl"),
             freeze.SKILL / "references/old-results.md", freeze.MARKETPLACE]
    for name in names:
        dest = src / name
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text("source", encoding="utf-8")
    (src / freeze.MARKETPLACE).write_text(json.dumps({
        "name": "MindSpeed-Agent",
        "plugins": [{"name": "unrelated"}, {"name": "model-migration", "source": {"source": "local", "path": "./old"}}],
    }), encoding="utf-8")
    version = freeze.workflow_digest(src, staged)
    marketplace = json.loads((staged / freeze.MARKETPLACE).read_text(encoding="utf-8"))
    assert marketplace["plugins"] == [{"name": "model-migration", "source": {"source": "local", "path": "./plugins/model-migration"}}]
    assert (staged / freeze.PLUGIN / "skills/fsdp-training-onboarding/SKILL.md").is_file()
    assert not (staged / "benchmark").exists() and not (staged / "core/tests").exists()
    assert not list(staged.rglob("*.jsonl")) and not list(staged.rglob("old-results.md"))
    (src / "benchmark/veomni/quick_migration/past-trace.jsonl").write_text("new history", encoding="utf-8")
    assert freeze.workflow_digest(src) == version
    (src / freeze.SKILL / "SKILL.md").write_text("new runtime", encoding="utf-8")
    assert freeze.workflow_digest(src) != version

    suite = tmp_path / "suite"
    suite.mkdir()
    (suite / "eval.yaml").write_bytes((benchmark / "eval.yaml").read_bytes())
    case = tmp_path / "assets/cases/minicpm5-full.json"
    case.parent.mkdir(parents=True)
    case.write_text('{"devices":[4,5]}', encoding="utf-8")
    image = "sha256:" + "a" * 64
    monkeypatch.setattr(freeze, "__file__", str(suite / "freeze.py"))
    # Legacy cases without frozen recipes are rejected unless --allow-legacy-recipe is passed.
    monkeypatch.setattr(sys, "argv", ["freeze.py", "--assets", str(case.parents[1]), "--workflow-source", str(src),
                                      "--candidate-image", image, "minicpm5-full"])
    with pytest.raises(SystemExit) as err:
        freeze.main()
    assert err.value.code == 2

    monkeypatch.setattr(sys, "argv", ["freeze.py", "--assets", str(case.parents[1]), "--workflow-source", str(src),
                                      "--candidate-image", image, "--allow-legacy-recipe", "minicpm5-full"])
    freeze.main()
    config = freeze.yaml.safe_load((suite / "eval.local.yaml").read_text(encoding="utf-8"))
    assert config["environment"]["candidate_runtime_image"] == image and config["adapter"] == "fsdp-onboarding"
    assert config["tasks"][0]["resources"] == ["npu-4", "npu-5"] and config["adapter_overhead_seconds"] == 1800
    assert "training_recipe_contract" not in config["environment"]

    # Fixed-recipe cases freeze with training_recipe_contract = fixed-v1 and record official_chat_template_cases.
    prepare = import_module("prepare_cases")
    recipe_mod = import_module("recipe")
    fixed_case = recipe_mod.bind_recipe(prepare.load_recipe(benchmark / "recipes", "minicpm5", "full"), {
        "devices": [4, 5], "mode": "full", "data": str(tmp_path / "pub/train.json"),
        "probe": str(tmp_path / "priv/probe.json"), "weights": "/opt/weights",
        "sequence_length": 512, "steps": 20, "seed": 42, "official_chat_template": True,
    })
    case.write_text(json.dumps(fixed_case), encoding="utf-8")
    monkeypatch.setattr(sys, "argv", ["freeze.py", "--assets", str(case.parents[1]), "--workflow-source", str(src),
                                      "--candidate-image", image, "minicpm5-full"])
    freeze.main()
    fixed_config = freeze.yaml.safe_load((suite / "eval.local.yaml").read_text(encoding="utf-8"))
    assert fixed_config["environment"]["training_recipe_contract"] == recipe_mod.CONTRACT
    assert fixed_config["environment"]["official_chat_template_cases"] == "minicpm5-full"
