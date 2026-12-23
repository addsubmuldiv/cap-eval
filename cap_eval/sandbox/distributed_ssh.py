"""Cross-host training with CapEval's existing fenced physical-device leases."""

from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, ExitStack
from . import runtime_defaults as policy
from ipaddress import IPv4Address
import logging
import os
import re
import subprocess
from uuid import uuid4

from ..planning.config import normalize_sandbox
from ..storage import EvalError, read_json, write_json
from .command_sandbox import apply_init_shell, bind, create_container, resolve_device_gids
from .distributed import Worker, env_flags, worker_env, worker_flags
from .remote_docker import LEGACY_WORK_ROOT, parse_remote_host
from .resource_pool import (
    Card, Host, Lease, allocated_keys, clear_lease, device_flags, infiniband_device_paths, probe_host,
    selected_sandbox, try_lease, verify_visible,
)


FAULTS = (EvalError, OSError, ValueError, subprocess.SubprocessError)
LOGGER = logging.getLogger(__name__)
DEFAULT_PORT = 29400
PROBE_NETWORK = """
import json, os, socket, threading, time
addr = os.environ['CAP_EVAL_TRAIN_ADDRESS']
peers = [host for host in json.loads(os.environ['CAP_EVAL_NODE_ADDRESSES']) if host != addr]
port = int(os.environ['MASTER_PORT'])
token = os.environ['CAP_EVAL_JOB_ID'].encode()
deadline = time.monotonic() + 12
failures = []

def accept(server):
    try:
        received = 0
        while received < len(peers) and time.monotonic() < deadline:
            try:
                connection, _ = server.accept()
            except TimeoutError:
                continue
            with connection:
                connection.settimeout(1)
                with connection.makefile('rb') as incoming:
                    if incoming.readline(40).rstrip() == token:
                        connection.sendall(token + b'\\n')
                        received += 1
        if received != len(peers):
            failures.append(f'Only {received}/{len(peers)} peers connected to {addr}:{port}')
    except OSError as error:
        failures.append(str(error))

with socket.socket() as server:
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server.bind((addr, port))
    server.listen(len(peers))
    server.settimeout(0.3)
    receiver = threading.Thread(target=accept, args=(server,), daemon=True)
    receiver.start()
    for peer in peers:
        while time.monotonic() < deadline:
            try:
                with socket.create_connection((peer, port), timeout=0.5) as connection:
                    connection.sendall(token + b'\\n')
                    with connection.makefile('rb') as incoming:
                        if incoming.readline(40).rstrip() == token:
                            break
            except OSError:
                pass
            time.sleep(0.1)
        else:
            failures.append(f'Could not reach {peer}:{port} from {addr}')
    receiver.join(timeout=max(0, deadline - time.monotonic()) + 1)
if failures or receiver.is_alive():
    raise SystemExit('; '.join(failures) or 'Training network probe did not finish')
print(f'{addr}:{port} reached {len(peers)} training peers', flush=True)
"""


def validate_ssh_pool(pool):
    required = {"backend", "worker_image", "workers"}
    options = {"rendezvous_port", "mounts", "shm_size", "init_shell"}
    if not required <= pool.keys() or pool.keys() - required - options:
        raise EvalError("SSH training pool requires backend, worker_image and workers; optional: rendezvous_port, mounts, shm_size, init_shell")
    image, workers = pool["worker_image"], pool["workers"]
    if not isinstance(image, str) or not image or image.startswith("-") or any(char.isspace() for char in image):
        raise EvalError("multinode.worker_image must name the training image available on remote workers")
    port = pool.get("rendezvous_port", DEFAULT_PORT)
    if type(port) is not int or not 1024 <= port <= 65535:
        raise EvalError("multinode.rendezvous_port must be an integer between 1024 and 65535")
    if not isinstance(workers, list) or not workers:
        raise EvalError("List at least one SSH training worker")
    ssh_hosts, addresses = set(), set()
    for node in workers:
        if not isinstance(node, dict) or not {"ssh", "train_address"} <= node.keys() or node.keys() - {"ssh", "train_address", "ssh_credential_ref"}:
            raise EvalError("Each SSH training worker requires ssh and train_address, with an optional SSH credential reference")
        remote = parse_remote_host(node["ssh"], user_config=True)
        if "ssh_credential_ref" in node:
            reference = node["ssh_credential_ref"]
            if not isinstance(reference, str) or not re.fullmatch(r"[0-9a-f]{32}", reference) or "@" not in remote.target:
                raise EvalError("Saved worker passwords require an explicit SSH username and a valid credential reference")
        address = node["train_address"]
        try:
            if not isinstance(address, str):
                raise ValueError()
            ip = IPv4Address(address)
        except ValueError as error:
            raise EvalError(f"{node['ssh']}: train_address must be a training-network IPv4 address") from error
        if ip.is_loopback or ip.is_unspecified or ip.is_multicast or ip.is_link_local:
            raise EvalError(f"{node['ssh']}: use an IPv4 address reachable from the other training workers")
        if node["ssh"] in ssh_hosts or address in addresses:
            raise EvalError("Training SSH hosts and training addresses must be distinct")
        ssh_hosts.add(node["ssh"])
        addresses.add(address)
    worker_options(pool)


def worker_options(pool):
    normalized = normalize_sandbox({key: pool[key] for key in ("mounts", "shm_size", "init_shell") if key in pool},
                                   "multinode", require_image=False)
    return {key: value for key, value in normalized.items() if key != "network"}


def host_for(node, connections=None):
    address = node["ssh"]
    if reference := node.get("ssh_credential_ref"):
        remote = (connections or {}).get((address, reference))
        if remote is None:
            raise EvalError(f"The saved SSH session is not configured for {address}")
        return Host(address, remote)
    remote = (connections or {}).get(address)
    if isinstance(remote, Exception):
        raise remote
    return Host(address, remote or parse_remote_host(address, user_config=True))


def compatible_cards(cards, vendor, *, free=False, excluded=()):
    if vendor == "cpu":
        return {("cpu", ""): []}
    groups = defaultdict(list)
    for card in cards:
        if card.vendor == vendor and card.key not in excluded and (card.state == "free" or not free and card.state == "busy"):
            groups[(card.vendor, card.driver)].append(card)
    return groups


def inspect_workers(pool, request, *, image, probe_program=True, connections=None):
    count = request["devices_per_node"]
    vendor = request["accelerator"]
    options = worker_options(pool)

    def probe(node):
        try:
            host = host_for(node, connections)
            status = probe_host(host, image, inspect_cards=vendor != "cpu", programs=("python3",) if probe_program else (), sandbox=options)
            if probe_program and "python3" not in status.programs:
                raise EvalError("python3 is missing from the training image")
            if not any(len(cards) >= count for cards in compatible_cards(status.cards, vendor).values()):
                raise EvalError(f"fewer than {count} healthy {vendor} cards with a common driver version")
            return node, status, None
        except FAULTS as exc:
            return node, None, str(exc)

    with ThreadPoolExecutor(max_workers=min(8, len(pool["workers"]))) as executor:
        return list(executor.map(probe, pool["workers"]))


def compile_ssh_group(pool, request, wait_seconds, frozen_image, connections=None):
    count = request["devices_per_node"]
    accelerator = request["accelerator"]
    if accelerator not in ("cpu", "nvidia", "ascend") or type(count) is not int or (count != 0 if accelerator == "cpu" else count < 1):
        raise EvalError("SSH workers use accelerator: cpu with devices_per_node: 0, or nvidia/ascend with a positive card count")
    results = inspect_workers(pool, request, image=frozen_image or pool["worker_image"], connections=connections)
    capacity = defaultdict(set)
    by_identity = {}
    for node, status, _ in results:
        if status:
            if status.identity in by_identity:
                raise EvalError(f"{node['ssh']} and {by_identity[status.identity]} point to the same Docker host")
            by_identity[status.identity] = node["ssh"]
            for kind, cards in compatible_cards(status.cards, request["accelerator"]).items():
                if len(cards) >= count:
                    capacity[(status.image, *kind)].add(status.identity)
    image = next((key[0] for key, ids in sorted(capacity.items()) if len(ids) >= request["nodes"]), None)
    if image is None:
        largest = max(map(len, capacity.values()), default=0)
        reasons = "; ".join(f"{node['ssh']}: {str(issue)[:300]}" for node, _, issue in results if issue)
        requirement = " (CPU only)" if accelerator == "cpu" else f" × {count} matching {accelerator} cards"
        raise EvalError(f"Need {request['nodes']} distinct SSH nodes{requirement} "
                        f"with the same image and driver; found {largest}. {reasons}".strip())
    return {**pool, **request, "worker_image": image, "rendezvous_port": pool.get("rendezvous_port", DEFAULT_PORT),
            "wait_seconds": wait_seconds, **worker_options(pool)}


def stage_path(root, name):
    if not re.fullmatch(r"capeval-training-[0-9a-f]{32}", name):
        raise EvalError("Invalid distributed staging directory")
    return f"{root.rstrip('/')}/{name}"


def clean_node(entry, connections=None):
    host = host_for(entry, connections)
    clear_lease(host, entry["token"], entry["keys"], entry["identity"])
    if stages := entry.get("stages"):
        root = host.remote.work_directory(create=True) if entry.get("private_work_directory") else LEGACY_WORK_ROOT
        for name in stages:
            host.remote.run(["rm", "-rf", "--", stage_path(root, name)], timeout=30)


def clean_ssh_lease(path, connections=None):
    document = read_json(path)
    pending = []
    failures = []
    for entry in reversed(document["leases"]):
        try:
            clean_node(entry, connections)
        except FAULTS as error:
            pending.append(entry)
            failures.append(f"{entry['ssh']}: {error}")
    if failures:
        write_json(path, {**document, "leases": pending})
        raise EvalError("Unconfirmed distributed cleanup: " + "; ".join(failures))
    path.unlink()


class SSHGroup:
    def __init__(self, spec, journal, connections=None):
        self.spec = spec
        self.token = uuid4().hex
        self.path = journal / f"{self.token}.json"
        self.selected = []
        self.entries = []
        self.connections = connections
        self.last_probe_issue = None

    @property
    def nodes(self):
        return [node["ssh"] for node, _, _ in self.selected]

    def save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        write_json(self.path, {"backend": "ssh-docker", "token": self.token, "leases": self.entries})

    def claim(self):
        results = inspect_workers(self.spec, self.spec, image=self.spec["worker_image"], probe_program=False,
                                  connections=self.connections)
        count, needed = self.spec["devices_per_node"], self.spec["nodes"]
        if len({status.identity for _, status, _ in results if status}) < needed:
            details = "; ".join(f"{node['ssh']}: {issue}" for node, _, issue in results if issue)
            if details != self.last_probe_issue:
                LOGGER.warning("Waiting for %s healthy SSH training workers. %s", needed, details)
                self.last_probe_issue = details
            return False
        self.last_probe_issue = None
        options = defaultdict(list)
        seen = set()
        for node, status, issue in results:
            if issue or status.identity in seen:
                continue
            seen.add(status.identity)
            try:
                locked = allocated_keys(status.host) if count else ()
            except FAULTS:
                continue
            for kind, cards in compatible_cards(status.cards, self.spec["accelerator"], free=True, excluded=locked).items():
                if len(cards) >= count:
                    options[kind].append((node, status, cards))
        self.save()
        ready = False
        try:
            for choices in options.values():
                if len(choices) < needed:
                    continue
                for node, status, cards in sorted(choices, key=lambda item: item[1].identity):
                    if self.claim_node(node, status, cards, count) and len(self.selected) == needed:
                        ready = True
                        return True
                self.release()
                self.save()
            return False
        finally:
            if not ready and self.path.is_file():
                self.release()

    def claim_node(self, node, status, cards, count):
        # The same host-side lock transaction fences both the exact devices and the job's TCP port.
        port = Card("capeval-training-port", str(self.spec["rendezvous_port"]), -1, "", "", "free")
        requested = [*cards, port]
        token = uuid4().hex
        entry = {**node, "token": token, "identity": status.identity, "keys": [item.key for item in requested], "stages": []}
        self.entries.append(entry)
        self.save()
        claim = try_lease(status.host, requested, count + 1, token, status.identity, required=port.key)
        if claim is None:
            self.entries.remove(entry)
            self.save()
            return False
        entry["keys"] = claim.keys
        self.save()
        lease = Lease(status.host, tuple(card for card in claim.cards if card.key != port.key), token, status.identity)
        sandbox = selected_sandbox({"image": self.spec["worker_image"], **worker_options(self.spec)}, lease)
        if self.spec["accelerator"] == "nvidia" and (devices := infiniband_device_paths(lease.host)):
            sandbox["devices"] = devices
            sandbox["device_groups"] = "auto"
        self.selected.append((node, lease, sandbox))
        return True

    def release(self):
        clean_ssh_lease(self.path, self.connections)
        self.selected.clear()
        self.entries.clear()

    def receipt(self):
        return {"backend": "ssh-docker", "lease_id": self.token, "accelerator": self.spec["accelerator"],
                "worker_image": self.spec["worker_image"], "devices_per_node": self.spec["devices_per_node"],
                "nodes": [{**lease.receipt(), "train_address": node["train_address"]} for node, lease, _ in self.selected]}

    def topology(self):
        nodes = [{"name": node["ssh"], "address": node["train_address"], "index": index,
                  "devices": list(range(len(lease.cards)))} for index, (node, lease, _) in enumerate(self.selected)]
        return {**self.receipt(), "nodes": nodes, "master": f"{nodes[0]['address']}:{self.spec['rendezvous_port']}"}

    def prepare(self, context):
        from .distributed import TrainingPhase
        def prepare_node(target):
            _, lease, sandbox = target
            sandbox["container"] = policy.merge(getattr(self, "runtime_policy", {}), policy.options(sandbox))
            sandbox.update(policy.prepare(sandbox, lease.host.remote, training=True))
            verify_visible(lease, sandbox)
            checked, _ = policy.inspect_runtime(sandbox)
            sandbox.update(checked)

        with ThreadPoolExecutor(max_workers=len(self.selected)) as executor:
            list(executor.map(prepare_node, self.selected))
        if len(self.selected) == 1:
            return
        phase = TrainingPhase(self, context, "network-check", 60)
        status = phase.run(["python3", "-I", "-c", PROBE_NETWORK], lambda event: None)
        if status:
            raise EvalError("Training containers could not reach every peer. See distributed.log for the failed address or port.")

    @contextmanager
    def worker_job(self, snapshot, argv, job, deadline, *, development=False, artifact=None):
        stage = f"capeval-training-{job}"
        confirmed = []
        recovery = None
        stack = ExitStack()
        try:
            workers = []
            for index, (node, lease, sandbox) in enumerate(self.selected):
                entry = next(item for item in self.entries if item["token"] == lease.token)
                remote = lease.host.remote
                path = stage_path(remote.work_directory(create=True), stage)
                entry["private_work_directory"] = True
                entry["stages"].append(stage)
                self.save()
                name = f"capeval-training-{job}-{index}"
                remote.run(["mkdir", "-p", "-m", "700", f"{path}/output"], timeout=20)
                workspace = f"{path}/workspace"
                if development and index == 0:
                    # Lease reconciliation removes the stage, even after a lost SSH connection.
                    workspace = f"{path}.workspace"
                    remote.run(["mkdir", "-m", "700", "--", workspace], timeout=20)
                    recovery = (remote, workspace)
                remote.upload_path(snapshot, workspace)
                uid, gid = remote.remote_ids()
                launch = apply_init_shell(argv, sandbox.get("init_shell"))
                env = {**policy.cache_env(sandbox), **sandbox["env"], **worker_env(self.topology(), index, job),
                       "HOME": "/home/capeval", "TMPDIR": "/tmp"}
                args = ["create", "--pull=never", "--name", name, *worker_flags(uid, gid, sandbox=sandbox),
                        *policy.cache_mount(stack, sandbox, uid, gid, remote=remote, remote_dir=path),
                        *policy.passwd_flags(stack, sandbox, uid, gid, remote, path),
                        "--network", "host", *device_flags(sandbox),
                        *bind(workspace, "/workspace", writable=development),
                        *bind(f"{path}/output", "/output", writable=True), *env_flags(env)]
                if artifact is not None:
                    remote.upload_path(artifact, f"{path}/artifact")
                    args.extend(bind(f"{path}/artifact", "/artifact"))
                for extra in resolve_device_gids(sandbox.get("devices", []), sandbox.get("device_groups", "none"), remote):
                    if extra != gid:
                        args.extend(("--group-add", str(extra)))
                for mount in sandbox.get("mounts", ()):
                    args.extend(bind(mount["source"], mount["target"]))
                args.extend(("--entrypoint", launch[0], sandbox["image"], *launch[1:]))
                create_container(args, name, sandbox["image"], os.environ.copy(), remote=remote, deadline=deadline, lease=lease)
                confirmed.append((remote, path, name, entry))
                workers.append(Worker(node["ssh"], name, remote))
            try:
                yield workers
            except BaseException as exc:
                if recovery:
                    _, directory = recovery
                    recovery = None
                    message = f"Development workspace retained on {workers[0].name} at {directory}"
                    LOGGER.error(message)
                    if isinstance(exc, FAULTS):
                        raise EvalError(f"{message}: {exc}") from exc
                raise
        finally:
            # An unacknowledged create stays in the journal for the host's lease fence to reconcile.
            try:
                self.cleanup_job(confirmed, stage)
                if recovery:
                    remote, directory = recovery
                    remote.run(["rm", "-rf", "--", directory], timeout=30)
            finally:
                stack.close()

    def cleanup_job(self, prepared, stage):
        def stop(item):
            remote, path, name, _ = item
            containers = remote.docker(["ps", "-aq", "--filter", f"name=^/{name}$"])
            if containers:
                remote.docker(["rm", "-f", *containers.splitlines()])
            if remote.docker(["ps", "-aq", "--filter", f"name=^/{name}$"]):
                raise EvalError(f"Worker {name} is still present after cleanup")
            remote.run(["rm", "-rf", "--", path], timeout=30)

        if not prepared:
            return
        errors = []
        with ThreadPoolExecutor(max_workers=len(prepared)) as executor:
            operations = [(item, executor.submit(stop, item)) for item in prepared]
            for item, operation in operations:
                try:
                    operation.result()
                    item[3]["stages"].remove(stage)
                except FAULTS as error:
                    errors.append(str(error))
        self.save()
        if errors:
            raise EvalError("Distributed worker cleanup failed: " + "; ".join(errors))
