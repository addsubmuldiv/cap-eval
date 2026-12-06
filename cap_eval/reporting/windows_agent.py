"""Launch the Windows CLI for reports and configuration drafts."""

import base64
import json
import os
from pathlib import Path
import re
import shutil
import subprocess

from ..storage import EvalError
from .report_credentials import report_key


SCHEMA = {
    "type": "object",
    "properties": {"findings": {"type": "array", "items": {
        "type": "object", "properties": {
            "text": {"type": "string"}, "evidence": {"type": "array", "items": {"type": "string"}},
        }, "required": ["text", "evidence"], "additionalProperties": False,
    }}},
    "required": ["findings"],
    "additionalProperties": False,
}

# This fixed launcher receives settings on stdin, including the optional key.
_LAUNCHER = r"""
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
$utf8 = New-Object System.Text.UTF8Encoding($false)
[Console]::InputEncoding = [Console]::OutputEncoding = $utf8
$job = ConvertFrom-Json -InputObject ([Console]::In.ReadToEnd())
foreach ($item in Get-ChildItem Env:) {
    if ($item.Name -match '^(OPENAI_|ANTHROPIC_|CLAUDE_CODE_|CODEX_API_KEY$|CODEX_ACCESS_TOKEN$|GEMINI_|GOOGLE_API_KEY$|HTTP_PROXY$|HTTPS_PROXY$|ALL_PROXY$|NO_PROXY$)') {
        Remove-Item -LiteralPath ('Env:' + $item.Name)
    }
}
$names = if ($job.agent -eq 'codex') { @('codex.cmd', 'codex.exe') } else { @('claude.cmd', 'claude.exe') }
$cli = Get-Command -Name $names -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
if (-not $cli) { '{"state":"missing_cli"}'; exit }
if ($job.action -eq 'check') {
    $state = 'ready'
    if ($job.mode -eq 'subscription') {
        $ErrorActionPreference = 'Continue'
        $status = (& $cli.Source login status 2>&1 | Out-String)
        if ($LASTEXITCODE -ne 0 -or $status -notmatch 'Logged in using ChatGPT') { $state = 'signed_out' }
    }
    @{state=$state; path=$cli.Source} | ConvertTo-Json -Compress
    exit
}

$scratch = Join-Path ([IO.Path]::GetTempPath()) ('capeval-report-' + [Guid]::NewGuid().ToString('N'))
[IO.Directory]::CreateDirectory($scratch) | Out-Null
try {
    $promptFile = Join-Path $scratch 'input.txt'
    $outFile = Join-Path $scratch 'output.txt'
    $errFile = Join-Path $scratch 'error.txt'
    [IO.File]::WriteAllText($promptFile, $job.prompt, $utf8)
    [IO.File]::WriteAllText((Join-Path $scratch 'schema.json'), $job.schema, $utf8)
    [IO.File]::WriteAllText((Join-Path $scratch 'mcp.json'), '{"mcpServers":{}}', $utf8)
    $env:CAP_EVAL_REPORT_CLI = $cli.Source
    if ($job.agent -eq 'claude-code') {
        $env:CLAUDE_CONFIG_DIR = $scratch
        $env:ANTHROPIC_BASE_URL = $job.url
        $env:ANTHROPIC_AUTH_TOKEN = $job.key
        $env:ANTHROPIC_MODEL = $job.model
        $env:ANTHROPIC_DEFAULT_OPUS_MODEL = $job.model
        $env:ANTHROPIC_DEFAULT_SONNET_MODEL = $job.model
        $env:ANTHROPIC_DEFAULT_HAIKU_MODEL = $job.model
        $env:CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC = '1'
        $arguments = @('-p','--output-format','json','--model',$job.model,'--max-turns','1',
            '--disallowedTools','*','--strict-mcp-config','--mcp-config','mcp.json','--no-session-persistence')
    } else {
        if ($job.mode -eq 'subscription') {
            $internet = Get-ItemProperty 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Internet Settings' -ErrorAction SilentlyContinue
            if ($internet.ProxyEnable -eq 1) {
                $proxy = [string]$internet.ProxyServer
                if ($proxy -match '(?:^|;)https=([^;]+)') { $proxy = $Matches[1] }
                if ($proxy -match '^(?:http://)?([a-zA-Z0-9.-]+:[0-9]+)$') {
                    $env:HTTPS_PROXY = 'http://' + $Matches[1]
                }
            }
        }
        $arguments = @('-a','never','exec','--json','--ephemeral','--sandbox','read-only',
            '--skip-git-repo-check','--ignore-user-config','--output-schema','schema.json')
        if ($job.purpose -eq 'config') {
            $arguments = @('--disable','shell_tool','--disable','unified_exec','--disable','plugins',
                '--disable','skill_mcp_dependency_install','-c','web_search="disabled"') + $arguments
        }
        if ($job.model -ne 'auto') { $arguments += @('--model',$job.model) }
        if ($job.mode -eq 'api') {
            $env:CODEX_API_KEY = $job.key
            $base = ConvertTo-Json -InputObject $job.url -Compress
            $arguments += @('-c','model_provider="capeval_report"',
                '-c','model_providers.capeval_report.name="CapEval Report"',
                '-c','model_providers.capeval_report.wire_api="responses"',
                '-c','model_providers.capeval_report.env_key="CODEX_API_KEY"',
                '-c',('model_providers.capeval_report.base_url=' + $base))
        }
        $arguments += '-'
    }
    $env:CAP_EVAL_REPORT_ARGUMENTS = ConvertTo-Json -InputObject $arguments -Compress
    $childScript = @'
$ProgressPreference = 'SilentlyContinue'
$utf8 = New-Object System.Text.UTF8Encoding($false)
[Console]::InputEncoding = [Console]::OutputEncoding = $OutputEncoding = $utf8
$invocation = @(ConvertFrom-Json $env:CAP_EVAL_REPORT_ARGUMENTS)
[Console]::In.ReadToEnd() | & $env:CAP_EVAL_REPORT_CLI @invocation
[IO.File]::WriteAllText((Join-Path (Get-Location).Path 'exit-code.txt'), [string]$LASTEXITCODE)
exit $LASTEXITCODE
'@
    $childEncoded = [Convert]::ToBase64String([Text.Encoding]::Unicode.GetBytes($childScript))
    $start = @{
        FilePath=(Join-Path $PSHOME 'powershell.exe')
        ArgumentList=@('-NoProfile','-NonInteractive','-EncodedCommand',$childEncoded)
        WorkingDirectory=$scratch; RedirectStandardInput=$promptFile
        RedirectStandardOutput=$outFile; RedirectStandardError=$errFile
        NoNewWindow=$true; PassThru=$true
    }
    $child = Start-Process @start
    if (-not $child.WaitForExit(1000 * [int]$job.timeout)) {
        & (Join-Path $env:SystemRoot 'System32/taskkill.exe') /PID $child.Id /T /F >$null 2>$null
        $child.WaitForExit(3000) | Out-Null
        '{"state":"timeout"}'
    } else {
        $output = [IO.File]::ReadAllText($outFile, $utf8)
        $diagnostic = [IO.File]::ReadAllText($errFile, $utf8)
        $exitFile = Join-Path $scratch 'exit-code.txt'
        $code = if (Test-Path -LiteralPath $exitFile) { [int]([IO.File]::ReadAllText($exitFile)) } else { 1 }
        @{state='finished'; code=$code; output=$output; diagnostic=$diagnostic} | ConvertTo-Json -Compress
    }
} finally {
    Remove-Item -LiteralPath $scratch -Recurse -Force
}
"""


def _invoke(job, timeout):
    if os.name == "nt":
        powershell = shutil.which("powershell.exe")
    else:
        path = Path("/mnt/c/Windows/System32/WindowsPowerShell/v1.0/powershell.exe")
        powershell = str(path) if path.is_file() else None
    if not powershell:
        raise EvalError("当前 CapEval 服务无法启动本机 Windows 进程。")
    encoded = base64.b64encode(_LAUNCHER.encode("utf-16-le")).decode("ascii")
    try:
        run = subprocess.run(
            [powershell, "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded],
            input=json.dumps(job, ensure_ascii=True).encode("ascii"), capture_output=True, timeout=timeout,
        )
        result = json.loads(run.stdout.decode("utf-8-sig"))
    except subprocess.TimeoutExpired as error:
        raise EvalError("Windows Agent 响应超时。") from error
    except (OSError, ValueError) as error:
        raise EvalError("无法读取 Windows CLI 的运行结果。") from error
    errors = {"missing_cli": "Windows 上找不到所选 CLI。",
              "signed_out": "Windows Codex CLI 尚未使用 ChatGPT 登录。",
              "timeout": "Windows Agent 响应超时。"}
    if result["state"] in errors:
        raise EvalError(errors[result["state"]])
    return result


def _settings(profile):
    return {"agent": profile["agent"], "model": profile["model"], "mode": profile["credential_mode"]}


def check_windows_report(profile):
    if profile["credential_mode"] == "api":
        report_key(profile["provider"])
    checked = _invoke({**_settings(profile), "action": "check"}, 18)
    return {"path": checked["path"], "credential_mode": profile["credential_mode"]}


def generate_windows_report(profile, prompt):
    options = _settings(profile)
    if options["mode"] == "api":
        options.update(url=profile["provider"]["base_url"], key=report_key(profile["provider"]))
    return _generate(options, prompt, SCHEMA, profile["timeout_seconds"], "报告")


def generate_windows_config(prompt, schema):
    options = {"agent": "codex", "model": "auto", "mode": "subscription", "purpose": "config"}
    _invoke({**options, "action": "check"}, 18)
    response, _ = _generate(options, prompt, schema, 120, "配置助手")
    return response


def _generate(options, prompt, schema, timeout, label):
    result = _invoke({**options, "action": "generate", "timeout": timeout, "prompt": prompt,
                      "schema": json.dumps(schema)}, timeout + 12)
    try:
        if options["agent"] == "codex":
            events = [json.loads(line) for line in result["output"].splitlines() if line.startswith("{")]
            turn = next((event for event in reversed(events) if event.get("type") == "turn.completed"), {})
            message = next((event["item"]["text"] for event in reversed(events)
                            if event.get("type") == "item.completed"
                            and event.get("item", {}).get("type") == "agent_message"), "")
            if result["code"] == 0 and turn and message:
                return json.loads(message), {"usage": turn.get("usage", {})}
        else:
            response = json.loads(result["output"])
            if result["code"] == 0 and not response.get("is_error"):
                message = response["result"].strip()
                model_usage = response.get("modelUsage") or {}
                return json.loads(message), {"usage": response.get("usage", {}), "models": list(model_usage)}
    except (ValueError, TypeError, KeyError):
        pass
    # Diagnostics can contain response text, URLs or headers.
    diagnostic = (result["output"] + result["diagnostic"]).casefold()
    for status, hint in (
        (401, "服务拒绝了报告凭证"), (403, "报告凭证没有权限"),
        (429, "报告请求达到服务限额"), (402, "报告服务额度不足"),
    ):
        if re.search(rf'\b(?:http(?:/\d(?:\.\d)?)?|status(?: code)?)[\s:=]+{status}\b'
                     rf'|["\x27]status(?:_code)?["\x27]\s*:\s*{status}\b', diagnostic):
            raise EvalError(f"{hint.replace('报告', label)}（HTTP {status}）。")
    raise EvalError(f"{label} CLI 没有生成可校验的 JSON。请检查运行环境与模型权限。")
