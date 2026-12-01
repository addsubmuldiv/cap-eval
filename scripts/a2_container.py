"""Run the remote A2 candidate or verifier in its own network-disabled Docker container."""

from contextlib import ExitStack
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import tarfile
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from cap_eval import sandbox_network


def mount(source, target, *, writable=False):
    return ["--mount", f"type=bind,src={source},dst={target}" + ("" if writable else ",readonly")]


def stage_sources(root, destination, workflow, revisions):
    expected = {"mindspeed": {"mindspeed"}, "cannbot": {"cannbot", "cannbot-skills", "cannbot-knowledge"}}
    if set(revisions) != expected[workflow]:
        raise ValueError("The A2 recipe is missing a frozen source")
    for name, revision in revisions.items():
        if not re.fullmatch(r"[0-9a-f]{40}", revision):
            raise ValueError("An exact source revision is required")
        target = destination / name
        target.mkdir(parents=True)
        with tempfile.TemporaryFile() as archive:
            subprocess.run(["git", "-C", str(root / "sources" / name), "archive", revision], stdout=archive, check=True)
            archive.seek(0)
            with tarfile.open(fileobj=archive) as files:
                files.extractall(target, filter="data")


def container_command(root, trial, device, image, phase):
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", image):
        raise ValueError("An immutable CAP_EVAL_A2_IMAGE is required")
    job = root / "trials" / trial
    name = f"capeval-{trial}-{phase}"
    argv = ["docker", "run", "--pull=never", "--rm", "--init", "--interactive", "--name", name,
            "--label", f"capeval.attempt={trial}", "--network", "none", "--read-only",
            "--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--pids-limit", "4096",
            "--tmpfs", "/tmp:exec,mode=1777", "--shm-size", "1g", "--user", f"{os.getuid()}:{os.getgid()}"]
    nodes = [Path(f"/dev/davinci{device}"), *map(Path, ("/dev/davinci_manager", "/dev/devmm_svm", "/dev/hisi_hdc"))]
    for node in nodes:
        argv += ["--device", str(node)]
    for group in sorted({p.stat().st_gid for p in nodes}):
        argv += ["--group-add", str(group)]
    for path in [Path("/usr/local/Ascend"), Path("/etc/ascend_install.info"),
                 *(root / p for p in ("venv", "node", "node-tools", "bin", "host-libs", "native-tools"))]:
        if path.exists():
            argv += mount(path.resolve(), path)
    path = ":".join([str(root / p) for p in ("venv/bin", "node-tools/node_modules/.bin", "node/bin", "bin")])
    argv += ["--env", "PATH=" + path + ":/usr/local/bin:/usr/bin:/bin", "--env", "ASCEND_RT_VISIBLE_DEVICES=0",
             "--env", "PYTHONNOUSERSITE=1", "--env", "PYTHONDONTWRITEBYTECODE=1"]
    if (root / "native-tools/usr/lib/git-core").is_dir():
        argv += ["--env", f"GIT_EXEC_PATH={root}/native-tools/usr/lib/git-core"]
    if (root / "host-libs").is_dir():
        argv += ["--env", f"LD_LIBRARY_PATH={root}/host-libs"]
    return job, name, argv


def run(action, root, trial, device, image, args):
    suite = root / "payload/benchmarks/a2"
    verify = action == "verify"
    job, name, docker = container_command(root, trial, device, image, "verify" if verify else "candidate")
    work = job / "workspace"
    with ExitStack() as stack:
        docker += mount(suite / "fixture", "/opt/suite/fixture")
        if verify:
            workflow = args[0]
            if workflow:
                subprocess.run(["bash", suite / "workflow.sh", "--collect", workflow, work], check=False)
            submitted = work / "submission.py"
            if submitted.is_file() and not submitted.is_symlink():
                shutil.copyfile(submitted, job / "delivery/submission.py")
            out = job / "verifier-output"
            out.mkdir()
            docker += mount(job / "delivery", "/delivery") + mount(suite / "verify.py", "/opt/suite/verify.py")
            docker += mount(out, "/results", writable=True) + ["--env", "HOME=/tmp", "--workdir", "/tmp"]
            command = ["python", "/opt/suite/verify.py", "--submission", "/delivery/submission.py",
                       "--output", "/results/verdict.json"]
            duration = 240
        else:
            workflow, model, port, duration, auth, revision_spec, *command = args
            duration, port = int(duration), int(port)
            home = job / "home"
            docker += mount(work, work, writable=True) + mount(home, home, writable=True)
            docker += mount(job / "prompt.md", job / "prompt.md") + ["--env", f"HOME={home}", "--workdir", str(work)]
            if workflow:
                sources = job / "sources"
                stage_sources(root, sources, workflow, json.loads(revision_spec))
                docker += mount(sources, sources, writable=True)
                docker += mount(suite / "workflow.sh", "/opt/suite/workflow.sh")
                command = ["bash", "/opt/suite/workflow.sh", workflow, str(work), str(sources), model,
                           str(job / "prompt.md")]
            else:
                shutil.copytree(suite / "fixture", work / "reference")
            model_socket = stack.enter_context(sandbox_network.model_socket(relay_port=port or None))
            docker += mount(model_socket, sandbox_network.SOCKET) + mount(Path(sandbox_network.__file__), sandbox_network.SCRIPT)
            if port:
                token = sys.stdin.readline().strip()
                if not token:
                    raise ValueError("Missing trial model token")
                os.environ["ANTHROPIC_AUTH_TOKEN"] = token
                docker += ["--env", "ANTHROPIC_AUTH_TOKEN"]
            elif auth:
                path = Path(auth).resolve(strict=True)
                if not path.is_file():
                    raise ValueError("Codex authentication file is missing")
                (home / ".codex").mkdir(mode=0o700)
                docker += mount(path, home / ".codex/auth.json")
            command = ["python3", sandbox_network.SCRIPT, "relay" if port else "codex", *command]
        bootstrap = ('envfile=/usr/local/Ascend/cann/set_env.sh; '
                     '[ -f "$envfile" ] || envfile=/usr/local/Ascend/ascend-toolkit/set_env.sh; '
                     'source "$envfile" || exit 70; exec "$@"')
        docker += ["--entrypoint", "/bin/bash", image, "-c", bootstrap, "capeval",
                   "timeout", "-k", "8s", f"{duration}s", *command]
        stdin = stack.enter_context((job / "prompt.md").open("rb")) if not verify and not workflow else subprocess.DEVNULL
        try:
            result = subprocess.run(docker, stdin=stdin, timeout=duration + 45)
        finally:
            subprocess.run(["docker", "rm", "-f", name], capture_output=True, timeout=15)
        if verify:
            receipt = out / "verdict.json"
            if receipt.is_symlink() or not receipt.is_file():
                raise OSError("The isolated A2 verifier did not return a regular verdict file")
            value = json.loads(receipt.read_text())
            (job / "precision.json").write_text(json.dumps(value, allow_nan=False))
        return 70 if result.returncode == 125 else result.returncode


if __name__ == "__main__":
    def stopped(signum, frame):
        raise SystemExit(128 + signum)
    for sig in (signal.SIGHUP, signal.SIGTERM):
        signal.signal(sig, stopped)
    try:
        action, root, trial, device, image, *args = sys.argv[1:]
        sys.exit(run(action, Path(root), trial, device, image, args))
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
        print(f"A2 container: {error}", file=sys.stderr)
        sys.exit(70)
