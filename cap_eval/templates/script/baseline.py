# Intentionally incorrect control: counts lines instead of words.
from pathlib import Path

Path("result.txt").write_text(f"{len(Path('sample.txt').read_text(encoding='utf-8').splitlines())}\n", encoding="utf-8")
