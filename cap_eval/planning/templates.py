"""Distribute editable projects using the unified project configuration."""
from pathlib import Path
import shutil

from ..storage import EvalError


def init_project(directory: Path, template: str) -> Path:
    if template not in ("skill", "script", "agent", "hybrid"):
        raise EvalError("Unknown template")
    destination = directory.resolve()
    source = Path(__file__).resolve().parents[1] / "templates" / template
    if destination.is_relative_to(source):
        raise EvalError("Destination must be outside the template")
    metadata = {".DS_Store", ".idea"}
    if destination.exists() and (not destination.is_dir() or any(path.name not in metadata for path in destination.iterdir())):
        raise EvalError(f"Project directory must be new or empty: {destination}")
    shutil.copytree(source, destination, dirs_exist_ok=True, ignore=shutil.ignore_patterns("__pycache__"))
    ignore = destination / ".gitignore"
    if not ignore.exists():
        ignore.write_text("runs/\n__pycache__/\n.pytest_cache/\n.venv/\n.env\n", encoding="utf-8")
    return destination
