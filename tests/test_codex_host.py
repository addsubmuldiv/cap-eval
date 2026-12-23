import tomllib
from uuid import uuid4

import pytest

from cap_eval.accounting.usage import HOST_CODEX_SUBSCRIPTION
from cap_eval.planning.profiles import validate_profile
from cap_eval.sandbox.codex_host import HostCodex, environment_config
from cap_eval.sandbox.codex_host_client import request
from cap_eval.storage import EvalError


def test_host_subscription_is_explicit_and_has_no_local_executor(tmp_path):
    profile = {"runtime": "docker", "image": "probe:local", "credential_mode": "subscription"}
    with pytest.raises(EvalError, match="trusted local"):
        validate_profile(profile, "test")
    profile["usage"] = {"metering": HOST_CODEX_SUBSCRIPTION}
    validate_profile(profile, "test")

    config = tomllib.loads(environment_config("trial-container"))
    assert config["include_local"] is False
    assert config["default"] == config["environments"][0]["id"] == "container"
    assert config["environments"][0]["args"][:3] == ["exec", "-i", "trial-container"]

    engine = HostCodex("codex", tmp_path, tmp_path, "gpt-6-luna", tmp_path / "stderr")
    payload = request(["exec", "--json", "--model", "gpt-6-luna", "run the test"])
    args = engine.command(payload)
    assert args[-1] == "-" and "run the test" not in args
    with pytest.raises(ValueError, match="model"):
        engine.command({**payload, "model": "different-model"})
    session = str(uuid4())
    resume = request(["exec", "--sandbox", "workspace-write", "resume", "--json", session, "continue"])
    with pytest.raises(ValueError, match="session"):
        engine.command(resume)
    engine.sessions.add(session)
    assert engine.command(resume)[-3:] == ["resume", session, "-"]
    with pytest.raises(ValueError):
        request(["exec", "--remote", "ws://outside", "run the test"])
