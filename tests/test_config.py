from pathlib import Path

import pytest
from pydantic import ValidationError

from poe2_pricer.config import Settings

ENV_EXAMPLE = Path(__file__).parents[1] / ".env.example"


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for name in Settings.model_fields:
        monkeypatch.delenv(name.upper(), raising=False)


def test_default_bind_host_is_loopback():
    assert Settings(_env_file=None).bind_host == "127.0.0.1"


@pytest.mark.parametrize("host", ["192.168.1.10", "100.100.1.2", "fd7a:115c:a1e0::1"])
def test_accepts_lan_and_tailscale(monkeypatch, host):
    monkeypatch.setenv("BIND_HOST", host)
    assert Settings(_env_file=None).bind_host == host


@pytest.mark.parametrize(
    "host", ["0.0.0.0", "::", "::ffff:0.0.0.0", "8.8.8.8", "example.com"]
)
def test_rejects_wildcard_public_and_hostname(monkeypatch, host):
    monkeypatch.setenv("BIND_HOST", host)
    with pytest.raises(ValidationError):
        Settings(_env_file=None)


def test_default_realm_is_intl():
    assert Settings(_env_file=None).poe2_realm == "intl"


@pytest.mark.parametrize("realm", ["intl", "tw"])
def test_accepts_supported_realms(monkeypatch, realm):
    monkeypatch.setenv("POE2_REALM", realm)
    assert Settings(_env_file=None).poe2_realm == realm


@pytest.mark.parametrize("realm", ["poe2", "unknown"])
def test_rejects_unsupported_realms(monkeypatch, realm):
    monkeypatch.setenv("POE2_REALM", realm)
    with pytest.raises(ValidationError, match="poe2_realm"):
        Settings(_env_file=None)


def test_reasoning_effort_defaults_to_medium():
    assert Settings(_env_file=None).new_api_reasoning_effort == "medium"


@pytest.mark.parametrize("effort", ["", "minimal", "low", "medium", "high"])
def test_accepts_reasoning_effort(monkeypatch, effort):
    monkeypatch.setenv("NEW_API_REASONING_EFFORT", effort)
    assert Settings(_env_file=None).new_api_reasoning_effort == effort


def test_reasoning_effort_accepts_none():
    settings = Settings(_env_file=None, new_api_reasoning_effort=None)
    assert settings.new_api_reasoning_effort is None


@pytest.mark.parametrize("effort", ["med", "MEDIUM", "example-model"])
def test_rejects_invalid_reasoning_effort(monkeypatch, effort):
    monkeypatch.setenv("NEW_API_REASONING_EFFORT", effort)
    with pytest.raises(ValidationError, match="new_api_reasoning_effort"):
        Settings(_env_file=None)


def test_empty_values_in_env_file(monkeypatch, tmp_path):
    """推理強度留空代表停用；其他欄位留空仍採用預設值或較低優先的來源。"""
    env_file = tmp_path / ".env"
    env_file.write_text("NEW_API_REASONING_EFFORT=\nBIND_PORT=\nPOE2_LEAGUE=Foo\n")
    monkeypatch.setenv("POE2_LEAGUE", "")
    settings = Settings(_env_file=env_file)
    assert settings.new_api_reasoning_effort == ""
    assert settings.bind_port == 8000
    assert settings.poe2_league == "Foo"


def test_env_example_matches_settings_and_has_no_secrets():
    pairs = dict(
        line.split("=", 1)
        for line in ENV_EXAMPLE.read_text(encoding="utf-8").splitlines()
        if line and not line.startswith("#")
    )
    assert set(pairs) == {name.upper() for name in Settings.model_fields}
    assert pairs["NEW_API_API_KEY"] == ""
    assert pairs["POE2_POESESSID"] == ""
    assert Settings(_env_file=ENV_EXAMPLE).poe2_realm == "intl"
    assert Settings(_env_file=ENV_EXAMPLE).new_api_reasoning_effort == "medium"
