"""Matrix's Channels-page card (Desktop + web dashboard): the PlatformEntry ``dashboard_*`` /
``docs_url`` fields register() spreads in. Kept apart from adapter.py, which is over its size cap."""

# The dashboard also loads this file without importing the adapter or its SDK.
# Keep the accepted values and diagnostics shared with adapter startup.
_E2EE_MODES = {
    **dict.fromkeys(("required", "require", "true", "1", "yes", "on"), "required"),
    **dict.fromkeys(("optional", "prefer", "preferred"), "optional"),
    **dict.fromkeys(("off", "false", "0", "no"), "off"),
}
_SESSION_SCOPES = {"auto", "room", "thread"}
_E2EE_ERROR = "MATRIX_E2EE_MODE must be off, optional, or required."
_SCOPE_ERROR = "MATRIX_SESSION_SCOPE must be auto, room, or thread."


def normalize_e2ee_mode(value: object) -> str:
    mode = _E2EE_MODES.get(str(value).strip().lower())
    if mode is None:
        raise ValueError(_E2EE_ERROR)
    return mode


def normalize_session_scope(value: object) -> str:
    scope = str(value).strip().lower()
    if scope not in _SESSION_SCOPES:
        raise ValueError(_SCOPE_ERROR)
    return scope


DASHBOARD_CARD = dict(
    env_value_rules={
        "MATRIX_E2EE_MODE": (lambda value: value.strip().lower() in _E2EE_MODES, _E2EE_ERROR),
        "MATRIX_SESSION_SCOPE": (lambda value: value.strip().lower() in _SESSION_SCOPES, _SCOPE_ERROR),
    },
    dashboard_description="Use Hermes in Matrix rooms and direct messages.",
    docs_url="https://matrix.org/ecosystem/servers/",
    dashboard_env_vars=(
        "MATRIX_HOMESERVER", "MATRIX_ACCESS_TOKEN", "MATRIX_USER_ID", "MATRIX_ALLOWED_USERS",
    ),
    dashboard_required_env=("MATRIX_HOMESERVER", "MATRIX_ACCESS_TOKEN", "MATRIX_USER_ID"),
)
