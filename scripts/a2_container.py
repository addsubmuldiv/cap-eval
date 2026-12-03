"""Run the remote A2 candidate or verifier in its own network-disabled Docker container."""

from contextlib import ExitStack, contextmanager
import csv
import io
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
import time
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from cap_eval.sandbox import sandbox_network
if __package__:
    from . import a2_runtime
else:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import a2_runtime


def mount(source, target, *, writable=False):
    fields = ["type=bind", f"src={source}", f"dst={target}"]
    if not writable:
        fields.append("readonly")
    stream = io.StringIO()
    csv.writer(stream, lineterminator="\n").writerow(fields)
    return ["--mount", stream.getvalue().rstrip("\n")]


def runtime_source(root, path):
    source = path.resolve(strict=True)
    for name in ("trials", "payload", "sources"):
        private = (root / name).resolve()
        if private.is_relative_to(source) or source.is_relative_to(private):
            raise ValueError(f"Runtime dependency overlaps private A2 data: {path}")
    return source


def python_prefix(root):
    venv = (root / "venv").resolve(strict=True)
    executable = (venv / "bin/python").resolve(strict=True)
    if executable.parent.name != "bin" or not executable.is_file():
        raise ValueError("A2 venv/bin/python must point to a Python installation's bin directory")
    prefix = executable.parent.parent
    if prefix == venv:
        # Some virtual environments copy the executable and record the external stdlib in pyvenv.cfg.
        config = venv / "pyvenv.cfg"
        settings = dict(line.split("=", 1) for line in config.read_text().splitlines() if "=" in line) if config.is_file() else {}
        home_bin = next((Path(value.strip()) for key, value in settings.items() if key.strip() == "home"), None)
        if home_bin is None or home_bin.resolve(strict=True).parent == venv:
            return None
        prefix = home_bin.resolve(strict=True).parent
    if prefix in (Path("/usr"), Path("/usr/local")):
        return None  # Use the compatible system installation in the pinned image.
    source = runtime_source(root, prefix)
    if (Path.home().resolve().is_relative_to(source) or source.parent in (Path("/home"), Path("/Users"))
            or not any(source.glob("lib*/python[0-9]*.[0-9]*/os.py"))):
        raise ValueError(f"Expected a dedicated Python prefix containing the standard library: {source}")
    return source


def python_prefix_mounts(root):
    prefix = python_prefix(root)
    return mount(prefix, prefix) if prefix else []


def runtime_bindings(root, phase):
    names = ["venv", "host-libs"]
    if phase == "candidate":
        names.extend(("node", "node-tools", "bin", "native-tools"))
    paths = [Path("/usr/local/Ascend"), Path("/etc/ascend_install.info"), *(root / p for p in names)]
    bindings = [(runtime_source(root, path), path) for path in paths if path.exists()]
    if prefix := python_prefix(root):
        bindings.append((prefix, prefix))
    return bindings


def extract_source(archive, directory):
    # Git archives contain ordinary files, directories and links. Restrict extraction on
    # older host Pythons that predate tarfile's data filter (including Python 3.9.9).
    directory = directory.resolve()
    for member in archive:
        relative = Path(member.name)
        path = directory / relative
        if relative.is_absolute() or ".." in relative.parts or not path.parent.resolve().is_relative_to(directory):
            raise ValueError(f"Invalid entry in the pinned A2 source: {member.name}")
        if member.isdir():
            path.mkdir(exist_ok=True)
        elif member.isreg():
            with archive.extractfile(member) as reader, path.open("xb") as writer:
                shutil.copyfileobj(reader, writer)
            path.chmod(0o755 if member.mode & 0o111 else 0o644)
        elif (member.issym() and not Path(member.linkname).is_absolute()
              and (path.parent / member.linkname).resolve().is_relative_to(directory)):
            path.symlink_to(member.linkname)
        else:
            raise ValueError(f"Unsupported entry in the pinned A2 source: {member.name}")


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
                extract_source(files, target)


def container_command(root, trial, device, image, phase):
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", image) or not device.isdecimal():
        raise ValueError("An immutable CAP_EVAL_A2_IMAGE and numeric device are required")
    inspection = subprocess.run(["docker", "image", "inspect", "--format", "{{.Id}}", image],
                                capture_output=True, text=True, timeout=15)
    if inspection.returncode or inspection.stdout.strip() != image:
        raise RuntimeError(f"The exact A2 image {image} is unavailable locally: {inspection.stderr.strip()}")
    name = f"capeval-{trial}-{phase}"
    argv = ["docker", "create", "--name", name, "--label", f"capeval.attempt={trial}",
            "--network", "none", "--read-only", "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
            "--pids-limit", "4096", "--tmpfs", "/tmp:exec,mode=1777", "--shm-size", "1g",
            "--user", f"{os.getuid()}:{os.getgid()}"]
    if phase != "grade":
        nodes = [Path(f"/dev/davinci{device}"), *map(Path, ("/dev/davinci_manager", "/dev/devmm_svm", "/dev/hisi_hdc"))]
        for node in nodes:
            argv += ["--device", str(node)]
        for group in sorted({p.stat().st_gid for p in nodes}):
            argv += ["--group-add", str(group)]
    for source, destination in runtime_bindings(root, phase):
        argv += mount(source, destination)
    search = ["venv/bin"]
    if phase == "candidate":
        search.extend(("node-tools/node_modules/.bin", "node/bin", "bin"))
    path = ":".join(str(root / p) for p in search)
    argv += ["--env", "PATH=" + path + ":/usr/local/bin:/usr/bin:/bin", "--env", "ASCEND_RT_VISIBLE_DEVICES=0",
             "--env", "USER=capeval", "--env", "LOGNAME=capeval", "--env", "TORCHINDUCTOR_CACHE_DIR=/tmp/torchinductor",
             "--env", "PYTHONNOUSERSITE=1", "--env", "PYTHONDONTWRITEBYTECODE=1"]
    for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "FTP_PROXY", "NO_PROXY"):
        argv += ["--env", key + "=", "--env", key.lower() + "="]
    if phase == "candidate" and (root / "native-tools/usr/lib/git-core").is_dir():
        argv += ["--env", f"GIT_EXEC_PATH={root}/native-tools/usr/lib/git-core"]
    if (root / "host-libs").is_dir():
        argv += ["--env", f"LD_LIBRARY_PATH={root}/host-libs"]
    return name, argv


BOOTSTRAP = ('envfile=/usr/local/Ascend/cann/set_env.sh; '
             '[ -f "$envfile" ] || envfile=/usr/local/Ascend/ascend-toolkit/set_env.sh; '
             'source "$envfile" || exit 70; exec "$@"')


def remove_container(name):
    result = subprocess.run(["docker", "rm", "-f", name], capture_output=True, text=True, timeout=20)
    if result.returncode and "no such container" not in result.stderr.lower():
        raise RuntimeError(f"Could not remove A2 container {name}: {result.stderr.strip()}")


def run_offline(root, trial, device, image, role, mounts, command, timeout):
    name, docker = container_command(root, trial, device, image, role)
    docker += mounts + ["--env", "HOME=/tmp", "--workdir", "/tmp", "--entrypoint", "/bin/bash", image,
                        "-c", BOOTSTRAP, "capeval", *command]
    try:
        subprocess.run(docker, stdout=subprocess.DEVNULL, check=True, timeout=30)
        try:
            subprocess.run(["docker", "start", "--attach", name], stdin=subprocess.DEVNULL, timeout=timeout)
        except subprocess.TimeoutExpired:
            if role == "worker":
                return 124
            raise
        state = subprocess.check_output(["docker", "inspect", "--format", "{{.State.Status}} {{.State.ExitCode}}",
                                         name], text=True, timeout=15).strip()
        status, _, code = state.partition(" ")
        if status != "exited" or not code.isdecimal():
            raise RuntimeError(f"A2 {role} container did not exit normally: {state}")
        return int(code)
    finally:
        remove_container(name)


def write_result(path, value):
    path.write_text(json.dumps(value, allow_nan=False, indent=2) + "\n", encoding="utf-8")


def diagnostic(output):
    if isinstance(output, bytes):
        output = output.decode("utf-8", "replace")
    output = (output or "").strip()
    return output if len(output) <= 12000 else output[:4000] + "\n[truncated]\n" + output[-8000:]


def measure_runtime(root, trial, device, image, launcher=None):
    host, hardware = a2_runtime.host_device(device)
    common = set(runtime_bindings(root, "worker"))
    mounts = [{"source": str(src), "target": str(dst), "used_by_verifier": (src, dst) in common}
              for src, dst in runtime_bindings(root, "candidate")]
    name, create = container_command(root, trial + "-probe", device, image, "candidate")
    command = ["docker", "run", "--rm", *create[2:]]
    command += mount(root / "payload/scripts/a2_runtime.py", "/opt/capeval-check/a2_runtime.py")
    command += mount(root / "payload/benchmarks/a2/verify.py", "/opt/capeval-check/verify.py")
    command += ["--env", "HOME=/tmp", "--workdir", "/tmp", "--entrypoint", "/bin/bash", image,
                "-c", BOOTSTRAP, "capeval", "python", "-P", "/opt/capeval-check/a2_runtime.py"]
    if launcher:
        command.append(launcher)
    try:
        result = subprocess.run(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                encoding="utf-8", errors="replace", timeout=60)
    except subprocess.TimeoutExpired as error:
        try:
            remove_container(name)
        finally:
            raise RuntimeError(f"A2 device/runtime probe timed out: {diagnostic(error.output)}") from error
    except BaseException:
        remove_container(name)
        raise
    if result.returncode:
        raise RuntimeError(f"A2 device/runtime probe exited {result.returncode}: {diagnostic(result.stdout)}")
    records = [json.loads(line.removeprefix(a2_runtime.PREFIX)) for line in result.stdout.splitlines()
               if line.startswith(a2_runtime.PREFIX)]
    if (len(records) != 1 or not isinstance(records[0], dict) or records[0].get("tensor_check") != "pass"
            or records[0].get("triton_backend") not in ("ascend", "npu") or not records[0].get("device_name")):
        raise RuntimeError("A2 runtime probe did not confirm its NPU operation and Triton backend")
    return {"coverage": "partial", "method": a2_runtime.METHOD, "image": image,
            "host": host, "device": hardware, "mounts": mounts, "runtime": records[0]}


@contextmanager
def checked_environment(root, trial, device, image, phase, path, expected=None, launcher=None):
    evidence = {"phase": phase, "status": "failed"}

    def sample(label):
        start = time.monotonic()
        try:
            value = measure_runtime(root, f"{trial}-{phase}-{label}", device, image, launcher)
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as error:
            raise RuntimeError(f"A2 {phase} {label} runtime check: {error}") from error
        finally:
            evidence[label + "_seconds"] = time.monotonic() - start
        evidence[label] = value
        return value

    try:
        before = sample("before")
        if expected is not None and a2_runtime.identity_digest(before) != expected:
            raise RuntimeError(f"A2 host runtime or device changed before {phase}")
        try:
            yield before
        finally:
            after = sample("after")
            if after != before:
                changed = ", ".join(k for k in before if after.get(k) != before[k])
                raise RuntimeError(f"A2 host runtime or device changed during {phase}: {changed}")
            evidence["status"] = "matched"
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as error:
        evidence["reason"] = str(error)
        raise
    finally:
        write_result(path, evidence)


def run_verifier(root, trial, device, image, submitted, verdict, expected=None, launcher=None):
    identity = None
    try:
        with checked_environment(root, trial, device, image, "verifier", verdict.with_suffix(".runtime.json"),
                                 expected, launcher) as identity:
            path = submitted() if callable(submitted) else submitted
            code = grade_submission(root, trial, device, image, path, verdict)
        value = json.loads(verdict.read_text(encoding="utf-8"))
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as error:
        code = 2
        value = {"verdict": "infra_error", "reason": str(error), "evidence_trust": "independent",
                 "violations": [{"code": "verification_environment", "detail": str(error)}]}
    if identity is not None:
        value["host_dependencies"] = identity
    write_result(verdict, value)
    return code


def grade_submission(root, trial, device, image, submitted, verdict):
    suite = root / "payload/benchmarks/a2"
    if submitted.is_symlink() or not submitted.is_file() or submitted.stat().st_size > 4 * 1024 * 1024:
        write_result(verdict, {"verdict": "fail", "evidence_trust": "independent", "violations": [
            {"code": "missing_submission", "detail": "Expected one regular submission.py of at most 4 MiB"}]})
        return 1
    with tempfile.TemporaryDirectory(prefix="capeval-a2-verifier-") as staging:
        stage = Path(staging)
        inputs, expected, outputs, results = [stage / name for name in ("inputs", "expected", "outputs", "results")]
        for path in (inputs, expected, outputs, results):
            path.mkdir(mode=0o700)
        verifier = mount(suite / "verify.py", "/opt/suite/verify.py")
        controller = ["python", "-P", "/opt/suite/verify.py"]
        prepare = verifier + mount(suite / "fixture", "/opt/suite/fixture") + mount(inputs, "/inputs", writable=True)
        prepare += mount(expected, "/expected", writable=True) + mount(results, "/results", writable=True)
        status = run_offline(root, trial, device, image, "prepare", prepare,
                             [*controller, "--prepare", "--inputs", "/inputs", "--expected", "/expected",
                              "--output", "/results/verdict.json"], 60)
        if not status:
            worker = mount(suite / "submission_worker.py", "/opt/worker.py") + mount(submitted, "/delivery/submission.py")
            worker += mount(inputs, "/inputs") + mount(outputs, "/outputs", writable=True)
            code = run_offline(root, trial, device, image, "worker", worker,
                               ["python", "-P", "/opt/worker.py", "--submission", "/delivery/submission.py",
                                "--inputs", "/inputs", "--outputs", "/outputs"], 175)
            grader = verifier + mount(expected, "/expected") + mount(outputs, "/outputs") + mount(results, "/results", writable=True)
            status = run_offline(root, trial, device, image, "grade", grader,
                                 [*controller, "--grade", "--expected", "/expected", "--outputs", "/outputs",
                                  "--worker-code", str(code), "--output", "/results/verdict.json"], 45)
        receipt = results / "verdict.json"
        if receipt.is_symlink() or not receipt.is_file() or receipt.stat().st_size > 4 * 1024 * 1024:
            raise RuntimeError("The trusted A2 controller did not produce a verdict")
        value = json.loads(receipt.read_text(encoding="utf-8"))
        if value.get("verdict") not in {"pass", "fail", "infra_error"}:
            raise RuntimeError("Invalid verdict from the trusted A2 controller")
        write_result(verdict, value)
        return status


def collect(job, suite, workflow):
    work = job / "workspace"
    if workflow:
        subprocess.run(["bash", suite / "workflow.sh", "--collect", workflow, work], check=False, timeout=20)
    source = work / "submission.py"
    target = job / "delivery/submission.py"
    target.unlink(missing_ok=True)
    if source.is_file() and not source.is_symlink() and source.stat().st_size <= 4 * 1024 * 1024:
        shutil.copyfile(source, target)
    return target


class CandidateTiming:
    """The remote controller spans both probes, setup, the agent dispatch and cleanup."""

    def __init__(self):
        self.started = time.monotonic()
        self.agent_start = self.agent_end = self.teardown_start = None
        self.model_channel_exposed = False

    def receipt(self, trial, device, image):
        now = time.monotonic()
        dispatched = self.agent_start is not None
        teardown = self.agent_end if dispatched else self.teardown_start
        if teardown is None:
            teardown = now
        setup_end = self.agent_start if dispatched else teardown
        return {"schema_version": 1, "trial": trial, "device": device, "image": image,
                "agent_dispatched": dispatched, "model_channel_exposed": self.model_channel_exposed,
                "setup_seconds": setup_end - self.started,
                "agent_wall_seconds": teardown - self.agent_start if dispatched else 0,
                "teardown_seconds": now - teardown}


def run_candidate(root, trial, device, image, args, timing):
    suite, job = root / "payload/benchmarks/a2", root / "trials" / trial
    work, home = job / "workspace", job / "home"
    workflow, model, port_value, duration, auth, revision_spec, *cli = args
    seconds, port = int(duration), int(port_value)
    name, docker = container_command(root, trial, device, image, "candidate")
    try:
        with ExitStack() as stack:
            docker += mount(work, work, writable=True) + mount(home, home, writable=True)
            docker += mount(job / "prompt.md", job / "prompt.md") + ["--env", f"HOME={home}", "--workdir", str(work)]
            if workflow:
                sources = job / "sources"
                stage_sources(root, sources, workflow, json.loads(revision_spec))
                docker += mount(sources, sources, writable=True) + mount(suite / "fixture", "/opt/suite/fixture")
                docker += mount(suite / "workflow.sh", "/opt/suite/workflow.sh")
                recipe = [workflow, str(work), str(sources), model, str(job / "prompt.md")]
                setup = ["bash", "/opt/suite/workflow.sh", "--setup", *recipe]
                cli = ["bash", "/opt/suite/workflow.sh", "--agent", *recipe]
            else:
                setup = None
                shutil.copytree(suite / "fixture", work / "reference")
            token_env = {}
            socket = stack.enter_context(sandbox_network.model_socket(relay_port=port or None))
            docker += mount(socket, sandbox_network.SOCKET) + mount(Path(sandbox_network.__file__), sandbox_network.SCRIPT)
            if port:
                token = sys.stdin.readline().strip()
                if not token:
                    raise ValueError("Missing trial model token")
                token_env["ANTHROPIC_AUTH_TOKEN"] = token
                docker += ["--env", "ANTHROPIC_AUTH_TOKEN"]
            elif auth:
                path = Path(auth).resolve(strict=True)
                if not path.is_file():
                    raise ValueError("Codex authentication file is missing")
                (home / ".codex").mkdir(mode=0o700)
                docker += mount(path, home / ".codex/auth.json")
            docker += ["--entrypoint", "/bin/sleep", image, "infinity"]
            subprocess.run(docker, stdout=subprocess.DEVNULL, env={**os.environ, **token_env}, check=True, timeout=30)
            subprocess.run(["docker", "start", name], stdout=subprocess.DEVNULL, check=True, timeout=30)
            invoke = ["docker", "exec", "-i", name, "/bin/bash", "-c", BOOTSTRAP, "capeval", "python",
                      sandbox_network.SCRIPT, "relay" if port else "codex"]
            if setup:
                # Workflow installers can reach the metered relay even before the agent starts.
                timing.model_channel_exposed = True
                subprocess.run([*invoke, *setup], stdin=subprocess.DEVNULL, check=True, timeout=150)
            stdin = stack.enter_context((job / "prompt.md").open("rb")) if not workflow else subprocess.DEVNULL
            timing.model_channel_exposed = True
            timing.agent_start = time.monotonic()
            try:
                status = subprocess.run([*invoke, *cli], stdin=stdin, timeout=seconds).returncode
            except subprocess.TimeoutExpired:
                status = 124
            finally:
                timing.agent_end = time.monotonic()
        return status
    finally:
        timing.teardown_start = time.monotonic()
        remove_container(name)


def main(argv):
    action, root_value, *args = argv
    root = Path(root_value)
    if action == "standalone-verify":
        device, image, submitted, verdict = args
        return run_verifier(root, "standalone-" + uuid4().hex, device, image, Path(submitted), Path(verdict))
    trial, device, image, *options = args
    if action == "candidate":
        job = root / "trials" / trial
        timing = CandidateTiming()
        try:
            launcher = "claude" if options[0] else options[6]
            with checked_environment(root, trial, device, image, "candidate", job / "candidate-runtime.json", launcher=launcher):
                return run_candidate(root, trial, device, image, options, timing)
        finally:
            write_result(job / "candidate-timing.json", timing.receipt(trial, device, image))
    if action == "verify":
        job = root / "trials" / trial
        expected = options[1] if len(options) > 1 else None
        launcher = options[2] if len(options) > 2 else None
        def submitted():
            return collect(job, root / "payload/benchmarks/a2", options[0])
        return run_verifier(root, trial, device, image, submitted, job / "precision.json", expected, launcher)
    raise ValueError("Unknown A2 container action")


if __name__ == "__main__":
    def stopped(signum, frame):
        raise SystemExit(128 + signum)
    for sig in (signal.SIGHUP, signal.SIGTERM):
        signal.signal(sig, stopped)
    try:
        sys.exit(main(sys.argv[1:]))
    except (OSError, RuntimeError, ValueError, KeyError, subprocess.SubprocessError) as error:
        print(f"A2 container: {error}", file=sys.stderr)
        sys.exit(70)
