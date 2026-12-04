"""Copy a structure-preserving decoder prefix from a staged official checkpoint."""

import argparse
import json
from pathlib import Path
import re
import shutil

from weights import digest


LAYER = re.compile(r"(?:^|\.)(?:language_model\.)?(?:model\.)?layers\.(\d+)\.")
VISION = {"vision_model", "vision_tower", "vision_encoder", "vision", "visual", "vpm"}


def decoder_config(config):
    return config.get("text_config", config.get("llm_config", config))


def shorten(config, count):
    text = decoder_config(config)
    original = text["num_hidden_layers"]
    if not 0 < count < original:
        raise ValueError("Retained layer count must be smaller than the official configuration")
    for field in ("layer_types", "layers_block_type"):
        if field in text:
            types = text[field]
            if len(types) != original or set(types[:count]) != set(types):
                raise ValueError(f"The retained layers omit a structural type declared in {field}")
            text[field] = types[:count]
    if not any(field in text for field in ("layer_types", "layers_block_type")) and text.get("full_attention_interval"):
        if count < text["full_attention_interval"]:
            raise ValueError("The retained layers omit full attention")
    dense = text.get("num_dense_layers", text.get("first_k_dense_replace", 0))
    if dense and count <= dense < original:
        raise ValueError("The retained layers omit routed experts")
    text["num_hidden_layers"] = count
    return original


def retain(name, count):
    if set(name.split(".")) & VISION:
        return True
    match = LAYER.search(name)
    return match is None or int(match[1]) < count


def materialize(source, destination, count):
    from safetensors import safe_open
    from safetensors.torch import save_file

    manifest = json.loads((source / "manifest.json").read_text(encoding="utf-8"))
    config = json.loads((source / "config.json").read_text(encoding="utf-8"))
    original = shorten(config, count)
    destination.mkdir(parents=True)
    weight_map = {}
    retained_decoder_layers = set()
    total_size = 0
    for entry in manifest["files"]:
        name = entry["path"]
        file = source / name
        target = destination / name
        if name == "config.json" or name.endswith(".safetensors.index.json"):
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        if file.suffix != ".safetensors":
            shutil.copy2(file, target)
            continue
        with safe_open(file, framework="pt", device="cpu") as handle:
            retained = {}
            for key in handle.keys():
                if retain(key, count):
                    tensor = handle.get_tensor(key)
                    retained[key] = tensor
                    weight_map[key] = name
                    total_size += tensor.numel() * tensor.element_size()
                    match = LAYER.search(key)
                    if match and not set(key.split(".")) & VISION:
                        retained_decoder_layers.add(int(match[1]))
            if retained:
                save_file(retained, target, metadata={"format": "pt"})
    if retained_decoder_layers != set(range(count)):
        raise ValueError("The official tensor names do not map to the requested decoder layers")
    (destination / "config.json").write_text(json.dumps(config, indent=2), encoding="utf-8")
    if (source / "model.safetensors.index.json").is_file():
        index = {"metadata": {"total_size": total_size}, "weight_map": weight_map}
        (destination / "model.safetensors.index.json").write_text(json.dumps(index, indent=2), encoding="utf-8")
    files = [{"path": path.relative_to(destination).as_posix(), "size": path.stat().st_size, "sha256": digest(path)}
             for path in sorted(destination.rglob("*")) if path.is_file()]
    reduced = {**manifest, "files": files, "source_manifest_sha256": digest(source / "manifest.json"),
               "original_layers": original, "retained_layer_indices": list(range(count))}
    (destination / "manifest.json").write_text(json.dumps(reduced, indent=2), encoding="utf-8")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("destination", type=Path)
    parser.add_argument("--layers", type=int, required=True)
    args = parser.parse_args()
    materialize(args.source.resolve(strict=True), args.destination.resolve(), args.layers)


if __name__ == "__main__":
    main()
