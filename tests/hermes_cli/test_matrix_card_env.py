"""Matrix WebApp card env var exposure and password-only setup tests."""
from __future__ import annotations

from types import SimpleNamespace

from hermes_cli.config_defaults import OPTIONAL_ENV_VARS
from hermes_cli.setup_hidden_env import is_setup_hidden_env
from hermes_cli.web_routers.messaging import _platform_enablement
from hermes_cli.web_server_messaging import _build_catalog_entry


def test_matrix_advanced_env_vars_registered_and_unhidden() -> None:
    for key in ("MATRIX_ALLOWED_ROOMS", "MATRIX_SESSION_SCOPE", "MATRIX_E2EE_MODE"):
        assert key in OPTIONAL_ENV_VARS
        assert OPTIONAL_ENV_VARS[key].get("advanced") is True
        assert OPTIONAL_ENV_VARS[key].get("password") is not True

    for key in ("MATRIX_REQUIRE_MENTION", "MATRIX_FREE_RESPONSE_ROOMS", "MATRIX_AUTO_THREAD"):
        assert is_setup_hidden_env(key) is False


def test_matrix_catalog_entry_omits_access_token_from_required_env() -> None:
    plugin_entry = SimpleNamespace(
        required_env=("MATRIX_HOMESERVER", "MATRIX_ACCESS_TOKEN", "MATRIX_USER_ID"),
        optional_env=(),
        label="Matrix",
        install_hint="",
        dashboard_label="Matrix",
        dashboard_description="",
        docs_url="",
        dashboard_env_vars=(),
        dashboard_required_env=None,
    )
    entry = _build_catalog_entry("matrix", plugin_entry=plugin_entry, env_table=OPTIONAL_ENV_VARS)
    assert "MATRIX_ACCESS_TOKEN" not in entry["required_env"]
    assert "MATRIX_HOMESERVER" in entry["required_env"]
    assert "MATRIX_USER_ID" in entry["required_env"]


def test_matrix_scoped_enablement_accepts_password_or_access_token() -> None:
    entry = {"required_env": ("MATRIX_HOMESERVER", "MATRIX_USER_ID")}
    base = {"MATRIX_HOMESERVER": "https://matrix.example.test", "MATRIX_USER_ID": "@bot:example.test"}

    configured_none, *_ = _platform_enablement("matrix", entry, base, scoped=True, source_keys=set())
    configured_pw, *_ = _platform_enablement(
        "matrix", entry, {**base, "MATRIX_PASSWORD": "secret"}, scoped=True, source_keys=set(),
    )
    configured_tok, *_ = _platform_enablement(
        "matrix", entry, {**base, "MATRIX_ACCESS_TOKEN": "tok"}, scoped=True, source_keys=set(),
    )
    assert configured_none is False
    assert configured_pw is True
    assert configured_tok is True
