import json
from pathlib import Path

import pytest
from cap_eval.cli import main
from cap_eval.sandbox import command_sandbox
from cap_eval.storage import read_json


def test_report_keys_are_bound_to_provider_origin(tmp_path, monkeypatch):
    from cap_eval.reporting.report_credentials import report_key, save_report_key
    from cap_eval.storage import EvalError

    monkeypatch.setenv("CAP_EVAL_SECRETS_DIR", str(tmp_path))
    monkeypatch.setenv("OPENAI_API_KEY", "evaluation-key")
    provider = {"credential_ref": "demo", "base_url": "https://api.minimax.io/anthropic"}
    save_report_key(provider, "report-only-key")
    assert report_key(provider) == "report-only-key"
    with pytest.raises(EvalError, match="报告 API Key"):
        report_key({**provider, "base_url": "https://api.minimax.cn/anthropic"})


def test_windows_agent_uses_archived_data_without_changing_standard_content(tmp_path, monkeypatch):
    from cap_eval.reporting import author, windows_agent
    from cap_eval.storage import EvalError

    facts = {"rows": [{"task": "one", "candidate": "raw", "repeat": 1, "verdict": "pass", "metrics": {"custom": 42},
                      "candidate_seconds": 1, "verifier_seconds": 1, "usage": {}, "record": "private-path"}]}
    monkeypatch.setattr(author, "author_material", lambda report: ("", [], facts))
    baseline = "# Summary\n\n| custom |\n| --- |\n| 42 |\n"

    def agent(profile, prompt):
        assert "private-path" not in prompt
        assert '"custom": 42' in prompt
        return {"findings": [{"text": "The candidate passed.", "evidence": ["T1"]}]}, {"usage": {"input_tokens": 200}}

    monkeypatch.setattr(windows_agent, "generate_windows_report", agent)
    profile = {"agent": "codex", "model": "auto"}
    out = author.write_windows_agent_report({}, tmp_path, profile, baseline)
    assert out.read_text(encoding="utf-8").endswith("| custom |\n| --- |\n| 42 |\n")
    assert read_json(tmp_path / "report-agent-status.json")["state"] == "done"
    monkeypatch.setattr(windows_agent, "generate_windows_report", lambda *_: (
        {"findings": [{"text": "The candidate passed.", "evidence": ["unknown"]}]}, {},
    ))
    with pytest.raises(EvalError, match="不存在"):
        author.write_windows_agent_report({}, tmp_path, {**profile, "model": "another-model"}, baseline)
    assert read_json(tmp_path / "report-agent-status.json")["state"] == "fallback"


def test_windows_report_profile_keeps_its_own_model_and_credentials(tmp_path, monkeypatch):
    import yaml
    from cap_eval.planning.profiles import resolve_project_config
    from cap_eval.planning.quickstart import preflight

    software = tmp_path / "profiles.yaml"
    monkeypatch.setenv("CAP_EVAL_CONFIG", str(software))
    software.write_text(yaml.safe_dump({
        "default_profile": "demo", "profiles": {"demo": {
            "runtime": "local", "harness": "codex", "model": "evaluation-model",
            "report_agent": {"runtime": "windows", "agent": "claude-code", "model": "report-model",
                             "credential_mode": "api", "provider": {
                                 "id": "deepseek", "protocol": "anthropic_messages",
                                 "base_url": "https://api.deepseek.com/anthropic", "credential_ref": "report-key",
                             }},
        }},
    }), encoding="utf-8")
    sample(tmp_path)
    authored = yaml.safe_load((tmp_path / "eval.yaml").read_text(encoding="utf-8"))
    config, name, collection = resolve_project_config(authored, tmp_path)
    plan = preflight(config, tmp_path, profile_name=name, task_collection=collection,
                     credentials=False).require_plan()
    assert plan.manifest["model"] == "evaluation-model"
    assert plan.report_agent["model"] == "report-model"
    assert plan.report_agent["provider"]["credential_ref"] == "report-key"


def sample(root):
    task = root / "tasks" / "one"
    task.mkdir(parents=True)
    (task / "prompt.md").write_text("deliver", encoding="utf-8")
    (task / "task.yaml").write_text("metrics: {hi: {label: End, format: .2f}}", encoding="utf-8")
    (root / "eval.yaml").write_text(
        "tasks: tasks\nworkflows: [{name: good, path: good.py}, {name: bad, path: bad.py}]\nverifier: verify.py\n"
        "metrics: {lo: {label: Start}, scored: higher}\n"
        "report_columns: [{label: Trend, pair: [lo, hi], format: .2f}]\n", encoding="utf-8",
    )
    (root / "good.py").write_text(
        "import os\nfrom pathlib import Path\n"
        "Path(os.environ['CAP_EVAL_DIAGNOSTICS_FILE']).write_text('{\"review_rejections\":2}')\n"
        "Path('answer').touch()\n", encoding="utf-8",
    )
    (root / "bad.py").write_text(
        "import os\nfrom pathlib import Path\n"
        "Path(os.environ['CAP_EVAL_DIAGNOSTICS_FILE']).write_text('{broken')\n"
        "print('Workflow internal check failed')\n", encoding="utf-8",
    )
    (root / "verify.py").write_text(
        "import os\nfrom pathlib import Path\n"
        "passed = Path(os.environ['CAP_EVAL_WORKSPACE'], 'answer').exists()\n"
        "if not passed: print('delivery was not written', file=__import__('sys').stderr)\n"
        """body = '{"verdict": "pass", "metrics": {"lo": 3, "hi": 2, "scored": 1e999}}' if passed else """
        """'{"verdict": "fail", "reason": "Missing delivery", "phase": "read_delivery", "metrics": {"lo": 3}}'\n"""
        "Path(os.environ['CAP_EVAL_VERDICT_FILE']).write_text(body)\n", encoding="utf-8",
    )
    return root / "eval.yaml"


def test_compact_overview_reads_final_delivery_and_keeps_valid_verdict(tmp_path):
    config = sample(tmp_path)
    run = tmp_path / "run"
    assert main(["run", str(config), "-o", str(run)]) == 0
    matrix = read_json(run / "report.json")["matrix"]
    assert len(matrix) == 1
    good, bad = (matrix[0]["results"][key] for key in ("good", "bad"))
    assert good["verdict"] == "pass" and good["failure"] is None
    assert good["metrics"] == {"lo": 3, "hi": 2}
    assert good["diagnostics"]["review_rejections"] == 2
    assert bad["verdict"] == "fail"
    assert bad["failure"]["phase"] == "read_delivery"
    assert "Missing delivery" in bad["failure"]["summary"]
    assert "Workflow internal check failed" not in bad["failure"]["summary"]
    layout = read_json(run / "report.json")["metric_layouts"]["one"]
    assert layout["report_columns"] == [{"label": "Trend", "pair": ["lo", "hi"], "format": ".2f"}]
    assert main(["report", str(run)]) == 0
    assert read_json(run / "report.json")["matrix"] == matrix


def test_compact_metric_collision_reports_both_declarations(tmp_path, capsys):
    config = sample(tmp_path)
    (tmp_path / "tasks" / "one" / "task.yaml").write_text("metrics: {scored: higher}", encoding="utf-8")
    assert main(["check", str(config), "--json"]) == 1
    issues = json.loads(capsys.readouterr().out)["issues"]
    assert any(all(part in issue["message"] for part in ("scored", "eval.yaml", "task.yaml")) for issue in issues)


@pytest.mark.parametrize(("metric_declarations", "label"), [
    ("first: {label: Score}, second: {label: ' Score '}", "Score"),
    ("first: {label: Trend}", "Trend"),
    ("first: {label: '结果'}", "结果"),
    ("first: {label: '失败原因'}", "失败原因"),
])
def test_preflight_rejects_duplicate_report_headers(tmp_path, capsys, metric_declarations, label):
    config = sample(tmp_path)
    task = tmp_path / "tasks" / "one" / "task.yaml"
    task.write_text(f"metrics: {{hi: {{format: .2f}}, {metric_declarations}}}", encoding="utf-8")
    assert main(["check", str(config), "--json"]) == 1
    issues = json.loads(capsys.readouterr().out)["issues"]
    assert any("duplicate report column" in issue["message"] and label in issue["message"] for issue in issues)


def test_preflight_rejects_same_header_for_different_metrics_across_tasks(tmp_path, capsys):
    config = sample(tmp_path)
    for name in ("one", "two"):
        task = tmp_path / "tasks" / name
        task.mkdir(exist_ok=True)
        (task / "prompt.md").write_text("deliver", encoding="utf-8")
        (task / "task.yaml").write_text(f"metrics: {{hi: {{}}, {name}_score: {{label: Score}}}}", encoding="utf-8")
    assert main(["check", str(config), "--json"]) == 1
    issues = json.loads(capsys.readouterr().out)["issues"]
    assert any(all(text in issue["message"] for text in ("duplicate report column", "one", "two", "Score"))
               for issue in issues)

    for name in ("one", "two"):
        task = tmp_path / "tasks" / name / "task.yaml"
        task.write_text("metrics: {hi: {}, shared_score: {label: Score}}", encoding="utf-8")
    assert main(["check", str(config), "--json"]) == 0


def test_regenerated_markdown_uses_next_filename(tmp_path, capsys):
    config = sample(tmp_path)
    run = tmp_path / "run"
    assert main(["run", str(config), "-o", str(run)]) == 0
    assert Path(capsys.readouterr().out.strip()) == run / "report-latest.md"
    original = run / "report.md"
    original.write_text("# Earlier report\n", encoding="utf-8")

    assert main(["report", str(run)]) == 0
    assert Path(capsys.readouterr().out.strip()) == run / "report-latest.md"
    assert (run / "report-2.md").is_file()
    assert original.read_text(encoding="utf-8") == "# Earlier report\n"

    assert main(["report", str(run), "--offline"]) == 0
    assert Path(capsys.readouterr().out.strip()) == run / "report.json"
    assert not (run / "report-3.md").exists()


def test_windows_report_creates_one_archive_cache_hits_reuse_it_and_standard_skips_agent(tmp_path, monkeypatch, capsys):
    from cap_eval.reporting import windows_agent
    from cap_eval.storage import write_json

    config = sample(tmp_path)
    run = tmp_path / "run"
    assert main(["run", str(config), "-o", str(run)]) == 0
    write_json(run / "report-agent.json", {"runtime": "windows", "agent": "codex", "model": "auto"})
    calls = []

    def generate(profile, prompt):
        calls.append(prompt)
        return {"findings": [{"text": "The candidate passed.", "evidence": ["T1"]}]}, {}

    monkeypatch.setattr(windows_agent, "generate_windows_report", generate)
    assert main(["report", str(run)]) == 0
    assert main(["report", str(run)]) == 0
    assert len(calls) == 1
    assert (run / "report-2.md").is_file()
    assert not (run / "report-3.md").exists()
    assert "AI 报告摘要" in (run / "report-latest.md").read_text(encoding="utf-8")
    latest = (run / "report-latest.md").read_bytes()
    status = read_json(run / "report-agent-status.json")
    capsys.readouterr()
    assert main(["report", str(run), "--standard"]) == 0
    assert len(calls) == 1
    assert read_json(run / "report-agent-status.json") == status
    assert (run / "report-3.md").read_bytes() == (run / "report-standard.md").read_bytes()
    assert (run / "report-latest.md").read_bytes() == latest
    assert capsys.readouterr().out.strip() == str(run / "report-standard.md")


def test_numeric_format_rejects_large_precision(tmp_path, capsys):
    config = sample(tmp_path)
    task = tmp_path / "tasks" / "one" / "task.yaml"
    task.write_text("metrics: {hi: {format: .100000000f}}", encoding="utf-8")
    assert main(["check", str(config), "--json"]) == 1
    issues = json.loads(capsys.readouterr().out)["issues"]
    assert any("hi" in issue["message"] and "format" in issue["message"] for issue in issues)


def test_analysis_reaches_same_row_without_rerunning_or_reading_internal_logs(tmp_path, monkeypatch):
    config = sample(tmp_path)
    run = tmp_path / "run"
    assert main(["run", str(config), "-o", str(run)]) == 0
    calls = []

    def analyze(argv, files, context, phase, timeout, **options):
        calls.append(context.prompt.read_text(encoding="utf-8"))
        assert "delivery was not written" in calls[-1]
        assert "Workflow internal check failed" not in calls[-1]
        response = {"status": "explained", "summary": "No delivery from candidate",
                    "evidence": [{"file": "verifier.stderr.log", "line_start": 1, "line_end": 1}]}
        events = [dict(type="turn.completed")]
        events.insert(0, {"type": "item.completed", "item": {"type": "agent_message", "text": json.dumps(response)}})
        (context.attempt_dir / "reviewer.stdout.log").write_text(
            "\n".join(json.dumps(event) for event in events), encoding="utf-8",
        )
        return {"status": "exited", "returncode": 0, "duration_seconds": 1.0}

    monkeypatch.setattr(command_sandbox, "run_docker_phase", analyze)
    args = ["analyze-failures", str(run), "--image", "sha256:" + "a" * 64, "--model", "test"]
    assert main(args) == 0
    assert main(args) == 0
    assert len(calls) == 1
    assert main(["report", str(run)]) == 0
    bad = read_json(run / "report.json")["matrix"][0]["results"]["bad"]
    assert bad["verdict"] == "fail" and bad["failure"]["analysis"]["summary"] == "No delivery from candidate"
    assert bad["usage"]["coverage"] == "unknown"
    path, = run.glob("trials/one/bad/*/*/verifier.stderr.log")
    path.write_text("Changed terminal log\n", encoding="utf-8")
    assert main(["report", str(run)]) == 0
    bad = read_json(run / "report.json")["matrix"][0]["results"]["bad"]
    assert "analysis" not in bad["failure"]


def test_configured_agent_authors_markdown_from_template_and_report_data(tmp_path, monkeypatch, capsys):
    from cap_eval.planning import quickstart
    from cap_eval.planning.profiles import config_path
    from cap_eval.reporting import report

    monkeypatch.setattr(quickstart, "probe_report_agent", lambda *args: None, raising=False)
    config = sample(tmp_path)
    profiles = config_path()
    profiles.parent.mkdir(parents=True, exist_ok=True)
    profiles.write_text("default_profile: test\nprofiles:\n  test: {model: test}\n", encoding="utf-8")
    config.write_text(config.read_text(encoding="utf-8") + (
        "report_agent:\n  agent: codex\n  image: sha256:" + "a" * 64 + "\n"
    ), encoding="utf-8")
    run = tmp_path / "run"
    assert main(["run", str(config), "-o", str(run), "--prepare-only"]) == 0
    assert Path(capsys.readouterr().out.strip()) == run / "report.json"
    (run / "report.md").write_text("# Earlier Markdown\n", encoding="utf-8")
    (run / "report-renderer.py").write_text("# Earlier script\n", encoding="utf-8")
    prompts = []
    drafts = []
    content = (
        "# Agent 评测报告\n\n## 候选结果\n\n## 逐试验指标一览\n\n"
        "| 任务 | 轮次 | 候选 | 结果 | 交付耗时(s) | 验收耗时(s) | 输入 token | 输出 token | 缓存命中率 | 折算金额 | 验证打回 | Trend | scored | 失败原因 |\n"
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |\n"
        "| one | 1 | good | pass | — | — | — | — | — | — | 2 | 3.00 → 2.00 | — | — |\n"
        "| one | 1 | bad | fail | — | — | — | — | — | — | — | 3.00 → — | — | Missing delivery |\n"
        "\n## 失败与异常详情\n\n## 对比结论\n"
    )

    def docker(argv, files, context, phase, timeout, **options):
        prompt = context.prompt.read_text(encoding="utf-8")
        prompts.append(prompt)
        assert next(line for line in content.splitlines() if line.startswith("| 任务")) in prompt
        assert '"hi": 2' not in prompt
        assert "Missing delivery" not in prompt
        assert "Workflow internal check failed" not in prompt
        if len(prompts) > 1:
            assert "列名或列顺序" in prompt
        item = {"type": "agent_message", "text": "print('sample script')"}
        (context.attempt_dir / "reviewer.stdout.log").write_text(
            json.dumps({"type": "item.completed", "item": item}) + '\n{"type":"turn.completed"}\n',
            encoding="utf-8",
        )
        return {"status": "exited", "returncode": 0, "duration_seconds": 1.0}

    from cap_eval.reporting import author as report_author

    def run_script(source, template, facts, profile, host):
        assert source.strip() == "print('sample script')"
        assert facts['rows'][0]['metrics']['lo'] == 3
        assert any('Missing delivery' in row['failure']['summary'] for row in facts['rows'] if row['failure'])
        draft = content
        for row in facts["rows"]:
            candidate, verdict = row["candidate"], row["verdict"]
            values = [f"{row[key]:.3f}" for key in ("candidate_seconds", "verifier_seconds")]
            start = f"| one | 1 | {candidate} | {verdict} |"
            draft = draft.replace(f"{start} — | — |", f"{start} {values[0]} | {values[1]} |")
        draft = draft.replace("| good | pass |", "| good | **pass** |")
        if len(prompts) == 1:
            draft = draft.replace("| Trend |", "| Wrong column |", 1)
        drafts.append(draft)
        return draft, {"duration_seconds": 0}

    monkeypatch.setattr(report_author, "run_report_script", run_script, raising=False)

    monkeypatch.setattr(command_sandbox, "run_docker_phase", docker)
    assert main(["run", str(config), "-o", str(run)]) == 0
    assert Path(capsys.readouterr().out.strip()) == run / "report-latest.md"
    assert (run / "report-2.md").read_text(encoding="utf-8") == drafts[-1]
    assert read_json(run / "report-agent-status.json") == {"state": "done", "markdown": "report-2.md"}
    standard = (run / "report-standard.md").read_text(encoding="utf-8")
    assert standard == report.markdown(read_json(run / "report.json"), run)
    assert standard != drafts[-1]
    assert (run / "report-renderer-2.py").read_text(encoding="utf-8") == "print('sample script')\n"
    assert (run / "report.md").read_text(encoding="utf-8") == "# Earlier Markdown\n"
    assert (run / "report-renderer.py").read_text(encoding="utf-8") == "# Earlier script\n"
    assert main(["report", str(run)]) == 0
    assert Path(capsys.readouterr().out.strip()) == run / "report-latest.md"
    assert not (run / "report-3.md").exists()
    assert len(prompts) == 2
    author = read_json(run / "report-author.json")
    assert author["profile"]["model"] == "test"
    assert len(author["attempts"]) == 2
    assert read_json(run / "report.json")["matrix"][0]["results"]["good"]["verdict"] == "pass"


def test_report_author_accepts_data_and_markdown_over_384_kib(tmp_path, monkeypatch):
    from cap_eval.reporting import author
    from cap_eval.reporting.report import trial_overview_markdown

    matrix = [{"task_id": "one", "repeat": i, "results": {"candidate": {
        "verdict": "fail", "failure": {"summary": "Unmet requirement. " * 90},
    }}} for i in range(1, 251)]
    report = {"task_count": 1, "repeats": len(matrix), "model": "test",
              "matrix": matrix, "candidates": [], "comparisons": []}
    content = "# Report\n\n## 候选结果\n" + "\n".join(trial_overview_markdown(report))
    content += "\n\n## 失败与异常详情\n"
    assert len(content.encode("utf-8")) > 384 * 1024
    monkeypatch.setattr(author, "agent_message", lambda *args: ("print('renderer')\n", {}))

    def docker(argv, files, context, phase, timeout, **options):
        assert (context.workspace / "report.json").stat().st_size > 384 * 1024
        (context.attempt_dir / "verifier.stdout.log").write_text(content, encoding="utf-8")
        return {"status": "exited", "returncode": 0}

    monkeypatch.setattr(command_sandbox, "run_docker_phase", docker)
    profile = {"image": "sha256:" + "a" * 64, "timeout": 30}
    assert author.write_agent_report(report, tmp_path, profile).read_text(encoding="utf-8") == content


def test_failure_analysis_preserves_tail_and_line_numbers_for_large_logs(tmp_path):
    from cap_eval.execution.failure_analysis import MAX_LOG_BYTES, excerpts

    log = tmp_path / "verifier.stderr.log"
    log.write_bytes((b"noise" * 100 + b"\r\n") * 2500 + b"final error\r\n")
    assert log.stat().st_size > MAX_LOG_BYTES
    lines = excerpts(tmp_path, {})["verifier.stderr.log"]
    assert len(lines) == 48 and lines[2501] == "final error"


def test_bad_archived_diagnostics_do_not_break_report(tmp_path):
    config = sample(tmp_path)
    run = tmp_path / "run"
    assert main(["run", str(config), "-o", str(run)]) == 0
    path, = run.glob("trials/one/good/*/*/record.json")
    record = read_json(path)
    record["execution"]["diagnostics"] = {"review_rejections": "2", "first_pass": False}
    path.write_text(json.dumps(record, ensure_ascii=False), encoding="utf-8")
    assert main(["report", str(run)]) == 0
    row = read_json(run / "report.json")["matrix"][0]["results"]["good"]
    assert row["diagnostics"] == {"first_pass": False}


def test_report_agent_stops_after_three_invalid_drafts_and_writes_standard_report(tmp_path, monkeypatch):
    from cap_eval.reporting import author

    config = sample(tmp_path)
    run = tmp_path / "run"
    assert main(["run", str(config), "-o", str(run)]) == 0
    out = tmp_path / "draft"
    out.mkdir()
    (out / "report.md").write_text("# Earlier report\n", encoding="utf-8")
    prompts = []

    def invalid_draft(prompt, profile, host):
        prompts.append(prompt)
        return "print('incomplete')\n", {"duration_seconds": 0}

    monkeypatch.setattr(author, "agent_message", invalid_draft)
    monkeypatch.setattr(author, "run_report_script", lambda *args: ("# Bad report\n", {}), raising=False)
    assert main(["report", str(run), "-o", str(out), "--agent", "codex", "--image",
                 "sha256:" + "a" * 64, "--model", "test"]) == 0
    assert len(prompts) == 3
    assert read_json(out / "report.json")["matrix"][0]["results"]["good"]["verdict"] == "pass"
    assert (out / "report.md").read_text(encoding="utf-8") == "# Earlier report\n"
    latest = (out / "report-latest.md").read_text(encoding="utf-8")
    assert (out / "report-2.md").read_text(encoding="utf-8") == latest
    assert "| Trend |" in latest and "3.00 → 2.00" in latest
    assert len(read_json(out / "report-author-error.json")["attempts"]) == 3
    assert read_json(out / "report-agent-status.json")["state"] == "fallback"
    assert (out / "report-standard.md").read_text(encoding="utf-8") == latest


def test_unconfigured_resume_discards_the_previous_report_agent(tmp_path, monkeypatch):
    from cap_eval.reporting import author

    config = sample(tmp_path)
    run = tmp_path / "run"
    assert main(["run", str(config), "-o", str(run)]) == 0
    profile = run / "report-agent.json"
    profile.write_text(json.dumps({"agent": "codex", "image": "sha256:" + "a" * 64, "model": "test"}))

    def unexpected(*args):
        pytest.fail("Removing report_agent from eval.yaml must disable the old profile")

    monkeypatch.setattr(author, "write_agent_report", unexpected)
    assert main(["run", str(config), "-o", str(run)]) == 0
    assert not profile.exists()


def test_failure_log_can_be_read_from_a_relative_attempt_path(tmp_path, monkeypatch):
    from pathlib import Path
    from cap_eval.execution.failure_analysis import excerpts

    target = tmp_path / "attempt"
    target.mkdir()
    (target / "verifier.stderr.log").write_text("missing delivery\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    assert excerpts(Path("attempt"), {})["verifier.stderr.log"] == {1: "missing delivery"}


def test_author_facts_distinguish_partial_estimate_from_platform_reported_payment():
    from cap_eval.reporting.author import usage_facts

    reported = [{"unit": "USD", "amount": "4.20"}]
    row = {
        "usage": {"coverage": "partial", "by_model": {"m": {"input_tokens": 12, "output_tokens": 2}}},
        "pricing": {"estimated": {"coverage": "partial", "observed": {"USD": "0.42"}, "total": None},
                    "reported": reported},
    }
    facts = usage_facts(row)
    assert facts["estimated_observed"] == {"USD": "0.42"}
    assert facts["estimated_total"] is None
    assert facts["reported"] == reported


def test_agent_markdown_keeps_more_than_five_custom_columns():
    from cap_eval.reporting.author import author_material, validate_draft

    report = {
        "task_count": 1, "repeats": 1, "model": "test", "candidates": [], "comparisons": [],
        "metric_layouts": {"demo": {
            "report_columns": [{"label": "Trend", "pair": ["start", "end"], "format": ".2f"}],
            "metric_order": ["start", "end", "accuracy", "loss", "speedup", "errors", "samples"],
            "metric_display": {"accuracy": {"format": ".1f", "unit": "%"}},
        }},
        "matrix": [{"task_id": "demo", "repeat": 1, "results": {"example": {
            "verdict": "pass",
            "metrics": {"start": 2, "end": 1.5, "accuracy": 95, "loss": 0.4, "speedup": 1.5, "errors": 0},
        }}}],
    }
    template, headers, facts = author_material(report)
    assert headers[10:] == ["Trend", "accuracy", "loss", "speedup", "errors", "samples"]
    row = "| demo | 1 | example | pass | — | — | — | — | — | — | 2.00 → 1.50 | 95.0% | 0.4 | 1.5 | 0 | — |\n"
    validate_draft(template + row, template, headers, facts)


def test_validator_rejects_wrong_money_and_accepts_ordinary_markdown_escaping():
    from cap_eval.reporting.author import validate_draft
    from cap_eval.storage import EvalError

    headers = ["任务", "轮次", "候选", "结果", "折算金额"]
    template = "# Report\n## 逐试验指标一览\n| 任务 | 轮次 | 候选 | 结果 | 折算金额 |\n| --- | --- | --- | --- | --- |\n"
    facts = {"rows": [{"task": "demo_task", "repeat": 1, "candidate": "raw", "verdict": "pass", "failure": None,
                       "usage": {"estimated_total": {"USD": "4.20"}, "pricing_coverage": "complete"}}],
             "metric_layout": {}}
    cells = r"| demo\_task | 1 | raw | **pass** | USD 4.20 |"
    validate_draft(template + cells, template, headers, facts)
    with pytest.raises(EvalError):
        validate_draft(template + cells.replace("4.20", "0.42"), template, headers, facts)


def test_preflight_reports_an_unavailable_report_agent_image(tmp_path, monkeypatch, capsys):
    from cap_eval.planning import quickstart
    from cap_eval.storage import EvalError

    config = sample(tmp_path)
    config.write_text(config.read_text(encoding="utf-8") + (
        "report_agent:\n  image: sha256:" + "0" * 64 + "\n"
    ), encoding="utf-8")

    def missing(*args):
        raise EvalError("image unavailable")

    monkeypatch.setattr(quickstart.sys, "platform", "linux")
    monkeypatch.setattr(quickstart, "relay_ready", lambda *args: True)
    monkeypatch.setattr(quickstart, "inspect_image", missing)
    assert main(["check", str(config), "--json"]) == 1
    issues = json.loads(capsys.readouterr().out)["issues"]
    assert any(issue["field"] == "report_agent.image" and "unavailable" in issue["message"] for issue in issues)


def test_report_script_only_receives_data_in_an_offline_phase(monkeypatch):
    import subprocess
    import sys
    from cap_eval.reporting.author import run_report_script

    def docker(argv, files, context, phase, timeout, **options):
        assert phase == "verifier"
        assert options["sandbox"]["network"] == "none" and "meter" not in options
        assert len(files) == 2
        facts = context.workspace / "report.json"
        template = context.workspace / "template.md"
        assert context.prompt == template
        # Execute a test-authored script. The actual isolation boundary is Docker.
        command = [sys.executable, "-I", "-S", files[1]["path"], str(facts), str(template)]
        result = subprocess.run(command, capture_output=True, check=True, timeout=5)
        (context.attempt_dir / "verifier.stdout.log").write_bytes(result.stdout)
        return {"status": "exited", "returncode": 0}

    monkeypatch.setattr(command_sandbox, "run_docker_phase", docker)
    content, receipt = run_report_script(
        "import json, sys\nwith open(sys.argv[1]) as source:\n    print(json.load(source)['amount'])\n",
        "example", {"amount": 4.2}, {"image": "sha256:" + "a" * 64, "timeout": 10}, None,
    )
    assert content == "4.2\n" and receipt["status"] == "exited"
