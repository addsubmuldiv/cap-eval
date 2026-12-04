"""Select the task fields that are available during model development."""

from pathlib import Path

from recipe import fixed_recipe


PUBLIC_FIELDS = (
    "model", "revision", "model_type", "modality", "mode", "python", "turbo",
    "weights", "data", "ranks", "devices", "seed", "sequence_length", "steps", "train_timeout",
)


def candidate_task(task):
    data = Path(task["data"]).resolve(strict=True)
    probe = Path(task["probe"]).resolve(strict=True)
    if probe.is_relative_to(data.parent):
        raise ValueError("Final verification probes must be staged outside the candidate training data directory")
    public = {key: task[key] for key in PUBLIC_FIELDS}
    public["devices"] = list(range(len(task["devices"])))
    if (recipe := fixed_recipe(task)) is not None:
        public.update(recipe=recipe, recipe_sha256=task["recipe_sha256"])
    return public
