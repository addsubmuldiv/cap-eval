"""Store report credentials independently of evaluation credentials."""

import os
from pathlib import Path

from ..planning.report_metrics import report_provider_origin
from ..storage import EvalError, json_digest, write_text


def credential_path(provider):
    root = Path(os.environ.get("CAP_EVAL_SECRETS_DIR") or Path.home() / ".cap-eval" / "secrets")
    scope = json_digest([provider["credential_ref"], report_provider_origin(provider["base_url"])])
    return root / "report-agents" / scope


def save_report_key(provider, key):
    if not isinstance(key, str):
        raise EvalError("请输入报告服务 API Key。")
    key = key.strip()
    if not 0 < len(key) <= 512 or any(not "!" <= char <= "~" for char in key):
        raise EvalError("请输入有效格式的报告服务 API Key。")
    path = credential_path(provider)
    path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    write_text(path, key)


def report_key(provider):
    try:
        key = credential_path(provider).read_text(encoding="utf-8").strip()
    except (OSError, ValueError):
        key = ""
    if not key:
        raise EvalError("请在「管理 Profile」里保存这个服务的报告 API Key。")
    return key
