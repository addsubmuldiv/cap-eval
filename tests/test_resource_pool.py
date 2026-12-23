import json
import os
import subprocess
import sys
from contextlib import contextmanager
from dataclasses import replace

from cap_eval.planning.config import prepare_run
from cap_eval.storage import read_json

import pytest

from cap_eval.cli import main


def test_nvidia_inventory_excludes_busy_and_partitioned_cards():
    from cap_eval.sandbox.resource_pool import nvidia_cards

    inventory = (
        "0, GPU-01234567-89ab-cdef-0123-456789abcdef, GPU A, 550, 2, 0, [N/A]\n"
        "1, GPU-11234567-89ab-cdef-0123-456789abcdef, GPU A, 550, 2, 0, Disabled\n"
        "2, GPU-21234567-89ab-cdef-0123-456789abcdef, GPU A, 550, 2, 0, Enabled\n"
    )
    cards = nvidia_cards(inventory, "GPU-11234567-89ab-cdef-0123-456789abcdef, 312\n")
    assert [(item.index, item.state) for item in cards] == [(0, "free"), (1, "busy"), (2, "unknown")]


def test_ascend_inventory_maps_chip_to_logical_dev_and_excludes_processes():
    from cap_eval.sandbox.resource_pool import ascend_cards

    mapping = ("NPU ID    Chip ID    Chip Logic ID    Chip Name\n"
               "0         0          4                Ascend 910B\n"
               "1         0          5                Ascend 910B\n")
    table = (
        "| npu-smi 24.1 |\n"
        "| 0  910B | OK | 65 35 0 / 0 |\n"
        "| 0 | 0000:81:00.0 | 0 0 / 0 3420 / 65536 |\n"
        "| 1  910B | OK | 65 35 0 / 0 |\n"
        "| 0 0000:82:00.0 | 0 0 / 0 128 / 65536 |\n"
        "| No running processes found in NPU 0 |\n"
        "| 1 0 | 312 | python | 128 |\n"
    )
    cards = ascend_cards(table, mapping)
    assert [(item.index, item.state) for item in cards] == [(4, "free"), (5, "busy")]
    assert cards[0].identity == "0000:81:00.0"


@pytest.mark.parametrize("name", ["910", "Ascend950DT"])
def test_ascend_slot_inventory_uses_physical_ids_and_process_table(name):
    from cap_eval.sandbox.resource_pool import ascend_cards

    mapping = ("NPU ID  Slot ID  Chip ID  Chip Phy-ID  Chip Name\n"
               f"0       0        0        4            {name}\n"
               f"1       1        0        7            {name}\n"
               f"2       2        0        2            {name}\n")
    table = (
        "| npu-smi 25.1.rc5 |\n"
        f"| 0 | {name} | OK | 65 35 0 / 0 |\n"
        "|   |        | NA | 0  0 / 0 3420 / 65536 |\n"
        f"| 1 | {name} | OK | 65 35 0 / 0 |\n"
        "|   |        | NA | 0  0 / 0 128 / 65536 |\n"
        f"| 2 | {name} | OK | 65 35 0 / 0 |\n"
        "|   |        | NA | 0  0 / 0 128 / 65536 |\n"
        "| NPU ID | Process id | Process name |\n"
        "| No running processes found in NPU 0 |\n"
        "| 1 | 312 | python |\n"
    )
    cards = ascend_cards(table, mapping)
    assert [(card.index, card.model, card.state) for card in cards] == [
        (2, name, "unknown"), (4, name, "free"), (7, name, "busy"),
    ]


def test_ascend_maps_noncontiguous_cards_and_rechecks_the_final_environment():
    from cap_eval.sandbox.resource_pool import Card, Lease, selected_sandbox, verify_visible

    class Remote:
        def remote_ids(self):
            return 2000, 2000

        def device_gids(self, devices):
            return [2000]

    class FakeHost:
        address = "ssh://worker"
        remote = Remote()

        def command(self, argv):
            assert argv[:3] == ("python3", "-I", "-c")
            assert "'/dev/ummu'" in argv[3] and "'/dev/uburma'" in argv[3]
            assert [path for path in argv[4:] if path.removeprefix("/dev/davinci").isdecimal()] == [
                "/dev/davinci7", "/dev/davinci2",
            ]
            return json.dumps([
                "/dev/davinci7", "/dev/davinci2", "/dev/davinci_manager", "/dev/hisi_hdc",
                "/dev/ummu/tid", "/dev/uburma/udmac1d1e2",
            ])

        def probe_container(self, image, options, entrypoint, command, *, timeout, lease):
            assert timeout == 60
            assert entrypoint == "/bin/bash"
            assert command[:4] == ["-c", '. /opt/ascend/set_env.sh && exec "$@"', "capeval-init", "python3"]
            assert "LD_LIBRARY_PATH=/opt/ascend/lib" in options
            assert "/tmp:rw,exec,nosuid,nodev,mode=1777" in options
            assert "--pids-limit=4096" in options
            assert options[options.index("--shm-size") + 1] == "8g"
            devices = [options[index + 1] for index, option in enumerate(options) if option == "--device"]
            assert "/dev/uburma/udmac1d1e2" in devices and "/dev/ummu/tid" in devices
            assert "/dev/devmm_svm" not in devices and "/dev/davinci0" not in devices
            assert command[-2] == "2"
            variables = [entry for entry in options if entry.startswith("ASCEND_RT_VISIBLE_DEVICES=")]
            if command[-1] == "mapping":
                assert variables == ["ASCEND_RT_VISIBLE_DEVICES=7,2"]
                return 'CAPEVAL_ASCEND_MAPPING={"7": 1, "2": 0}\n[WARN] driver message'
            assert command[-1] == "verify"
            assert variables == ["ASCEND_RT_VISIBLE_DEVICES=0,1"]
            return 'CAPEVAL_ASCEND_MAPPING={"2": 0, "7": 1}'

    cards = tuple(Card("ascend", f"pci-{index}", index, "NPU A", "25.5.1", "free") for index in (7, 2))
    lease = Lease(FakeHost(), cards, "a" * 32, "b" * 64)
    sandbox = selected_sandbox({
        "image": "image", "init_shell": ". /opt/ascend/set_env.sh",
        "env": {"LD_LIBRARY_PATH": "/opt/ascend/lib"}, "tmpfs_exec": True,
        "pids_limit": 4096, "shm_size": "8g",
    }, lease)
    verify_visible(lease, sandbox)
    assert sandbox["env"]["ASCEND_RT_VISIBLE_DEVICES"] == "0,1"
    assert lease.receipt()["visibility"] == {"ASCEND_RT_VISIBLE_DEVICES": "0,1", "physical_to_logical": {"7": 1, "2": 0}}


def test_capacity_is_per_host_and_check_reports_busy_without_blocking(tmp_path, monkeypatch, capsys):
    from dataclasses import replace
    from types import SimpleNamespace
    from cap_eval import cli
    from cap_eval.sandbox import remote_docker, resource_pool

    task = tmp_path / "tasks" / "one"
    task.mkdir(parents=True)
    (task / "prompt.md").write_text("task", encoding="utf-8")
    (tmp_path / "workflow.py").write_text("pass", encoding="utf-8")
    (tmp_path / "verify.py").write_text("pass", encoding="utf-8")
    config = tmp_path / "eval.yaml"
    source = ("tasks: tasks\nworkflows: [{name: workflow, path: workflow.py}]\nverifier: verify.py\n"
              "machines: ['ssh://worker-one', 'ssh://worker-two']\nimage: eval:dev\n")
    config.write_text(source + "defaults: {cards: 3}\n", encoding="utf-8")
    active = set()
    sessions = []

    @contextmanager
    def session(host, *, interactive):
        assert interactive
        sessions.append(host.target)
        transport = object()
        active.add(transport)
        try:
            yield replace(host, transport=transport)
        finally:
            active.remove(transport)

    def probe(host, *args, **kwargs):
        assert host.remote.transport in active
        return resource_pool_test_probe(host, *args, **kwargs)

    monkeypatch.setattr(remote_docker.RemoteHost, "session", session)
    monkeypatch.setattr(cli.sys, "stdin", SimpleNamespace(isatty=lambda: True))
    monkeypatch.setattr(resource_pool, "probe_host", probe)
    from cap_eval.sandbox import runtime_defaults

    def inspect(target, include_devices):
        assert target["_host"].transport in active and not include_devices
        return target, {"ok": True, "limits": runtime_defaults.resolve(target, 128 << 30)}

    monkeypatch.setattr(runtime_defaults, "inspect_runtime", inspect)
    assert main(["check", str(config), "--json"]) == 1
    payload = json.loads(capsys.readouterr().out)
    assert any("same machine" in issue["message"] for issue in payload["issues"])
    config.write_text(source + "defaults: {cards: 2}\n", encoding="utf-8")
    assert main(["check", str(config), "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert [host["free"] for host in payload["machines"]] == [1, 1]
    assert any(issue["severity"] == "warning" for issue in payload["issues"])
    assert main(["run", str(config), "--prepare-only", "-o", str(tmp_path / "run")]) == 0
    assert sessions == ["worker-one", "worker-two"] * 3
    assert not active


def resource_pool_test_probe(host, requested_image, *, inspect_cards=False, programs=(), sandbox=None):
    from cap_eval.sandbox.resource_pool import Card, HostStatus

    return HostStatus(host, "sha256:" + "1" * 64, (
        Card("nvidia", "GPU-01234567-89ab-cdef-0123-456789abcdef", 0, "GPU A", "550", "free"),
        Card("nvidia", "GPU-11234567-89ab-cdef-0123-456789abcdef", 1, "GPU A", "550", "busy"),
    ), tuple(programs), "a" * 64)


def test_dynamic_runner_prioritizes_larger_trial_and_retries_with_fresh_lease(tmp_path, monkeypatch):
    from cap_eval.sandbox import command_sandbox, resource_pool
    from cap_eval.planning import quickstart
    from cap_eval.execution.runner import run_trials

    for name, count in (("a-small", 1), ("z-large", 2)):
        directory = tmp_path / "tasks" / name
        directory.mkdir(parents=True)
        (directory / "prompt.md").write_text("task", encoding="utf-8")
        (directory / "task.yaml").write_text(f"cards: {count}\n", encoding="utf-8")
    (tmp_path / "workflow.py").write_text("pass", encoding="utf-8")
    (tmp_path / "verify.py").write_text("pass", encoding="utf-8")
    config = {"tasks": "tasks", "workflows": [{"name": "review", "path": "workflow.py"}], "verifier": "verify.py",
              "machines": ["ssh://worker-one", "ssh://worker-two"], "image": "eval:dev"}
    monkeypatch.setattr(resource_pool, "probe_host", resource_pool_test_probe)
    check = quickstart.preflight(config, tmp_path, credentials=False)
    plan = check.require_plan()
    out = tmp_path / "run"
    out.mkdir()
    prepare_run(plan, out)
    chosen = []
    released = []

    class Pool:
        def acquire(self, count, *, prefer, avoid, reserved_host, deadline):
            host = check.hosts[1 if avoid is not None else 0]
            return resource_pool.Lease(host.host, host.cards[:count], "test-lease", host.identity)

        def release(self, lease, record):
            released.append((lease.host.address, record["verdict"]))

    def probe(lease, sandbox):
        chosen.append((lease.host.address, len(lease.cards)))
        if chosen == [("ssh://worker-one", 2)]:
            raise resource_pool.EvalError("Device probe failed.")

    def docker(argv, files, context, phase, timeout, **options):
        if phase == "verifier":
            (context.attempt_dir / "verdict.json").write_text('{"verdict":"pass"}', encoding="utf-8")
        return {"status": "exited", "returncode": 0, "duration_seconds": 0.1, "argv": argv}

    monkeypatch.setattr(resource_pool, "verify_visible", probe)
    from cap_eval.sandbox import runtime_defaults
    monkeypatch.setattr(runtime_defaults, "inspect_runtime", lambda s, **kwargs: (s, {"ok": True}))
    monkeypatch.setattr(command_sandbox, "run_docker_phase", docker)
    run_trials(out, plan, resource_pool=Pool())
    assert chosen == [("ssh://worker-one", 2), ("ssh://worker-two", 2), ("ssh://worker-one", 1)]
    assert released == [("ssh://worker-one", "infra_error"), ("ssh://worker-two", "pass"), ("ssh://worker-one", "pass")]
    records = [read_json(path) for path in out.glob("trials/z-large/*/*/*/record.json")]
    from cap_eval.reporting.failures import failure
    from cap_eval.reporting.report import build_report
    failed = next(r for r in records if r["attempt"] == 1)
    assert failure(failed)["phase"] == "preflight" and failed["usage"]["requests"] == 0
    receipt = read_json(next(out.glob("trials/z-large/*/*/attempt-0001/runtime-preflight.json")))
    assert receipt == {"ok": False, "error": "Device probe failed."}
    report = build_report(out, plan.manifest)
    assert report["candidates"][0]["all_attempts"]["infra_attempts"] == 1
    assert {record["attempt"]: record["resource_allocation"]["host"] for record in records} == {
        1: "ssh://worker-one", 2: "ssh://worker-two",
    }


@pytest.mark.parametrize("backend", ["dynamic", "distributed"])
def test_resource_waits_survive_resuming_other_candidates(tmp_path, monkeypatch, backend):
    from types import SimpleNamespace

    from cap_eval.execution import runner
    from cap_eval.execution.trials import Slot, resource_waits
    from cap_eval.sandbox import distributed
    from cap_eval.storage import write_json
    from cap_eval.ui.server import _scan_trial_progress

    task = {"id": "task", "distributed": {"backend": "local-docker", "nodes": 2}} if backend == "distributed" else {"id": "task"}
    manifest = {
        "tasks": [task], "candidates": [{"id": "a"}, {"id": "b"}], "repeats": 1,
        "quickstart": {"resource_wait_seconds": 0}, "infra_retries": 0,
    }
    write_json(tmp_path / "manifest.json", manifest)
    plan = SimpleNamespace(manifest=manifest)
    lease = object()
    ready = False

    class Pool:
        def acquire(self, *_args, **_kwargs):
            return lease if ready else None

        def release(self, *_args):
            pass

    monkeypatch.setattr(distributed, "recover", lambda *_args: None)
    monkeypatch.setattr(distributed, "wait_for_group", lambda *_args, **_kwargs: lease if ready else None)
    monkeypatch.setattr(runner, "run_attempt", lambda *_args, **_kwargs: {"verdict": "pass"})
    if backend == "distributed":
        lease = SimpleNamespace(path=tmp_path / "released")
    pool = Pool() if backend == "dynamic" else None
    slot = Slot("task", "a", 1)
    assert runner.run_trials(tmp_path, plan, only={"a"}, resource_pool=pool)[0]["candidate"] == "a"
    assert slot in resource_waits(tmp_path)
    ready = True
    assert runner.run_trials(tmp_path, plan, only={"b"}, resource_pool=pool) == []
    assert slot in resource_waits(tmp_path)
    assert _scan_trial_progress(tmp_path)["trials"][0]["status"] == "resource_timeout"
    assert runner.run_trials(tmp_path, plan, only={"a"}, resource_pool=pool) == []
    assert resource_waits(tmp_path) == {}


def test_resource_pool_only_quarantines_confirmed_faults(monkeypatch):
    from dataclasses import replace
    from cap_eval.sandbox import resource_pool as resources

    status = resource_pool_test_probe(resources.Host("local"), "eval", inspect_cards=True)
    first, second = status.cards
    second = replace(second, state="free")
    current = (first, second)
    pool = resources.ResourcePool([replace(status, cards=current)])
    monkeypatch.setattr(resources, "inventory", lambda host, **kw: current)
    monkeypatch.setattr(resources, "allocated_keys", lambda host, **kw: set())
    monkeypatch.setattr(resources, "try_lease", lambda host, cards, count, token, identity, **kw:
                        resources.Lease(host, cards[:count], token, identity))
    monkeypatch.setattr(resources, "clear_lease", lambda *args, **kw: None)
    initial = pool.acquire(1)
    assert initial.cards == (first,)
    pool.release(initial, {"verdict": "infra_error"})
    assert not pool.quarantined
    retry = pool.acquire(1)
    current = (replace(first, state="fault"), second)
    pool.release(retry, {"verdict": "infra_error"})
    assert pool.quarantined == {("local", first.key)}
    assert pool.acquire(1).cards == (second,)


def test_remote_multiplex_forwards_allocate_and_cancel_independent_ports(monkeypatch):
    from dataclasses import replace
    from cap_eval.sandbox import remote_docker

    host = replace(remote_docker.parse_remote_host("ssh://alias", user_config=True), control_path="/tmp/control")
    calls = []

    def ssh(argv, **options):
        commands = argv[argv.index("-O") + 1:]
        calls.append(commands)
        port = 20000 + len(calls)
        return subprocess.CompletedProcess(argv, 0, str(port).encode(), b"")

    monkeypatch.setattr(remote_docker.subprocess, "run", ssh)
    assert "-F" not in host.ssh_options() and "-p" not in host.ssh_options()
    with remote_docker.reverse_relay(host, 18001) as first:
        with remote_docker.reverse_relay(host, 18002) as second:
            assert (first, second) == (20001, 20002)
    assert calls == [
        ["forward", "-R", "127.0.0.1:0:127.0.0.1:18001", "alias"],
        ["forward", "-R", "127.0.0.1:0:127.0.0.1:18002", "alias"],
        ["cancel", "-R", "127.0.0.1:0:127.0.0.1:18002", "alias"],
        ["cancel", "-R", "127.0.0.1:0:127.0.0.1:18001", "alias"],
    ]


@pytest.mark.parametrize("failure", [
    subprocess.CompletedProcess([], 0, b"", b"muxclient: master cancel forward request failed"),
    subprocess.CompletedProcess([], 255, b"", b"Control socket connect failed"),
    subprocess.TimeoutExpired("ssh", 5),
])
def test_remote_multiplex_logs_cancel_failure_without_masking_trial_error(monkeypatch, caplog, failure):
    from dataclasses import replace
    from cap_eval.sandbox import remote_docker

    host = replace(remote_docker.parse_remote_host("ssh://alias", user_config=True), control_path="/tmp/control")

    def ssh(argv, **options):
        operation = argv[argv.index("-O") + 1]
        if operation == "forward":
            return subprocess.CompletedProcess(argv, 0, b"23001\n", b"")
        assert operation == "cancel" and argv[-2] == "127.0.0.1:0:127.0.0.1:18001"
        if isinstance(failure, Exception):
            raise failure
        return failure

    monkeypatch.setattr(remote_docker.subprocess, "run", ssh)
    with pytest.raises(RuntimeError, match="trial failed"):
        with remote_docker.reverse_relay(host, 18001):
            raise RuntimeError("trial failed")
    assert "SSH relay port 23001" in caplog.text
    detail = str(failure) if isinstance(failure, Exception) else failure.stderr.decode()
    assert detail in caplog.text


@pytest.mark.skipif(os.name != "posix", reason="Requires Linux host file leases")
def test_host_claim_persists_after_process_exit_and_can_select_later_cards(tmp_path):
    from cap_eval.sandbox.resource_pool import LEASE_SCRIPT

    root = tmp_path / "leases"
    script = LEASE_SCRIPT.replace("/tmp/capeval-device-leases-v2", str(root))
    first, second = "a" * 32, "b" * 32
    offered = [f"gpu-{i}" for i in range(8)]
    docker = tmp_path / "docker"
    calls = tmp_path / "docker.calls"
    docker.write_text('''#!/bin/sh
printf "%s\\n" "$1" >> "$CAPEVAL_TEST_CALLS"
case "$1" in
    info) echo local-daemon ;;
    create)
        case "$3" in
            capeval-delayed) echo 'Error response from daemon: no space left on device' >&2; exit 50 ;;
            capeval-permission) echo 'permission denied while trying to connect to the Docker daemon socket at unix:///var/run/docker.sock: dial unix /var/run/docker.sock: connect: permission denied' >&2; exit 1 ;;
            capeval-refused) echo 'docker: dial unix /var/run/docker.sock: connect: connection refused' >&2; exit 1 ;;
            capeval-conflict) echo 'Error response from daemon: Conflict. The container name is already in use' >&2; exit 1 ;;
            capeval-missing) echo 'Error response from daemon: No such image: sha256:missing' >&2; exit 1 ;;
            capeval-bad-mount) echo 'docker: Error response from daemon: invalid mount config for type "bind"' >&2; exit 1 ;;
            capeval-bad-cpu) echo 'Error response from daemon: range of CPUs is from 0.01 to 20.00, as there are only 20 CPUs available' >&2; exit 1 ;;
        esac ;;
    ps) if [ -f "$CAPEVAL_TEST_STATE" ]; then cat "$CAPEVAL_TEST_STATE"; fi ;;
    rm) rm -f "$CAPEVAL_TEST_STATE" ;;
esac
''', encoding="utf-8")
    docker.chmod(0o755)
    state = tmp_path / "docker.state"
    env = {**os.environ, "PATH": str(tmp_path) + os.pathsep + os.environ["PATH"],
           "CAPEVAL_TEST_CALLS": str(calls), "CAPEVAL_TEST_STATE": str(state)}

    def command(action, identity, token, *args, check=True):
        return subprocess.run([sys.executable, "-I", "-c", script, action, identity, token, *args],
                              text=True, capture_output=True, check=check, env=env)

    identity = command("identity", "", "").stdout.strip()
    assert json.loads(command("acquire", identity, first, "4", *offered).stdout) == offered[:4]
    assert json.loads(command("acquire", identity, second, "4", *offered).stdout) == offered[4:]
    assert command("acquire", identity, "c" * 32, "1", *offered).stdout.strip() == "BUSY"
    assert command("release", "0" * 64, first, "0", *offered, check=False).returncode != 0
    assert command("release", identity, first, "0", *offered).stdout.strip() == "RELEASED"
    assert command("acquire", identity, first, "4", *offered, check=False).returncode != 0
    args = ("create", "--name", "capeval-first", "--label", "capeval.lease=" + first)
    assert command("docker-create", identity, first, *args, check=False).returncode != 0
    assert "create" not in calls.read_text(encoding="utf-8")
    assert json.loads(command("acquire", identity, "c" * 32, "4", *offered).stdout) == offered[:4]
    args = ("create", "--name", "capeval-second", "--label", "capeval.lease=" + second)
    command("docker-create", identity, second, *args)
    assert calls.read_text(encoding="utf-8").endswith("create\n")
    late = "d" * 32
    assert command("release", identity, late, "0", *offered).stdout.strip() == "RELEASED"
    assert command("acquire", identity, late, "1", *offered, check=False).returncode != 0

    # The client loses its response before the daemon registers the container.
    uncertain = ("create", "--name", "capeval-delayed", "--label", "capeval.lease=" + second)
    assert command("docker-create", identity, second, *uncertain, check=False).returncode == 50
    unresolved = command("release", identity, second, "0", *offered, check=False)
    assert unresolved.returncode != 0 and "pending CapEval create" in unresolved.stderr
    assert command("acquire", identity, "e" * 32, "1", *offered).stdout.strip() == "BUSY"
    state.write_text("0" * 64 + " capevel-unrelated\n", encoding="utf-8")
    assert command("release", identity, second, "0", *offered, check=False).returncode != 0
    state.write_text("0" * 64 + " capeval-delayed\n", encoding="utf-8")
    assert command("release", identity, second, "0", *offered).stdout.strip() == "RELEASED"
    assert not state.exists()
    assert json.loads(command("acquire", identity, "e" * 32, "1", *offered).stdout) == [offered[4]]

    rejected_creates = (("f" * 32, "capeval-missing"), ("0" * 32, "capeval-bad-mount"),
                        ("9" * 32, "capeval-conflict"), ("8" * 32, "capeval-permission"),
                        ("7" * 32, "capeval-refused"), ("6" * 32, "capeval-bad-cpu"))
    for token, name in rejected_creates:
        assert json.loads(command("acquire", identity, token, "0").stdout) == []
        denied = ("create", "--name", name, "--label", "capeval.lease=" + token)
        assert command("docker-create", identity, token, *denied, check=False).returncode == 1
        assert command("release", identity, token, "0").stdout.strip() == "RELEASED"


def test_resume_recovers_a_host_excluded_by_preflight_only_when_identity_agrees(tmp_path):
    from cap_eval.sandbox.resource_pool import ResourcePool
    from cap_eval.storage import write_json

    token = "a" * 32
    identity = "c" * 64
    events = []

    class Host:
        address = "ssh://worker"

        def command(self, command, **kw):
            events.append(command[4:])
            if len(events) == 1:
                from cap_eval.storage import EvalError
                raise EvalError("CapEval lease belongs to a different host or daemon")
            return "RELEASED"

    log = tmp_path / "resource-leases.json"
    original = {"leases": {token: {"host": Host.address, "identity": identity, "keys": ["nvidia:card"]}}}
    write_json(log, original)
    pool = ResourcePool([], [Host()])
    pool.bind(tmp_path)
    assert read_json(log) == original
    pool.bind(tmp_path)
    assert read_json(log) == {"leases": {}}
    assert events == [("release", identity, token, "0", "nvidia:card")] * 2


def test_real_pool_moves_a_cpu_retry_off_the_previous_host(monkeypatch):
    from cap_eval.sandbox import resource_pool as resources

    first = resource_pool_test_probe(resources.Host("first"), "eval")
    second = resource_pool_test_probe(resources.Host("second"), "eval")
    monkeypatch.setattr(resources, "clear_lease", lambda *args, **kw: None)
    monkeypatch.setattr(resources, "try_lease", lambda host, cards, count, token, identity, **kw:
                        resources.Lease(host, (), token, identity))
    pool = resources.ResourcePool([first, second])
    lease = pool.acquire(0)
    assert lease.host.address == "first"
    pool.release(lease, {"verdict": "infra_error"})
    assert pool.acquire(0, avoid=("first", ())).host.address == "second"


def test_expired_wait_does_not_create_a_claim_or_request_remote_cleanup(tmp_path):
    import time
    from cap_eval.sandbox.resource_pool import ResourcePool

    class Host:
        address = "first"

        def command(self, *args, **kwargs):
            pytest.fail("An expired wait should issue no remote commands")

    pool = ResourcePool([resource_pool_test_probe(Host(), "eval")])
    pool.bind(tmp_path)
    assert pool.acquire(0, deadline=time.monotonic() - 1) is None
    assert not pool.journal.is_file()
    assert pool.reservations == {}


def test_rejected_password_command_channel_leaves_other_hosts_eligible():
    from cap_eval.sandbox.remote_docker import RemoteHost
    from cap_eval.sandbox.resource_pool import Host, ResourcePool
    from cap_eval.sandbox.ssh_password import PasswordTransport

    class ChannelRejected(Exception):
        pass

    class Client:
        def get_transport(self):
            return self

        def is_active(self):
            return True

        def open_session(self, *, timeout):
            raise ChannelRejected("session limit")

    class Healthy:
        address = "second"

        def command(self, argv, **_):
            assert argv[4] == "acquire"
            return "[]"

    first = Host("first", RemoteHost("first", transport=PasswordTransport(Client(), channel_errors=(ChannelRejected,))))
    pool = ResourcePool([resource_pool_test_probe(host, "eval") for host in (first, Healthy())])
    assert pool.acquire(0).host.address == "second"


@pytest.mark.skipif(os.name != "nt", reason="Windows OpenSSH does not multiplex")
def test_windows_password_creates_one_reusable_authenticated_session(monkeypatch):
    from cap_eval.sandbox import remote_docker, ssh_password

    actions = []

    class Transport:
        def run(self, argv, stdin, timeout):
            actions.append(argv[0])
            return subprocess.CompletedProcess(argv, 0, b"ok", b"")

    def ssh(argv, **kw):
        assert "BatchMode=yes" in argv
        return subprocess.CompletedProcess(argv, 255, b"", b"Permission denied")

    @contextmanager
    def login(host):
        actions.append("authenticated")
        yield Transport()

    monkeypatch.setattr(remote_docker.subprocess, "run", ssh)
    monkeypatch.setattr(ssh_password, "password_session", login)
    host = remote_docker.parse_remote_host("ssh://worker", user_config=True)
    with host.session(interactive=True) as connected:
        connected.run(["first"])
        connected.run(["second"])
    assert actions == ["authenticated", "first", "second"]


@pytest.mark.skipif(os.name != "nt", reason="Windows CreateProcess command line")
@pytest.mark.parametrize("proxy", [r'C:\Windows\System32\OpenSSH\ssh.exe', r'"C:\Program Files\OpenSSH\ssh.exe"', None])
def test_windows_password_proxy_preserves_paths_and_generated_jump_arguments(monkeypatch, proxy):
    from types import SimpleNamespace
    from cap_eval.sandbox import ssh_password

    options = {"hostname": "target", "user": "user", "port": "2222"}
    if proxy:
        options["proxycommand"] = f"{proxy} -W %h:%p %r@jump"
        expected = f"{proxy} -W target:2222 user@jump"
    else:
        options["proxyjump"] = "jump"
        expected = ["ssh", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
                    "-W", "[target]:2222", "--", "jump"]

    @contextmanager
    def socket_for(command):
        assert command == expected
        yield "proxy socket"

    class Client:
        def load_system_host_keys(self):
            pass

        def get_host_keys(self):
            return SimpleNamespace(lookup=lambda name: name == "[target]:2222")

        def connect(self, **kwargs):
            assert kwargs["sock"] == "proxy socket"

        def get_transport(self):
            return self

        def set_keepalive(self, seconds):
            assert seconds == 20

        def close(self):
            pass

    monkeypatch.setitem(sys.modules, "paramiko", SimpleNamespace(SSHClient=Client, SSHException=RuntimeError))
    monkeypatch.setattr(ssh_password, "resolved_ssh_options", lambda _: options)
    monkeypatch.setattr(ssh_password, "proxy_socket", socket_for)
    monkeypatch.setattr(ssh_password.getpass, "getpass", lambda _: "unused test password")
    with ssh_password.password_session(object()):
        pass


def test_password_forwards_route_by_destination_and_cancel_independently(monkeypatch):
    from cap_eval.sandbox import sandbox_network, ssh_password

    class ForwardTransport:
        handler = None
        port = 34500

        def is_active(self):
            return True

        def close(self):
            raise AssertionError("No relay request should disconnect the transport")

        def request_port_forward(self, host, port, handler):
            assert (host, port) == ("127.0.0.1", 0)
            self.handler = handler
            self.port += 1
            return self.port

        def global_request(self, operation, destination):
            assert operation == "cancel-tcpip-forward"
            cancelled.append(destination[1])
            return object()

    class Channel:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            self.close()

        def close(self):
            closed.set()

    class Stream(Channel):
        def settimeout(self, _):
            pass

        def close(self):
            pass

    from threading import Event
    closed = Event()
    connections, cancelled = [], []
    mock = ForwardTransport()
    client = type("Client", (), {"get_transport": lambda self: mock})()
    connection = ssh_password.PasswordTransport(client)

    def connect(destination, **_):
        connections.append(destination[1])
        return Stream()

    monkeypatch.setattr(ssh_password.socket, "create_connection", connect)
    monkeypatch.setattr(sandbox_network, "transfer", lambda *_: None)

    def channel_for(port):
        closed.clear()
        mock.handler(Channel(), ("127.0.0.1", 12345), ("127.0.0.1", port))
        assert closed.wait(2)

    with connection.reverse(18201) as first:
        with connection.reverse(18202) as second:
            channel_for(first)
            channel_for(second)
        channel_for(second)
        channel_for(first)
    assert connections == [18201, 18202, 18201]
    assert cancelled == [second, first]


def test_proxy_socket_exchanges_data_through_a_windows_compatible_stream():
    from cap_eval.sandbox.ssh_password import proxy_socket

    program = "import sys; sys.stdout.buffer.write(sys.stdin.buffer.read(5)[::-1]); sys.stdout.flush()"
    with proxy_socket([sys.executable, "-I", "-c", program]) as endpoint:
        endpoint.settimeout(2)
        endpoint.sendall(b"hello")
        received = bytearray()
        while len(received) < 5:
            chunk = endpoint.recv(5 - len(received))
            assert chunk
            received.extend(chunk)
    assert received == b"olleh"


def test_pool_keeps_only_confirmed_cards_and_holds_them_until_release(tmp_path, monkeypatch):
    from cap_eval.sandbox import resource_pool as resources

    status = resource_pool_test_probe(resources.Host("host"), "eval")
    cards = tuple(replace(card, state="free") for card in status.cards)
    pool = resources.ResourcePool([replace(status, cards=cards)])
    pool.bind(tmp_path)
    monkeypatch.setattr(resources, "inventory", lambda host, **kw: cards)
    monkeypatch.setattr(resources, "allocated_keys", lambda host, **kw: set())
    monkeypatch.setattr(resources, "try_lease", lambda host, options, count, token, identity, **kw:
                        resources.Lease(host, options[:count], token, identity))
    lease = pool.acquire(1)
    document = read_json(tmp_path / "resource-leases.json")["leases"][lease.token]
    assert document["keys"] == list(lease.keys)

    def unavailable(*args, **kwargs):
        raise resources.EvalError("Docker unavailable")

    monkeypatch.setattr(resources, "clear_lease", unavailable)
    pool.release(lease, {"verdict": "pass"})
    assert (status.host.address, lease.keys[0]) in pool.held
    assert lease.token in pool.reservations and lease.token in pool.cleanup_errors

    monkeypatch.setattr(resources, "clear_lease", lambda *args, **kwargs: None)
    assert pool.clear(lease.host, lease.token)
    assert (status.host.address, lease.keys[0]) not in pool.held
    assert not pool.reservations and not pool.cleanup_errors


def test_remote_program_probe_uses_mounts_environment_and_init(tmp_path, monkeypatch):
    from cap_eval.sandbox import resource_pool as resources

    image = "sha256:" + "1" * 64
    observed = []
    monkeypatch.setattr(resources.Host, "docker", lambda *a, **kw: image)
    monkeypatch.setattr(resources.Host, "command", lambda *a, **kw: "a" * 64)

    def probe(host, image, options, entrypoint, argv, **kwargs):
        observed.append((options, entrypoint, argv))
        return "python3"

    monkeypatch.setattr(resources.Host, "probe_container", probe)
    sandbox = {"mounts": [{"source": "/training", "target": "/opt/training"}],
               "env": {"CANN_HOME": "/opt/training"}, "init_shell": ". /opt/training/set_env.sh"}
    host = resources.Host("ssh://worker")
    result = resources.probe_host(host, image, programs=("python3",), sandbox=sandbox)
    assert result.programs == ("python3",)
    options, entrypoint, argv = observed[0]
    assert "CANN_HOME=/opt/training" in options
    assert any("src=/training,dst=/opt/training" in word for word in options)
    assert entrypoint == "/bin/bash" and any(". /opt/training/set_env.sh" in word for word in argv)
