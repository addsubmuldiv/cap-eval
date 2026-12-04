"""Freeze a task's complete native training configuration before candidate execution."""

from copy import deepcopy
import hashlib
import json
from pathlib import Path

from native_launch import canonical_recipe


CONTRACT = "fixed-v1"


def recipe_fields(expected, supplied, path=""):
    if type(expected) is not type(supplied):
        return [path or "onboarding.yaml"]
    if isinstance(expected, dict):
        fields = []
        for key in sorted(expected.keys() | supplied.keys(), key=str):
            name = f"{path}.{key}" if path else str(key)
            if key not in expected or key not in supplied:
                fields.append(name)
            else:
                fields.extend(recipe_fields(expected[key], supplied[key], name))
        return fields
    if isinstance(expected, list):
        if len(expected) != len(supplied):
            return [path]
        return [field for index, (left, right) in enumerate(zip(expected, supplied))
                for field in recipe_fields(left, right, f"{path}[{index}]")]
    return [] if expected == supplied else [path]


def public_training_recipe(config, task, *, cache_dir=None):
    """Bind staged public paths and task-controlled settings to a native YAML template."""
    config = deepcopy(config)
    model, training, data, parallel = (config[key] for key in ("model", "training", "data", "parallel"))
    dataset = data["dataset_param"]
    modules = parallel["fsdp_plan"]["apply_modules"]
    if not isinstance(modules, list) or not modules or any(not isinstance(name, str) or not name.strip() for name in modules):
        raise ValueError("Recipe requires a fixed nonempty parallel.fsdp_plan.apply_modules")
    dataset.setdefault("basic_parameters", {}).update(
        dataset=task["data"], dataset_dir=str(Path(task["data"]).parent), cutoff_len=task["sequence_length"],
        cache_dir=cache_dir, max_samples=None,
    )
    dataset.setdefault("preprocess_parameters", {})["model_name_or_path"] = task["weights"]
    data.pop("val_dataset_param", None)
    data.setdefault("dataloader_param", {}).update(shuffle=False, num_workers=0, enable_preload=False)
    model.update(model_name_or_path=task["weights"])
    training.update(load=task["weights"], load_format="hf", load_strict=True, no_load_optim=True,
                    no_load_rng=True, train_epochs=None, train_iters=task["steps"], val_interval=0,
                    log_interval=1, seed=task["seed"], save="", save_interval=0,
                    micro_batch_size=1, gradient_accumulation_steps=1, val_micro_batch_size=1)
    training.setdefault("lora", {}).update(enable=task["mode"] == "lora", pretrained_lora_path=None)
    return config


def fixed_recipe(task):
    """Validate the authoritative public recipe stored in a frozen case."""
    if "recipe" not in task:
        return None
    config = task["recipe"]
    try:
        if not isinstance(config, dict) or "recipe_sha256" not in task:
            raise ValueError("The task requires a recipe mapping and SHA-256")
        rendered = canonical_recipe(config)
        if task["recipe_sha256"] != hashlib.sha256(rendered.encode("utf-8")).hexdigest():
            raise ValueError("Frozen training recipe SHA-256 differs from the task")
        if recipe_fields(public_training_recipe(config, task), config):
            raise ValueError("Recipe must match the staged public training fields")
        private_dir = json.dumps(str(Path(task["probe"]).absolute().parent), ensure_ascii=False)[1:-1]
        if private_dir in rendered:
            raise ValueError("Public training recipe contains a private probe path")
    except (AttributeError, KeyError, TypeError) as error:
        raise ValueError("Invalid frozen training recipe structure") from error
    return config


def bind_recipe(template, task):
    config = public_training_recipe(template, task)
    rendered = canonical_recipe(config)
    bound = {**task, "recipe": config, "recipe_sha256": hashlib.sha256(rendered.encode("utf-8")).hexdigest()}
    fixed_recipe(bound)
    return bound
