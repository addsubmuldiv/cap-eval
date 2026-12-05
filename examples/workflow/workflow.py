from pathlib import Path
import sys


sample = Path("sample.txt").read_text(encoding="utf-8")
items = sample.split() if sys.argv[1] == "words" else sample.splitlines()
Path("result.txt").write_text(f"{len(items)}\n", encoding="utf-8")
