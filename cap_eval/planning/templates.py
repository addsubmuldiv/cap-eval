"""Distribute editable projects using the existing V2 configuration schema."""
from pathlib import Path
import shutil

from ..storage import EvalError


def init_project(directory: Path, template: str) -> Path:
    if template not in ("script", "agent", "hybrid", "manual"):
        raise EvalError("Unknown template")
    destination = directory.resolve()
    source = Path(__file__).resolve().parents[1] / "templates" / template
    if destination.is_relative_to(source):
        raise EvalError("Destination must be outside the template")
    if destination.exists() and (not destination.is_dir() or any(destination.iterdir())):
        raise EvalError(f"Project directory must be new or empty: {destination}")
    shutil.copytree(source, destination, dirs_exist_ok=True, ignore=shutil.ignore_patterns("__pycache__"))
    return destination
