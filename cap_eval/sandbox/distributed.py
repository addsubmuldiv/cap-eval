"""Two or more logical training nodes on one Docker daemon."""

from contextlib import contextmanager, ExitStack
from . import runtime_defaults as policy
from dataclasses import dataclass
import json
from pathlib import Path
import re
import shutil
import socketserver
import subprocess
import tempfile
import threading
import time
from uuid import uuid4

from ..storage import EvalError, read_json, write_json


LABEL = "org.capeval.distributed"
BROKER_PATH = "/opt/capeval/job.sock"
CLIENT_PATH = "/usr/local/bin/capeval-job"
MAX_REQUEST = 32768


class TrainingBrokerError(EvalError):
    """An infrastructure failure while executing a job on the workers."""


def validate_pool(pool):
    if isinstance(pool, dict) and pool.get("backend") == "ssh-docker":
        from .distributed_ssh import validate_ssh_pool
        validate_ssh_pool(pool)
        return
    if not isinstance(pool, dict) or pool.keys() != {"backend", "worker_image", "workers"}:
        raise EvalError("multinode requires backend, worker_image, and workers")
    if pool["backend"] != "local-docker":
        raise EvalError("multinode.backend must be local-docker or ssh-docker")
    image, workers = pool["worker_image"], pool["workers"]
    if not isinstance(image, str) or not image or image.startswith("-") or any(c.isspace() for c in image):
        raise EvalError("multinode.worker_image must name a local worker image")
    if (not isinstance(workers, list) or len(workers) < 2
            or any(not isinstance(name, str) or not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,62}", name) for name in workers)
            or len(set(workers)) != len(workers)):
        raise EvalError("multinode.workers must list at least two distinct lowercase logical node names")


def compile_group(pool, request, wait_seconds, image_id, *, frozen_image=None, connections=None):
    validate_pool(pool)
    if not isinstance(request, dict) or request.keys() != {"nodes", "devices_per_node", "accelerator"}:
        raise EvalError("distributed requires nodes, devices_per_node, and accelerator")
    nodes = request["nodes"]
    minimum = 1 if pool["backend"] == "ssh-docker" else 2
    if type(nodes) is not int or nodes < minimum:
        raise EvalError(f"distributed.nodes must be an integer of at least {minimum}")
    if nodes > len(pool["workers"]):
        raise EvalError(f"Requested {nodes} nodes but the Profile offers {len(pool['workers'])}")
    if pool["backend"] == "ssh-docker":
        from .distributed_ssh import compile_ssh_group
        return compile_ssh_group(pool, request, wait_seconds, frozen_image, connections)
    if request["accelerator"] != "simulated" or type(request["devices_per_node"]) is not int or request["devices_per_node"] != 1:
        raise EvalError("local-docker uses accelerator: simulated and exactly one logical device per node")
    return {**pool, **request, "worker_image": image_id(pool["worker_image"]), "wait_seconds": wait_seconds}


def docker(args, *, contention=False):
    result = subprocess.run(["docker", *args], capture_output=True, text=True, errors="replace", timeout=30)
    if result.returncode:
        if contention and "container name" in result.stderr.lower() and "already in use" in result.stderr.lower():
            return None
        raise EvalError(f"Distributed Docker {args[0]}: {result.stderr.strip() or result.stdout.strip()}")
    return result.stdout.strip()


def containers(token, role):
    return docker(["ps", "-aq", "--filter", f"label={LABEL}={token}",
                   "--filter", f"label={LABEL}.role={role}"]).splitlines()


def remove_containers(token, role):
    if owned := containers(token, role):
        docker(["rm", "-f", *owned])
    if containers(token, role):
        raise EvalError(f"Distributed lease {token} still has {role} containers")


def clean_lease(path):
    token = read_json(path)["token"]
    if not isinstance(token, str) or not re.fullmatch(r"[a-f0-9]{32}", token):
        raise EvalError(f"Invalid distributed lease journal: {path}")
    remove_containers(token, "worker")
    for network in docker(["network", "ls", "-q", "--filter", f"label={LABEL}={token}"]).splitlines():
        docker(["network", "rm", network])
    remove_containers(token, "reservation")
    path.unlink()


def recover(run_dir, connections=None):
    for path in (run_dir / "distributed-leases").glob("*.json"):
        if read_json(path).get("backend") == "ssh-docker":
            from .distributed_ssh import clean_ssh_lease
            clean_ssh_lease(path, connections)
        else:
            clean_lease(path)


class Group:
    def __init__(self, spec, journal):
        self.spec = spec
        self.token = uuid4().hex
        self.path = journal / f"{self.token}.json"
        self.network = f"capeval-training-{self.token}"
        self.nodes = []

    def labels(self, role):
        return ["--label", f"{LABEL}={self.token}", "--label", f"{LABEL}.role={role}"]

    def claim(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        write_json(self.path, {"token": self.token})
        ready = False
        try:
            # Stable order avoids each contender continually taking a different first slot.
            for node in sorted(self.spec["workers"]):
                result = docker(["create", "--pull=never", "--name", f"capeval-node-{node}",
                                 *self.labels("reservation"), "--network", "none", "--entrypoint", "/bin/true",
                                 self.spec["worker_image"]], contention=True)
                if result is None:
                    continue
                self.nodes.append(node)
                if len(self.nodes) == self.spec["nodes"]:
                    docker(["network", "create", "--internal", "--label", f"{LABEL}={self.token}", self.network])
                    ready = True
                    return True
            return False
        finally:
            if not ready:
                self.release()

    def release(self):
        clean_lease(self.path)
        self.nodes.clear()

    def receipt(self):
        return {"backend": "local-docker", "lease_id": self.token, "accelerator": "simulated",
                "worker_image": self.spec["worker_image"], "nodes": tuple(self.nodes), "devices_per_node": 1}

    def topology(self):
        return {**self.receipt(), "nodes": [{"name": node, "index": index, "devices": [0], "address": f"node-{index}"}
                                           for index, node in enumerate(self.nodes)], "master": "node-0:29400"}

    @contextmanager
    def worker_job(self, snapshot, argv, job, deadline):
        stack = ExitStack()
        try:
            workers = []
            sandbox = policy.prepare({"container": getattr(self, "runtime_policy", {})}, training=True)
            for index, node in enumerate(self.nodes):
                env = {**policy.cache_env(sandbox), **worker_env(self.topology(), index, job),
                       "HOME": "/home/capeval", "TMPDIR": "/tmp"}
                env.update(CUDA_VISIBLE_DEVICES="", ASCEND_RT_VISIBLE_DEVICES="")
                from .command_sandbox import bind
                uid, gid = snapshot.stat().st_uid, snapshot.stat().st_gid
                output = snapshot.parent / f"output-{index}"
                output.mkdir()
                args = ["create", "--pull=never", *self.labels("worker"), *worker_flags(uid, gid, sandbox=sandbox),
                        *policy.cache_mount(stack, sandbox, uid, gid),
                        "--network", self.network, "--network-alias", f"node-{index}",
                        *bind(snapshot, "/workspace"), *bind(output, "/output", writable=True), *env_flags(env), "--entrypoint", argv[0],
                        self.spec["worker_image"], *argv[1:]]
                workers.append(Worker(node, docker(args)))
            yield workers
        finally:
            try:
                remove_containers(self.token, "worker")
            finally:
                stack.close()


def worker_flags(uid, gid, *, sandbox):
    from .command_sandbox import container_limit_flags
    return ["--read-only", "--cap-drop=ALL", "--security-opt=no-new-privileges",
            *container_limit_flags(sandbox), *policy.home_flags(sandbox, uid, gid),
            "--user", f"{uid}:{gid}", "--workdir", "/workspace"]


def env_flags(env):
    return [value for key, item in env.items() for value in ("--env", f"{key}={item}")]


def worker_env(topology, index, job):
    node = topology["nodes"][index]
    master, port = topology["master"].rsplit(":", 1)
    return {"CAP_EVAL_NODE": node["name"], "CAP_EVAL_NODE_INDEX": str(index), "CAP_EVAL_JOB_ID": job,
            "CAP_EVAL_NODES": str(len(topology["nodes"])), "CAP_EVAL_DEVICES_PER_NODE": str(topology["devices_per_node"]),
            "CAP_EVAL_TRAIN_ADDRESS": node["address"], "CAP_EVAL_RENDEZVOUS": topology["master"],
            "CAP_EVAL_TRAINING_OUTPUT": "/output",
            "CAP_EVAL_NODE_ADDRESSES": json.dumps([item["address"] for item in topology["nodes"]]),
            "MASTER_ADDR": master, "MASTER_PORT": port, "NODE_RANK": str(index)}


@dataclass(frozen=True)
class Worker:
    name: str
    container: str
    remote: object = None

    def start(self):
        command = ["docker", "start", "-a", self.container]
        if self.remote:
            # Merge diagnostics remotely so an attach error reaches the node log too.
            return self.remote.spawn(["sh", "-c", 'exec "$@" 2>&1', "capeval", *command])
        return subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                text=True, errors="replace")

    def state(self):
        run = self.remote.docker if self.remote else docker
        details = run(["inspect", "-f", "{{.State.Status}} {{.State.ExitCode}}", self.container]).split()
        if len(details) != 2 or not details[1].isdigit():
            raise EvalError(f"Worker {self.name} returned an invalid container status")
        return details[0], int(details[1])


def wait_for_group(spec, run_dir, on_wait, *, connections=None):
    deadline = time.monotonic() + spec["wait_seconds"]
    warned = False
    if spec.get("backend") == "ssh-docker":
        from .distributed_ssh import SSHGroup
        group = SSHGroup(spec, run_dir / "distributed-leases", connections)
    else:
        group = Group(spec, run_dir / "distributed-leases")
    while True:
        if group.claim():
            return group
        if time.monotonic() >= deadline:
            return None
        if not warned:
            on_wait()
            warned = True
        time.sleep(1 if spec.get("backend") == "ssh-docker" else 0.25)


class TrainingPhase:
    def __init__(self, group, context, phase, timeout):
        self.group = group
        self.context = context
        self.phase = phase
        self.deadline = time.monotonic() + timeout
        self.cancelled = threading.Event()
        self.busy = threading.Lock()
        self.log_lock = threading.Lock()
        self.infrastructure_error = None
        self.remote_workspace = None

    def run(self, argv, emit):
        if not self.busy.acquire(blocking=False):
            raise ValueError("A training job is already running for this phase")
        try:
            return self.run_workers(argv, emit)
        finally:
            self.busy.release()

    def run_workers(self, argv, emit):
        group = self.group
        processes = []
        readers = []
        job = uuid4().hex

        def log(line):
            with self.log_lock:
                with (self.context.attempt_dir / "distributed.log").open("a", encoding="utf-8") as stream:
                    stream.write(f"[{self.phase} {job[:8]}] {line}\n")
                emit({"line": line})

        def stream(process, node):
            with process.stdout:
                for line in process.stdout:
                    if isinstance(line, bytes):
                        line = line.decode("utf-8", errors="replace")
                    log(f"[{node}] {line.rstrip()}")

        # Copy only the candidate workspace; the private verifier files and broker never enter the snapshot.
        with tempfile.TemporaryDirectory(prefix="capeval-training-") as directory:
            snapshot = Path(directory) / "workspace"
            if self.remote_workspace:
                remote, path = self.remote_workspace
                remote.download_dir(path, snapshot)
            else:
                shutil.copytree(self.context.workspace, snapshot, symlinks=True)
            try:
                with group.worker_job(snapshot, argv, job, self.deadline) as workers:
                    for worker in workers:
                        process = worker.start()
                        processes.append(process)
                        reader = threading.Thread(target=stream, args=(process, worker.name))
                        reader.start()
                        readers.append(reader)
                    pending = list(zip(workers, processes, strict=True))
                    while pending:
                        for worker, process in list(pending):
                            attach_status = process.poll()
                            if attach_status is None:
                                continue
                            state, code = worker.state()
                            if state != "exited":
                                if worker.remote and attach_status == 255:
                                    raise EvalError(f"Lost the SSH training stream from {worker.name}")
                                raise EvalError(f"Worker {worker.name} lost its Docker job (container state: {state})")
                            if code != 0:
                                log(f"[{worker.name}] exited with code {code}; stopping the job")
                                return code if 0 < code <= 125 else 1
                            pending.remove((worker, process))
                        if pending and (self.cancelled.is_set() or time.monotonic() >= self.deadline):
                            log("Job cancelled or reached phase deadline")
                            return 124
                        if pending:
                            time.sleep(0.05)
                    return 0
            finally:
                for process in processes:
                    try:
                        process.wait(timeout=2)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait()
                for reader in readers:
                    reader.join()


@contextmanager
def training_broker(group, context, phase, timeout, *, remote=None, remote_dir=None):
    """Expose a scoped local socket; neither the workspace nor the candidate mounts Docker."""
    phase_job = TrainingPhase(group, context, phase, timeout)

    def handle(payload, write):
        def emit(value):
            try:
                write(json.dumps(value).encode() + b"\n")
            except OSError:
                pass  # The archive keeps receiving logs after a client detaches.

        try:
            if len(payload) > MAX_REQUEST:
                raise ValueError("Training request exceeds the size limit")
            request = json.loads(payload)
            if request == {"op": "env"}:
                emit({"topology": group.topology(), "exit": 0})
                return
            argv = request.get("argv") if isinstance(request, dict) and request.get("op") == "run" else None
            if not isinstance(argv, list) or not argv or any(not isinstance(x, str) or "\0" in x for x in argv):
                raise ValueError("Training request requires a command argument list")
            emit({"exit": phase_job.run(argv, emit)})
        except (TypeError, ValueError) as error:
            emit({"line": str(error), "exit": 2})
        except (OSError, EvalError, subprocess.SubprocessError) as error:
            phase_job.infrastructure_error = str(error)
            emit({"line": str(error), "exit": 125})

    if remote:
        from .ssh_broker import remote_broker

        phase_job.remote_workspace = remote, f"{remote_dir}/workspace"
        with remote_broker(remote, f"{remote_dir}/job.sock", MAX_REQUEST, handle) as endpoint:
            try:
                yield endpoint, phase_job
            finally:
                phase_job.cancelled.set()
        if phase_job.infrastructure_error:
            raise TrainingBrokerError(phase_job.infrastructure_error)
        return

    class Handler(socketserver.StreamRequestHandler):
        def handle(self):
            self.connection.settimeout(2)
            try:
                payload = self.rfile.readline(MAX_REQUEST + 1)
            except (TimeoutError, ConnectionError):
                return
            if payload:
                handle(payload, self.wfile.write)

    with tempfile.TemporaryDirectory(prefix="capeval-job-") as directory:
        endpoint = Path(directory) / "job.sock"
        with socketserver.ThreadingUnixStreamServer(str(endpoint), Handler) as server:
            server_thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.1})
            server_thread.start()
            try:
                yield endpoint, phase_job
            finally:
                phase_job.cancelled.set()
                server.shutdown()
                server_thread.join()
        if phase_job.infrastructure_error:
            raise TrainingBrokerError(phase_job.infrastructure_error)
