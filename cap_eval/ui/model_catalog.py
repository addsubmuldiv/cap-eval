"""Discover the models advertised by the local Codex CLI over stdio."""

from __future__ import annotations

import json
import os
from pathlib import Path
from queue import Empty, Queue
import shutil
import subprocess
import threading
import time

from ..execution.runner import stop_tree
from ..sandbox.windows_job import WindowsJob
from ..storage import EvalError


def codex_models(workspace: Path) -> list[dict[str, str]]:
    executable = shutil.which("codex")
    if not executable:
        raise EvalError("本机没有找到 Codex CLI。可以继续手动填写。")

    options = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {"start_new_session": True}
    job = None
    messages: Queue = Queue()
    deadline = time.monotonic() + 8
    try:
        with subprocess.Popen(
            [str(Path(executable).resolve()), "app-server", "--listen", "stdio://"],
            cwd=workspace, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True, encoding="utf-8", errors="replace", **options,
        ) as process:
            if os.name == "nt":
                try:
                    job = WindowsJob(int(process._handle))
                except (OSError, AttributeError):
                    pass

            def read_responses():
                try:
                    for line in process.stdout:
                        try:
                            message = json.loads(line)
                        except (ValueError, RecursionError):
                            continue
                        if isinstance(message, dict) and "id" in message and "method" not in message:
                            messages.put(message)
                finally:
                    messages.put(None)

            def send(method, params=None, request_id=None):
                message = {"method": method}
                if params is not None:
                    message["params"] = params
                if request_id is not None:
                    message["id"] = request_id
                process.stdin.write(json.dumps(message) + "\n")
                process.stdin.flush()

            def receive(request_id):
                while True:
                    message = messages.get(timeout=max(0, deadline - time.monotonic()))
                    if message is None:
                        raise EvalError("Codex 提前退出。请检查本机 CLI，或手动填写。")
                    if message.get("id") == request_id:
                        result = message.get("result")
                        if not isinstance(result, dict):
                            raise EvalError("Codex 没有返回模型列表。可以重试或手动填写。")
                        return result

            reader = threading.Thread(target=read_responses, daemon=True)
            reader.start()
            try:
                send("initialize", {"clientInfo": {"name": "capeval", "version": "1.0.0"}}, 1)
                receive(1)
                send("initialized")
                models = {}
                cursor = None
                seen_cursors = set()
                for request_id in range(2, 12):
                    send("model/list", {"cursor": cursor, "limit": 100, "includeHidden": False}, request_id)
                    page = receive(request_id)
                    items = page.get("data")
                    if not isinstance(items, list):
                        raise EvalError("Codex 返回的模型列表格式无法读取。可以手动填写。")
                    for model in items:
                        if not isinstance(model, dict) or model.get("hidden") or model.get("isAvailable") is False:
                            continue
                        identifier = model.get("model") or model.get("id")
                        if isinstance(identifier, str) and identifier.strip() and identifier != "auto":
                            label = model.get("displayName")
                            models.setdefault(identifier, {"id": identifier, "name": label if isinstance(label, str) else identifier})
                    cursor = page.get("nextCursor")
                    if not isinstance(cursor, str) or not cursor:
                        return list(models.values())
                    if cursor in seen_cursors:
                        break
                    seen_cursors.add(cursor)
                raise EvalError("Codex 返回的模型列表分页未完成。可以重试或手动填写。")
            finally:
                try:
                    process.stdin.close()
                    process.wait(timeout=1)
                except (OSError, subprocess.TimeoutExpired):
                    stop_tree(process, job)
                    if process.poll() is None:
                        process.kill()
                finally:
                    if job is not None:
                        job.close()
                    reader.join(timeout=1)
    except Empty as exc:
        raise EvalError("读取 Codex 模型列表超时。可以重试或手动填写。") from exc
    except OSError as exc:
        raise EvalError("无法启动本机 Codex CLI 读取模型列表。可以重试或手动填写。") from exc
