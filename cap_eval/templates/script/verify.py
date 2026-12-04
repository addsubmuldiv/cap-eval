"""示例确定性验收。替换为实际任务的测试逻辑；在候选工作目录中运行。"""

from pathlib import Path

result = Path("hello.txt")
# 0=通过；1=未达到预期；其他退出码=基础设施错误。
try:
    passed = result.is_file() and result.read_text(encoding="utf-8") == "Hello, CapEval!\n"
except UnicodeError:
    passed = False
except OSError:
    raise SystemExit(2)
raise SystemExit(0 if passed else 1)
