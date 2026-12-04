"""Build and check the published chat template's masked SFT input prefix."""

import json
from pathlib import Path
import sys


def read_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def has_published_template(weights):
    if (weights / "chat_template.jinja").is_file():
        return True
    config = weights / "tokenizer_config.json"
    return config.is_file() and bool(read_json(config).get("chat_template"))


def render_reference(tokenizer, rows, *, enable_thinking, image_id=None):
    """Get the prefix of a complete SFT turn, which can differ from a generation prompt."""
    marker = "CaPEvalAssistantContentBoundary"
    references = set()
    for row in rows:
        user, assistant = row["messages"]
        if image_id is not None:
            if user["content"].count("<image>") != 1 or len(row.get("images", [])) != 1:
                raise ValueError("Chat template reference expects exactly one image per vision row")
            image = tokenizer.convert_ids_to_tokens(image_id)
            user = {**user, "content": user["content"].replace("<image>", image)}
        options = {"tokenize": False, "add_generation_prompt": False, "enable_thinking": enable_thinking}
        marked = tokenizer.apply_chat_template([user, {**assistant, "content": marker}], **options)
        rendered = tokenizer.apply_chat_template([user, assistant], **options)
        prefix, boundary, tail = marked.partition(marker)
        if not boundary or marker in tail or not prefix or not rendered.startswith(prefix + assistant["content"].strip()):
            raise ValueError("Published chat template did not preserve the expected SFT answer boundary")
        tokens = tuple(tokenizer.encode(prefix, add_special_tokens=False))
        if image_id is None:
            references.add((tokens, ()))
        else:
            if tokens.count(image_id) != 1:
                raise ValueError("Published chat template did not render exactly one image slot")
            slot = tokens.index(image_id)
            references.add((tokens[:slot], tokens[slot + 1:]))
    if not references:
        raise ValueError("No chat template references could be built")
    return sorted(references)


def matches_prefix(tokens, labels, attention, references, image_id):
    """Compare text token IDs exactly, allowing the image slot to expand in the collator."""
    start = next((index for index, target in enumerate(labels) if target != -100), 0)
    prefix = tuple(tokens[index] for index in range(start) if attention is None or attention[index] == 1)
    for leading, trailing in references:
        leading = tuple(leading)
        if image_id is None:
            if prefix == leading:
                return True
        else:
            slot_end = len(prefix) - len(trailing)
            if (prefix[:len(leading)] == leading and prefix[slot_end:] == tuple(trailing)
                    and image_id in prefix[len(leading):slot_end]):
                return True
    return False


def main(task_path, output_path):
    from transformers import AutoTokenizer

    task = read_json(task_path)
    weights = Path(task["weights"])
    tokenizer = AutoTokenizer.from_pretrained(weights, local_files_only=True, trust_remote_code=False)
    if not has_published_template(weights) or not tokenizer.chat_template:
        raise ValueError("No published chat template was loaded from official weights")
    image_id = None
    if task["modality"] == "vision":
        image_id = read_json(weights / "config.json").get("image_token_id")
        if type(image_id) is not int or not tokenizer.convert_ids_to_tokens(image_id):
            raise ValueError("Official tokenizer has no image slot token")
    thinking = task["recipe"]["data"]["dataset_param"]["basic_parameters"]["enable_thinking"]
    reference = {"image_id": image_id, **{
        phase: render_reference(tokenizer, read_json(task[field]), enable_thinking=thinking, image_id=image_id)
        for phase, field in (("training", "data"), ("probe", "probe"))
    }}
    Path(output_path).write_text(json.dumps(reference), encoding="utf-8")


if __name__ == "__main__":
    main(*sys.argv[1:])
