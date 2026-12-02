"""Instrument the native trainer at checkpoint, evaluation and optimizer boundaries."""

import hashlib
import json
import math
import os
from pathlib import Path
import sys

import torch

from observer_support import check_sft_labels, json_read, json_write, sft_text
from template_audit import matches_prefix


TOKEN_KEYS = {"input_ids", "labels", "attention_mask"}
SMALL_METADATA_LIMIT = 2048


def load_runtime():
    from torch.distributed.fsdp import FSDPModule
    from transformers import AutoTokenizer

    from reduce_checkpoint import decoder_config
    from fsdp_training.checkpoint.hf_checkpointer import HuggingFaceCheckpointer
    from fsdp_training.data import build_mm_dataset
    from fsdp_training.data.dataloader.dataloader import prepare_base_dataloader
    from fsdp_training.train.trainer import Arguments, ConfigManager, Trainer

    return (
        FSDPModule, AutoTokenizer, decoder_config, HuggingFaceCheckpointer,
        build_mm_dataset, prepare_base_dataloader, Arguments, ConfigManager, Trainer,
    )


def number(value):
    value = float(value) if value is not None else None
    return value if value is not None and math.isfinite(value) else None


def bytes_for(tensor):
    return tensor.detach().cpu().contiguous().view(torch.uint8).numpy().tobytes()


def parameter_state(model):
    result = {}
    for name, parameter in model.named_parameters():
        tensor = parameter.detach()
        if hasattr(tensor, "to_local"):
            tensor = tensor.to_local()
        values = tensor.flatten()
        stride = max(1, values.numel() // 64)
        sample = values[::stride][:64].clone()
        result[name] = (parameter.requires_grad, hashlib.sha256(bytes_for(sample)).hexdigest())
    return result


def probe_ids(batches):
    digests = []
    for batch in batches:
        signature = hashlib.sha256()
        for key in ("input_ids", "labels", "pixel_values", "image_bound"):
            if key in batch and isinstance(batch[key], torch.Tensor):
                signature.update(key.encode())
                signature.update(str(tuple(batch[key].shape)).encode())
                signature.update(bytes_for(batch[key]))
        digests.append(signature.hexdigest())
    return digests


def workload_value(value, *, exact=False):
    if isinstance(value, torch.Tensor):
        description = ["tensor", str(value.dtype), list(value.shape)]
        # Hash grid sizes, positions and similar compact metadata. Avoid copying
        # full floating image inputs during the timed training steps.
        small_indices = (not value.is_floating_point() and not value.is_complex()
                         and value.numel() <= SMALL_METADATA_LIMIT)
        if exact or small_indices:
            description.append(hashlib.sha256(bytes_for(value.reshape(-1))).hexdigest())
        return description
    if type(value) is dict and all(isinstance(key, str) for key in value):
        return ["dict", [[key, workload_value(value[key], exact=exact)] for key in sorted(value)]]
    if type(value) in (list, tuple):
        return [type(value).__name__, [workload_value(item, exact=exact) for item in value]]
    if value is None or type(value) in (str, int, float, bool):
        return value
    raise TypeError("Unsupported batch field for workload fingerprint")


def workload_id(batch, *, exact=False):
    """Fingerprint a post-collator batch without serializing any batch payload."""
    if not all(isinstance(batch.get(key), torch.Tensor) for key in ("input_ids", "labels")):
        return None
    try:
        description = [[key, workload_value(batch[key], exact=exact or key in TOKEN_KEYS)] for key in sorted(batch)]
        payload = json.dumps(description, allow_nan=False, separators=(",", ":")).encode()
    except (RuntimeError, TypeError, ValueError):
        # An unavailable fingerprint cannot be used to compare workloads.
        return None
    return hashlib.sha256(payload).hexdigest()


def evaluate(engine, batches):
    engine.val_dataloader = [dict(batch) for batch in batches]
    loss, count = engine.evaluate()
    return number(loss) if count else None


def official_stop_tokens(weights, tokenizer):
    stops = {tokenizer.eos_token_id} if type(tokenizer.eos_token_id) is int else set()
    for name in ("config.json", "generation_config.json"):
        config = weights / name
        if config.is_file():
            value = json_read(config).get("eos_token_id")
            ids = value if isinstance(value, list) else [value]
            stops.update(token for token in ids if type(token) is int)
    return stops


def sft_examples(path, tokenizer, decode):
    def canonical(text):
        return sft_text(decode(tokenizer.encode(text, add_special_tokens=False)))

    return [
        (canonical(row["messages"][0]["content"].replace("<image>", "")),
         canonical(row["messages"][1]["content"]))
        for row in json_read(path)
    ]


def sft_batch_errors(batch, examples, decode, stop_ids, context_ids, references, image_id):
    inputs, labels, mask = (batch.get(key) for key in ("input_ids", "labels", "attention_mask"))
    if not all(isinstance(value, torch.Tensor) and value.ndim == 2 for value in (inputs, labels)):
        return "expected two-dimensional input_ids and labels tensors", None
    if inputs.shape != labels.shape or not labels.shape[0]:
        return "input_ids and labels must have the same nonempty batch shape", None
    if mask is not None and (not isinstance(mask, torch.Tensor) or mask.shape != labels.shape):
        return "attention_mask must match the labels shape", None
    masks = mask.detach().cpu().tolist() if mask is not None else [None] * labels.shape[0]
    template_error = None
    for row, (tokens, targets, attention) in enumerate(
        zip(inputs.detach().cpu().tolist(), labels.detach().cpu().tolist(), masks), start=1
    ):
        if error := check_sft_labels(tokens, targets, attention, decode=decode, examples=examples,
                                     stop_ids=stop_ids, context_ids=context_ids):
            return f"row {row}: {error}", template_error
        if references is not None and not matches_prefix(tokens, targets, attention, references, image_id):
            template_error = f"row {row}: masked input through the start of the assistant answer differs"
    return None, template_error


def announce_stage(stage):
    print(f"[fsdp-observe rank={int(os.environ['RANK'])}] stage={stage}", flush=True)


def main():
    announce_stage("initialization")
    (
        FSDPModule, AutoTokenizer, decoder_config, HuggingFaceCheckpointer,
        build_mm_dataset, prepare_base_dataloader, Arguments, ConfigManager, Trainer,
    ) = load_runtime()

    official = Path(os.environ["FSDP_OBSERVE_WEIGHTS"]).resolve(strict=True)
    tokenizer = AutoTokenizer.from_pretrained(str(official), local_files_only=True)
    stops = official_stop_tokens(official, tokenizer)
    visual_id = json_read(official / "config.json").get("image_token_id")
    context = set(tokenizer.all_special_ids) - stops
    if type(visual_id) is int:
        context.add(visual_id)

    def decode(ids):
        return tokenizer.decode(ids, skip_special_tokens=True, clean_up_tokenization_spaces=False)

    examples = {phase: sft_examples(Path(os.environ[variable]), tokenizer, decode)
                for phase, variable in (("probe", "FSDP_OBSERVE_PROBE_DATA"),
                                        ("training", "FSDP_OBSERVE_TRAIN_DATA"))}
    audit = {"probe_batches": 0, "training_batches": 0, "first_error": None}
    reference = os.environ.get("FSDP_OBSERVE_TEMPLATE_REFERENCE")
    references = json_read(Path(reference)) if reference else None
    template_audit = dict(audit) if references is not None else None
    workload = {"training": [], "probe": []} if os.environ.get("FSDP_VERIFY_FIXED_RECIPE") == "1" else None

    def audit_batch(batch, phase):
        count = f"{phase}_batches"
        audit[count] += 1
        if template_audit is not None:
            template_audit[count] += 1
        if workload is not None:
            # Reuse the labels audit's host copies for exact token hashing.
            batch = {key: value.detach().cpu() if key in TOKEN_KEYS and isinstance(value, torch.Tensor) else value
                     for key, value in batch.items()}
            workload[phase].append(workload_id(batch, exact=phase == "probe"))
        if audit["first_error"] is None:
            error, template_error = sft_batch_errors(
                batch, examples[phase], decode, stops, context,
                references[phase] if references is not None and template_audit["first_error"] is None else None,
                references["image_id"] if references is not None else None,
            )
            if error:
                audit["first_error"] = f"{phase} batch {audit[count]}: {error}"
            if template_error:
                template_audit["first_error"] = f"{phase} batch {audit[count]}: {template_error}"

    weights_loaded = False
    original_load = HuggingFaceCheckpointer.load

    def observe_load(cls, path, state, *args, **kwargs):
        nonlocal weights_loaded
        announce_stage("checkpoint_load")
        result = original_load(path, state, *args, **kwargs)
        announce_stage("initialization")
        weights_loaded = Path(path).resolve() == official and kwargs.get("load_strict") is True
        return result

    HuggingFaceCheckpointer.load = classmethod(observe_load)
    arguments = ConfigManager(config_class=Arguments).load_and_parse()
    trainer = Trainer(args=arguments)
    engine = trainer.trainer
    model = engine.model
    announce_stage("probe_before")
    before = parameter_state(model)
    probe_config = arguments.data.val_dataset_param
    probe_dataset = build_mm_dataset(probe_config)
    if isinstance(probe_dataset, tuple):
        probe_dataset = probe_dataset[0]
    probe_loader = prepare_base_dataloader(
        probe_dataset, collate_param=arguments.data.dataloader_param.collate_param.to_dict(),
        dataset_param=probe_config, model=model, seed=arguments.training.seed,
    )
    batches = list(probe_loader)
    for batch in batches:
        audit_batch(batch, "probe")
    original_probe = probe_ids(batches)
    loss_before = evaluate(engine, batches) if batches else None
    engine.val_dataloader = None
    optimizer_steps = 0
    metrics = []
    vision_forward = False

    original_step = engine.optimizer.step
    original_get_batch = engine.get_batch

    def observe_training_batch(data_iterator):
        batch = original_get_batch(data_iterator)
        audit_batch(batch, "training")
        return batch

    def count_step(*args, **kwargs):
        nonlocal optimizer_steps
        result = original_step(*args, **kwargs)
        optimizer_steps += 1
        return result

    count_step._wrapped_by_lr_sched = getattr(original_step, "_wrapped_by_lr_sched", False)
    engine.optimizer.step = count_step
    engine.get_batch = observe_training_batch

    def observe_vision(module, *args):
        nonlocal vision_forward
        vision_forward |= module.training

    vision_hooks = [module.register_forward_hook(observe_vision)
                    for name, module in model.named_modules()
                    if name.rsplit(".", 1)[-1] in {"vision_model", "vision_tower", "vision_encoder", "visual", "vpm"}]
    original_log = engine.training_log

    def observe_log(iteration, elapsed, lr, consumed, loss_dict, grad_norm, **kwargs):
        metric = {"step": iteration, "loss": number(loss_dict.get("loss")), "grad_norm": number(grad_norm)}
        if workload is not None:
            # Native training_log receives elapsed seconds and prints milliseconds.
            metric["step_seconds"] = number(elapsed)
        metrics.append(metric)
        return original_log(iteration, elapsed, lr, consumed, loss_dict, grad_norm, **kwargs)

    engine.training_log = observe_log
    try:
        announce_stage("training")
        trainer.train()
    finally:
        engine.optimizer.step = original_step
        engine.get_batch = original_get_batch
        for hook in vision_hooks:
            hook.remove()
    announce_stage("probe_after")
    after = parameter_state(model)
    effective_config = getattr(model, "config", None)
    text_config = decoder_config(effective_config.to_dict()) if effective_config is not None else {}
    adapters = {name for name in before if "lora_" in name.lower()}
    base = set(before) - adapters
    changed = {name for name in before if before[name][1] != after[name][1]}
    rank = int(os.environ["RANK"])
    loss_after = evaluate(engine, batches) if batches else None
    report = {
        "rank": rank, "world_size": torch.distributed.get_world_size(),
        "model_type": getattr(effective_config, "model_type", None),
        "layers": text_config.get("num_hidden_layers"),
        "sharded_modules": sum(isinstance(module, FSDPModule) for module in model.modules()),
        "official_weights": weights_loaded, "optimizer_steps": optimizer_steps,
        "metrics": metrics, "loss_before": loss_before, "loss_after": loss_after,
        "probe_batches": original_probe, "probe_batches_after": probe_ids(batches),
        "sft_labels": audit,
        "vision_forward": vision_forward, "adapters": len(adapters),
        "base_trainable": sum(before[name][0] for name in base),
        "frozen_base": sum(not before[name][0] for name in base),
        "base_changed": len(changed & base), "adapter_changed": len(changed & adapters),
    }
    if workload is not None:
        report["workload"] = workload
    if template_audit is not None:
        report["official_chat_template"] = template_audit
    json_write(Path(os.environ["FSDP_OBSERVE_DIR"]) / f"rank-{rank}.json", report)


if __name__ == "__main__":
    sys.exit(main())
