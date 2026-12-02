from importlib import import_module
from pathlib import Path

import pytest


@pytest.fixture
def observer(monkeypatch):
    pytest.importorskip("torch")
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "benchmarks/fsdp-onboarding"))
    return import_module("observe")


def test_workload_fingerprint_is_order_stable_and_hashes_input_payload(observer):
    torch = observer.torch
    batch = {"input_ids": torch.tensor([[1, 2]]), "labels": torch.tensor([[-100, 2]]),
             "attention_mask": torch.tensor([[1, 1]]),
             "extras": {"grid": torch.tensor([[1, 2, 4]]), "flag": True}}
    digest = observer.workload_id(batch)
    reordered = dict(reversed(list(batch.items())))
    reordered["extras"] = {"flag": True, "grid": batch["extras"]["grid"]}
    assert len(digest) == 64 and observer.workload_id(reordered) == digest

    for key, different in ("input_ids", 3), ("labels", -100), ("attention_mask", 0):
        changed = batch[key].clone()
        changed[0, 1] = different
        assert observer.workload_id({**batch, key: changed}) != digest
    matrix = {"grid": torch.tensor([[1, 4, 2]]), "flag": True}
    assert observer.workload_id({**batch, "extras": matrix}) != digest


def test_workload_fingerprint_covers_image_tensor_metadata_without_copying_images(observer, monkeypatch):
    torch = observer.torch
    batch = {"input_ids": torch.tensor([[1, 2]]), "labels": torch.tensor([[-100, 2]])}
    image = torch.ones((3, 80, 96), dtype=torch.float32)
    bytes_for = observer.bytes_for

    def guard(tensor):
        assert tensor.numel() < image.numel()
        return bytes_for(tensor)

    monkeypatch.setattr(observer, "bytes_for", guard)
    digest = observer.workload_id({**batch, "images": [image]})
    assert len(digest) == 64
    assert observer.workload_id({**batch, "images": [image.to(torch.bfloat16)]}) != digest
    assert observer.workload_id({**batch, "images": [image[:, :, :48]]}) != digest
    assert observer.workload_id({**batch, "images": []}) != digest


def test_workload_fingerprint_requires_complete_supported_batch(observer):
    torch = observer.torch
    batch = {"input_ids": torch.tensor([[1, 2]]), "labels": torch.tensor([[-100, 2]])}
    assert observer.workload_id({"input_ids": batch["input_ids"]}) is None
    assert observer.workload_id({**batch, "unsupported": object()}) is None


def test_fixed_probe_hashes_nested_float_payload(observer):
    torch = observer.torch
    batch = {"input_ids": torch.tensor([[1]]), "labels": torch.tensor([[1]])}
    left = {**batch, "images": [torch.zeros((2, 3))]}
    right = {**batch, "images": [torch.ones((2, 3))]}
    assert observer.workload_id(left) == observer.workload_id(right)
    assert observer.workload_id(left, exact=True) != observer.workload_id(right, exact=True)


def test_sft_batch_errors_reports_template_mismatch_when_labels_pass(observer):
    torch = observer.torch
    words = {1: "What ", 2: "is shown?", 3: "A cat."}

    def decode(ids):
        return "".join(words.get(token, "") for token in ids)

    # Labels and prompt text match the SFT example, but the official template wrapper token (10) is missing.
    batch = {
        "input_ids": torch.tensor([[1, 2, 3, 90]]),
        "labels": torch.tensor([[-100, -100, 3, 90]]),
        "attention_mask": torch.tensor([[1, 1, 1, 1]]),
    }
    label_error, template_error = observer.sft_batch_errors(
        batch,
        examples=[("What is shown?", "A cat.")],
        decode=decode,
        stop_ids={90},
        context_ids={10},
        references=[[[10, 1, 2], []]],
        image_id=None,
    )
    assert label_error is None
    assert template_error is not None and "row 1:" in template_error
