"""Inventory and coherent accelerator allocations for compact Docker evaluations."""

from __future__ import annotations

import csv
from collections import Counter
from dataclasses import dataclass, replace
import json
import re
import os
import subprocess
import time
from uuid import uuid4

from .remote_docker import RemoteHost
from ..storage import EvalError, read_json, write_json


NO_ACCELERATORS = {"NVIDIA_VISIBLE_DEVICES": "void", "CUDA_VISIBLE_DEVICES": "", "ASCEND_RT_VISIBLE_DEVICES": ""}
GPU_ID = re.compile(r"GPU-[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.I)
PCI_ID = re.compile(r"[0-9a-f]{4,8}:[0-9a-f]{2}:[0-9a-f]{2}\.[0-7]", re.I)
NVIDIA_QUERY = (
    "nvidia-smi", "--query-gpu=index,uuid,name,driver_version,memory.used,utilization.gpu,mig.mode.current",
    "--format=csv,noheader,nounits",
)
LEASE_SCRIPT = """
import fcntl, hashlib, json, os, pathlib, re, stat, subprocess, sys

action, identity, token, *args = sys.argv[1:]
machine = pathlib.Path('/etc/machine-id').read_bytes().strip()
docker_id = subprocess.check_output(['docker', 'info', '--format', '{{.ID}}'], timeout=8).strip()
if not machine or not docker_id:
    raise RuntimeError('could not identify the Linux host and Docker daemon')
observed = hashlib.sha256(machine + b'\\x00' + docker_id).hexdigest()
if action == 'identity':
    print(observed)
    sys.exit(0)
if identity != observed or not re.fullmatch(r'[0-9a-f]{32}', token):
    raise RuntimeError('CapEval lease belongs to a different host or daemon')

root = pathlib.Path('/tmp/capeval-device-leases-v2')
os.umask(0)
root.mkdir(exist_ok=True, mode=0o1777)
mode = root.lstat().st_mode
if not stat.S_ISDIR(mode) or not mode & stat.S_ISVTX:
    raise RuntimeError('unsafe CapEval device lease directory')

def locked(name):
    path = root / name
    while True:
        try:
            fd = os.open(path, os.O_RDWR | os.O_NOFOLLOW)
            break
        except FileNotFoundError:
            try:
                fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o666)
                break
            except FileExistsError:
                continue
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        raise RuntimeError('unsafe CapEval device lease file')
    fcntl.flock(fd, fcntl.LOCK_EX)
    return fd, os.read(fd, 256).decode()

def store(fd, value):
    os.lseek(fd, 0, os.SEEK_SET)
    data = value.encode()
    os.write(fd, data)
    os.ftruncate(fd, len(data))
    os.fsync(fd)

def create_rejected(stderr):
    for line in stderr.splitlines():
        if re.match(rb'(?:unknown flag|flag provided but not defined|unrecognized option):?\\s+[\\x22\\x27]?--?',
                    line, re.IGNORECASE):
            return True
        if line.startswith(b'docker: '):
            line = line[len(b'docker: '):]
        # A Unix socket connect failure occurs before the create request is sent.
        connect_failure = re.fullmatch(
            rb'(?:permission denied while trying to connect to the docker daemon socket at unix://[^:]+: )?'
            rb'(?:(?:get|post|head) "[^"]+": )?dial unix .+: connect: '
            rb'(?:permission denied|connection refused|no such file or directory)',
            line, re.IGNORECASE,
        )
        if connect_failure:
            return True
        prefix = b'Error response from daemon: '
        if line.startswith(prefix):
            message = line[len(prefix):].lower()
            if message.startswith((
                b'no such image:', b'invalid mount config for type', b'invalid reference format',
                b'error gathering device information while adding custom device', b'could not select device driver',
                b'conflict. the container name ',
            )):
                return True
            # Docker rejects out-of-range CPU limits while validating HostConfig.
            if re.fullmatch(rb'range of cpus is from [0-9.]+ to [0-9.]+, as there are only [0-9]+ cpus available', message):
                return True
    return False

token_fd, token_state = locked('token-' + token)
if action == 'docker-create':
    if token_state != 'active':
        raise RuntimeError('CapEval lease is no longer active')
    if 'capeval.lease=' + token not in args or not args or args[0] != 'create':
        raise RuntimeError('Docker create must use the active CapEval label')
    name = args[args.index('--name') + 1]
    if not re.fullmatch(r'capeval-[a-z0-9-]+', name):
        raise RuntimeError('invalid CapEval container name')
    store(token_fd, 'creating:' + name)
    # Retain the fence if this Python process disappears before its Docker client exits.
    try:
        client = subprocess.Popen(['docker', *args], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                  pass_fds=(token_fd,), start_new_session=True)
    except OSError:
        # The client could not be started; nothing was sent to the daemon.
        store(token_fd, 'active')
        raise
    try:
        stdout, stderr = client.communicate(timeout=25)
    except (OSError, subprocess.TimeoutExpired):
        # I/O failures after launch leave creation uncertain.
        client.kill()
        client.wait(timeout=5)
        raise
    finally:
        client.stdout.close()
        client.stderr.close()
    if client.returncode == 0 or (client.returncode > 0 and create_rejected(stderr)):
        store(token_fd, 'active')
    sys.stdout.buffer.write(stdout)
    sys.stderr.buffer.write(stderr)
    raise SystemExit(client.returncode)

if action not in ('acquire', 'acquire-required', 'release'):
    raise RuntimeError('unknown CapEval lease operation')
count, *ordered = args
if action == 'release':
    pending = token_state.partition(':')[2]
    store(token_fd, 'cancelled:' + pending if pending else 'cancelled')
    query = ['docker', 'ps', '-a', '--no-trunc', '--filter', 'label=capeval.lease=' + token,
             '--format', '{{.ID}} {{.Names}}']
    rows = [line.split(maxsplit=1) for line in subprocess.check_output(query, timeout=15).decode().splitlines()]
    if any(len(row) != 2 or not re.fullmatch(r'[0-9a-f]{64}', row[0]) for row in rows):
        raise RuntimeError('Docker returned an invalid CapEval container ID')
    if pending and not any(name == pending for _, name in rows):
        raise RuntimeError('Docker did not confirm completion of the pending CapEval create: ' + pending)
    store(token_fd, 'cancelled')
    ids = [identifier for identifier, _ in rows]
    if ids:
        subprocess.check_output(['docker', 'rm', '-f', *ids], timeout=15)
        if subprocess.check_output(query, timeout=15).strip():
            raise RuntimeError('CapEval containers remain after removal')
elif token_state:
    raise RuntimeError('CapEval lease ID was already used or cancelled')

locks = [(card, *locked(hashlib.sha256(card.encode()).hexdigest())) for card in sorted(set(ordered))]
if action == 'release':
    for _, fd, previous in locks:
        if previous == token:
            store(fd, '')
    print('RELEASED')
else:
    available = {identity: fd for identity, fd, previous in locks if not previous}
    chosen = [identity for identity in ordered if identity in available][:int(count)]
    if len(chosen) != int(count) or (action == 'acquire-required' and ordered[0] not in chosen):
        print('BUSY')
        sys.exit(0)
    for identity in chosen:
        store(available[identity], token)
    store(token_fd, 'active')
    print(json.dumps(chosen))
"""
ASCEND_PROBE = """
import ctypes, json, os, sys
initial_mapping = sys.argv[2] == 'mapping'
if initial_mapping:
    os.environ.pop('ASCEND_RT_VISIBLE_DEVICES', None)
acl = ctypes.CDLL('libascendcl.so')
def checked(code, operation):
    if code:
        raise SystemExit(f'Ascend {operation} failed: {code}')

checked(acl.aclInit(None), 'initialization')
count = ctypes.c_uint()
try:
    if acl.aclrtGetDeviceCount(ctypes.byref(count)) or count.value != int(sys.argv[1]):
        raise SystemExit('the Ascend runtime does not see the leased devices')
    lookup = getattr(acl, 'aclrtGetPhyDevIdByUserDevId', None) or acl.aclrtGetPhyDevIdByLogicDevId
    mapping = {}
    for user in range(count.value):
        physical = ctypes.c_int()
        logical = ctypes.c_int()
        checked(lookup(user, ctypes.byref(physical)), 'physical-device lookup')
        if initial_mapping:
            checked(acl.aclrtGetLogicDevIdByPhyDevId(physical, ctypes.byref(logical)), 'logical-device lookup')
            mapping[str(physical.value)] = logical.value
        else:
            checked(acl.aclrtSetDevice(user), 'device setup')
            checked(acl.aclrtResetDevice(user), 'device reset')
            mapping[str(physical.value)] = user
    print('CAPEVAL_ASCEND_MAPPING=' + json.dumps(mapping), flush=True)
finally:
    acl.aclFinalize()
"""
NVIDIA_PROBE = """
import ctypes as c, uuid
lib = c.CDLL('libcuda.so.1')
count = c.c_int()
def checked(status):
    if status:
        raise SystemExit(f'CUDA probe failed: {status}')
checked(lib.cuInit(0))
checked(lib.cuDeviceGetCount(c.byref(count)))
for index in range(count.value):
    device = c.c_int()
    identity = (c.c_ubyte * 16)()
    context = c.c_void_p()
    checked(lib.cuDeviceGet(c.byref(device), index))
    function = getattr(lib, 'cuDeviceGetUuid_v2', None) or lib.cuDeviceGetUuid
    checked(function(c.byref(identity), device))
    checked(lib.cuCtxCreate_v2(c.byref(context), 0, device))
    checked(lib.cuCtxDestroy_v2(context))
    print('GPU-' + str(uuid.UUID(bytes=bytes(identity))))
"""


@dataclass(frozen=True)
class Card:
    vendor: str
    identity: str
    index: int
    model: str
    driver: str
    state: str

    @property
    def key(self):
        return f"{self.vendor}:{self.identity}"


@dataclass(frozen=True)
class Host:
    address: str
    remote: RemoteHost | None = None

    def command(self, argv, *, timeout=12, env=None):
        if self.remote:
            result = self.remote.run(list(argv), timeout=timeout)
            return result.stdout.decode("utf-8", errors="replace").strip()
        result = subprocess.run(list(argv), stdin=subprocess.DEVNULL, capture_output=True,
                                text=True, encoding="utf-8", errors="replace", timeout=timeout, env=env)
        if result.returncode:
            raise EvalError(f"{argv[0]} exited {result.returncode}: {result.stderr[:2000].strip()}")
        return result.stdout.strip()

    def docker(self, argv, *, timeout=15):
        if self.remote:
            return self.remote.docker(list(argv), timeout=timeout)
        from .command_sandbox import checked_docker
        return checked_docker(list(argv), timeout=timeout)

    def probe_container(self, image, options, entrypoint, argv, *, timeout=20, lease=None):
        from .command_sandbox import create_container

        name = "capeval-device-probe-" + uuid4().hex
        command = ["create", "--pull=never", "--name", name, "--network", "none", "--read-only",
                   *options, "--entrypoint", entrypoint, image, *argv]
        created = False
        try:
            create_container(command, name, image, os.environ.copy(), remote=self.remote,
                             deadline=time.monotonic() + timeout, lease=lease)
            created = True
            output = self.docker(("start", "--attach", name), timeout=timeout)
            state = self.docker(("inspect", "--format", "{{.State.ExitCode}}", name))
            if state != "0":
                raise EvalError(f"Device or image probe exited {state}.")
            return output
        finally:
            if created or lease is None:
                try:
                    self.docker(("rm", "-f", name), timeout=5)
                except EvalError as error:
                    if created or "no such container" not in str(error).lower():
                        raise


@dataclass(frozen=True)
class HostStatus:
    host: Host
    image: str
    cards: tuple[Card, ...]
    programs: tuple[str, ...]
    identity: str

    def capacity(self, *, free=False):
        allowed = ("free",) if free else ("free", "busy")
        counts = Counter((card.vendor, card.model, card.driver) for card in self.cards if card.state in allowed)
        return max(counts.values(), default=0)


def nvidia_cards(inventory, processes):
    busy = set()
    process_table_valid = processes is not None
    for row in csv.reader((processes or "").splitlines(), skipinitialspace=True):
        if len(row) == 2 and GPU_ID.fullmatch(row[0].strip()) and row[1].strip().isdecimal():
            busy.add(row[0].strip().lower())
        elif row and "no running processes found" not in row[0].lower():
            process_table_valid = False
    cards = []
    for row in csv.reader(inventory.splitlines(), skipinitialspace=True):
        if len(row) != 7:
            if row:
                return ()
            continue
        index, identity, model, driver, memory, utilization, mig = map(str.strip, row)
        if not index.isdecimal() or not GPU_ID.fullmatch(identity):
            return ()
        state = "unknown"
        if process_table_valid and memory.isdecimal() and utilization.isdecimal() and mig.lower() in ("disabled", "[n/a]", "n/a"):
            state = ("busy" if identity.lower() in busy or int(memory) > 128 or int(utilization) > 0 else "free")
        cards.append(Card("nvidia", identity, int(index), model, driver, state))
    return tuple(cards) if len({card.key for card in cards}) == len(cards) else ()


def ascend_slot_cards(inventory, mapping):
    """Parse npu-smi's slot-based physical map and per-NPU process table."""
    listed = {}
    for line in mapping.splitlines():
        match = re.fullmatch(r"\s*(\d+)\s+\d+\s+(\d+)\s+(\d+)\s+(\S.*?)\s*", line)
        if not match:
            continue
        npu, chip, physical, name = match.groups()
        group = (int(npu), int(chip))
        if group in listed:
            return ()
        listed[group] = (int(physical), name)
    if len({physical for physical, _ in listed.values()}) != len(listed):
        return ()

    health, utilization = {}, {}
    idle, busy = set(), set()
    in_process_table = False
    npu = None
    for line in inventory.splitlines():
        columns = [part.strip() for part in line.strip().strip("|").split("|")]
        first = columns[0]
        if columns[:2] == ["NPU ID", "Process id"]:
            in_process_table = True
        if in_process_table:
            if no_processes := re.fullmatch(r"No running processes found in NPU\s+(\d+)", first, re.I):
                idle.add(int(no_processes[1]))
            elif re.fullmatch(r"\d+(?:\s+\d+)?", first) and len(columns) > 1 and columns[1].isdecimal():
                busy.add(int(first.split()[0]))
        elif len(columns) >= 3 and first.isdecimal() and columns[1]:
            npu = int(first)
            health[npu] = columns[2]
        elif (npu is not None and len(columns) >= 4 and not first
              and re.match(r"\d+\s", columns[3])):
            utilization[npu] = int(columns[3].split()[0])
    driver = next(iter(re.findall(r"\bnpu-smi\s+([\w.]+)", inventory)), "unknown")
    cards = []
    for (npu, _), (physical, name) in listed.items():
        state = "unknown"
        if health.get(npu) == "OK":
            if npu in busy or utilization.get(npu, 0) > 0:
                state = "busy"
            elif npu in idle and utilization.get(npu) == 0:
                state = "free"
        elif health.get(npu) in ("ALARM", "CRITICAL"):
            state = "fault"
        cards.append(Card("ascend", f"phy-{physical}", physical, name, driver, state))
    return tuple(sorted(cards, key=lambda card: card.index))


def ascend_cards(inventory, mapping):
    if "Slot ID" in mapping and "Chip Phy-ID" in mapping:
        return ascend_slot_cards(inventory, mapping)
    listed = {}
    for line in mapping.splitlines():
        match = re.match(r"^\s*(\d+)\s+(\d+)\s+(\d+)\s+(\S.*?)\s*$", line)
        if match:
            physical, chip, logical, name = match.groups()
            listed[(int(physical), int(chip))] = (int(logical), name)
    detected = {}
    all_idle = set()
    busy = set()
    physical, health = None, None
    driver = next(iter(re.findall(r"\bnpu-smi\s+([\w.]+)", inventory)), "unknown")
    for line in inventory.splitlines():
        columns = [item.strip() for item in line.strip().strip("|").split("|")]
        first = columns[0]
        if match := re.search(r"No running processes found in NPU\s+(\d+)", first, re.I):
            all_idle.add(int(match[1]))
            continue
        if len(columns) >= 2 and re.fullmatch(r"\d+\s+\d+", first) and columns[1].isdecimal():
            busy.add(tuple(map(int, first.split())))
            continue
        fields = first.split(maxsplit=1)
        if not fields or not fields[0].isdecimal() or len(columns) < 2:
            continue
        bus = columns[1] if len(fields) == 1 else fields[1]
        if PCI_ID.fullmatch(bus) and physical is not None:
            metrics = columns[2].split() if len(columns) >= 3 else []
            busy_core = bool(metrics and metrics[0].isdecimal() and int(metrics[0]))
            detected[(physical, int(fields[0]))] = (bus.lower(), health)
            if busy_core:
                busy.add((physical, int(fields[0])))
        elif columns[1].upper() in ("OK", "WARNING", "ALARM", "CRITICAL", "UNKNOWN"):
            physical, health = int(fields[0]), columns[1].upper()
    buses = Counter(bus for bus, _ in detected.values())
    cards = []
    for group, (logical, name) in listed.items():
        if group not in detected:
            continue
        bus, health = detected[group]
        identity = f"{bus}/{group[1]}" if buses[bus] > 1 else bus
        state = "unknown"
        if health == "OK":
            state = "busy" if group in busy else "free" if group[0] in all_idle else "unknown"
        elif health in ("ALARM", "CRITICAL"):
            state = "fault"
        cards.append(Card("ascend", identity, logical, name, driver, state))
    return tuple(sorted(cards, key=lambda card: card.index)) if len({c.index for c in cards}) == len(cards) else ()


def remaining(deadline, limit):
    if deadline is None:
        return limit
    budget = deadline - time.monotonic()
    if budget <= 0:
        raise subprocess.TimeoutExpired("resource acquisition", limit)
    return min(limit, budget)


def optional_command(host, argv, *, deadline=None):
    try:
        return host.command(argv, timeout=remaining(deadline, 12))
    except (EvalError, OSError, subprocess.SubprocessError):
        return None


def inventory(host, *, deadline=None):
    nv = optional_command(host, NVIDIA_QUERY, deadline=deadline)
    cards = nvidia_cards(nv, optional_command(host, ("nvidia-smi", "--query-compute-apps=gpu_uuid,pid",
                                                    "--format=csv,noheader,nounits"), deadline=deadline)) if nv else ()
    if cards:
        details = optional_command(host, ("nvidia-smi", "--query-gpu=uuid,gpu_recovery_action",
                                          "--format=csv,noheader,nounits"), deadline=deadline)
        faulty = {row[0].strip().lower() for row in csv.reader((details or "").splitlines(), skipinitialspace=True)
                  if len(row) == 2 and row[1].strip().lower() in ("reset", "reboot", "drain and reset")}
        cards = tuple(replace(card, state="fault") if card.identity.lower() in faulty else card for card in cards)
    ascend = optional_command(host, ("npu-smi", "info"), deadline=deadline)
    mapping = optional_command(host, ("npu-smi", "info", "-m"), deadline=deadline) if ascend else None
    return cards + (ascend_cards(ascend, mapping) if mapping else ())


def probe_host(host, requested_image, *, inspect_cards=False, programs=(), sandbox=None):
    if requested_image.startswith("-"):
        raise EvalError("Use a Docker image name or immutable image ID.")
    resolved = host.docker(("image", "inspect", "--format", "{{.Id}}", requested_image))
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", resolved):
        raise EvalError("Docker did not return one immutable image ID.")
    if requested_image.startswith("sha256:") and resolved != requested_image:
        raise EvalError("Docker reported a different image ID.")
    found = []
    if programs:
        if any(not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.+-]*", name) for name in programs):
            raise EvalError("Unsupported runtime probe.")
        script = "for name; do if command -v \"$name\" >/dev/null; then printf '%s\\n' \"$name\"; fi; done"
        from .command_sandbox import apply_init_shell, probe_options

        sandbox = sandbox or {}
        options = probe_options(sandbox)
        if host.remote is not None and sandbox.get("mounts"):
            host.remote.check_mounts(sandbox["mounts"])
        entry, *argv = apply_init_shell(["/bin/sh", "-c", script, "capeval", *programs], sandbox.get("init_shell"))
        result = host.probe_container(resolved, options, entry, argv)
        found = [name for name in result.splitlines() if name in programs]
    identity = host.command(("python3", "-I", "-c", LEASE_SCRIPT, "identity", "", ""))
    if not re.fullmatch(r"[0-9a-f]{64}", identity):
        raise EvalError("The Linux host did not return its lease identity.")
    return HostStatus(host, resolved, inventory(host) if inspect_cards else (), tuple(found), identity)


@dataclass
class Lease:
    host: Host
    cards: tuple[Card, ...]
    token: str
    identity: str
    visibility: dict | None = None

    @property
    def keys(self):
        return tuple(card.key for card in self.cards)

    def receipt(self):
        result = {"host": self.host.address, "lease_id": self.token, "cards": [
            {"vendor": card.vendor, "id": card.identity, "index": card.index, "model": card.model, "driver": card.driver}
            for card in self.cards
        ]}
        if self.visibility is not None:
            result["visibility"] = self.visibility
        return result


def lease_command(host, action, identity, token, args, *, timeout, env=None):
    command = ("python3", "-I", "-c", LEASE_SCRIPT, action, identity, token, *args)
    return host.command(command, timeout=timeout, env=env) if env is not None else host.command(command, timeout=timeout)


def try_lease(host, cards, count, token, identity, *, timeout=15, required=None):
    keys = [card.key for card in cards]
    if required is not None:
        keys.remove(required)
        keys.insert(0, required)
    action = "acquire-required" if required is not None else "acquire"
    output = lease_command(host, action, identity, token, (str(count), *keys),
                           timeout=timeout)
    if output == "BUSY":
        return None
    claimed = json.loads(output)
    index = {card.key: card for card in cards}
    if (not isinstance(claimed, list) or not all(isinstance(item, str) for item in claimed)
            or len(set(claimed)) != count or not set(claimed).issubset(index) or (required is not None and required not in claimed)):
        raise EvalError("The host returned an invalid device lease.")
    return Lease(host, tuple(index[key] for key in claimed), token, identity)


def clear_lease(host, token, keys, identity, *, timeout=25):
    outcome = lease_command(host, "release", identity, token, ("0", *keys), timeout=timeout)
    if outcome != "RELEASED":
        raise EvalError("The host did not confirm lease release.")


def allocated_keys(host, *, deadline=None):
    containers = host.docker(("ps", "-a", "--filter", "label=capeval.cards", "--format", '{{.Label "capeval.cards"}}'),
                             timeout=remaining(deadline, 12))
    return {key for line in containers.splitlines() for key in line.split(",") if key}


def ascend_device_paths(host, indexes):
    cards = [f"/dev/davinci{index}" for index in indexes]
    # Driver control/transport nodes may be absent, single nodes, or groups of
    # character devices. Add only those present and never enumerate other NPUs.
    controls = ("/dev/davinci_manager", "/dev/hisi_hdc", "/dev/devmm_svm", "/dev/hisi_soc_cache_mgmt")
    probe = """
import json, pathlib, sys
paths = [pathlib.Path(path) for path in sys.argv[1:]]
for root in (pathlib.Path('/dev/ummu'), pathlib.Path('/dev/uburma')):
    if not root.is_symlink():
        paths.extend(sorted(root.glob('*')) if root.is_dir() else [root])
print(json.dumps([str(path) for path in paths if not path.is_symlink() and path.is_char_device()]))
"""
    devices = json.loads(host.command(("python3", "-I", "-c", probe, *cards, *controls)))
    if not all(card in devices for card in cards):
        raise EvalError("The host does not expose every assigned Ascend device node.")
    return devices


def infiniband_device_paths(host):
    discover = """
import json, pathlib
root = pathlib.Path('/dev/infiniband')
devices = []
if not root.is_symlink():
    paths = [root / 'rdma_cm']
    paths.extend(path for path in sorted(root.glob('uverbs*')) if path.name[6:].isdigit())
    devices = [str(path) for path in paths if not path.is_symlink() and path.is_char_device()]
print(json.dumps(devices))
"""
    return json.loads(host.command(("python3", "-I", "-c", discover)))


def selected_sandbox(sandbox, lease):
    selected = {**sandbox, "host": lease.host.address, "_host": lease.host.remote, "_lease": lease,
                "_lease_token": lease.token}
    env = {**selected.get("env", {}), **NO_ACCELERATORS}
    selected["env"] = env
    if not lease.cards:
        return selected
    selected["_card_keys"] = lease.keys
    if lease.cards[0].vendor == "nvidia":
        gpu_ids = [card.identity for card in lease.cards]
        selected["_gpus"] = gpu_ids
        env["CUDA_VISIBLE_DEVICES"] = ",".join(gpu_ids)
        env["NVIDIA_VISIBLE_DEVICES"] = ",".join(gpu_ids)
    else:
        indexes = [str(card.index) for card in lease.cards]
        selected["devices"] = ascend_device_paths(lease.host, indexes)
        selected["device_groups"] = "auto"
        env["ASCEND_RT_VISIBLE_DEVICES"] = ",".join(indexes)
    return selected


def device_flags(selected):
    flags = []
    if ids := selected.get("_gpus"):
        flags.extend(("--gpus", '"device=' + ",".join(ids) + '"'))
    for path in selected.get("devices", []):
        flags.extend(("--device", path))
    if token := selected.get("_lease_token"):
        flags.extend(("--label", "capeval.lease=" + token))
    if keys := selected.get("_card_keys"):
        flags.extend(("--label", "capeval.cards=" + ",".join(keys)))
    return flags


def verify_visible(lease, sandbox):
    if not lease.cards:
        return
    from .command_sandbox import apply_init_shell, bind, container_limit_flags, resolve_device_gids

    remote = lease.host.remote
    uid, gid = remote.remote_ids() if remote else (os.getuid(), os.getgid())
    options = ["--user", f"{uid}:{gid}", "--cap-drop=ALL", "--security-opt=no-new-privileges",
               *container_limit_flags(sandbox), *device_flags(sandbox)]
    for group in resolve_device_gids(sandbox.get("devices", []), sandbox.get("device_groups", "none"), remote):
        if group != gid:
            options.extend(("--group-add", str(group)))
    for mount in sandbox.get("mounts", ()):
        options.extend(bind(mount["source"], mount["target"]))
    env = {"HOME": "/tmp", **sandbox["env"]}

    def probe(script, *args, env, timeout=20):
        env_flags = [flag for key, value in env.items() for flag in ("--env", f"{key}={value}")]
        entrypoint, *command = apply_init_shell(["python3", "-I", "-c", script, *args], sandbox.get("init_shell"))
        return lease.host.probe_container(
            sandbox["image"], [*options, *env_flags], entrypoint, command, timeout=timeout, lease=lease,
        )

    if lease.cards[0].vendor == "nvidia":
        expected = {card.identity.lower() for card in lease.cards}
        found = probe(NVIDIA_PROBE, env=env)
        if {line.strip().lower() for line in found.splitlines() if GPU_ID.fullmatch(line.strip())} != expected:
            raise EvalError("The CUDA runtime did not see exactly the leased cards.")
        lease.visibility = {"CUDA_VISIBLE_DEVICES": sandbox["env"]["CUDA_VISIBLE_DEVICES"]}
    else:
        def inspect_mapping(operation, runtime_env):
            found = probe(ASCEND_PROBE, str(len(lease.cards)), operation, env=runtime_env, timeout=60)
            prefix = "CAPEVAL_ASCEND_MAPPING="
            receipts = [line[len(prefix):] for line in found.splitlines() if line.startswith(prefix)]
            return json.loads(receipts[0]) if len(receipts) == 1 else None

        mapping = inspect_mapping("mapping", env)
        expected = {str(card.index) for card in lease.cards}
        if (not isinstance(mapping, dict) or set(mapping) != set(expected)
                or any(type(index) is not int or index < 0 for index in mapping.values())
                or len(set(mapping.values())) != len(lease.cards)):
            raise EvalError("The Ascend runtime did not see exactly the leased physical devices.")
        visible = ",".join(map(str, sorted(mapping.values())))
        observed = inspect_mapping("verify", {**env, "ASCEND_RT_VISIBLE_DEVICES": visible})
        if not isinstance(observed, dict) or set(observed) != expected:
            raise EvalError("The final Ascend visibility did not match the leased physical devices.")
        sandbox["env"]["ASCEND_RT_VISIBLE_DEVICES"] = visible
        lease.visibility = {"ASCEND_RT_VISIBLE_DEVICES": visible, "physical_to_logical": mapping}


class ResourcePool:
    def __init__(self, hosts, recovery_hosts=()):
        self.hosts = tuple(hosts)
        self.recovery_hosts = {row.host.address: row.host for row in self.hosts}
        self.recovery_hosts.update((host.address, host) for host in recovery_hosts)
        self.identities = {row.host.address: row.identity for row in self.hosts}
        self.active = Counter()
        self.held = set()
        self.quarantined = set()
        self.journal = None
        self.reservations = {}
        self.cleanup_errors = {}
        self.last = {item.host.address: item for item in self.hosts}
        self.probes = {}

    def bind(self, run_dir):
        self.journal = run_dir / "resource-leases.json"
        if self.journal.is_file():
            self.reservations = read_json(self.journal)["leases"]
        for token, document in list(self.reservations.items()):
            if host := self.recovery_hosts.get(document["host"]):
                self.clear(host, token)

    def save(self):
        if self.journal is not None:
            write_json(self.journal, {"leases": self.reservations})

    def clear(self, host, token, *, deadline=None):
        document = self.reservations[token]
        try:
            timeout = remaining(deadline, 25)
            clear_lease(host, token, document["keys"], document["identity"], timeout=timeout)
        except (EvalError, KeyError, OSError, ValueError, subprocess.SubprocessError) as error:
            # A disconnected host retains its durable claims until a resumed run confirms cleanup.
            detail = str(error).splitlines()[-1:]
            self.cleanup_errors[token] = detail[0][:300] if detail else type(error).__name__
            return False
        self.reservations.pop(token, None)
        self.held.difference_update((host.address, key) for key in document["keys"])
        self.cleanup_errors.pop(token, None)
        self.save()
        return True

    def reserve_host(self, count):
        complete = [row for row in self.last.values() if row.capacity() >= count]
        return max(complete, key=lambda row: row.capacity(free=True)).host.address if complete else None

    def available_devices(self, host, deadline):
        now = time.monotonic()
        cached = self.probes.get(host.address)
        if cached is not None and now - cached[0] < 1:
            return cached[1:]
        hidden = allocated_keys(host, deadline=deadline)
        current = inventory(host, deadline=deadline)
        self.probes[host.address] = (time.monotonic(), hidden, current)
        return hidden, current

    def acquire(self, count, *, prefer=None, avoid=None, reserved_host=None, deadline=None):
        choices = []
        for status in self.hosts:
            host = status.host
            if host.address == reserved_host:
                continue
            if not count:
                choices.append((int(bool(avoid and avoid[0] == host.address)), self.active[host.address], host, ()))
                continue
            try:
                hidden, current = self.available_devices(host, deadline)
            except (EvalError, OSError, subprocess.SubprocessError):
                self.last.pop(host.address, None)
                continue
            self.last[host.address] = replace(status, cards=current)
            groups = {}
            for card in current:
                identifier = (host.address, card.key)
                if card.state == "free" and card.key not in hidden and identifier not in self.quarantined and identifier not in self.held:
                    groups.setdefault((card.vendor, card.model, card.driver), []).append(card)
            for group in groups.values():
                if len(group) < count:
                    continue
                index = {card.key: card for card in group}
                if prefer and prefer != avoid and host.address == prefer[0] and len(prefer[1]) == count and all(key in index for key in prefer[1]):
                    choices.append((-2, self.active[host.address], host, tuple(index[key] for key in prefer[1])))
                # Pick another healthy group after a fault or interrupted attempt if capacity permits.
                old = set(avoid[1]) if avoid and avoid[0] == host.address else set()
                ordered = sorted(group, key=lambda card: (card.key in old, card.index))
                penalty = int(bool(avoid and avoid[0] == host.address))
                choices.append((penalty, self.active[host.address], host, tuple(ordered)))
        for _, _, host, cards in sorted(choices, key=lambda choice: choice[:2]):
            try:
                timeout = remaining(deadline, 15)
            except subprocess.TimeoutExpired:
                break
            token = uuid4().hex
            keys = tuple(card.key for card in cards)
            identity = self.identities[host.address]
            self.reservations[token] = {"host": host.address, "keys": keys, "identity": identity}
            self.save()
            try:
                lease = try_lease(host, cards, count, token, identity, timeout=timeout)
                if lease is None:
                    self.reservations.pop(token, None)
                    self.save()
                    continue
                self.reservations[token]["keys"] = lease.keys
                self.save()
                if cards:
                    current = inventory(host, deadline=deadline)
                    hidden = allocated_keys(host, deadline=deadline)
                    self.probes[host.address] = (time.monotonic(), hidden, current)
                    held = {card.key for card in current if card.state == "free"}
                    if not set(lease.keys).issubset(held) or set(lease.keys) & hidden:
                        self.clear(host, token, deadline=deadline)
                        continue
                self.active[host.address] += 1
                self.held.update((host.address, key) for key in lease.keys)
                return lease
            except (EvalError, OSError, ValueError, subprocess.SubprocessError):
                self.clear(host, token, deadline=deadline)
                continue
        return None

    def release(self, lease, record):
        try:
            if lease.cards and record and record.get("verdict") == "infra_error":
                for card in inventory(lease.host):
                    if card.key in lease.keys and card.state == "fault":
                        self.quarantined.add((lease.host.address, card.key))
        finally:
            self.probes.pop(lease.host.address, None)
            self.active[lease.host.address] -= 1
            self.clear(lease.host, lease.token)
