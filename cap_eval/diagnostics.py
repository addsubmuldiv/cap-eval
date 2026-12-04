"""Read optional candidate diagnostics independently of evaluation results."""

from pathlib import Path
import stat

from .storage import EvalError, checked_mode, read_json

MAX_DIAGNOSTICS = 64 * 1024


def normalize_candidate_diagnostics(value):
    if not isinstance(value, dict):
        return {}
    result = {}
    if type(count := value.get("review_rejections")) is int and 0 <= count < 2**63:
        result["review_rejections"] = count
    if type(first_pass := value.get("first_pass")) is bool:
        result["first_pass"] = first_pass
    return result


def read_candidate_diagnostics(path: Path):
    mode = checked_mode(path)
    if not stat.S_ISREG(mode) or path.stat().st_size > MAX_DIAGNOSTICS:
        raise EvalError("Invalid candidate diagnostics file")
    value = read_json(path)
    if not isinstance(value, dict):
        raise EvalError("Candidate diagnostics must be an object")
    result = normalize_candidate_diagnostics(value)
    if invalid := (value.keys() & {"review_rejections", "first_pass"}) - result.keys():
        raise EvalError(f"Invalid candidate diagnostics: {', '.join(sorted(invalid))}")
    return result


def candidate_diagnostics(path: Path, execution: dict):
    if not path.exists() and not path.is_symlink():
        return
    try:
        if result := read_candidate_diagnostics(path):
            execution["diagnostics"] = result
    except (EvalError, OSError, ValueError, RecursionError) as error:
        execution["diagnostics_warning"] = str(error)
