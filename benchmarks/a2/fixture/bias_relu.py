"""PyTorch golden and deterministic input groups for the BiasReLU task."""

import json
from pathlib import Path

import torch


PERFORMANCE_BASELINE_CLASS = "BenchmarkModel"


class Model(torch.nn.Module):
    def forward(self, x, bias):
        x_cpu = x.to(device="cpu", dtype=torch.float32)
        bias_cpu = bias.to(device="cpu", dtype=torch.float32)
        result = torch.relu(x_cpu + bias_cpu).to(torch.float16)
        return result.to(device=x.device)


class BenchmarkModel(torch.nn.Module):
    def forward(self, x, bias):
        return torch.relu(x + bias)


def case_specs():
    path = Path(__file__).with_suffix(".json")
    cases = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    return [dict(id=case["id"], shape=case["inputs"][0]["shape"], seed=case["seed"]) for case in cases]


def make_inputs(m, n, seed):
    generator = torch.Generator(device="cpu").manual_seed(seed)
    x = torch.randn(m, n, generator=generator, dtype=torch.float32).half()
    bias = torch.randn(n, generator=generator, dtype=torch.float32).half()
    # Every case has nonzero output at the boundary, including masked tails.
    x[:, -1] = x[:, -1].abs() + 0.5
    bias[-1] = bias[-1].abs()
    return [x, bias]


def get_inputs():
    case = case_specs()[0]
    return make_inputs(*case["shape"], case["seed"])


def get_input_groups():
    return [make_inputs(*case["shape"], case["seed"]) for case in case_specs()]


def get_init_inputs():
    return []
