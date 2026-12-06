import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from cap_eval.cli import main
from cap_eval.storage import EvalError, run_lock


def write(path, text):
    path.write_text(text, encoding="utf-8")


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


@pytest.fixture
def fixture(tmp_path):
    workspace = tmp_path / "start"
    workspace.mkdir()
    write(workspace / "seed.txt", "pristine")
    write(tmp_path / "prompt.txt", "make result.txt")
    write(tmp_path / "candidate.py", '''
import json, os, pathlib, sys, time
workspace = pathlib.Path(os.environ['CAP_EVAL_WORKSPACE'])
attempt = pathlib.Path(os.environ['CAP_EVAL_ATTEMPT_DIR'])
assert workspace == pathlib.Path.cwd()
assert (workspace / 'seed.txt').read_text() == 'pristine'
assert pathlib.Path(os.environ['CAP_EVAL_PROMPT_FILE']).read_text() == 'make result.txt'
(workspace / 'seed.txt').write_text('changed')
candidate = os.environ['CAP_EVAL_CANDIDATE_ID']
usage = {'coverage': 'complete', 'source': 'test', 'by_model': {
    'model': {'input_tokens': 2 if candidate == 'next' else 8, 'output_tokens': 2}}}
pathlib.Path(os.environ['CAP_EVAL_USAGE_FILE']).write_text(json.dumps(usage))
if candidate == 'retry' and attempt.name == 'attempt-0001':
    (workspace / 'test-environment-error').touch()
    sys.exit(70)
if candidate != 'old':
    (workspace / 'result.txt').write_text('usable')
pathlib.Path(os.environ['CAP_EVAL_VERDICT_FILE']).write_text('{"verdict":"pass"}')
if candidate == 'nonzero':
    sys.exit(70)
if candidate == 'slow':
    time.sleep(5)
''')
    write(tmp_path / "verify.py", '''
import json, os, pathlib
path = pathlib.Path('result.txt')
verdict = 'pass' if path.is_file() and path.read_text() == 'usable' else 'fail'
if pathlib.Path('test-environment-error').exists():
    verdict = 'infra_error'
pathlib.Path(os.environ['CAP_EVAL_VERDICT_FILE']).write_text(json.dumps({'verdict': verdict}))
''')
    return tmp_path


def configure(root, candidates, *, verifier=True, retries=0, timeout=5):
    config = root / "eval.yaml"
    lines = [
        "schema_version: 1", "model: model", f"timeout_seconds: {timeout}",
        "verifier_timeout_seconds: 5", "repeats: 1", f"infra_retries: {retries}", "candidates:",
    ]
    for candidate in candidates:
        lines += [
            f"  - id: {candidate}", "    artifact_ref: pinned-v1",
            '    entry: ["{python}", "{root}/candidate.py"]',
        ]
    lines += ["tasks:", "  - id: file", "    prompt: prompt.txt", "    workspace: start"]
    command = '["{python}", "{root}/verify.py"]' if verifier else "null"
    lines += [f"    verifier: {command}"]
    write(config, "\n".join(lines))
    return config


def record_dir(output, candidate, attempt=1):
    return output / "trials" / "file" / candidate / "1" / f"attempt-{attempt:04}"


@pytest.mark.parametrize("source,provenance", [
    ("custom_gateway", "native_cli"), ("custom-meter", "host_relay"), ("unverified_gateway", None),
])
def test_adapter_usage_survives_post_dispatch_failure(tmp_path, monkeypatch, source, provenance):
    from types import SimpleNamespace
    from cap_eval.adapters import adapter_contract
    from cap_eval.execution import runner

    receipt = {"coverage": "complete", "source": source, "requests": 1,
               "by_model": {"model": {"input_tokens": 100, "output_tokens": 8}}}
    if provenance is not None:
        receipt["provenance"] = provenance
    script = tmp_path / "controller.py"
    write(script, "import os, pathlib, sys\npathlib.Path(os.environ['CAP_EVAL_USAGE_FILE']).write_text("
          + repr(json.dumps(receipt)) + ")\nsys.exit(70)\n")
    monkeypatch.setattr(adapter_contract, "trusted_adapter_argv", lambda name, argv: argv)
    monkeypatch.setattr(runner, "local_metering", lambda *a, **k: pytest.fail("controller owns the model channel"))
    context = runner.ExecutionContext(tmp_path, tmp_path, tmp_path, tmp_path / "prompt", "model",
                                      SimpleNamespace(task_id="task", candidate_id="test", repeat=1))
    candidate = {"entry": ["{python}", str(script)], "entry_files": [], "usage": {"metering": "openai-relay"}}
    record = runner.command_trial({"timeout_seconds": 5}, {"adapter": "custom"}, candidate, context)
    assert record["verdict"] == "infra_error" and record["usage"]["by_model"] == receipt["by_model"]
    assert record["usage"]["source"] == source and record["usage"]["requests"] == 1
    assert record["usage"].get("provenance") == provenance
    assert read(tmp_path / "usage.json") == receipt


def test_isolates_inputs_and_pairs_independent_verdicts(fixture):
    output = fixture / "out"
    config = configure(fixture, ["old", "next"])
    assert main(["run", str(config), "-o", str(output)]) == 0
    assert (fixture / "start/seed.txt").read_text() == "pristine"
    assert read(record_dir(output, "old") / "record.json")["verdict"] == "fail"
    assert read(record_dir(output, "next") / "record.json")["verdict"] == "pass"
    assert read(output / "report.json")["comparisons"][0]["evidence_grade"] == "exploratory"
    assert read(output / "report.json")["comparisons"][0]["token_delta"] is None
    assert main(["report", str(output), "--exploratory"]) == 0
    report = read(output / "report.json")
    assert report["comparisons"][0]["improved"] == 1
    assert report["comparisons"][0]["token_savings_percent"] == 60
    result = report["matrix"][0]["results"]["next"]
    record = read(record_dir(output, "next") / "record.json")
    assert result["timing"] == {
        "candidate_seconds": record["execution"]["duration_seconds"],
        "candidate_status": "exited",
        "candidate_returncode": 0,
        "verifier_seconds": record["verifier_execution"]["duration_seconds"],
    }
    assert report["candidates"][1]["timing"]["candidate"] == {
        "measured_runs": 1, "observed_seconds": result["timing"]["candidate_seconds"],
    }
    assert report["comparisons"][0]["timing"]["measured_pairs"] == 0
    assert main(["run", str(config), "-o", str(output)]) == 0
    assert not record_dir(output, "next", 2).exists()
    write(fixture / "prompt.txt", "changed task")
    assert main(["run", str(config), "-o", str(output)]) != 0


def test_runner_prices_native_usage_and_recomputes_without_source_catalog(fixture):
    output = fixture / "out"
    config = configure(fixture, ["retry"], retries=1)
    config.write_text(
        "pricing: rates.json\nusage: {format: claude-code, provider: example, "
        "model_aliases: {tool-alias: glm-custom}}\n" + config.read_text(encoding="utf-8"), encoding="utf-8",
    )
    prices = fixture / "rates.json"
    write(prices, json.dumps({"version": 1, "as_of": "2026-11-30", "providers": {
        "example": {"currency": "CNY", "source": "evaluation quote", "models": {"glm-custom": [
            {"input": 2, "cache_read": 1, "output": 5},
        ]}},
    }}))
    write(fixture / "candidate.py", '''
import json, os, pathlib, sys
print(json.dumps({"type": "result", "subtype": "success", "total_cost_usd": 5, "modelUsage": {"tool-alias": {
    "inputTokens": 1000, "cacheReadInputTokens": 1000, "cacheCreationInputTokens": 0, "outputTokens": 200,
}}}))
if pathlib.Path(os.environ["CAP_EVAL_ATTEMPT_DIR"]).name == "attempt-0001":
    pathlib.Path("test-environment-error").touch()
    sys.exit(70)
pathlib.Path("result.txt").write_text("usable")
''')
    assert main(["run", str(config), "-o", str(output)]) == 0
    report = read(output / "report.json")
    assert report["candidates"][0]["pricing"]["estimated"]["total"] == {"CNY": "0.004"}
    assert report["costs"]["observed_total"]["pricing"]["estimated"]["total"] == {"CNY": "0.008"}
    assert report["costs"]["infrastructure_attempts"]["pricing"]["reported"][0]["amount"] == "5"
    assert "CNY 0.004" in (output / "report.md").read_text(encoding="utf-8")
    prices.rename(fixture / "rates-archived.json")
    assert main(["report", str(output)]) == 0
    assert read(output / "report.json") == report


def test_import_native_usage_preserves_source_and_can_reprice(fixture):
    output = fixture / "out"
    config = configure(fixture, ["next"])
    assert main(["run", str(config), "-o", str(output), "--prepare-only"]) == 0
    manifest = read(output / "manifest.json")
    source = fixture / "glm.json"
    write(source, json.dumps({"id": "glm-1", "model": "glm-5.3", "usage": {
        "prompt_tokens": 3000, "prompt_tokens_details": {"cached_tokens": 2000}, "completion_tokens": 100,
    }}))
    envelope = fixture / "result.json"
    write(envelope, json.dumps({"manifest_fingerprint": manifest["fingerprint"], "records": [{
        "task_id": "file", "candidate_id": "next", "repeat": 1, "verdict": "pass",
        "native_usage": {"format": "openai-api", "file": "glm.json", "provider": "zhipu"},
    }]}))
    assert main(["import", str(output), str(envelope)]) == 0
    assert main(["import", str(output), str(envelope)]) == 0
    assert not record_dir(output, "next", 2).exists()
    assert (record_dir(output, "next") / "imported" / "glm.json").read_bytes() == source.read_bytes()
    assert main(["report", str(output), "--prices", "official"]) == 0
    report = read(output / "report.json")
    assert report["matrix"][0]["results"]["next"]["pricing"]["estimated"]["total"] == {"CNY": "0.0148"}
    assert read(output / "manifest.json") == manifest


def test_runner_can_meter_claude_code_on_a_glm_compatible_endpoint(fixture, monkeypatch):
    class GLMFixture(BaseHTTPRequestHandler):
        def do_POST(self):
            assert self.path == "/api/anthropic/v1/messages"
            assert self.headers["x-api-key"] == "fixture-upstream-credential"
            self.rfile.read(int(self.headers["Content-Length"]))
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("request-id", "glm-upstream-id")
            self.end_headers()
            self.wfile.write(json.dumps({"id": "msg-1", "model": "sonnet-alias", "usage": {
                "input_tokens": 1000, "cache_read_input_tokens": 2000, "cache_creation_input_tokens": 0,
                "output_tokens": 100,
            }}).encode())

    with ThreadingHTTPServer(("127.0.0.1", 0), GLMFixture) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            monkeypatch.setenv("ANTHROPIC_BASE_URL", f"http://127.0.0.1:{server.server_port}/api/anthropic")
            monkeypatch.setenv("ANTHROPIC_API_KEY", "fixture-upstream-credential")
            monkeypatch.delenv("ANTHROPIC_AUTH_TOKEN", raising=False)
            config = configure(fixture, ["next"])
            config.write_text(
                "pricing: official\nusage: {metering: anthropic-relay, provider: zhipu, "
                "billing: subscription, model_aliases: {sonnet-alias: glm-5.3}}\n"
                + config.read_text(encoding="utf-8"), encoding="utf-8",
            )
            write(fixture / "candidate.py", '''
import os, pathlib, urllib.request
assert "ANTHROPIC_API_KEY" not in os.environ
request = urllib.request.Request(os.environ["ANTHROPIC_BASE_URL"] + "/v1/messages", data=b"{}", headers={
    "Authorization": "Bearer " + os.environ["ANTHROPIC_AUTH_TOKEN"],
    "Content-Type": "application/json",
})
with urllib.request.urlopen(request, timeout=3) as response:
    assert response.status == 200
pathlib.Path("result.txt").write_text("usable")
''')
            output = fixture / "out"
            assert main(["run", str(config), "-o", str(output)]) == 0
            attempt = record_dir(output, "next")
            usage = read(attempt / "record.json")["usage"]
            assert usage["observations"][0]["request_id"] == "glm-upstream-id"
            assert usage["observations"][0]["billing"] == "subscription"
            assert read(output / "report.json")["candidates"][0]["pricing"]["estimated"]["total"] == {"CNY": "0.0148"}
            assert "fixture-upstream-credential" not in (attempt / "model-requests.jsonl").read_text()
        finally:
            server.shutdown()


def test_verifies_timeout_artifact_and_tracks_infra_cost(fixture):
    output = fixture / "out"
    config = configure(fixture, ["retry", "slow"], retries=1, timeout=1)
    assert main(["run", str(config), "-o", str(output)]) == 0
    first = read(record_dir(output, "retry") / "record.json")
    second = read(record_dir(output, "retry", 2) / "record.json")
    slow = read(record_dir(output, "slow") / "record.json")
    assert first["verdict"] == "infra_error"
    assert second["verdict"] == slow["verdict"] == "pass"
    assert slow["execution"]["status"] == "timeout"
    report = read(output / "report.json")
    costs = report["costs"]
    assert costs["infrastructure_attempts"]["observed_total_tokens"] == 10
    assert costs["observed_total"]["observed_total_tokens"] == 30
    assert report["comparisons"][0]["token_status"] == "incomplete_usage"
    assert report["comparisons"][0]["token_savings_percent"] is None
    assert report["comparisons"][0]["candidate_usage"]["observed_total_tokens"] == 10
    assert report["matrix"][0]["results"]["slow"]["timing"]["candidate_status"] == "timeout"
    assert report["comparisons"][0]["timing"]["savings_percent"] is None
    assert report["candidates"][0]["timing"]["candidate"]["observed_seconds"] == second["execution"]["duration_seconds"]
    assert "超时" in (output / "report.md").read_text(encoding="utf-8")


def test_import_requires_a_manifest_and_an_effective_verdict(fixture):
    config = configure(fixture, ["next"])
    evidence = fixture / "review.txt"
    write(evidence, "External verifier receipt")
    blank = fixture / "blank"
    assert main(["run", str(config), "-o", str(blank), "--prepare-only"]) == 0
    envelope = fixture / "external.json"
    result = {"task_id": "file", "candidate_id": "next", "repeat": 1,
              "verdict": "pass", "evidence": ["review.txt"]}
    write(envelope, json.dumps({"manifest_fingerprint": "wrong", "records": [result]}))
    assert main(["import", str(blank), str(envelope)]) != 0
    fingerprint = read(blank / "manifest.json")["fingerprint"]
    write(envelope, json.dumps({"manifest_fingerprint": fingerprint, "records": [{**result, "verdict": "pending"}]}))
    assert main(["import", str(blank), str(envelope)]) != 0
    assert not record_dir(blank, "next").exists()
    write(envelope, json.dumps({"manifest_fingerprint": fingerprint, "records": [result]}))
    assert main(["import", str(blank), str(envelope)]) == 0
    assert main(["import", str(blank), str(envelope)]) == 0
    assert not record_dir(blank, "next", 2).exists()
    assert read(blank / "report.json")["candidates"][0]["usage"]["total_tokens"] is None
    assert read(blank / "report.json")["candidates"][0]["timing"]["candidate"] == {
        "measured_runs": 0, "observed_seconds": None,
    }
    assert (record_dir(blank, "next") / "imported/review.txt").exists()
    result["verdict"] = "fail"
    write(envelope, json.dumps({"manifest_fingerprint": fingerprint, "records": [result]}))
    assert main(["import", str(blank), str(envelope)]) != 0


def test_reports_paired_wall_time_from_imported_trials(fixture, capsys):
    output = fixture / "out"
    config = configure(fixture, ["old", "next"])
    assert main(["run", str(config), "-o", str(output), "--prepare-only"]) == 0
    fingerprint = read(output / "manifest.json")["fingerprint"]
    envelope = fixture / "external.json"
    records = [
        {"task_id": "file", "candidate_id": name, "repeat": 1, "verdict": "pass",
         "execution": {"status": "exited", "returncode": 0, "duration_seconds": seconds},
         "verifier_execution": {"duration_seconds": verifier_seconds}}
        for name, seconds, verifier_seconds in [("old", 20, 0), ("next", 15, True)]
    ]
    write(envelope, json.dumps({"manifest_fingerprint": fingerprint, "records": records}))
    assert main(["import", str(output), str(envelope)]) == 0
    assert main(["report", str(output), "--exploratory"]) == 0
    report = read(output / "report.json")
    assert report["comparisons"][0]["timing"] == {
        "measured_pairs": 1, "baseline_seconds": 20, "candidate_seconds": 15,
        "delta_seconds": -5, "savings_percent": 25,
    }
    assert report["candidates"][0]["timing"]["verifier"]["observed_seconds"] == 0
    assert report["candidates"][1]["timing"]["verifier"]["observed_seconds"] is None
    markdown_path = Path(capsys.readouterr().out.splitlines()[-1])
    markdown = markdown_path.read_text(encoding="utf-8")
    assert "执行 15.000 秒" in markdown
    assert "25.00%" in markdown


def test_compare_reuses_baseline_and_reports_changed_protocol(fixture):
    first, second, destination = (fixture / n for n in ("first", "second", "comparison"))
    config = configure(fixture, ["old", "next"])
    assert main(["run", str(config), "-o", str(first), "--only", "old"]) == 0
    assert not record_dir(first, "next").exists()
    assert main(["run", str(config), "-o", str(second), "--only", "next"]) == 0
    compare = ["compare", "--arm", f"base={first}:old", "--arm", f"test={second}:next", "-o", str(destination)]
    assert main(compare) == 2
    assert read(destination / "comparison.json")["comparisons"][0]["tasks"][0]["token_delta"] is None
    assert main([*compare, "--exploratory"]) == 0
    result = read(destination / "comparison.json")
    task, = result["comparisons"][0]["tasks"]
    assert (result["status"], task["pass_delta_pp"], task["token_delta"], task["cost_delta"]) == ("exploratory", 100, -6, None)
    previous = (second / "report.json").read_bytes()
    reprice = fixture / "reprice"
    assert main(["report", str(second), "--prices", "litellm", "-o", str(reprice)]) == 0
    assert (second / "report.json").read_bytes() == previous
    assert (reprice / "report.json").is_file()
    write(fixture / "prompt.txt", "changed task")
    third = fixture / "third"
    assert main(["run", str(config), "-o", str(third), "--prepare-only"]) == 0
    assert main(["compare", "--arm", f"a={first}:old", "--arm", f"b={third}:next", "-o", str(destination)]) == 2
    assert "inputs" in read(destination / "comparison.json")["comparisons"][0]["tasks"][0]["incompatible"]


def test_repeated_samples_do_not_pair_by_repeat_number():
    from cap_eval.reporting.report import compare

    def row(verdict, seconds):
        return {"verdict": verdict, "timing": {"candidate_status": "exited", "candidate_returncode": 0,
                                               "candidate_seconds": seconds},
                "usage": {"coverage": "complete", "by_model": {"a": {"input_tokens": 0, "output_tokens": 0}}}}

    def compared(a, b):
        return compare("a", "b", [{"task_id": "case", "repeat": i, "results": {"a": x, "b": y}}
                                  for i, (x, y) in enumerate(zip(a, b), 1)])

    a = [row("pass", 12), row("pass", 18), row("fail", 1)]
    b = [row("fail", 2), row("pass", 10), row("pass", 14)]
    result = compared(a, b)
    assert result == compared(a, list(reversed(b)))
    assert result["pairs"] is None and result["improved"] == result["regressed"] == 0
    assert result["tasks"][0]["baseline"]["flaky"]
    assert result["timing"]["baseline_seconds"] == 15 and result["timing"]["candidate_seconds"] == 12


def test_repeated_suite_pins_transitive_files_and_reports_offline(fixture):
    output = fixture / "out"
    config = configure(fixture, ["old", "nonzero"])
    suite = fixture / "suite"
    suite.mkdir()
    write(suite / "tasks.yaml", '''
verifier: ["{python}", "{root}/verify.py"]
tasks:
  - id: file
    prompt: ../prompt.txt
    workspace: ../start
''')
    control = suite / "control.txt"
    write(control, "pinned dependency")
    setup = config.read_text(encoding="utf-8").split("\ntasks:")[0]
    write(config, setup.replace("repeats: 1", "repeats: 2") + '\nsuite: suite/tasks.yaml\npinned_files: [suite/control.txt]\n')

    assert main(["run", str(config), "-o", str(output)]) == 0
    manifest = read(output / "manifest.json")
    assert manifest["pinned_files"][0]["path"] == "suite/control.txt"
    assert (output / "inputs" / manifest["pinned_files"][0]["snapshot"]).read_text() == "pinned dependency"
    report = read(output / "report.json")
    assert [row["repeat"] for row in report["matrix"]] == [1, 2]
    assert report["candidates"][1]["passed_runs"] == 2
    assert report["candidates"][1]["passed_tasks"] == 1
    nonzero = read(record_dir(output, "nonzero") / "record.json")
    assert nonzero["execution"]["returncode"] == 70
    assert nonzero["verdict"] == "pass"

    write(control, "changed dependency")
    assert main(["run", str(config), "-o", str(output)]) != 0
    assert main(["report", str(output)]) == 0
    assert read(output / "report.json") == report


def test_default_static_tasks_use_multiple_parallel_slots():
    from collections import deque
    from cap_eval.execution.runner import run_parallel_slots
    from cap_eval.execution.trials import Slot

    pending = deque([Slot("a", "candidate", 1), Slot("b", "candidate", 1)])
    barrier = threading.Barrier(2, timeout=3)
    run_parallel_slots(pending, {"a": {}, "b": {}}, 2, lambda _slot: barrier.wait())
    assert not pending


def test_interrupted_attempt_is_preserved_when_allowing_another(fixture):
    output = fixture / "out"
    config = configure(fixture, ["next"])
    assert main(["run", str(config), "-o", str(output), "--prepare-only"]) == 0
    interrupted = record_dir(output, "next")
    interrupted.mkdir(parents=True)
    write(interrupted / "candidate.stdout.log", "work begun")
    assert main(["run", str(config), "-o", str(output)]) == 2
    first = read(interrupted / "record.json")
    assert first["source"] == "interrupted"
    assert first["verdict"] == "infra_error"
    assert not record_dir(output, "next", 2).exists()
    assert main(["run", str(config), "-o", str(output), "--retry-infra"]) == 0
    assert read(interrupted / "record.json") == first
    assert read(record_dir(output, "next", 2) / "record.json")["verdict"] == "pass"


def test_discards_preexisting_verifier_output(fixture):
    output = fixture / "out"
    config = configure(fixture, ["next"])
    write(fixture / "verify.py", "pass\n")
    script = fixture / "candidate.py"
    with script.open("a", encoding="utf-8") as handle:
        handle.write('''\n(attempt / "verdict.json").write_text('{"verdict":"pass"}')\n''')
    assert main(["run", str(config), "-o", str(output)]) == 2
    trial = read(record_dir(output, "next") / "record.json")
    assert trial["verdict"] == "verification_error"
    assert trial["verifier_execution"]["returncode"] == 0


def test_candidate_timeout_stops_descendants_before_they_write(fixture):
    output = fixture / "out"
    config = configure(fixture, ["next"], timeout=1)
    script = fixture / "candidate.py"
    write(script, '''\nimport subprocess, sys, time
subprocess.Popen([sys.executable, '-c',
    'import time; from pathlib import Path; time.sleep(2); Path("late").write_text("leaked")'])
time.sleep(5)
''')
    assert main(["run", str(config), "-o", str(output)]) == 0
    time.sleep(1.5)
    assert not (record_dir(output, "next") / "workspace/late").exists()


def test_run_lock_is_exclusive(tmp_path):
    with run_lock(tmp_path):
        with pytest.raises(EvalError, match="Run is locked"):
            with run_lock(tmp_path):
                pass
