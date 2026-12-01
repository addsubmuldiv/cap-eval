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
from .pricing import load_prices, summarize_pricing, validate_prices
from .storage import EvalError, json_digest, read_json, run_lock, write_json, write_text
from .crossrun import compare_runs, comparison_markdown
from .litellm import import_catalog
from .trials import validate_usage
from .usage import NATIVE_FORMATS, usage_settings


def create_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="cap-eval", description="Run and compare paired agent trials.")
    commands = parser.add_subparsers(dest="command", required=True)

    run = commands.add_parser("run", help="Create or resume a run")
    run.add_argument("config", type=Path, help="Evaluation YAML configuration")
    run.add_argument("--only", action="append", default=[], metavar="CANDIDATE", help="Execute only the named candidate (repeatable)")
    run.add_argument("--jobs", type=int, default=1, help="Parallel slots with disjoint resources; default 1")
    run.add_argument("-o", "--output", "--run-dir", type=Path, help="Run directory")
    mode = run.add_mutually_exclusive_group()
    mode.add_argument("--prepare-only", action="store_true", help="Write the manifest and snapshots without executing trials")
    mode.add_argument("--retry-infra", action="store_true", help="Allow another attempt for exhausted infrastructure failures")

    report = commands.add_parser("report", help="Recompute a run's JSON and Markdown reports offline")
    report.add_argument("run_dir", type=Path)
    report.add_argument("--prices", help="Use 'official', 'litellm', or a frozen price JSON file")
    report.add_argument("-o", "--output", type=Path, help="Write recomputed reports outside the archived run")

    compare = commands.add_parser("compare", help="Compare candidates from compatible archived runs")
    compare.add_argument("--arm", action="append", required=True, metavar="LABEL=DIRECTORY:CANDIDATE")
    compare.add_argument("--baseline", help="Baseline label (defaults to the first arm)")
    compare.add_argument("--prices", help="Reprice every arm with the same snapshot")
    for cmd in (report, compare):
        cmd.add_argument("--exploratory", action="store_true", help="Show descriptive deltas with incomplete isolation evidence")
    compare.add_argument("-o", "--output", type=Path, help="Write comparison.json and comparison.md")

    freeze = commands.add_parser("freeze-prices", help="Freeze selected models from a local LiteLLM price catalog")
    freeze.add_argument("catalog", type=Path)
    freeze.add_argument("--model", action="append", required=True)
    freeze.add_argument("--as-of", required=True, help="Catalog date (YYYY-MM-DD)")
    freeze.add_argument("-o", "--output", type=Path, required=True)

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


def run_from_config(args: argparse.Namespace) -> Path:
    if args.jobs < 1:
        raise EvalError("--jobs must be at least 1")
    plan = load_plan(args.config)
    unknown = set(args.only) - {c["id"] for c in plan.manifest["candidates"]}
    if unknown:
        raise EvalError(f"Unknown --only candidate: {', '.join(sorted(unknown))}")
    run_dir = (args.output or new_run_path(args.config)).resolve()
    for source, _ in plan.sources.values():
        if source.is_dir() and run_dir.is_relative_to(source):
            raise EvalError(f"Run directory must be outside pinned task input: {source}")
    run_dir.mkdir(parents=True, exist_ok=True)
    with run_lock(run_dir):
        prepare_run(plan, run_dir)
        if not args.prepare_only:
            scope_path = run_dir / "execution-scope.json"
            selected = set(args.only) or {c["id"] for c in plan.manifest["candidates"]}
            if scope_path.is_file():
                selected.update(read_json(scope_path)["selected"])
            write_json(scope_path, {"manifest_fingerprint": plan.manifest["fingerprint"], "selected": sorted(selected)})
            run_trials(run_dir, plan, retry_infra=args.retry_infra, only=set(args.only), jobs=args.jobs)
        write_report(run_dir, plan.manifest)
    return run_dir


def update_run(args: argparse.Namespace) -> Path:
    run_dir = args.run_dir.resolve()
    if args.command == "report" and args.output:
        destination = args.output.resolve()
        if destination.is_relative_to(run_dir):
            raise EvalError("Use a report output directory outside the source run")
        destination.mkdir(parents=True, exist_ok=True)
        prices = load_prices(args.prices) if args.prices else None
        write_report(run_dir, load_manifest(run_dir), prices=prices, destination=destination, exploratory=args.exploratory)
        return destination
    with run_lock(run_dir):
        manifest = load_manifest(run_dir)
        if args.command == "import":
            count = import_results(run_dir, manifest, args.envelope)
            print(f"Imported {count} result(s).")
        if args.command == "judge":
            slot = known_slot(manifest, args.task, args.candidate, args.repeat)
            judge(run_dir, manifest, slot, args.verdict, args.reason, args.evidence)
        prices = load_prices(args.prices) if getattr(args, "prices", None) else None
        write_report(run_dir, manifest, prices=prices, exploratory=getattr(args, "exploratory", False))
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
        if args.command == "compare":
            result = compare_runs(args.arm, args.baseline, load_prices(args.prices) if args.prices else None,
                                  exploratory=args.exploratory)
            output = comparison_markdown(result)
            if args.output:
                destination = args.output.resolve()
                if any(destination.is_relative_to(Path(arm["run"])) for arm in result["arms"].values()):
                    raise EvalError("Use a comparison output directory outside the source runs")
                destination.mkdir(parents=True, exist_ok=True)
                write_json(destination / "comparison.json", result)
                write_text(destination / "comparison.md", output)
                print(destination / "comparison.md")
            else:
                print(output)
            return 2 if result["status"] == "incompatible" or (
                not args.exploratory and result["status"] != "compatible") else 0
        if args.command == "freeze-prices":
            if args.catalog.resolve() == args.output.resolve():
                raise EvalError("Output must be different from the source catalog")
            book = validate_prices(import_catalog(args.catalog, args.model, args.as_of))
            args.output.parent.mkdir(parents=True, exist_ok=True)
            write_json(args.output, book)
            print(args.output)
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
