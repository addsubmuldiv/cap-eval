"""Validate and isolate external host-adapter controllers via their declared contracts."""

from __future__ import annotations

import hashlib
import importlib.util
import os
from pathlib import Path
import runpy
import sys

if __name__ == "__main__" and not __package__:
    # The runner starts this exact installed file with python -I; its cwd is a task fixture.
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    __package__ = "cap_eval.adapters"

from ..storage import EvalError, checked_mode, file_digest


def regular_file(path: Path) -> Path:
    lexical = Path(os.path.abspath(path))
    try:
        if lexical.resolve(strict=True) != lexical or not lexical.is_file():
            raise EvalError(f"Expected an ordinary host adapter file: {path}")
        checked_mode(lexical)
    except OSError as error:
        raise EvalError(f"Missing host adapter file: {path}") from error
    return lexical


def contract_path(script: Path) -> Path:
    return script.with_name(f"{script.stem}_contract.py")


def load_contract(script: Path):
    script = regular_file(script)
    spec_file = regular_file(contract_path(script))
    module_name = f"cap_eval._adapter_contract_{hashlib.sha256(str(spec_file).encode()).hexdigest()[:16]}"
    spec = importlib.util.spec_from_file_location(module_name, spec_file)
    if spec is None or spec.loader is None:
        raise EvalError(f"Cannot load host adapter contract: {spec_file}")
    module = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(module)
    except Exception as error:
        raise EvalError(f"Invalid host adapter contract {spec_file}: {error}") from error
    adapter_name = getattr(module, "ADAPTER_NAME", None)
    controls = getattr(module, "CONTROLS", None)
    pass_env = getattr(module, "PASS_ENV", None)
    checker = getattr(module, "check_arguments", None)
    if (not isinstance(adapter_name, str) or not adapter_name
            or not isinstance(controls, (tuple, list)) or not all(isinstance(item, str) for item in controls)
            or not isinstance(pass_env, (set, frozenset, tuple, list)) or not all(isinstance(item, str) for item in pass_env)
            or not callable(checker)):
        raise EvalError(f"Incomplete host adapter contract: {spec_file}")
    return module


def adapter_runtime_options(script: Path) -> dict:
    contract = load_contract(script)
    return {
        "managed_metering": tuple(getattr(contract, "MANAGED_METERING", ())),
        "candidate_only_env": tuple(getattr(contract, "CANDIDATE_ONLY_ENV", ())),
        "candidate_home_defaults": dict(getattr(contract, "CANDIDATE_HOME_DEFAULTS", {})),
        "host_system_env": {k: tuple(v) for k, v in dict(getattr(contract, "HOST_SYSTEM_ENV", {})).items()},
    }


def validate_adapter(name, candidates, task, config_dir):
    if not isinstance(name, str) or not name:
        raise EvalError(f"Unknown host adapter: {name}")
    script = None
    entries = []
    for candidate in [None, *candidates]:
        phase = "candidate" if candidate is not None else "verify"
        argv = candidate["entry"] if candidate is not None else task["verifier"]
        if (not isinstance(argv, list) or len(argv) < 3 or argv[0] not in ("{python}", sys.executable)
                or not all(isinstance(arg, str) for arg in argv)):
            raise EvalError(f"The {name} adapter requires the CapEval Python interpreter and script")
        command = Path(argv[1].replace("{root}", str(config_dir)).replace("{config_dir}", str(config_dir)))
        if not command.is_absolute():
            raise EvalError(f"The {name} entry must refer to its actual adapter script")
        resolved = regular_file(command)
        if script is not None and resolved != script:
            raise EvalError(f"All {name} entries must use one host adapter script")
        script = resolved
        entries.append((argv[2:], phase, candidate))

    contract = load_contract(script)
    if contract.ADAPTER_NAME != name:
        raise EvalError(f"Adapter contract {contract.ADAPTER_NAME!r} does not match declared adapter {name!r}")
    for args, phase, candidate in entries:
        contract.check_arguments(args, phase, candidate)

    if set(task.get("pass_env", [])) - set(contract.PASS_ENV):
        raise EvalError(f"Unrecognized environment passthrough for the {name} adapter")
    pins = {Path(os.path.abspath(config_dir / pin["path"])): pin["sha256"] for pin in task.get("pinned_files", [])}
    required = {contract_path(script), *(Path(os.path.abspath(script.parent / item)) for item in contract.CONTROLS)}
    for control in sorted(required):
        actual = regular_file(control)
        if pins.get(actual) != file_digest(actual):
            raise EvalError(f"The {name} adapter requires its pinned control: {control.name}")
    validate_task = getattr(contract, "validate_task", None)
    if callable(validate_task):
        validate_task(task, config_dir, script.parent)


def trusted_adapter_argv(name, expanded_argv):
    if not isinstance(name, str) or not name or len(expanded_argv) < 3 or expanded_argv[0] != sys.executable:
        raise EvalError("Invalid host adapter invocation")
    script = regular_file(Path(expanded_argv[1]))
    contract = load_contract(script)
    if contract.ADAPTER_NAME != name:
        raise EvalError(f"Adapter contract {contract.ADAPTER_NAME!r} does not match declared adapter {name!r}")
    args = expanded_argv[2:]
    contract.check_arguments(args, args[0])
    return [sys.executable, "-I", str(Path(__file__).resolve()), str(script), *args]


def main():
    if not sys.flags.isolated or len(sys.argv) < 3:
        raise SystemExit("Use the isolated CapEval host adapter launcher")
    script = regular_file(Path(sys.argv[1]))
    args = sys.argv[2:]
    contract = load_contract(script)
    contract.check_arguments(args, args[0])
    sys.path.insert(0, str(script.parent))
    sys.argv = [str(script), *args]
    runpy.run_path(str(script), run_name="__main__")


if __name__ == "__main__":
    main()
