"""Choose an unused filename for a Markdown report and its renderer."""

from itertools import count
from pathlib import Path

STANDARD_MARKDOWN = "report-standard.md"


def next_report_paths(destination: Path) -> tuple[Path, Path]:
    # A directory lock is held by the caller while selecting and writing the files.
    for index in count(1):
        suffix = "" if index == 1 else f"-{index}"
        paths = destination / f"report{suffix}.md", destination / f"report-renderer{suffix}.py"
        if not any(path.exists() or path.is_symlink() for path in paths):
            return paths
