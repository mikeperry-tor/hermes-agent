"""Matrix rejects unknown encryption and session settings at save and startup."""

import pytest
from fastapi import HTTPException

from gateway.config import PlatformConfig
from hermes_cli.web_routers.messaging import _env_value_rules, _validate_messaging_env_value
from plugins.platforms.matrix.adapter import MatrixAdapter


@pytest.mark.parametrize(("key", "value"), [
    ("MATRIX_E2EE_MODE", "requird"),
    ("MATRIX_SESSION_SCOPE", "thred"),
])
def test_unknown_matrix_setting_is_rejected_before_save_and_on_startup(monkeypatch, key, value):
    monkeypatch.setenv(key, value)
    with pytest.raises(ValueError, match=key):
        MatrixAdapter(PlatformConfig())
    monkeypatch.delenv(key)
    with pytest.raises(ValueError, match=key):
        MatrixAdapter(PlatformConfig(extra={key.removeprefix("MATRIX_").lower(): value}))

    with pytest.raises(HTTPException) as exc:
        _validate_messaging_env_value(_env_value_rules("matrix"), key, value)
    assert exc.value.status_code == 400
    assert key in exc.value.detail and value not in exc.value.detail


@pytest.mark.parametrize(("mode", "scope", "expected"), [
    ("", "", "off"), ("required", "auto", "required"), (" Require ", " Room ", "required"),
    ("on", "thread", "required"), ("true", "ROOM", "required"), ("yes", "room", "required"),
    ("1", "room", "required"), ("preferred", "thread", "optional"), ("prefer", "room", "optional"),
    ("optional", "room", "optional"), ("off", "auto", "off"), ("false", "auto", "off"),
    ("0", "auto", "off"), ("no", "auto", "off"),
])
def test_matrix_dashboard_and_adapter_agree_on_modes(monkeypatch, mode, scope, expected):
    monkeypatch.delenv("MATRIX_ENCRYPTION", raising=False)
    rules = _env_value_rules("matrix")
    for key, value in (("MATRIX_E2EE_MODE", mode), ("MATRIX_SESSION_SCOPE", scope)):
        _validate_messaging_env_value(rules, key, value)
        monkeypatch.setenv(key, value)
    adapter = MatrixAdapter(PlatformConfig())
    assert adapter._e2ee_mode == expected
    assert adapter._matrix_session_scope == (scope.strip().lower() or "auto")


def test_matrix_legacy_encryption_precedence(monkeypatch):
    monkeypatch.setenv("MATRIX_ENCRYPTION", "true")
    monkeypatch.delenv("MATRIX_E2EE_MODE", raising=False)
    assert MatrixAdapter(PlatformConfig())._e2ee_mode == "required"
    assert MatrixAdapter(PlatformConfig(extra={"e2ee_mode": False}))._e2ee_mode == "required"
    monkeypatch.setenv("MATRIX_E2EE_MODE", "off")
    assert MatrixAdapter(PlatformConfig())._e2ee_mode == "off"
