import json
from dataclasses import replace
from types import SimpleNamespace

import pytest

from cap_eval.sandbox.distributed import Group, compile_group
from cap_eval.sandbox.distributed_ssh import SSHGroup, clean_ssh_lease
from cap_eval.sandbox.resource_pool import Card, Host, HostStatus, Lease, selected_sandbox
from cap_eval.storage import EvalError, read_json, write_json


def test_simulator_requires_a_complete_group():
    profile = {"backend": "local-docker", "worker_image": "training", "workers": ["a", "b"]}
    with pytest.raises(EvalError, match="3 nodes"):
        compile_group(profile, {"nodes": 3, "devices_per_node": 1, "accelerator": "simulated"}, 10, str)


def test_group_claim_rolls_back_when_another_trial_owns_a_node(tmp_path, monkeypatch):
    group = Group({"workers": ["a", "b"], "nodes": 2, "worker_image": "training"}, tmp_path)
    calls = []
    own = []

    def docker(args, **kwargs):
        calls.append(args)
        if args[0] == "create":
            if args[args.index("--name") + 1] == "capeval-node-b":
                return None
            own.append("reservation-id")
            return "reservation-id"
        if args[0] == "ps" and args[-1].endswith("=reservation"):
            return "\n".join(own)
        if args[0] == "rm":
            assert args[2:] == ["reservation-id"]
            own.clear()
        return ""

    monkeypatch.setattr("cap_eval.sandbox.distributed.docker", docker)
    assert group.claim() is False
    assert len([args for args in calls if args[0] == "create"]) == 2
    assert not own
    assert not list(tmp_path.glob("*.json"))


def ssh_workers():
    image = "sha256:" + "a" * 64
    nodes = [{"ssh": f"ssh://worker-{index}", "train_address": f"10.1.0.{index}"} for index in (1, 2)]
    gpu = Card("nvidia", "GPU-1", 0, "A100", "500", "free")
    statuses = [HostStatus(Host(row["ssh"]), image, (gpu,), ("python3",), str(index) * 64)
                for index, row in enumerate(nodes, start=1)]
    pool = {"backend": "ssh-docker", "worker_image": "training:latest", "workers": nodes, "rendezvous_port": 29502}
    request = {"nodes": 2, "devices_per_node": 1, "accelerator": "nvidia"}
    return pool, request, statuses


def test_ssh_preflight_requires_distinct_hosts_with_compatible_cards(monkeypatch):
    pool, request, statuses = ssh_workers()
    results = [(node, status, None) for node, status in zip(pool["workers"], statuses, strict=True)]
    monkeypatch.setattr("cap_eval.sandbox.distributed_ssh.inspect_workers", lambda *_args, **_kwargs: results)
    resolved = compile_group(pool, request, 30, str)
    assert resolved["worker_image"] == statuses[0].image
    assert resolved["rendezvous_port"] == 29502
    results[1] = (pool["workers"][1], statuses[0], None)
    with pytest.raises(EvalError, match="same Docker host"):
        compile_group(pool, request, 30, str)


def test_ssh_cpu_groups_use_port_leases_without_probing_accelerators(tmp_path, monkeypatch):
    pool, request, statuses = ssh_workers()
    request.update(accelerator="cpu", devices_per_node=0)
    cpu_hosts = {status.host.address: HostStatus(status.host, status.image, (), status.programs, status.identity)
                 for status in statuses}

    def probe(host, image, *, inspect_cards, **options):
        assert not inspect_cards
        return cpu_hosts[host.address]

    def claim(host, cards, count, token, identity, *, required):
        assert count == len(cards) == 1 and cards[0].key == required == "capeval-training-port:29502"
        return Lease(host, tuple(cards), token, identity)

    monkeypatch.setattr("cap_eval.sandbox.distributed_ssh.probe_host", probe)
    monkeypatch.setattr("cap_eval.sandbox.distributed_ssh.try_lease", claim)
    monkeypatch.setattr("cap_eval.sandbox.distributed_ssh.clear_lease", lambda *args, **kwargs: None)
    spec = compile_group(pool, request, 30, str)
    group = SSHGroup(spec, tmp_path)
    assert group.claim()
    assert [node["cards"] for node in group.receipt()["nodes"]] == [[], []]
    group.release()


def test_ssh_lease_fences_cards_and_port_and_rolls_back_partial_group(tmp_path, monkeypatch):
    pool, request, statuses = ssh_workers()
    results = [(node, status, None) for node, status in zip(pool["workers"], statuses, strict=True)]
    monkeypatch.setattr("cap_eval.sandbox.distributed_ssh.inspect_workers", lambda *_args, **_kwargs: results)
    monkeypatch.setattr("cap_eval.sandbox.distributed_ssh.allocated_keys", lambda host: set())
    monkeypatch.setattr("cap_eval.sandbox.distributed_ssh.infiniband_device_paths", lambda host: [])
    held, released = {}, []
    busy = {statuses[1].host.address}

    def claim(host, cards, count, token, identity, *, required):
        assert count == 2 and required == "capeval-training-port:29502"
        if host.address in busy:
            return None
        receipt = Lease(host, tuple(cards), token, identity)
        held[host.address] = receipt.keys
        return receipt

    def release(host, token, keys, identity):
        released.append(host.address)
        assert tuple(keys) == held.pop(host.address)

    monkeypatch.setattr("cap_eval.sandbox.distributed_ssh.try_lease", claim)
    monkeypatch.setattr("cap_eval.sandbox.distributed_ssh.clear_lease", release)
    group = SSHGroup({**pool, **request}, tmp_path)
    assert not group.claim()
    assert not held and released == [statuses[0].host.address] and not list(tmp_path.iterdir())
    busy.clear()
    assert group.claim()
    topology = group.topology()
    assert topology["master"] == "10.1.0.1:29502"
    assert [item["devices"] for item in topology["nodes"]] == [[0], [0]]
    assert len(held) == 2
    group.release()
    assert not held and not list(tmp_path.iterdir())


def test_ssh_gpu_workers_forward_local_rdma_devices_and_groups(tmp_path, monkeypatch):
    pool, request, statuses = ssh_workers()
    group = SSHGroup({**pool, **request}, tmp_path)
    rdma_paths = ["/dev/infiniband/rdma_cm", "/dev/infiniband/uverbs3"]
    launches = []

    def remote_for(devices):
        def run(args, **options):
            if args[0] == "mkdir":
                return
            assert args[:3] == ["python3", "-I", "-c"]
            return SimpleNamespace(stdout=json.dumps(devices).encode())

        def device_gids(paths):
            assert paths == devices
            return [1000, 1100]

        return SimpleNamespace(work_directory=lambda **_: "/tmp/worker", remote_ids=lambda: (1000, 1000), run=run,
                               device_gids=device_gids, upload_path=lambda *_args: None)

    def claim(host, cards, count, token, identity, *, required):
        return Lease(host, tuple(cards), token, identity)

    monkeypatch.setattr("cap_eval.sandbox.distributed_ssh.try_lease", claim)
    monkeypatch.setattr("cap_eval.sandbox.distributed_ssh.create_container", lambda args, *_args, **options: launches.append(args))
    monkeypatch.setattr(group, "cleanup_job", lambda *_args: None)
    for rank, (node, status, devices) in enumerate(zip(pool["workers"], statuses, [rdma_paths, []], strict=True)):
        card = replace(status.cards[0], identity=f"GPU-{rank}")
        status = replace(status, host=Host(node["ssh"], remote_for(devices)))
        assert group.claim_node(node, status, [card], count=1)

    with group.worker_job(tmp_path, ["python3", "train.py"], "a" * 32, None) as workers:
        assert len(workers) == 2

    def values(args, flag):
        return [value for option, value in zip(args, args[1:]) if option == flag]

    assert [values(args, "--device") for args in launches] == [rdma_paths, []]
    assert [values(args, "--group-add") for args in launches] == [["1100"], []]
    for rank, args in enumerate(launches):
        assert values(args, "--gpus") == [f'"device=GPU-{rank}"']
        assert f"CUDA_VISIBLE_DEVICES=GPU-{rank}" in values(args, "--env")


def test_disconnected_ssh_worker_keeps_its_lease_until_recovery(tmp_path, monkeypatch):
    pool, _, _ = ssh_workers()
    healthy, disconnected = pool["workers"]
    path = tmp_path / "lease.json"
    write_json(path, {"backend": "ssh-docker", "leases": [healthy, disconnected]})
    released = []

    def clean(entry, _connections):
        if entry == disconnected:
            raise OSError("SSH disconnected")
        released.append(entry["ssh"])

    monkeypatch.setattr("cap_eval.sandbox.distributed_ssh.clean_node", clean)
    with pytest.raises(EvalError, match="SSH disconnected"):
        clean_ssh_lease(path)
    assert read_json(path)["leases"] == [disconnected]
    assert released == [healthy["ssh"]]

    monkeypatch.setattr("cap_eval.sandbox.distributed_ssh.clean_node", lambda entry, _: released.append(entry["ssh"]))
    clean_ssh_lease(path)
    assert released == [healthy["ssh"], disconnected["ssh"]] and not path.exists()


def test_unacknowledged_ssh_create_stays_for_fenced_recovery(tmp_path, monkeypatch):
    pool, request, statuses = ssh_workers()
    group = SSHGroup({**pool, **request}, tmp_path)
    calls, cleaned = [], []
    for index, (node, status) in enumerate(zip(pool["workers"], statuses, strict=True)):
        remote = SimpleNamespace(work_directory=lambda **_: "/tmp/worker", remote_ids=lambda: (1000, 1000),
                                 run=lambda *_a, **_kw: None, upload_path=lambda *_a, **_kw: None)
        lease = Lease(Host(node["ssh"], remote), status.cards, str(index) * 32, status.identity)
        group.entries.append({**node, "token": lease.token, "stages": []})
        group.selected.append((node, lease, selected_sandbox({"image": status.image}, lease)))

    def create(args, name, *rest, **kwargs):
        calls.append(name)
        if len(calls) == 2:
            raise EvalError("Docker create acknowledgement lost")

    monkeypatch.setattr("cap_eval.sandbox.distributed_ssh.create_container", create)
    monkeypatch.setattr(group, "cleanup_job", lambda confirmed, _: cleaned.extend(item[2] for item in confirmed))
    job = "f" * 32
    with pytest.raises(EvalError, match="acknowledgement lost"):
        with group.worker_job(tmp_path, ["python3", "train.py"], job, 100):
            pytest.fail("Workers cannot be started before every container is ready")
    assert cleaned == calls[:1]
    assert read_json(group.path)["leases"][1]["stages"] == [f"capeval-training-{job}"]
