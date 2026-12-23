from __future__ import annotations

import argparse
from contextlib import ExitStack
from copy import deepcopy
from dataclasses import replace
import json
import os
import subprocess
import sys
import tempfile
import yaml
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from .planning.config import expand_root, load_manifest, load_mapping, nonempty, prepare_run
from .execution.external import import_results
from .reporting.report import write_report
from .execution.runner import run_trials
from .accounting.evaluation_credentials import OPENAI_KEY_NAME, read_saved_openai_key
from .accounting.native_usage import read_native_usage
from .accounting.pricing import load_prices, summarize_pricing, validate_prices
from .storage import EvalError, json_digest, read_json, run_lock, write_json, write_text
from .reporting.crossrun import compare_runs, comparison_markdown
from .accounting.litellm import import_catalog
from .accounting.usage import NATIVE_FORMATS, subscription_gateway, usage_settings, validate_usage
from .planning.quickstart import Check, preflight, workflow_command
from .planning.project_config import existing_path, is_authored_project, verifier_spec
from .planning.templates import init_project
from .planning.profiles import config_path as software_path, init_software, load_software, resolve_project_config, selected_profile, use_profile
from .execution.progress import TerminalProgress
from .sandbox.remote_docker import parse_remote_host
from .sandbox.resource_pool import ResourcePool


def create_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="cap-eval", description="Evaluate Skills, Workflows and Agents on the same tasks. Start with init, check, then run.")
    commands = parser.add_subparsers(dest="command", required=True)

    run = commands.add_parser("run", help="Create or resume a run")
    run.add_argument("config", type=Path, nargs="?", default=Path("eval.yaml"), help="Evaluation YAML or project directory (default: ./eval.yaml)")
    auto = commands.add_parser("auto", help="Evaluate Skills and Workflows without writing YAML")
    auto.add_argument("--skill", action="append", default=[], help="Skill directory or SKILL.md path; repeat for multiple candidates")
    auto.add_argument("--workflow", action="append", default=[], metavar="NAME=PYTHON_PATH", help="Python Workflow candidate; repeat to compare multiple workflows")
    auto.add_argument("--with-baseline", action="store_true", help="Add the same native model/CLI without a Skill (ID: raw-agent)")
    auto.add_argument("--trusted-local-subscription", action="store_true",
                      help="Let a trusted local candidate use the CLI's logged-in subscription")
    auto.add_argument("--tasks", required=True, help="Task root with <id>/prompt.md and optional workspace/")
    auto.add_argument("--verifier", required=True, help="Python acceptance script")
    auto.add_argument("--harness", choices=("auto", "codex", "claude-code"), help="Override the software profile harness")
    auto.add_argument("--machine", action="append", help="Execution machine: local or ssh://host; repeat if needed")
    auto.add_argument("--image", help="Docker runtime image for strict evaluation")
    auto.add_argument("--write-config", type=Path, help="Export equivalent editable YAML to a new file; does not overwrite")
    auto.add_argument("--json", action="store_true", help="Print structured preflight output with --dry-run")
    for command in (run, auto):
        command.add_argument("--profile", help="Software runtime profile (none disables inherited defaults)")
        command.add_argument("--only", action="append", default=[], metavar="CANDIDATE", help="Execute only the named candidate (repeatable)")
        command.add_argument("--jobs", type=int, help="Parallel slots; default 1 or one per eligible machine")
        command.add_argument("-o", "--output", "--run-dir", type=Path, help="Run directory")
        mode = command.add_mutually_exclusive_group()
        mode.add_argument("--prepare-only", action="store_true", help="Write the manifest and snapshots without executing trials")
        if command is auto:
            mode.add_argument("--dry-run", action="store_true", help="Check credentials, runtime and full plan without executing trials or writing a run")
        mode.add_argument("--retry-infra", action="store_true", help="Allow another attempt for exhausted infrastructure failures")
    init = commands.add_parser("init", help="Create an editable example project (default: offline Workflow comparison)")
    init.add_argument("directory", type=Path)
    init.add_argument("--template", choices=("skill", "script", "agent", "hybrid"), default="script",
                      help="skill: Skill vs native Agent; script: Workflow vs control (no model); agent: model review; hybrid: tests then model review")
    check = commands.add_parser("check", help="Check a plan and its environment before running it")
    check.add_argument("config", type=Path, nargs="?", default=Path("eval.yaml"), help="Evaluation YAML or project directory (default: ./eval.yaml)")
    check.add_argument("--json", action="store_true")
    check.add_argument("--profile", help="Software runtime profile (none disables inherited defaults)")
    check.add_argument("--only", action="append", default=[], metavar="CANDIDATE", help="Preflight the named candidate (repeatable)")
    config = commands.add_parser("config", help="Manage reusable software infrastructure profiles")
    config_commands = config.add_subparsers(dest="config_command", required=True)
    config_commands.add_parser("init", help="Create the editable software config; never overwrites")
    show = config_commands.add_parser("show", help="Show the config path and profile defaults")
    show.add_argument("--profile", help="Show only the selected profile")
    use = config_commands.add_parser("use", help="Select the default profile; creates the software config if missing")
    use.add_argument("name")
    verify = config_commands.add_parser("check", help="Preflight a profile without running a model")
    verify.add_argument("--profile", help="Check a named profile instead of the default")
    verify.add_argument("--json", action="store_true")

    report = commands.add_parser("report", help="Refresh the report for an archived run")
    report.add_argument("run_dir", type=Path)
    report.add_argument("--prices", help="Use 'official', 'litellm', or a frozen price JSON file")
    report.add_argument("-o", "--output", type=Path, help="Write recomputed reports outside the archived run")
    author = report.add_mutually_exclusive_group()
    author.add_argument("--agent", choices=("codex", "claude-code"), help="Use an Agent to author Markdown")
    author.add_argument("--offline", action="store_true", help="Refresh report.json without calling an Agent")
    author.add_argument("--standard", action="store_true", help="Refresh JSON and standard Markdown without calling an Agent")
    report.add_argument("--image", help="Report Agent Docker image ID (sha256)")
    report.add_argument("--model", help="Report Agent model ID")
    report.add_argument("--host", help="Optional SSH Docker host for the report Agent")

    analysis = commands.add_parser("analyze-failures", help="Analyze final delivery or verification logs in an archived run")
    analysis.add_argument("run_dir", type=Path)
    analysis.add_argument("--image", required=True, help="Docker image ID (sha256) with Python and the selected harness")
    analysis.add_argument("--model", required=True)
    analysis.add_argument("--harness", choices=("codex", "claude-code"), default="codex")
    analysis.add_argument("--host", help="Optional ssh:// Docker host (local execution requires Linux Docker)")
    analysis.add_argument("--limit", type=int, default=10, help="Maximum number of new analyses")
    analysis.add_argument("--timeout", type=int, default=120, help="Seconds per analysis")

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

    ui = commands.add_parser("ui", help="Launch the local CapEval Web UI console")
    ui.add_argument("workspace", type=Path, nargs="?", default=Path("."), help="Project directory (default: .)")
    ui.add_argument("--config", type=Path, help="Evaluation YAML path (default: <workspace>/eval.yaml)")
    ui.add_argument("--runs-dir", type=Path, help="Runs directory (default: <workspace>/runs)")
    ui.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1)")
    ui.add_argument("--port", type=int, default=18765, help="Bind port (default: 18765)")
    ui.add_argument("--no-browser", action="store_true", help="Do not open the browser automatically")
    return parser


def new_run_path(config: Path) -> Path:
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return config.resolve().parent / "runs" / f"{config.stem}-{timestamp}-{uuid4().hex[:8]}"


def auto_config(args):
    candidates = [{"kind": "skill", "path": path} for path in args.skill]
    for item in args.workflow:
        name, separator, path = item.partition("=")
        if not separator or not name or not path:
            raise EvalError("Use --workflow NAME=PYTHON_PATH")
        candidates.append({"id": name, "kind": "workflow", "path": path})
    if args.with_baseline:
        candidates.append({"kind": "agent"})
    if not candidates:
        raise EvalError("Specify at least one candidate with --skill, --workflow or --with-baseline.")
    config = {"candidates": candidates, "tasks": {"directory": args.tasks},
              "verifier": {"kind": "script", "path": args.verifier}}
    if args.harness:
        config["harness"] = args.harness
    if args.profile:
        config["profile"] = args.profile
    if args.machine:
        config["machines"] = args.machine
    if args.image:
        config["image"] = args.image
    if args.trusted_local_subscription:
        config["trusted_local_subscription"] = True
    return config


def machine_connections(config, stack, *, include_report_agent=True, interactive=None):
    if interactive is None:
        interactive = sys.stdin.isatty()
    machines = config.get("machines", [])
    connections = {}
    addresses = list(machines) if is_authored_project(config) and isinstance(machines, list) and config.get("image") else []
    author = config.get("report_agent")
    if include_report_agent and isinstance(author, dict) and author.get("host"):
        addresses.append(author["host"])
    workers = config.get("multinode", {}).get("workers", ())
    for worker in workers:
        if isinstance(worker, dict) and "ssh_credential_ref" not in worker and os.name == "nt":
            from .sandbox.worker_ssh import SavedWorkerSSH
            connections[worker["ssh"]] = stack.enter_context(SavedWorkerSSH(worker))
            continue
        if isinstance(worker, dict) and "ssh_credential_ref" in worker:
            from .sandbox.worker_ssh import SavedWorkerSSH
            key = (worker["ssh"], worker["ssh_credential_ref"])
            if key not in connections:
                connections[key] = stack.enter_context(SavedWorkerSSH(worker))
            if machines == [worker["ssh"]]:
                connections[worker["ssh"]] = connections[key]
    for address in addresses:
        if not isinstance(address, str) or address == "local" or address in connections:
            continue
        try:
            host = parse_remote_host(address, user_config=True)
            connections[address] = stack.enter_context(host.session(interactive=interactive))
        except (EvalError, OSError, ValueError, subprocess.SubprocessError) as error:
            connections[address] = error
    return connections


def plan_scale(manifest, only=()):
    candidates = sum(not only or c["id"] in only for c in manifest["candidates"])
    tasks, repeats = len(manifest["tasks"]), manifest["repeats"]
    return {"candidates": candidates, "tasks": tasks, "repeats": repeats, "trials": candidates * tasks * repeats}


def scale_text(scale):
    return (f"{scale['candidates']} candidates x {scale['tasks']} tasks x "
            f"{scale['repeats']} repeats = {scale['trials']} trials")


def load_evaluation_config(path):
    if not path.is_file():
        raise EvalError(f"Evaluation config not found: {path}. Run cap-eval init demo (offline example) or cap-eval init my-eval --template skill, cd into the project, then cap-eval check; or provide the correct YAML path.")
    return load_mapping(path)


def evaluation_config_path(path):
    return (path / "eval.yaml" if path.is_dir() else path).resolve()


def check_command(args):
    try:
        path = evaluation_config_path(args.config)
        config, name, collection = resolve_project_config(load_evaluation_config(path), path.parent, args.profile)
        with ExitStack() as stack:
            result = preflight(config, path.parent, only=set(args.only), probe_standard=True, probe_devices=True, config_path=path,
                               connections=machine_connections(config, stack), profile_name=name, task_collection=collection)
    except (EvalError, OSError, ValueError, subprocess.SubprocessError) as error:
        result = Check()
        result.issue("config", error)
    return display_check(result, json_output=args.json, only=args.only)


def check_passed(result):
    return result.plan is not None and not any(row["severity"] == "error" for row in result.issues)


def candidate_billing(candidate, requested_model):
    usage = candidate.get("usage", {})
    modeled = bool(candidate.get("harness") or candidate.get("model") or usage
                   or (candidate.get("kind") == "workflow" and requested_model not in (None, "auto", "unknown-model"))
                   or candidate.get("benchflow_agent") not in (None, "oracle", "nop"))
    if subscription_gateway(usage):
        return modeled, "subscription (API relay)"
    return modeled, (candidate.get("credential_mode") or usage.get("billing")
                     or ("api" if usage.get("metering") else "unknown" if modeled else "-"))


def display_check(result, *, json_output=False, only=()):
    ok = check_passed(result)
    scale = plan_scale(result.plan.manifest, only) if ok else None
    if json_output:
        print(json.dumps({**result.summary(), "ok": ok, "scale": scale, "profile": result.profile_name}, ensure_ascii=False, indent=2))
    else:
        def reviewer_billing(review):
            billing = review.get("billing", review["credential_mode"])
            return "subscription (API relay)" if billing == "subscription" and review["credential_mode"] == "api" else billing

        if result.profile_name:
            print(f"Profile: {result.profile_name}")
        for issue in result.issues:
            print(f"{issue['severity'].upper()} {issue['field']}  {issue['message']}")
        if result.candidates:
            print("CANDIDATE | KIND | MODEL (REQUESTED) | BILLING | VERSION | ENTRY | METERING")
        for row in result.candidates:
            usage = row.get("usage", {})
            meter = usage.get("metering") or usage.get("format") or "none"
            entry = " ".join(row.get("entry") or [])
            modeled, billing = candidate_billing(row, result.requested_model)
            model = (row.get("model") or result.requested_model or "auto") if modeled else "-"
            print(f"{row['id']} | {row.get('kind', 'command')} | {model} | {billing} | {row['artifact_ref']} | {entry} | {meter}")
        if result.reviewer:
            review = result.reviewer
            print(f"Reviewer: {review['agent']} | model: {review['model']} | billing: {reviewer_billing(review)}")
        if result.tasks:
            print("TASK | CARDS / RESOURCES | CANDIDATE TIMEOUT | VERIFIER TIMEOUT | VERIFIER")
        for row in result.tasks:
            resources = row.get("cards") or ", ".join(row.get("resources") or []) or "—"
            if spec := row.get("distributed"):
                kind = "simulated nodes" if spec["backend"] == "local-docker" else "SSH nodes"
                devices = "CPU only" if spec["accelerator"] == "cpu" else f"{spec['devices_per_node']} {spec['accelerator']} devices"
                resources = f"{spec['nodes']} {kind} × {devices}"
            verifier = row.get("verifier") or "—"
            if not result.reviewer and (review := row.get("reviewer")):
                verifier += f" (model: {review['model']}, billing: {reviewer_billing(review)})"
            timeout = row["verifier_timeout_seconds"]
            print(f"{row['id']} | {resources} | {row['timeout_seconds']}s | "
                  f"{'native' if timeout is None else f'{timeout}s'} | {verifier}")
        if result.machines:
            print("MACHINE | STATUS | FREE / CAPACITY | IMAGE")
        for row in result.machines:
            counts = f"{row['free']}/{row['capacity']}" if "capacity" in row else "—"
            print(f"{row['host']} | {row['status']} | {counts} | {row.get('image', '—')}")
        for probe in result.runtime_probes:
            limits = probe["limits"]
            status = "disabled" if probe.get("skipped") else "ready"
            if probe.get("devices_deferred"):
                status = "device tests deferred"
            elif count := probe.get("devices_tested"):
                status = f"{count} device(s) tested" + (", AllReduce passed" if count > 1 else "")
            print(f"Container {probe['host']} ({status}): shm={limits['shm_size']} "
                  f"cache={limits['cache_backend']} pids={limits['pids_limit']} nofile={limits['nofile_limit']}")
        print("Check passed: " + scale_text(scale) if ok else "Check failed: fix the errors above before running.")
    return 0 if ok else 1


def rebase_export_tasks(collection, base, destination, effective):
    """Expand task declarations when an auto project is exported to another root.

    Export only authored settings, not resolved credentials or runtime defaults.
    Static container mounts and host adapter contracts depend on the original
    project root, so refuse to relocate those rather than change their meaning.
    """
    if collection.issues:
        raise EvalError("\n".join(f"{issue['field']}: {issue['message']}" for issue in collection.issues))
    if effective.get("image") or effective.get("adapter") or any(
            row.overrides.get("image") or row.overrides.get("adapter") or row.overrides.get("verifier_inputs")
            for row in collection.rows):
        raise EvalError("Export Docker or host-adapter projects in the original project directory: their mounts and controls depend on that root.")

    def absolute(value, label, *, expand_user=True):
        path = Path(nonempty(value, label))
        return str((base / (path.expanduser() if expand_user else path)).resolve())

    def resolved_argv(argv, root, label):
        result = []
        for arg in workflow_command(argv, root, label):
            arg = expand_root(arg, root)
            # Windows may normalize the drive/path spelling of an existing file.
            # Compare its actual location rather than mixed slash spellings.
            try:
                path = Path(arg)
                if path.is_absolute() and path.is_file():
                    arg = str(path.resolve())
            except (OSError, ValueError):
                pass
            result.append(arg)
        return result

    entries = {}
    for row in collection.rows:
        label = f"tasks/{row.id}"
        task = deepcopy(row.overrides)
        if row.directory is not None:
            task.setdefault("prompt", str(row.directory / "prompt.md"))
            if (row.directory / "workspace").exists():
                task.setdefault("workspace", str(row.directory / "workspace"))
        task["prompt"] = str(existing_path(task.get("prompt"), base, f"{label}.prompt"))
        if "workspace" in task:
            task["workspace"] = str(existing_path(task["workspace"], base, f"{label}.workspace", directory=True))
        if "benchflow_target" in task:
            task["benchflow_target"] = absolute(task["benchflow_target"], f"{label}.benchflow_target", expand_user=False)
        if "pinned_files" in task:
            if not isinstance(task["pinned_files"], list):
                raise EvalError(f"{label}.pinned_files must be a list of file paths")
            task["pinned_files"] = [absolute(path, f"{label}.pinned_files", expand_user=False) for path in task["pinned_files"]]
        if "verifier" in task:
            spec = verifier_spec(task["verifier"], f"{label}.verifier", unified=True)
            for field in ("path", "rubric"):
                if field in spec:
                    spec[field] = absolute(spec[field], f"{label}.verifier.{field}")
            if "command" in spec:
                argv = resolved_argv(spec["command"], base, f"{label}.verifier.command")
                relocated = resolved_argv(argv, destination.parent, f"{label}.verifier.command")
                if relocated != argv:
                    raise EvalError(f"{label}.verifier.command would resolve different files after relocation. Export in the original project directory.")
                spec["command"] = argv
            if "skills" in spec:
                if not isinstance(spec["skills"], list):
                    raise EvalError(f"{label}.verifier.skills must list Skill paths")
                spec["skills"] = [absolute(path, f"{label}.verifier.skills") for path in spec["skills"]]
            if "tools" in spec:
                if not isinstance(spec["tools"], dict):
                    raise EvalError(f"{label}.verifier.tools must map names to scripts")
                spec["tools"] = {name: absolute(path, f"{label}.verifier.tools") for name, path in spec["tools"].items()}
            task["verifier"] = spec
        entries[row.id] = task
    return {"entries": entries}


def auto_export_destination(path):
    destination = path.resolve()
    if path.is_symlink() or destination.exists():
        raise EvalError(f"Config already exists: {destination}; choose a new --write-config path.")
    return destination


def prepare_auto_export(destination, config, *, base, collection, effective):
    # Absolute references retain their meaning when the YAML is saved outside cwd.
    exported = {**config, "candidates": [{**row, **({"path": str((base / Path(row["path"]).expanduser()).resolve())} if "path" in row else {})}
                                         for row in config["candidates"]],
                "tasks": {"directory": str((base / Path(config["tasks"]["directory"]).expanduser()).resolve())},
                "verifier": {"kind": "script", "path": str((base / Path(config["verifier"]["path"]).expanduser()).resolve())}}
    if destination.parent != base:
        # Do not read task.yaml again relative to the new directory, or duplicate
        # its metric declarations. The exported entries contain its effective fields.
        exported["tasks"] = rebase_export_tasks(collection, base, destination, effective)
    return destination, yaml.safe_dump(exported, sort_keys=False, allow_unicode=True)


def export_auto_config(destination, text):
    try:
        destination.parent.mkdir(parents=True, exist_ok=True)
        with destination.open("x", encoding="utf-8") as stream:
            stream.write(text)
    except FileExistsError as error:
        raise EvalError(f"Config already exists: {destination}; choose a new --write-config path.") from error
    print(f"Saved config: {destination}", file=sys.stderr)


def auto_dry_run(args):
    if args.jobs is not None and args.jobs < 1:
        raise EvalError("--jobs must be at least 1")
    authored = auto_config(args)
    path = (Path.cwd() / "auto.yaml").resolve()
    config, name, collection = resolve_project_config(authored, path.parent, args.profile)
    with ExitStack() as stack:
        result = preflight(config, path.parent, only=set(args.only), credentials=True, probe_standard=True,
                           config_path=path, connections=machine_connections(config, stack), profile_name=name, task_collection=collection)
    if args.write_config:
        try:
            destination = auto_export_destination(args.write_config)
            export = prepare_auto_export(destination, authored, base=path.parent, collection=collection, effective=config)
            if check_passed(result):
                export_auto_config(*export)
        except (EvalError, OSError, ValueError) as error:
            result.issue("--write-config", error)
    return display_check(result, json_output=args.json, only=args.only)


def resume_legacy_auto(plan, existing, config):
    """Recognize the historical profile billing stamp on auto Workflows.

    New plans leave offline Workflows unmetered. For old auto archives only,
    reconstruct that historical field and require an exact manifest fingerprint.
    Never copy arbitrary saved settings or waive changes to pinned inputs.
    """
    if not existing or plan.manifest["fingerprint"] == existing["fingerprint"]:
        return plan
    billing = config.get("_native_usage", {}).get("billing")
    if billing not in ("api", "subscription"):
        return plan
    manifest = deepcopy(plan.manifest)
    changed = False
    for candidate in manifest["candidates"]:
        if candidate.get("kind") == "workflow" and "billing" not in candidate.get("usage", {}):
            candidate.setdefault("usage", {})["billing"] = billing
            changed = True
    if changed:
        manifest["fingerprint"] = json_digest({k: v for k, v in manifest.items() if k != "fingerprint"})
        if manifest["fingerprint"] == existing["fingerprint"]:
            return replace(plan, manifest=manifest)
    return plan


def run_from_config(args: argparse.Namespace) -> tuple[Path, int]:
    if args.jobs is not None and args.jobs < 1:
        raise EvalError("--jobs must be at least 1")
    path = Path.cwd() / "auto.yaml" if args.command == "auto" else evaluation_config_path(args.config)
    authored = auto_config(args) if args.command == "auto" else load_evaluation_config(path)
    run_dir = (args.output or new_run_path(path)).resolve()
    existing = load_manifest(run_dir) if (run_dir / "manifest.json").is_file() else None
    config, name, collection = resolve_project_config(authored, path.parent, args.profile, existing=existing)
    export = (prepare_auto_export(auto_export_destination(args.write_config), authored, base=path.parent, collection=collection, effective=config)
              if args.command == "auto" and args.write_config else None)
    if name:
        print(f"Profile: {name}", file=sys.stderr)
    with ExitStack() as stack:
        connections = machine_connections(config, stack, include_report_agent=not args.prepare_only)
        check = preflight(config, path.parent, existing=existing, only=set(args.only), probe_report=True,
                          credentials=not args.prepare_only, config_path=path, connections=connections, profile_name=name,
                          task_collection=collection)
        if (existing and not args.prepare_only and (run_dir / "resource-leases.json").is_file()
                and (check.plan is None or any(issue["severity"] == "error" for issue in check.issues))):
            with run_lock(run_dir):
                ResourcePool((), check.recovery_hosts).bind(run_dir)
        plan = check.require_plan()
        if args.command == "auto":
            plan = resume_legacy_auto(plan, existing, config)
        if export:
            export_auto_config(*export)
        for issue in check.issues:
            if issue["severity"] == "warning":
                print(f"cap-eval: {issue['field']}: {issue['message']}", file=sys.stderr)
        resources = (ResourcePool(check.hosts, check.recovery_hosts)
                     if plan.manifest.get("quickstart", {}).get("scheduler") else None)
        jobs = args.jobs or (len(check.hosts) if resources is not None else 1)
        print("Plan: " + scale_text(plan_scale(plan.manifest, args.only)) + f"; output: {run_dir}", file=sys.stderr)
        if not args.prepare_only:
            runtimes = sorted({"Docker" if task.get("sandbox") else "host process" for task in plan.manifest["tasks"]})
            if plan.manifest.get("quickstart", {}).get("runner_location") == "local":
                runtimes = ["local Runner + SSH Docker"]
            billing = [f"{row['id']} ({mode})" for row in plan.manifest["candidates"]
                       if not args.only or row["id"] in args.only
                       if (mode := candidate_billing(row, plan.manifest.get("model"))[1]) != "-"]
            print("Candidate runtime: " + ", ".join(runtimes) + "; billing: " + (", ".join(billing) or "no model configured"),
                  file=sys.stderr)
        try:
            return execute_plan(args, plan, run_dir, jobs, resources, worker_connections=connections)
        except KeyboardInterrupt:
            if (run_dir / "manifest.json").is_file():
                print(f'Resume with the same evaluation configuration and options, using -o "{run_dir}".', file=sys.stderr)
                print("Omit --write-config when resuming. Add --retry-infra after fixing an environment failure.", file=sys.stderr)
            raise


def show_candidate_errors(report, run_dir, only=()):
    """Surface observed process failures separately from an ordinary negative verdict."""
    errors = []
    for row in report["matrix"]:
        for name, result in row["results"].items():
            if only and name not in only:
                continue
            timing = result.get("timing") or {}
            status, code = timing.get("candidate_status"), timing.get("candidate_returncode")
            if status == "timeout":
                detail = "timed out"
            elif status == "start_error":
                detail = "could not start"
            elif type(code) is int and code != 0:
                detail = f"exited with code {code}"
            else:
                continue
            errors.append((row, name, result, detail))
    for row, name, result, detail in errors[:5]:
        print(f"Candidate execution: {row['task_id']}/{name} #{row['repeat']} {detail} (verdict: {result['verdict']}).", file=sys.stderr)
        if result.get("record"):
            log = (run_dir / result["record"]).parent / "candidate.stderr.log"
            if log.is_file():
                print(f"  stderr: {log}", file=sys.stderr)
            else:
                print(f"  record: {run_dir / result['record']}", file=sys.stderr)
    if len(errors) > 5:
        print(f"{len(errors) - 5} additional candidate execution abnormalities; see report-latest.md.", file=sys.stderr)


def show_verification_errors(report, run_dir, only=()):
    """Print a bounded stderr excerpt, retaining the complete archived log."""
    selected = [(row, name, result) for row in report["matrix"]
                for name, result in row["results"].items() if not only or name in only]
    errors = [(row, name, result) for row, name, result in selected if result["verdict"] == "verification_error"]
    for row, name, result in errors[:5]:
        print(f"Verification error: {row['task_id']}/{name} #{row['repeat']}: {result.get('reason', 'No verdict')}", file=sys.stderr)
        if not result.get("record"):
            continue
        record_path = run_dir / result["record"]
        attempt = record_path.parent
        execution = read_json(record_path).get("verifier_execution") or {}
        if execution.get("returncode") is not None and "exited with code" not in str(result.get("reason")):
            print(f"  Verifier exit code: {execution['returncode']}", file=sys.stderr)
        if "verdict.json" in str(result.get("reason", "")):
            print('  Script verifiers must write JSON such as {"verdict": "pass"} or {"verdict": "fail", "reason": "..."} '
                  "to CAP_EVAL_VERDICT_FILE. An exit code alone is not a verdict.", file=sys.stderr)
            if (attempt / "verifier.stderr.log").is_file():
                print(f"  Expected verdict file: {attempt / 'verdict.json'}", file=sys.stderr)
        logs = [attempt / "verifier.stderr.log", attempt / "review" / "reviewer.stderr.log"]
        logs.extend(sorted((attempt / "review" / "tools").glob("*/verifier.stderr.log")))
        has_stderr = False
        for log in (log for log in logs if log.is_file()):
            try:
                with log.open("rb") as stream:
                    stream.seek(max(0, log.stat().st_size - 4096))
                    tail = stream.read(4096).decode("utf-8", errors="replace")
                if not tail.strip():
                    print(f"  stderr (empty): {log}", file=sys.stderr)
                    stdout_log = log.with_name(log.name.replace(".stderr.", ".stdout."))
                    if stdout_log.is_file() and stdout_log.stat().st_size:
                        print(f"  stdout: {stdout_log}", file=sys.stderr)
                    continue
                has_stderr = True
                print(f"  stderr: {log}", file=sys.stderr)
                for line in tail.splitlines()[-8:]:
                    print("    " + "".join(c if c.isprintable() or c == "\t" else "?" for c in line)[:600], file=sys.stderr)
            except OSError:
                print(f"  stderr (could not read): {log}", file=sys.stderr)
        if not has_stderr:
            print(f"  No verifier stderr details; see the original record: {record_path}", file=sys.stderr)
    if len(errors) > 5:
        print(f"{len(errors) - 5} additional verification errors; see report.json.", file=sys.stderr)
    if errors:
        print("Fix the verifier and start a new run. Failed verification is not a candidate failure and does not trigger candidate retries.", file=sys.stderr)
    return 2 if selected and all(result["verdict"] not in ("pass", "fail") for _, _, result in selected) else 0


def result_summary_text(row):
    if row["missing_runs"] == row["planned_runs"]:
        scope = " (outside --only selection)" if row.get("outside_execution_scope") else ""
        return f"{row['id']}: not run ({row['planned_runs']} trials planned){scope}"
    return (f"{row['id']}: {row['passed_runs']}/{row['planned_runs']} passed, {row['failed_runs']} failed, "
            f"{row['pending_runs']} pending, {row.get('verification_error_runs', 0)} verification errors, "
            f"{row['infra_error_runs']} infra errors, {row['missing_runs']} missing")


def execute_plan(args, plan, run_dir, jobs, resource_pool, *, worker_connections=None):
    unknown = set(args.only) - {c["id"] for c in plan.manifest["candidates"]}
    if unknown:
        raise EvalError(f"Unknown --only candidate: {', '.join(sorted(unknown))}")
    if not args.prepare_only:
        for task in plan.manifest["tasks"]:
            if task.get("backend") != "benchflow" and not (task.get("verifier") or task.get("reviewer")):
                raise EvalError(f"Task {task['id']} requires an automatic verifier")
    for source, _ in plan.sources.values():
        if source is not None and source.is_dir() and run_dir.is_relative_to(source):
            raise EvalError(f"Run directory must be outside pinned task input: {source}")
    run_dir.mkdir(parents=True, exist_ok=True)
    with run_lock(run_dir):
        prepare_run(plan, run_dir)
        from .reporting.author import CONFIG
        if plan.report_agent is None:
            (run_dir / CONFIG).unlink(missing_ok=True)
        else:
            write_json(run_dir / CONFIG, plan.report_agent)
        if not args.prepare_only:
            scope_path = run_dir / "execution-scope.json"
            selected = set(args.only) or {c["id"] for c in plan.manifest["candidates"]}
            if scope_path.is_file():
                selected.update(read_json(scope_path)["selected"])
            write_json(scope_path, {"manifest_fingerprint": plan.manifest["fingerprint"], "selected": sorted(selected)})
            progress = TerminalProgress(sys.stderr) if sys.stderr.isatty() else None
            waits = run_trials(run_dir, plan, retry_infra=args.retry_infra, only=set(args.only), jobs=jobs,
                               progress=progress, resource_pool=resource_pool, worker_connections=worker_connections)
            for blocked in waits:
                unit = blocked.get("resource_unit", "card(s)")
                print(f"cap-eval: {blocked['task']}/{blocked['candidate']} #{blocked['repeat']} "
                      f"waited for {blocked['cards']} {unit}: {blocked['reason']}", file=sys.stderr)
            if resource_pool is not None:
                if resource_pool.reservations:
                    print(f"cap-eval: {len(resource_pool.reservations)} lease(s) need host-side cleanup. "
                          "Resume this run when the hosts can confirm container cleanup.", file=sys.stderr)
                    for token, detail in resource_pool.cleanup_errors.items():
                        print(f"cap-eval: {resource_pool.reservations[token]['host']} ({token[:8]}): {detail}",
                              file=sys.stderr)
        report_path = write_report(run_dir, plan.manifest, offline=args.prepare_only and plan.report_agent is not None)
        report = read_json(run_dir / "report.json")
        rows = report["candidates"]
        if not args.prepare_only:
            print("Results: " + "; ".join(result_summary_text(r) for r in rows), file=sys.stderr)
            from .reporting.decision import decision_text
            if decision := report.get("single_run_decision"):
                if len(rows) > 1:
                    print(decision_text(decision) + f" ({decision['grade']})", file=sys.stderr)
            print(f"Latest overview: {run_dir / 'report-latest.md'}", file=sys.stderr)
        if not args.prepare_only:
            show_candidate_errors(report, run_dir, set(args.only))
        code = 0 if args.prepare_only else show_verification_errors(report, run_dir, set(args.only))
        if code:
            print("Evaluation produced no valid verdicts; see report-latest.md for details.", file=sys.stderr)
        return report_path, code


def update_run(args: argparse.Namespace) -> Path:
    run_dir = args.run_dir.resolve()
    author = None
    offline = getattr(args, "offline", False)
    standard_only = getattr(args, "standard", False)
    if args.command == "report":
        if args.agent:
            from .planning.report_metrics import report_agent_profile
            author = report_agent_profile({**{"agent": args.agent, "image": args.image, "model": args.model},
                                           **({"host": args.host} if args.host else {})})
        elif any((args.image, args.model, args.host)):
            raise EvalError("--image, --model and --host require --agent")
    if args.command == "report" and args.output:
        destination = args.output.resolve()
        if destination.is_relative_to(run_dir):
            raise EvalError("Use a report output directory outside the source run")
        destination.mkdir(parents=True, exist_ok=True)
        prices = load_prices(args.prices) if args.prices else None
        with run_lock(destination):
            return write_report(run_dir, load_manifest(run_dir), prices=prices, destination=destination,
                                exploratory=args.exploratory, author=author, offline=offline, standard_only=standard_only)
    with run_lock(run_dir):
        manifest = load_manifest(run_dir)
        if author is not None:
            from .reporting.author import CONFIG
            write_json(run_dir / CONFIG, author)
        if args.command == "analyze-failures":
            from .execution.failure_analysis import analyze_failures
            analyze_failures(run_dir, manifest, args)
        if args.command == "import":
            count = import_results(run_dir, manifest, args.envelope)
            print(f"Imported {count} result(s).")
        prices = load_prices(args.prices) if getattr(args, "prices", None) else None
        return write_report(run_dir, manifest, prices=prices, exploratory=getattr(args, "exploratory", False),
                            author=author, offline=offline, standard_only=standard_only)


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


def software_config_command(args):
    path = software_path()
    if args.config_command == "init":
        print(f"Created {init_software(path)}; edit profiles, then run cap-eval config check.")
        return 0
    if args.config_command == "use":
        print(f"Default profile: {use_profile(args.name, path)} ({path})")
        return 0
    data, exists = load_software(path)
    if args.config_command == "show":
        print(f"Software config: {path}" + ("" if exists else " (built-in defaults; run config init to edit)"))
        if args.profile:
            name, profile = selected_profile(data, args.profile)
            data = {"default_profile": data["default_profile"], "profiles": {name: profile}}
        print(yaml.safe_dump(data, sort_keys=False, allow_unicode=True), end="")
        return 0
    name, _ = selected_profile(data, args.profile)
    return display_check(profile_preflight(name, path), json_output=args.json)


def profile_preflight(name, path, *, interactive=None):
    data, _ = load_software(path)
    _, selected = selected_profile(data, name)
    # A synthetic plan probes both candidate and reviewer infrastructure, never invokes a model.
    with tempfile.TemporaryDirectory(prefix="cap-eval-profile-") as directory:
        base = Path(directory)
        task = base / "tasks" / "probe"
        task.mkdir(parents=True)
        (task / "prompt.md").write_text("Profile check only; do not execute.", encoding="utf-8")
        (base / "acceptance.md").write_text("Profile check only.", encoding="utf-8")
        verifier = {"kind": "agent", "rubric": "acceptance.md"}
        if selected.get("usage", {}).get("metering") == "codex-host-subscription":
            (base / "verify.py").write_text("pass", encoding="utf-8")
            verifier = {"kind": "script", "path": "./verify.py"}
        config, name, collection = resolve_project_config({"candidates": [{"kind": "agent"}], "tasks": {"directory": "tasks"},
                                                          "verifier": verifier}, base, name, path=path)
        with ExitStack() as stack:
            result = preflight(config, base, probe_standard=True, probe_devices=True,
                               connections=machine_connections(config, stack, interactive=interactive),
                               profile_name=name, task_collection=collection)
        return result


def main(argv: list[str] | None = None) -> int:
    parser = create_parser()
    args = parser.parse_args(argv)
    if args.command == "auto" and args.json and not args.dry_run:
        parser.error("auto --json requires --dry-run")
    saved_key = ""
    original_key = os.environ.get(OPENAI_KEY_NAME)
    uses_api = (args.command in ("check", "run", "auto", "analyze-failures", "import")
                or (args.command == "report" and not args.standard and not args.offline)
                or (args.command == "config" and args.config_command == "check"))
    if not original_key and uses_api:
        try:
            saved_key = read_saved_openai_key()
            if saved_key:
                os.environ[OPENAI_KEY_NAME] = saved_key
        except (EvalError, OSError, ValueError):
            print("cap-eval: could not read the saved OpenAI API key.", file=sys.stderr)
    try:
        if args.command == "config":
            return software_config_command(args)
        if args.command == "init":
            project = init_project(args.directory, args.template)
            if args.template == "script":
                print(f"Created {project}; the offline example runs unchanged (no credentials or Docker).")
            else:
                print(f"Created {project}; edit eval.yaml, tasks and acceptance files for your evaluation.")
            print(f'Next: cap-eval check "{project / "eval.yaml"}"')
            print(f'Then: cap-eval run "{project / "eval.yaml"}"')
            print("Open the report path printed after the run.")
            return 0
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
            if result["status"] == "incompatible":
                print("Comparison report is available; incompatible conditions prevent controlled comparison. --exploratory cannot override hard conflicts.", file=sys.stderr)
                return 2
            if not args.exploratory and result["status"] != "compatible":
                print("Comparison report is available, but strict comparability was not established. "
                      "Use --exploratory to display permitted observational differences (not a controlled comparison).", file=sys.stderr)
                return 2
            return 0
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
        if args.command == "ui":
            from .ui.server import serve_ui
            serve_ui(
                args.workspace,
                config_path=args.config,
                runs_root=args.runs_dir,
                host=args.host,
                port=args.port,
                open_browser=not args.no_browser,
            )
            return 0
        if args.command == "check":
            return check_command(args)
        if args.command == "auto" and args.dry_run:
            return auto_dry_run(args)
        if args.command in ("run", "auto"):
            report_path, exit_code = run_from_config(args)
        else:
            report_path, exit_code = update_run(args), 0
        if (not (args.command == "report" and args.standard) and report_path.suffix == ".md"
                and (latest := report_path.parent / "report-latest.md").is_file()):
            report_path = latest
    except (EvalError, OSError, ValueError) as exc:
        print(f"cap-eval: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("cap-eval: interrupted", file=sys.stderr)
        return 130
    finally:
        if saved_key:
            if original_key is None:
                os.environ.pop(OPENAI_KEY_NAME, None)
            else:
                os.environ[OPENAI_KEY_NAME] = original_key
    print(report_path)
    return exit_code
