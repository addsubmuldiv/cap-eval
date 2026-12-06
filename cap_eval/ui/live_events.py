"""Turn raw runtime events into short, evidence-based progress messages."""

import json
import re
import shlex

from ..accounting.metering import journal_rows


def event_object(line):
    try:
        data = json.loads(line)
    except (ValueError, RecursionError):
        return {}
    return data if isinstance(data, dict) else {}


def file_label(value):
    if not isinstance(value, str):
        return ""
    path = value.replace("\\", "/").split("::", 1)[0].removeprefix("./")
    for root in ("/workspace/", "/work/"):
        if path.startswith(root):
            path = path[len(root):]
            break
    if (not re.fullmatch(r"[\w.-]+(?:/[\w.-]+)*\.[\w-]{1,12}", path)
            or any(part in (".", "..") for part in path.split("/"))
            or re.search(r"(?i)(?:^|/)(?:\.env|secrets?|credentials|sk-)", path)):
        return ""
    return "/".join(path.split("/")[-3:])[:150]


def command_activity(command):
    if not isinstance(command, str) or len(command) > 8000:
        return "command", []
    try:
        argv = shlex.split(command)
        if len(argv) == 3 and argv[0].rsplit("/", 1)[-1] in ("bash", "sh", "zsh") and argv[1] in ("-c", "-lc"):
            command = argv[2]
        lexer = shlex.shlex(command, posix=True, punctuation_chars=";&|")
        lexer.whitespace_split = True
        tokens = list(lexer)
    except (TypeError, ValueError):
        return "command", []
    segments = [[]]
    for token in tokens:
        if re.fullmatch(r"[;&|]+", token):
            segments.append([])
        else:
            segments[-1].append(token)
    selected = "command"
    paths = []
    for segment in segments:
        if not segment:
            continue
        tool, *args = segment
        tool = tool.rsplit("/", 1)[-1].lower()
        if (tool in ("pytest", "cargo", "npm", "go") and (tool == "pytest" or args[:1] == ["test"])
                or tool.startswith("python") and args[:2] in (["-m", "pytest"], ["-m", "unittest"])):
            return "test", [path for arg in args if (path := file_label(arg))]
        if tool == "git" and args[:1] in (["diff"], ["status"]):
            selected = "diff"
        if tool in ("cat", "sed", "head", "tail", "get-content", "rg", "grep", "find", "ls"):
            selected = "read"
            paths.extend(path for arg in args if (path := file_label(arg)))
    return selected, paths


def with_paths(message, paths):
    paths = list(dict.fromkeys(path for path in paths if path))
    if not paths:
        return message
    more = f" 等 {len(paths)} 个文件" if len(paths) > 3 else ""
    return f"{message} · {'、'.join(paths[:3])}{more}"


def command_event(event_type, item):
    kind, paths = command_activity(item.get("command"))
    if event_type == "item.started":
        messages = {"test": "正在运行测试", "read": "正在查阅文件", "diff": "正在检查代码差异"}
        return with_paths(messages.get(kind, "Codex 正在执行命令"), paths)

    if event_type != "item.completed":
        return ""
    exit_code = item.get("exit_code")
    if kind == "test" and type(exit_code) is int:
        result = "测试命令通过" if exit_code == 0 else f"测试未通过（退出码 {exit_code}）"
        output = item.get("aggregated_output")
        if isinstance(output, str):
            summary = re.findall(r"\b([0-9]{1,6}) (passed|failed|skipped|errors?)\b", output[-3000:])
            labels = {"passed": "通过", "failed": "失败", "skipped": "跳过", "error": "错误", "errors": "错误"}
            if summary:
                result += "（" + "，".join(f"{number} {labels[kind]}" for number, kind in dict.fromkeys(summary)) + "）"
        return with_paths(result, paths)
    if type(exit_code) is int and exit_code != 0 and (kind != "read" or exit_code != 1):
        return with_paths(f"命令异常退出（退出码 {exit_code}）", paths)
    return ""


def display_live_line(line):
    if not line.startswith("{"):
        stage = re.fullmatch(r"\[MindSpeed\] (develop|review): (.*)", line)
        if stage:
            name = "开发" if stage[1] == "develop" else "审查"
            detail = stage[2]
            if detail.startswith("starting Codex"):
                return f"Workflow 已进入{name}阶段"
            if detail.startswith("completed REWORK"):
                return "Workflow 审查要求返工"
            if detail.startswith("completed APPROVE"):
                return "Workflow 内部审查通过"
            if detail.startswith("completed"):
                return f"Workflow {name}阶段已完成"
        return line[:1000]
    event = event_object(line)
    event_type = event.get("type")
    messages = {"thread.started": "Codex 会话已启动", "turn.completed": "Codex 本轮已完成",
                "turn.failed": "Codex 本轮失败", "error": "Codex 返回错误，详情见原始日志"}
    if isinstance(event_type, str) and event_type in messages:
        return messages[event_type]
    item = event.get("item")
    if not isinstance(item, dict):
        return ""
    if item.get("type") == "command_execution":
        return command_event(event_type, item)
    if event_type == "item.completed" and item.get("type") == "file_change":
        changes = item.get("changes")
        paths = [file_label(change.get("path")) for change in changes if isinstance(change, dict)] if isinstance(changes, list) else []
        return with_paths("已更新文件", paths)
    return ""


def summarize_model_requests(lines):
    last_success = ""
    issues = []
    records = {}
    for line in lines:
        for record in journal_rows(event_object(line)):
            request = record.get("request")
            if type(request) is not int or request <= 0 or record.get("event") == "begin":
                continue
            records.pop(request, None)
            records[request] = record
    for record in records.values():
        request, status = record.get("request"), record.get("http_status")
        if type(status) is int and 200 <= status < 300 and record.get("complete") is True:
            model = record.get("model")
            model = f" · {model}" if isinstance(model, str) and re.fullmatch(r"[\w./:@+-]{1,120}", model, re.ASCII) else ""
            last_success = f"模型连接正常{model} · 最近成功响应 #{request}"
            continue
        if type(status) is int and 100 <= status <= 599:
            hint = {401: "凭证无效", 403: "服务拒绝请求", 429: "服务限流"}.get(
                status, "响应记录不完整" if 200 <= status < 300 else "模型响应异常")
            issues.append(f"模型请求 #{request} · {hint}（HTTP {status}）")
        else:
            issues.append(f"模型请求 #{request} · 未收到 HTTP 状态")
    return ([last_success] if last_success else []) + issues[-3:]
