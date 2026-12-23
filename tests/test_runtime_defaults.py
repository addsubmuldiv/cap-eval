from contextlib import ExitStack
import json
from pathlib import Path

import pytest
import yaml

from cap_eval.planning.config import normalize_sandbox
from cap_eval.planning.profiles import merge_config, validate_profile, validate_software
from cap_eval.sandbox import command_sandbox as docker, runtime_defaults as policy
from cap_eval.sandbox.resource_pool import Host
from cap_eval.storage import EvalError


@pytest.mark.parametrize("total,shm", [(32, 8), (64, 16), (256, 64), (2048, 128)])
def test_auto_training_limits(total, shm):
    limits = policy.resolve({}, total * policy.GIB, training=True)
    assert limits["shm_size"] == f"{shm}g"
    assert limits["tmpfs_exec"] and limits["pids_limit"] == 8192
    assert limits["nofile_limit"] == 1048576
    assert not policy.resolve({}, total * policy.GIB)["tmpfs_exec"]


def test_qwen4_regression():
    path = Path(__file__).parents[1] / "examples/profiles/qwen4-a2.yaml"
    data = validate_software(yaml.safe_load(path.read_text(encoding="utf-8")))
    profile = data["profiles"]["qwen4-a2-auto"]
    sandbox = {"container": policy.options(profile, profile=True)}
    limits = policy.resolve(sandbox, 2048 * policy.GIB)
    assert limits["shm_size"] == "128g"
    assert limits["min_free_disk"] == 50 * policy.GIB
    assert policy.cache_env({"_limits": limits})["HF_DATASETS_CACHE"] == "/cache/hf/datasets"
    with pytest.raises(EvalError, match="/dev/shm"):
        policy.resolve(sandbox, 128 * policy.GIB)
    with pytest.raises(EvalError, match="/dev/shm"):
        policy.resolve({"container": policy.merge(sandbox["container"], {"resources": {"shm_size": "32g"}})},
                       2048 * policy.GIB)


@pytest.mark.parametrize("section,options", [
    ("resources", {"memory_limit": -1}), ("resources", {"nofile_limit": True}),
    ("permissions", {"tmpfs_exec": "false"}), ("cache", {"root": "/workspace"}),
    ("cache", {"root": "/cache/../etc"}), ("cache", {"backend": "tmpfs", "cleanup": False}),
    ("resources", {"shm_size": "12xx"}), ("preflight", {"arbitrary": True}),
])
def test_reject_broken_policy(section, options):
    with pytest.raises(EvalError):
        validate_profile({"runtime": "docker", "image": "example", section: options}, "bad")


def test_profile_merge_preserves_old_fields_and_explicit_false(tmp_path):
    path = tmp_path / "profiles.yaml"
    profile = {"runtime": "docker", "image": "test", "shm_size": "8g", "tmpfs_exec": True,
               "resources": {"pids_limit": 4096}, "cache": {"backend": "tmpfs"}}
    path.write_text(yaml.safe_dump({"default_profile": "test", "profiles": {"test": profile}}))
    config = {"profile": "test", "tasks": "tasks", "workflows": [{"name": "fake", "path": "test.py"}],
              "tmpfs_exec": False, "container": {"resources": {"shm_size": "12g", "cache_size": "4g"}}}
    merged, _ = merge_config(config, path=path)
    sandbox = normalize_sandbox({"container": merged["container"]}, "test", require_image=False)
    limits = policy.resolve(sandbox, 128 * policy.GIB, training=True)
    assert limits["pids_limit"] == 4096 and not limits["tmpfs_exec"]
    assert limits["shm_size"] == "12g" and limits["cache_size"] == 4 * policy.GIB
    with ExitStack() as stack:
        args = policy.cache_mount(stack, {"_limits": limits}, 123, 456)
        assert "uid=123,gid=456" in args[1] and "size=4294967296" in args[1]


def test_isolated_cache_cleanup_and_legacy_env(tmp_path):
    sandbox = {"_limits": policy.resolve({}, 64 * policy.GIB)}
    with ExitStack() as stack:
        for _ in range(2):
            policy.cache_mount(stack, sandbox, 0, 0, scratch=tmp_path)
        assert len(list(tmp_path.iterdir())) == 2
    assert not list(tmp_path.iterdir())
    with pytest.raises(EvalError, match="conflicts"):
        policy.resolve({"mounts": [{"target": "/cache/data"}]}, 4 * policy.GIB)


@pytest.mark.parametrize("ok", [True, False])
def test_probe_and_runtime_share_limits(monkeypatch, tmp_path, ok):
    monkeypatch.setattr(policy.os, "getuid", lambda: 1001, raising=False)
    monkeypatch.setattr(policy.os, "getgid", lambda: 1001, raising=False)
    monkeypatch.setattr(docker, "docker_host", lambda remote: {"memory_bytes": 512 * policy.GIB})
    sandbox = {"image": "sha256:" + "a" * 64, "env": {"HF_HOME": "/tmp/custom"},
               "container": {"permissions": {"tmpfs_exec": True}, "resources": {"memory_limit": "64g"}}}

    def probe(self, image, flags, entry, argv, **kwargs):
        assert "HF_HOME=/tmp/custom" in flags and "TRITON_CACHE_DIR=/cache/triton" in flags
        assert flags[flags.index("--shm-size") + 1] == "16g"
        assert flags[flags.index("--memory") + 1] == str(64 * policy.GIB)
        assert "--privileged" not in flags
        assert entry == "python3"
        compile(argv[2], "<probe>", "exec")
        compile(argv[-1], "<device>", "exec")
        return "CAPEVAL_RUNTIME=" + json.dumps({"ok": ok, "missing_uid": True, "error": "read-only cache"})

    monkeypatch.setattr(Host, "probe_container", probe)
    if not ok:
        with pytest.raises(EvalError, match="read-only cache"):
            policy.inspect_runtime(sandbox, scratch=tmp_path)
    else:
        resolved, receipt = policy.inspect_runtime(sandbox, scratch=tmp_path)
        assert resolved["_missing_uid"] and receipt["limits"]["shm_size"] == "16g"
        assert "--ulimit" in docker.container_limit_flags(resolved)
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("result", ["ok", "uid_missing", "no_devices"])
def test_distributed_probe_maps_uid_before_hccl(monkeypatch, tmp_path, result):
    monkeypatch.setattr(policy.os, "getuid", lambda: 1003, raising=False)
    monkeypatch.setattr(policy.os, "getgid", lambda: 1004, raising=False)
    monkeypatch.setattr(docker, "docker_host", lambda remote: {"memory_bytes": 512 * policy.GIB})
    sandbox = {"image": "sha256:" + "a" * 64, "devices": [f"/dev/davinci{i}" for i in (1, 5, 6, 7)],
               "container": {"preflight": {"distributed": True}}}
    users = "root:x:0:0:root:/root:/bin/sh\nexisting:x:44:44::/:/bin/false\n"
    calls = []

    def probe(self, image, flags, entry, argv, **kwargs):
        calls.append(list(flags))
        assert flags[flags.index("--user") + 1] == "1003:1004"
        assert "--cap-drop=ALL" in flags
        mounts = [f for f in flags if "dst=/etc/passwd" in f]
        if len(calls) == 1:
            assert not mounts
            return "CAPEVAL_RUNTIME=" + json.dumps({"ok": True, "missing_uid": True, "image_users": users})
        assert len(mounts) == 1 and mounts[0].endswith(",readonly")
        path = Path(mounts[0].split("src=", 1)[1].split(",dst=", 1)[0])
        assert path.read_text().startswith(users + "capeval:x:1003:1004:")
        return "CAPEVAL_RUNTIME=" + json.dumps({"ok": True, "missing_uid": result == "uid_missing",
                                               "devices_tested": 0 if result == "no_devices" else 4})

    monkeypatch.setattr(Host, "probe_container", probe)
    if result == "ok":
        resolved, receipt = policy.inspect_runtime(sandbox, scratch=tmp_path)
        assert receipt["uid_mapped"] and receipt["devices_tested"] == 4
        assert "image_users" not in receipt and resolved["_image_users"] == users
    else:
        with pytest.raises(EvalError, match="UID mapping|accelerator test"):
            policy.inspect_runtime(sandbox, scratch=tmp_path)
    assert len(calls) == 2 and not list(tmp_path.iterdir())


def test_profile_ui_roundtrip():
    from cap_eval.ui.server import _profiles_payload, _profile_draft, PROFILE_FORM_FIELDS
    profile = {"image": "test", "runtime": "docker", "cache": {"cleanup": False}, "tmpfs_exec": True,
               "resources": {"min_shm": "32g"}, "preflight": {"distributed": True}}
    payload = _profiles_payload(Path("config.yaml"), {"profiles": {"p": profile}}, True, "1")
    body = {"fields": {k: v for k, v in profile.items() if k in PROFILE_FORM_FIELDS},
            "extras_yaml": payload["profile_extras"]["p"]}
    assert _profile_draft(body, "p") == profile


@pytest.mark.parametrize("mode", ["ok", "busy", "failure", "save", "disabled"])
def test_explicit_runtime_check_uses_and_releases_real_lease(tmp_path, monkeypatch, mode):
    from types import SimpleNamespace
    from cap_eval.planning import quickstart
    from cap_eval.sandbox import resource_pool as pool

    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    cards = tuple(pool.Card("nvidia", f"id-{i}", i, "GPU", "550", "free") for i in range(4))
    status = pool.HostStatus(Host("local"), "image", cards, (), "a" * 64)
    sandbox = {"image": "image", "container": {"preflight": {"enabled": mode != "disabled", "distributed": True}}}
    tasks = [{"id": str(i), "cards": n, "sandbox": sandbox} for i, n in enumerate((2, 4, 4))]
    check = quickstart.Check(hosts=[status], plan=SimpleNamespace(manifest={"tasks": tasks}))
    events = []

    def acquire(self, count, *, deadline):
        events.append(("acquire", count))
        if mode != "busy":
            return pool.Lease(status.host, cards[:count], "test", status.identity)

    def inspect(target, *, include_devices=True):
        if not include_devices:
            assert "_lease" not in target
            return target, {"ok": True}
        count = len(target["_lease"].cards)
        events.append(("test", count))
        if mode == "failure":
            raise EvalError("AllReduce failed")
        return target, {"ok": True, "devices_tested": count}

    monkeypatch.setattr(pool.ResourcePool, "acquire", acquire)
    monkeypatch.setattr(pool.ResourcePool, "release", lambda self, lease, record: events.append(("release", len(lease.cards))))
    monkeypatch.setattr(pool, "verify_visible", lambda lease, target: events.append(("visible", len(lease.cards))))
    monkeypatch.setattr(policy, "inspect_runtime", inspect)
    quickstart.probe_runtime_limits(check, probe_devices=mode != "save")
    if mode in ("ok", "failure"):
        assert events == [(op, n) for n in (2, 4) for op in ("acquire", "visible", "test", "release")]
        if mode == "ok":
            assert [r["devices_tested"] for r in check.runtime_probes] == [2, 4]
        else:
            assert len(check.issues) == 2 and all(i["severity"] == "error" for i in check.issues)
    elif mode == "busy":
        assert events == [("acquire", 2), ("acquire", 4)]
        assert all(i["severity"] == "warning" for i in check.issues)
        assert all(r["devices_deferred"] for r in check.runtime_probes)
    else:
        assert not events and all(bool(r.get("devices_deferred")) == (mode == "save") for r in check.runtime_probes)
