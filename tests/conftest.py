"""Never let a developer's personal software profile alter test execution."""
import pytest


@pytest.fixture(autouse=True)
def isolated_software_config(tmp_path, monkeypatch):
    monkeypatch.setenv("CAP_EVAL_CONFIG", str(tmp_path / "software" / "config.yaml"))
