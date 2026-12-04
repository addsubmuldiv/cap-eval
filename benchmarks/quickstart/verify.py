from pathlib import Path

result = Path("hello.txt")
raise SystemExit(0 if result.is_file() and result.read_text(encoding="utf-8") == "Hello, CapEval!\n" else 1)
