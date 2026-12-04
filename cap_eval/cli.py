from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from .config import load_manifest, load_plan, prepare_run
from .external import import_results, judge, known_slot
from .report import write_report
from .runner import run_trials
from .native_usage import read_native_usage
from .pricing import load_prices, summarize_pricing
from .storage import EvalError, json_digest, run_lock, write_json
from .trials import validate_usage
from .usage import NATIVE_FORMATS, usage_settings
from .simple import AGENTS, init_project, preflight


def create_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="cap-eval", description="Run and compare paired agent trials.")
    commands = parser.add_subparsers(dest="command", required=True)

    run = commands.add_parser("run", help="Create or resume a run")
    run.add_argument("config", type=Path, nargs="?", default=Path("eval.yaml"), help="Evaluation YAML or project directory (default: eval.yaml)")
    run.add_argument("-o", "--output", "--run-dir", type=Path, help="Run directory")
    run.add_argument("--candidate", action="append", metavar="ID", help="Execute only this candidate in the existing plan")
    mode = run.add_mutually_exclusive_group()
    mode.add_argument("--prepare-only", action="store_true", help="Write the manifest and snapshots without executing trials")
    mode.add_argument("--retry-infra", action="store_true", help="Allow another attempt for exhausted infrastructure failures")

    init = commands.add_parser("init", help="Create a ready-to-edit evaluation project")
    init.add_argument("directory", type=Path)
    init.add_argument("--agent", choices=AGENTS, default="codex")
    init.add_argument("--template", "--verifier", dest="verifier",
                      choices=("agent", "script", "hybrid", "manual"), default="agent",
                      help="Copy a reusable project template (default: agent)")

    check = commands.add_parser("check", help="Validate configuration and show trial count without running agents")
    check.add_argument("config", type=Path, nargs="?", default=Path("eval.yaml"))
    check.add_argument("--offline", action="store_true", help="Skip local executable and environment checks")
    check.add_argument("--json", action="store_true", help="Show the fully resolved manifest")

    report = commands.add_parser("report", help="Recompute a run's JSON and Markdown reports offline")
    report.add_argument("run_dir", type=Path)
    report.add_argument("--prices", help="Override the price snapshot with 'official' or a JSON file")

    usage = commands.add_parser("usage", help="Read a trial's native usage log or export")
    usage.add_argument("format", choices=NATIVE_FORMATS)
    usage.add_argument("file", type=Path)
    usage.add_argument("--provider", help="Pricing channel, such as zhipu or a custom gateway")
    usage.add_argument("--model", help="Actual model when the log does not identify it")
    usage.add_argument("--model-alias", metavar="REPORTED=ACTUAL", action="append", default=[])
    usage.add_argument("--price-tier", help="Billing tier when the log does not establish it")
    usage.add_argument("--cache-write-ttl", help="Known TTL of cache writes, such as 5m or 1h")
    usage.add_argument("--billing", choices=("api", "subscription", "gateway"))
    usage.add_argument("--partial", action="store_true", help="The source covers only part of the trial")
    usage.add_argument("--prices", help="Estimate charges with 'official' or a JSON price snapshot")
    usage.add_argument("-o", "--output", type=Path, help="Write normalized usage JSON to this file")

    ingest = commands.add_parser("import", help="Import a manifest-bound JSON result envelope")
    ingest.add_argument("run_dir", type=Path)
    ingest.add_argument("envelope", type=Path)

    judgment = commands.add_parser("judge", help="Record a human verdict for a pending trial")
    judgment.add_argument("run_dir", type=Path)
    judgment.add_argument("--task", required=True)
    judgment.add_argument("--candidate", required=True)
    judgment.add_argument("--repeat", required=True, type=int)
    judgment.add_argument("--verdict", required=True, choices=("pass", "fail"))
    judgment.add_argument("--evidence", required=True, type=Path, action="append")
    judgment.add_argument("--reason")
    return parser


def new_run_path(config: Path) -> Path:
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return config.resolve().parent / "runs" / f"{config.stem}-{timestamp}-{uuid4().hex[:8]}"


def config_path(path: Path) -> Path:
    return path / "eval.yaml" if path.is_dir() else path


def print_plan(manifest: dict) -> None:
    tasks, candidates = manifest["tasks"], manifest["candidates"]
    repeats = manifest["repeats"]
    print(f"{len(tasks)} task(s) x {len(candidates)} candidate(s) x {repeats} repeat(s) = "
          f"{len(tasks) * len(candidates) * repeats} trials")
    print("Tasks: " + ", ".join(t["id"] for t in tasks))
    print("Candidates: " + ", ".join(c["id"] for c in candidates))
    print(f"Model: {manifest['model']}; timeout: {manifest['timeout_seconds']}s; "
          f"verifier timeout: {manifest['verifier_timeout_seconds']}s")
    if manifest["model"] == "default" and (any("agent" in c for c in candidates) or any("judge" in t for t in tasks)):
        print("Note: native agent defaults are used; specify model for a controlled comparison.")
    if any(t["backend"] == "command" and t["verifier"] is None for t in tasks):
        print("Note: tasks without a verifier need manual judgment.")


def run_from_config(args: argparse.Namespace) -> Path:
    config = config_path(args.config)
    plan = load_plan(config)
    selected = set(args.candidate) if args.candidate else None
    if selected and (unknown := selected - {c["id"] for c in plan.manifest["candidates"]}):
        raise EvalError(f"Candidates outside the run plan: {', '.join(sorted(unknown))}")
    if not args.prepare_only:
        preflight(plan.manifest, selected)
    if "simple" in plan.manifest:
        print_plan(plan.manifest)
    run_dir = (args.output or new_run_path(config)).resolve()
    for source, _ in plan.sources.values():
        if source.is_dir() and run_dir.is_relative_to(source):
            raise EvalError(f"Run directory must be outside pinned task input: {source}")
    run_dir.mkdir(parents=True, exist_ok=True)
    with run_lock(run_dir):
        prepare_run(plan, run_dir)
        if not args.prepare_only:
            run_trials(run_dir, plan, retry_infra=args.retry_infra,
                       only_candidates=selected, progress="simple" in plan.manifest)
        write_report(run_dir, plan.manifest)
    return run_dir


def update_run(args: argparse.Namespace) -> Path:
    run_dir = args.run_dir.resolve()
    with run_lock(run_dir):
        manifest = load_manifest(run_dir)
        if args.command == "import":
            count = import_results(run_dir, manifest, args.envelope)
            print(f"Imported {count} result(s).")
        if args.command == "judge":
            slot = known_slot(manifest, args.task, args.candidate, args.repeat)
            judge(run_dir, manifest, slot, args.verdict, args.reason, args.evidence)
        prices = load_prices(args.prices) if getattr(args, "prices", None) else None
        write_report(run_dir, manifest, prices=prices)
    return run_dir


def read_usage_command(args: argparse.Namespace) -> None:
    settings = {"format": args.format}
    for key in ("provider", "model", "price_tier", "cache_write_ttl", "billing"):
        if getattr(args, key) is not None:
            settings[key] = getattr(args, key)
    aliases = {}
    for entry in args.model_alias:
        alias, separator, model = entry.partition("=")
        if not separator or alias in aliases:
            raise EvalError("Specify each --model-alias as a unique REPORTED=ACTUAL pair")
        aliases[alias] = model
    settings["model_aliases"] = aliases
    usage = validate_usage(read_native_usage(args.file, usage_settings(settings), partial=args.partial))
    if args.prices:
        book = load_prices(args.prices)
        usage["pricing"] = summarize_pricing([usage], book)
        usage["pricing"]["snapshot"] = {"as_of": book["as_of"], "sha256": json_digest(book)}
    if args.output:
        if args.output.resolve() == args.file.resolve():
            raise EvalError("Usage output must be a different file from the native input")
        write_json(args.output, usage)
    else:
        print(json.dumps(usage, ensure_ascii=False, indent=2, allow_nan=False))


def main(argv: list[str] | None = None) -> int:
    args = create_parser().parse_args(argv)
    try:
        if args.command == "init":
            project = init_project(args.directory, agent=args.agent, verifier=args.verifier)
            print(f"Created {project}")
            print(f'Next: cap-eval check "{project}"')
            print(f'Run:  cap-eval run "{project}"')
            return 0
        if args.command == "check":
            plan = load_plan(config_path(args.config))
            if not args.offline:
                preflight(plan.manifest)
            if args.json:
                print(json.dumps(plan.manifest, ensure_ascii=False, indent=2, allow_nan=False))
            else:
                print_plan(plan.manifest)
                print("Configuration OK")
            return 0
        if args.command == "usage":
            read_usage_command(args)
            return 0
        run_dir = run_from_config(args) if args.command == "run" else update_run(args)
    except (EvalError, OSError, ValueError) as exc:
        print(f"cap-eval: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("cap-eval: interrupted", file=sys.stderr)
        return 130
    print(run_dir / "report.md")
    return 0
