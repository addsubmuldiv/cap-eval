"""示例机械门禁；通过才继续独立 Agent 验收。"""

from pathlib import Path

result = Path("hello.txt")
try:
    passed = result.is_file() and result.read_text(encoding="utf-8") == "Hello, CapEval!\n"
except UnicodeError:
    passed = False
except OSError:
    raise SystemExit(2)
raise SystemExit(0 if passed else 1)
