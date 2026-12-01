"""JSON interchange and token-label checks shared by the host and rank observer."""

from itertools import groupby
import json
from unicodedata import normalize


def json_read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def json_write(path, value):
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(value, indent=2, allow_nan=False) + "\n", encoding="utf-8")
    temporary.replace(path)


def sft_text(text):
    return " ".join(normalize("NFC", text).split())


def check_sft_labels(input_ids, labels, attention_mask, *, decode, examples, stop_ids, context_ids):
    """Check target spans in the unshifted labels consumed by the native trainer."""
    if len(input_ids) != len(labels) or (attention_mask is not None and len(labels) != len(attention_mask)):
        return "input_ids, labels, and attention_mask must have matching lengths"
    if not all(type(token) is int and token >= 0 for token in input_ids) or not all(
        type(token) is int and (token >= 0 or token == -100) for token in labels
    ):
        return "expected integer token IDs and -100 for ignored labels"
    supervised = [index for index, label in enumerate(labels) if label != -100]
    if not supervised:
        return "no supervised assistant tokens"
    if supervised[0] == 0:
        return "assistant target needs a masked prompt"
    if any(labels[index] != input_ids[index] for index in supervised):
        return "supervised labels must match their input token IDs"
    if attention_mask is not None and any(attention_mask[index] != 1 for index in supervised):
        return "padding or an attention-masked position is supervised"
    if any(labels[index] in context_ids for index in supervised):
        return "an image or other special context token is supervised"

    previous_end = 0
    for value, positions in groupby(enumerate(labels), key=lambda item: item[1] != -100):
        if not value:
            continue
        span = list(positions)
        start, end = span[0][0], span[-1][0] + 1
        target_ids = labels[start:end]
        stop = next((index for index, token in enumerate(target_ids) if token in stop_ids), len(target_ids))
        after_stop = target_ids[stop + 1:]
        if any(token in stop_ids for token in after_stop):
            return "multiple stop tokens are supervised for one assistant target"
        if after_stop and sft_text(decode(after_stop)):
            return "non-whitespace target tokens follow a supervised stop token"
        answer = sft_text(decode(target_ids[:stop]))
        context = sft_text(decode(input_ids[previous_end:start]))
        if not answer or not any(question in context and answer == expected for question, expected in examples):
            return "supervised tokens do not match the assistant target for the fixed prompt"
        previous_end = end
    return None
