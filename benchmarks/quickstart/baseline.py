from pathlib import Path

# Deliberately incorrect control.
Path("hello.txt").write_text("Hello!\n", encoding="utf-8")
