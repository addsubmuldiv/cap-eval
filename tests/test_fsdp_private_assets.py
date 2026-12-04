from importlib import import_module
from io import BytesIO
import json
from pathlib import Path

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


@pytest.mark.parametrize("changed", [None, "data", "workers", "boolean", "sharding"])
def test_fixed_recipe_rejects_recipe_drift_before_training(tmp_path, monkeypatch, changed):
    benchmark = Path(__file__).resolve().parents[1] / "benchmarks/fsdp-onboarding"
    monkeypatch.syspath_prepend(str(benchmark))
    recipes = import_module("recipe")
    verify = import_module("verify")
    repo, out = tmp_path / "repo", tmp_path / "review"
    repo.mkdir()
    out.mkdir()
    template = {"model": {}, "training": {"adam_fused": False}, "data": {"dataset_param": {
        "basic_parameters": {"preprocessing_num_workers": 0},
        "preprocess_parameters": {"image_max_pixels": 262144},
    }}, "parallel": {"fsdp_plan": {"apply_modules": ["model.layers"]}}}
    task = recipes.bind_recipe(template, {
        "mode": "full", "modality": "text", "sequence_length": 512, "steps": 20, "seed": 42,
        "data": str(tmp_path / "public/train.json"), "probe": str(tmp_path / "private/probe.json"),
        "weights": str(tmp_path / "weights"),
    })
    supplied = verify.copy.deepcopy(task["recipe"])
    changes = {
        "data": (supplied["data"]["dataset_param"]["preprocess_parameters"], "image_max_pixels", 1003520,
                 "data.dataset_param.preprocess_parameters.image_max_pixels"),
        "workers": (supplied["data"]["dataset_param"]["basic_parameters"], "preprocessing_num_workers", 1,
                    "data.dataset_param.basic_parameters.preprocessing_num_workers"),
        "boolean": (supplied["training"], "adam_fused", 0, "training.adam_fused"),
        "sharding": (supplied["parallel"]["fsdp_plan"], "apply_modules", ["other.layers"],
                     "parallel.fsdp_plan.apply_modules[0]"),
    }
    if changed:
        obj, key, value, field = changes[changed]
        obj[key] = value
    (repo / "onboarding.yaml").write_text(verify.yaml.safe_dump(supplied), encoding="utf-8")
    if changed:
        with pytest.raises(verify.InvalidSubmission, match="differs from the frozen training recipe") as failure:
            verify.pinned_config(repo, task, out)
        assert failure.value.invalid_fields == [field]
        assert not list(out.iterdir())
        return
    config = verify.yaml.safe_load(verify.pinned_config(repo, task, out).read_text(encoding="utf-8"))
    assert config["data"]["val_dataset_param"]["basic_parameters"]["dataset"] == task["probe"]
    assert config["data"]["dataset_param"]["basic_parameters"]["dataset"] == task["data"]
    assert "val_dataset_param" not in task["recipe"]["data"]
    assert config["parallel"] == task["recipe"]["parallel"]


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
