"""Materialize fixed public text and image-text subsets and A2 task manifests."""

import argparse
from copy import deepcopy
import json
from pathlib import Path
from urllib.parse import urlencode, urlparse
from urllib.request import urlopen

import yaml

from recipe import bind_recipe
from template_audit import has_published_template
from weights import MODELS, digest
from reduce_checkpoint import decoder_config


DATASETS = {"text": ("HuggingFaceFW/fineweb-edu", "sample-10BT"),
            "vision": ("HuggingFaceM4/the_cauldron", "textcaps")}


def save(path, value):
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)


def prepare_data(root, modality):
    train = root / "data" / "public" / modality / "train.json"
    probe = root / "private-data" / modality / "probe.json"
    paths = (train, probe)
    manifests = tuple(path.with_name("manifest.json") for path in paths)
    if all(path.is_file() for path in (*paths, *manifests)):
        return train, probe
    for path in paths:
        path.parent.mkdir(parents=True, exist_ok=True)
    dataset, config = DATASETS[modality]
    metadata_url = f"https://huggingface.co/api/datasets/{dataset}"
    with urlopen(metadata_url, timeout=45) as response:
        revision = json.load(response)["sha"]
    query = urlencode({"dataset": dataset, "config": config, "split": "train", "offset": 0, "length": 80})
    with urlopen(f"https://datasets-server.huggingface.co/rows?{query}", timeout=65) as response:
        rows = json.load(response)["rows"]
    examples = {train: [], probe: []}
    ids = {train: [], probe: []}
    assets = {train: {}, probe: {}}
    for item in rows:
        destination = train if len(examples[train]) < 48 else probe
        row, identifier = item["row"], item["row_idx"]
        if modality == "text":
            words = row["text"].split()
            if len(words) < 64:
                continue
            question, answer = "Continue the passage:\n" + " ".join(words[:32]), " ".join(words[32:224])
            example = {}
        else:
            if not row["images"] or not row["texts"]:
                continue
            url = row["images"][0]["src"]
            if urlparse(url).scheme != "https":
                raise ValueError("Dataset image URL must use HTTPS")
            path = destination.parent / f"image-{identifier}.jpg"
            if not path.is_file():
                with urlopen(url, timeout=35) as response:
                    path.write_bytes(response.read())
            assets[destination][path.name] = digest(path)
            message = row["texts"][0]
            question, answer = message["user"], message["assistant"]
            question = question if "<image>" in question else "<image>\n" + question
            example = {"images": [path.name]}
        examples[destination].append({**example, "messages": [{"role": "user", "content": question},
                                                                 {"role": "assistant", "content": answer}]})
        ids[destination].append(identifier)
        if len(examples[probe]) == 8:
            break
    if len(examples[train]) != 48 or len(examples[probe]) != 8:
        raise ValueError(f"Dataset {dataset} has too few usable samples")
    for path, manifest in zip(paths, manifests):
        save(path, examples[path])
        save(manifest, {"dataset": dataset, "revision": revision, "configuration": config,
                        "split": "train", "row_indices": ids[path],
                        "files": {**assets[path], path.name: digest(path)}})
    return train, probe


def overlay_recipe(base, changes):
    for key, value in changes.items():
        if isinstance(value, dict) and isinstance(base.get(key), dict):
            overlay_recipe(base[key], value)
        else:
            base[key] = deepcopy(value)


def load_recipe(directory, model, mode):
    dedicated = directory / f"{model}-{mode}.yaml"
    if dedicated.is_file():
        return yaml.safe_load(dedicated.read_text(encoding="utf-8"))
    matrix = yaml.safe_load((directory / "matrix.yaml").read_text(encoding="utf-8"))
    entry = matrix["models"][model]
    recipe = yaml.safe_load((directory / entry["base"]).read_text(encoding="utf-8"))
    overlay_recipe(recipe, entry.get("common", {}))
    if mode == "lora":
        overlay_recipe(recipe, matrix["lora"])
    overlay_recipe(recipe, entry.get(mode, {}))
    return recipe


def write_cases(args):
    root = args.root.resolve()
    python = args.python.absolute()
    if not python.is_file():
        raise ValueError(f"Missing training interpreter: {python}")
    modes = args.modes or ("full", "lora")
    recipe_dir = args.recipe_dir.resolve(strict=True)
    recipes = {(model, mode): load_recipe(recipe_dir, model, mode)
               for model in args.models or MODELS for mode in modes}
    cases = root / "cases"
    cases.mkdir(parents=True, exist_ok=True)
    for model_key in args.models or MODELS:
        _, model, revision = MODELS[model_key]
        weights = root / "weights" / (f"{model_key}-reduced" if model_key in args.reduced else model_key)
        model_config = json.loads((weights / "config.json").read_text(encoding="utf-8"))
        weights_manifest = weights / "manifest.json"
        manifest = json.loads(weights_manifest.read_text(encoding="utf-8"))
        if manifest["model"] != model or not manifest["revision"].startswith(revision):
            raise ValueError(f"Incorrect staged weights: {weights}")
        modality = "vision" if model_key == "minicpmv" else "text"
        data, probe = prepare_data(root, modality)
        text_config = decoder_config(model_config)
        devices = args.devices if model_key == "lfm-moe" else args.devices[:2]
        for mode in modes:
            path = cases / f"{model_key}-{mode}.json"
            task = {"model": model, "revision": manifest["revision"], "mode": mode,
                    "model_type": model_config["model_type"], "layers": text_config["num_hidden_layers"],
                    "modality": modality, "weights": str(weights), "weights_sha256": digest(weights_manifest),
                    "data": str(data), "probe": str(probe), "data_sha256": digest(data), "probe_sha256": digest(probe),
                    "dataset_manifest_sha256": digest(data.parent / "manifest.json"),
                    "probe_manifest_sha256": digest(probe.parent / "manifest.json"),
                    "python": str(python), "turbo": str(args.turbo.resolve(strict=True)),
                    "devices": devices, "ranks": len(devices), "steps": args.steps, "seed": 42,
                    "sequence_length": 512, "min_relative_drop": args.min_relative_drop,
                    "train_timeout": 900}
            if has_published_template(weights):
                task["official_chat_template"] = True
            save(path, bind_recipe(recipes[(model_key, mode)], task))
            print(path, flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", required=True, type=Path)
    parser.add_argument("--python", required=True, type=Path)
    parser.add_argument("--turbo", required=True, type=Path)
    parser.add_argument("--recipe-dir", type=Path, default=Path(__file__).resolve().parent / "recipes",
                        help="Directory containing native YAML recipes or a matrix with shared bases")
    parser.add_argument("--mode", dest="modes", choices=("full", "lora"), action="append",
                        help="Prepare only the requested mode (default: both)")
    parser.add_argument("--devices", type=lambda text: [int(device) for device in text.split(",")],
                        default=list(range(8)))
    parser.add_argument("--steps", type=int, default=20)
    parser.add_argument("--min-relative-drop", type=float, default=0.0)
    parser.add_argument("--reduced", choices=MODELS, action="append", default=[])
    parser.add_argument("models", choices=MODELS, nargs="*")
    arguments = parser.parse_args()
    if len(set(arguments.devices)) != len(arguments.devices) or len(arguments.devices) < 2:
        parser.error("Supply at least two distinct NPU IDs")
    if arguments.steps < 2 or not 0 <= arguments.min_relative_drop < 1:
        parser.error("Invalid probe thresholds")
    write_cases(arguments)


if __name__ == "__main__":
    main()
