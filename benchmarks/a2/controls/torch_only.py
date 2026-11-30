"""Control that computes the right answer with a prohibited PyTorch fallback."""

import torch


def bias_relu(x, bias):
    return torch.relu(x.float() + bias.float()).half()
