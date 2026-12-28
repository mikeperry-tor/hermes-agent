"""Managed scope — IT-pushed, user-immutable config & env layer.

DISTINCT from ``hermes_cli.config.is_managed()`` / ``HERMES_MANAGED`` (a coarse package-manager
write-lock that blocks all mutation); this layer injects specific immutable values. The two are
independent and may coexist. v1 enforcement is filesystem permissions only (see
``docs/design/managed-scope.md`` §7); ``get_managed_dir()`` is the single seam for adding
macOS / Windows native locations later.
"""
from __future__ import annotations

import copy
import logging
import os
import threading
from pathlib import Path
from typing import Dict, Optional


# Stale-module bridge: this module binds ``utils`` names at import time, so a fresh
# import in a post-pull updater process (pre-handoff purge keeps root modules cached) dies
# unless the stale ``utils`` is dropped first. See hermes_cli.stale_modules.
from hermes_cli.stale_modules import drop_stale_root_modules

drop_stale_root_modules()

from utils import fast_safe_load, file_cache_version, file_signature  # file_signature: bound for the bridge above
from hermes_cli.profile_env import load_env_file
from hermes_platform.host.facts import os_family

logger = logging.getLogger(__name__)


def default_managed_dir(platform: str) -> Optional[Path]:
    """``/etc/hermes`` on POSIX. None on Windows (``platform`` is ``sys.platform``'s value): there
    that path is ``<drive>:\\etc\\hermes``, a folder any local account may create, so it says nothing
    about who wrote it; IT sets ``HERMES_MANAGED_DIR`` instead. Other-platform locations belong ONLY here."""
    return None if platform == "win32" else Path("/etc/hermes")


_DEFAULT_MANAGED_DIR = default_managed_dir(os_family())

_CACHE_LOCK = threading.Lock()
# path_key -> (*file_cache_version, parsed)
_CONFIG_CACHE: dict[str, tuple] = {}
_ENV_CACHE: dict[str, tuple] = {}
# Last dotenv applied by the process. Keep source templates for routed scopes
# so they never receive values expanded against another profile's environment.
_APPLIED_ENV: tuple[Path, list[tuple[str, str | None]], dict[str, str]] | None = None


def _under_pytest() -> bool:
    """True inside the test suite: ignore the system ``/etc/hermes`` so a real managed scope on a
    dev/CI box can't leak policy into the suite. An explicit ``HERMES_MANAGED_DIR`` still wins."""
    return "PYTEST_CURRENT_TEST" in os.environ


def get_managed_dir(*, strict: bool = False) -> Optional[Path]:
    """Resolve the managed-scope directory, or None when no scope is present.

    Priority: ``$HERMES_MANAGED_DIR`` (IT-only bootstrap override; never persisted to any .env;
    honored only when non-empty AND the directory exists), then ``/etc/hermes`` when it exists
    (``default_managed_dir``: none on Windows). A missing directory resolves to None — the common
    case, so it must be cheap + side-effect-free. In strict mode return the selected path directly
    so stat on the file distinguishes absence from an inaccessible directory. Normal callers keep
    the optional existing-directory check.
    """
    override = os.environ.get("HERMES_MANAGED_DIR", "").strip()
    if override:
        p = Path(override)
    elif _under_pytest() or _DEFAULT_MANAGED_DIR is None:
        return None
    else:
        p = _DEFAULT_MANAGED_DIR
    if strict:
        return p
    try:
        return p if p.is_dir() else None
    except OSError:
        return None


def _raise_if_managed_dir_unreadable() -> None:
    """For strict loads that found no scope: ``Path.is_dir`` also says False when the stat fails,
    which must not read as "no managed scope"."""
    override = os.environ.get("HERMES_MANAGED_DIR", "").strip()
    path = Path(override) if override else _DEFAULT_MANAGED_DIR
    if path is None or (not override and _under_pytest()):
        return
    try:
        path.stat()
    except (FileNotFoundError, NotADirectoryError):
        return


def invalidate_managed_cache() -> None:
    """Drop cached managed config/env. For tests and post-edit reloads."""
    with _CACHE_LOCK:
        _CONFIG_CACHE.clear()
        _ENV_CACHE.clear()


def _cached_read(path: Path, cache: dict[str, tuple], parse, *, strict: bool = False):
    """Shared stat-signature-keyed read; returns a deepcopy of the parsed value.

    ``None`` when the file is absent or fails to parse (fail-open). A parse failure is logged
    LOUDLY — the admin needs to know their policy isn't applied — but never raises, so a malformed
    managed file can't brick startup. *strict* re-raises read/parse failures (only a missing file is
    absent) for a security gate that must fail closed instead.
    """
    try:
        st = path.stat()
    except FileNotFoundError:
        return None  # absent
    except OSError:
        if strict:
            raise
        return None
    key = file_cache_version(path, st)
    path_key = str(path)
    from hermes_cli.config_backend import versioned_cache_value

    with _CACHE_LOCK:
        cached = versioned_cache_value(cache, path_key, key)
        if cached is not None:
            return copy.deepcopy(cached)
    try:
        parsed = parse(path)
    except Exception as exc:
        if strict:
            raise
        logger.warning(
            "managed scope: failed to parse %s: %s — IGNORING this managed file. "
            "Admin policy from this file is NOT being applied. Fix and restart.",
            path, exc)
        return None
    with _CACHE_LOCK:
        cache[path_key] = (*key, copy.deepcopy(parsed))
    return parsed


def _load_managed_file(name: str, cache: dict[str, tuple], parse, *, strict: bool = False) -> dict:
    managed_dir = get_managed_dir(strict=strict)
    if managed_dir is None:
        if strict:
            _raise_if_managed_dir_unreadable()
        return {}
    parsed = _cached_read(managed_dir / name, cache, parse, strict=strict)
    if isinstance(parsed, dict):
        return parsed
    if strict and parsed is not None:
        raise ValueError(f"managed {name}: the top level must be a mapping")
    return {}


def _parse_managed_config(path: Path) -> dict:
    parsed = fast_safe_load(path.read_text(encoding="utf-8-sig"))
    if not isinstance(parsed, dict):
        raise ValueError("managed config.yaml must contain a mapping")
    return parsed


def load_managed_config(*, strict: bool = False) -> dict:
    """Parsed managed config.yaml, or {} when absent/malformed (fail-open). Always {} under a config
    backend that takes config and locks from elsewhere (remote mode, D18; boot warns about the file).
    *strict* raises on an unreadable or malformed file instead of returning {}."""
    if get_managed_dir(strict=strict) is None:
        if strict:
            _raise_if_managed_dir_unreadable()
        return {}
    from hermes_cli.config_backend import get_config_backend

    if not get_config_backend().honors_managed_config():
        return {}
    return _load_managed_file("config.yaml", _CONFIG_CACHE, _parse_managed_config,
                              strict=strict)


def remember_applied_managed_env(path: Path, raw: list[tuple[str, str | None]], values: dict[str, str]) -> None:
    global _APPLIED_ENV
    with _CACHE_LOCK:
        _APPLIED_ENV = (path, raw, values)


def applied_managed_env(path: Path | None) -> tuple[list[tuple[str, str | None]], dict[str, str]]:
    """Return the ordered source and the subset that was published at that path."""
    with _CACHE_LOCK:
        saved = _APPLIED_ENV
        if saved is not None and saved[0] == path:
            return saved[1].copy(), saved[2].copy()
        return [], {}


def retain_managed_env_claims(path: Path | None, names: frozenset[str]) -> None:
    """Forget values whose assignments the administrator removed."""
    global _APPLIED_ENV
    with _CACHE_LOCK:
        saved = _APPLIED_ENV
        if saved is not None and saved[0] == path:
            path, raw, values = saved
            active = {name: values[name] for name in names & values.keys()}
            _APPLIED_ENV = (path, raw, active) if active else None


def load_managed_env() -> dict[str, str]:
    """Parsed managed .env, retaining templates for applied names on a read error."""
    try:
        directory = get_managed_dir(strict=True)
    except TypeError:
        directory = get_managed_dir()
    if directory is None:
        return {}
    path = directory / ".env"
    try:
        parsed = _cached_read(path, _ENV_CACHE, _parse_managed_env, strict=True) or {}
    except FileNotFoundError:
        parsed = {}
    except OSError:
        raw, applied = applied_managed_env(path)
        return {name: value for name, value in dict(raw).items() if value is not None and name in applied}
    except UnicodeError as exc:
        logger.warning("Could not parse managed dotenv %s: %s", path, exc)
        return {}
    retain_managed_env_claims(path, frozenset(parsed))
    return parsed


def _parse_managed_env(path: Path) -> dict[str, str]:
    from hermes_cli.profile_env import _parse_env_text

    return _parse_env_text(path.read_text(encoding="utf-8-sig"))


def promote_bare_models(config: dict, managed: dict) -> tuple[dict, dict]:
    """Promote bare root ``model: x`` strings to ``{"default": x}`` before the deep merge: always on
    the managed side, and on the user side when the managed model is a mapping, so a managed
    ``model.provider`` keeps the user's model. A promoted side is a shallow copy; the other is
    returned as passed."""
    if isinstance(managed.get("model"), str):
        managed = {**managed, "model": {"default": managed["model"]}}
    if isinstance(config.get("model"), str) and isinstance(managed.get("model"), dict):
        config = {**config, "model": {"default": config["model"]}}
    return config, managed


def apply_managed_overlay(
    config: dict, *, strict: bool = False, expand: bool = True,
    managed_snapshot: Optional[dict] = None,
) -> dict:
    """Overlay administrator-pinned config values on top of an already-built dict.

    ``${VAR}`` refs in the managed config expand against the PROCESS env only, so a user cannot
    shadow a managed literal via a ref they control; a bare root ``model: x/y`` string is promoted
    to ``model.default`` so it can't clobber the dict shape callers expect; managed values
    deep-merge ON TOP per leaf while sibling keys stay user-controlled. Returns ``config`` unchanged
    when no scope is present; an error also returns it unchanged, or raises under *strict*. An
    explicit validated snapshot is applied without rereading the file, and expansion/merge errors
    then propagate. Otherwise returns a merged copy. Use ``expand=False`` only for provenance reads
    that must retain the original templates in both layers.
    """
    try:
        managed = load_managed_config(strict=strict) if managed_snapshot is None else managed_snapshot
        if not managed:
            return config
        # Imported lazily to avoid an import cycle (config imports managed_scope).
        from hermes_cli.config import _deep_merge, _expand_env_vars, _normalize_root_model_keys
        normalized = _normalize_root_model_keys(_expand_env_vars(managed) if expand else managed)
        return _deep_merge(*promote_bare_models(config, normalized))
    except Exception:
        if strict or managed_snapshot is not None:
            raise
        logger.warning("managed scope: failed to apply config overlay", exc_info=True)
        return config


def _flatten_keys(d: dict, prefix: str = "") -> set:
    keys: set = set()
    for k, v in d.items():
        dotted = f"{prefix}.{k}" if prefix else str(k)
        if isinstance(v, dict) and v:
            keys |= _flatten_keys(v, dotted)
        else:
            keys.add(dotted)
    return keys


def managed_config_keys() -> set:
    """Dotted leaf keys pinned by the managed config (e.g. {'model.default'})."""
    return _flatten_keys(load_managed_config())


def is_key_managed(dotted_key: str) -> bool:
    """True if the exact dotted config key is pinned by the managed layer."""
    return dotted_key in managed_config_keys()


def is_env_managed(name: str) -> bool:
    """True if the env var name is pinned by the managed .env layer."""
    return name in load_managed_env()


def pinned_terminal_backend() -> Optional[str]:
    """The non-empty ``terminal.backend`` the managed config pins, or None. An empty or null value
    names no backend to run, so it pins nothing."""
    terminal = apply_managed_overlay({}).get("terminal")
    backend = terminal.get("backend") if isinstance(terminal, dict) else None
    return (backend.strip() or None) if isinstance(backend, str) else None
