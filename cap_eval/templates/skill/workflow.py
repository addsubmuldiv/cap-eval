from pathlib import Path
import sys


mode = sys.argv[1] if len(sys.argv) > 1 else "words"
sample = Path("sample.txt").read_text(encoding="utf-8")
parts = sample.split() if mode == "words" else sample.splitlines()
Path("result.txt").write_text(f"{len(parts)}\n", encoding="utf-8")
