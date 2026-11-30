"""Control that launches a Triton BiasReLU kernel."""

import torch
import triton
import triton.language as tl


@triton.jit
def _bias_relu(x, bias, out, cols: tl.constexpr, tiles_per_row: tl.constexpr, block: tl.constexpr):
    tile = tl.program_id(0)
    row = tile // tiles_per_row
    column = (tile % tiles_per_row) * block + tl.arange(0, block)
    valid = column < cols
    index = row * cols + column
    x_values = tl.load(x + index, valid, other=0).to(tl.float32)
    bias_values = tl.load(bias + column, valid, other=0).to(tl.float32)
    result = tl.maximum(x_values + bias_values, 0.0)
    tl.store(out + index, result, valid)


def bias_relu(x, bias):
    rows, cols = x.shape
    block = 128
    tiles_per_row = triton.cdiv(cols, block)
    out = torch.empty_like(x)
    _bias_relu[(rows * tiles_per_row,)](x, bias, out, cols, tiles_per_row, block)
    return out
