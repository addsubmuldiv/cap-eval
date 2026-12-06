"""Extract CapEval entry-point contracts without running or sending project code."""

import ast
from pathlib import Path, PurePosixPath, PureWindowsPath


CONTRACT_VARIABLES = {
    "CAP_EVAL_WORKSPACE", "CAP_EVAL_VERDICT_FILE", "CAP_EVAL_PROMPT_FILE", "CAP_EVAL_ARTIFACT",
}


def _env_keys(node: ast.AST) -> set[str]:
    keys = set()
    for part in ast.walk(node):
        if (isinstance(part, ast.Subscript) and isinstance(part.ctx, ast.Load)
                and ast.unparse(part.value) in {"os.environ", "environ"}):
            key = part.slice
        elif (isinstance(part, ast.Call) and part.args
              and ast.unparse(part.func) in {"os.getenv", "getenv", "os.environ.get", "environ.get"}):
            key = part.args[0]
        else:
            continue
        if isinstance(key, ast.Constant) and isinstance(key.value, str) and key.value in CONTRACT_VARIABLES:
            keys.add(key.value)
    return keys


def _artifact_directories(project: Path, directories: list[str], tree: ast.AST, aliases: set[str]) -> list[str]:
    required = set()
    for node in ast.walk(tree):
        if (isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div)
                and isinstance(node.left, ast.Name) and node.left.id in aliases
                and isinstance(node.right, ast.Constant) and isinstance(node.right.value, str)):
            value = node.right.value
            path = PurePosixPath(value)
            if path.parts and ".." not in path.parts and not PureWindowsPath(value).anchor and "\\" not in value:
                required.add(path)
    if not required:
        return []

    matches = []
    for directory in directories:
        root = project / directory
        try:
            if all((root / path).resolve(strict=True).is_relative_to(root) for path in required):
                matches.append(directory)
        except (OSError, RuntimeError):
            continue
    return matches


def python_contracts(project: Path, paths: list[str]) -> dict:
    directories = [path[:-1] for path in paths if path.endswith("/")]
    scripts = [path for path in paths if path.lower().endswith(".py") and len(PurePosixPath(path).parts) <= 2]
    contracts = {}
    for script in scripts[:32]:
        try:
            with (project / script).open("rb") as stream:
                source = stream.read(128 * 1024 + 1)
            if len(source) > 128 * 1024:
                continue
            tree = ast.parse(source)
        except (OSError, SyntaxError, ValueError):
            continue
        keys = _env_keys(tree)
        if not keys:
            continue
        aliases = {}
        for node in ast.walk(tree):
            if isinstance(node, ast.Assign):
                bindings = _env_keys(node.value)
                for target in node.targets:
                    if isinstance(target, ast.Name):
                        aliases.setdefault(target.id, set()).update(bindings)

        contract = {"reads": sorted(keys)}
        if "CAP_EVAL_ARTIFACT" in keys:
            artifact_aliases = {name for name, bindings in aliases.items() if "CAP_EVAL_ARTIFACT" in bindings}
            contract["artifact_directories"] = _artifact_directories(project, directories, tree, artifact_aliases)
        if "CAP_EVAL_VERDICT_FILE" in keys:
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute) or node.func.attr != "write_text":
                    continue
                target = node.func.value
                target_keys = aliases.get(target.id, set()) if isinstance(target, ast.Name) else _env_keys(target)
                if "CAP_EVAL_VERDICT_FILE" in target_keys and any(
                    isinstance(part, ast.Call) and ast.unparse(part.func) in {"json.dumps", "dumps"}
                    for arg in node.args for part in ast.walk(arg)
                ):
                    contract["writes_verdict_json"] = True
                    break
        contracts[script] = contract
    return contracts
