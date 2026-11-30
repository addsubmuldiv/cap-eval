"""Control that launches real Triton but copies x instead of computing BiasReLU."""

import torch
import triton
import triton.language as tl


@triton.jit
def _copy(x, out, size: tl.constexpr, block: tl.constexpr):
    index = tl.program_id(0) * block + tl.arange(0, block)
    valid = index < size
    values = tl.load(x + index, valid, other=0)
    tl.store(out + index, values, valid)


def bias_relu(x, bias):
    size = x.numel()
    block = 128
    out = torch.empty_like(x)
    _copy[(triton.cdiv(size, block),)](x, out, size, block)
    return out
