"""Resolve dashboard workspace file requests against the owning SSH chat."""

import hashlib
import json
import posixpath
import re
from pathlib import Path, PurePosixPath

from fastapi import HTTPException

from hermes_cli import ssh_project_probe as _ssh_project_probe
from hermes_cli.ssh_project_probe import _under_roots
from hermes_cli.ssh_workspace_fs import SshWorkspaceFsError


def _stored_terminal(session, profile):
    from gateway.session_policy import restore_policy
    from hermes_cli.web_routers.sessions import _with_db
    from persistence.core.errors import AuthorityRefusal

    def read(store):
        owner = store.bindings.lineage_owner(session["id"])
        if not store.bindings.binding_marks(owner).policy:
            return None
        return json.loads(restore_policy(store.bindings.receipt(owner).policy).terminal_json)

    try:
        return _with_db(profile, read, read_only=True)
    except AuthorityRefusal as exc:
        raise SshWorkspaceFsError("ECONN", "The saved session workspace is unavailable.") from exc


def managed_file_request(path, profile, session, home, roots, terminal):
    """Return a pinned adapter and absolute path for the current managed policy."""
    requested = path.strip()
    if not requested or (requested == "~" or requested.startswith("~/")) or "\0" in requested:
        raise SshWorkspaceFsError("EINVAL", "Invalid SSH workspace file path.")

    cwd = roots[0]
    if session is not None:
        saved = _stored_terminal(session, profile)
        if saved is not None:
            if saved.get("TERMINAL_ENV") != "ssh":
                raise SshWorkspaceFsError("EWORKSPACE", "Select an SSH project for this session before opening workspace files.")
            candidate = saved.get("TERMINAL_CWD")
        else:
            candidate = session.get("cwd")
        if candidate not in (None, "", ".", "auto", "cwd", "~"):
            cwd = candidate
    if not _under_roots(cwd, roots):
        raise SshWorkspaceFsError("EWORKSPACE", "The saved session workspace is outside the applied SSH roots.")
    requested = posixpath.normpath(posixpath.join(cwd, requested))
    if not _under_roots(requested, roots):
        raise SshWorkspaceFsError("EGRANT", "The file is outside the applied SSH workspace roots.")
    backend = _ssh_project_probe.managed_project_connection(terminal, str(home))
    facts = backend.inspect_projects([cwd], roots)[cwd]
    if facts.get("cwd") != cwd:
        raise SshWorkspaceFsError("EWORKSPACE", "The saved session workspace is unavailable.")
    target = backend.normalize(requested)
    if target != requested:
        raise SshWorkspaceFsError("EINVAL", "Invalid SSH workspace file path.")
    return backend, target, roots


def staged_file_candidate(path, home, caches):
    """Only explicit names in owned staging locations may reach the host resolver."""
    candidate = PurePosixPath(path)
    if candidate.name in ("", ".", ".."):
        return False
    cache_dirs = (caches,) if isinstance(caches, (str, PurePosixPath)) or not hasattr(caches, "__iter__") else caches
    return candidate.is_absolute() and (
        any(candidate.parent == PurePosixPath(c) for c in cache_dirs)
        or (candidate.parent == PurePosixPath(home) / "uploads" and candidate.name.startswith("web-"))
    )


def guard_remote_target_path(backend, path: str, target: str, *, is_sensitive, roots=None) -> None:
    """Enforce managed-root and sensitive-path checks across requested, normalized, and realpath-resolved SSH targets."""
    if roots is not None and not _under_roots(target, roots):
        raise HTTPException(status_code=403, detail="The file resolves outside the applied SSH workspace roots.")
    requested = (PurePosixPath(path), PurePosixPath(backend.normalize(path)))
    if any(is_sensitive(p) for p in (*requested, PurePosixPath(target))):
        raise HTTPException(status_code=403, detail="Access to sensitive files is not allowed")


def remote_stat_target(backend, path: str, *, is_sensitive, raise_err, roots=None) -> tuple[str, int, str]:
    """*path* resolved on the SSH workspace to a regular file with its size and change stamp."""
    try:
        target, size, raw_meta = backend.stat_file(path)
    except SshWorkspaceFsError as exc:
        raise_err(exc)
    guard_remote_target_path(backend, path, target, is_sensitive=is_sensitive, roots=roots)
    stamp = hashlib.sha256(f"{target}\0{size}\0{raw_meta}".encode("utf-8", "surrogateescape")).hexdigest()[:32]
    return target, size, stamp


def remote_download_target(backend, path: str, *, is_sensitive, raise_err, roots=None) -> tuple[str, int]:
    """*path* resolved on the SSH workspace to a regular file a download may read, and its size."""
    try:
        target, size = backend.inspect_file(path)
    except SshWorkspaceFsError as exc:
        raise_err(exc)
    guard_remote_target_path(backend, path, target, is_sensitive=is_sensitive, roots=roots)
    return target, size


def remote_stream_target(backend, path: str, *, is_sensitive, raise_err, stream_exts, roots=None) -> tuple[str, int]:
    """*path* on the SSH workspace as media the stream route may serve, and its size."""
    target, size = remote_download_target(backend, path, is_sensitive=is_sensitive, raise_err=raise_err, roots=roots)
    if PurePosixPath(target).suffix.lower() not in stream_exts:
        raise HTTPException(status_code=415, detail="Unsupported media type")
    return target, size


def raise_fs_backend_error(exc: Exception) -> None:
    if not isinstance(exc, SshWorkspaceFsError):
        raise exc
    status = {
        "EACCES": 403, "ECONN": 503, "EEXIST": 409, "EFBIG": 413, "EGRANT": 403,
        "EINVAL": 400, "EIO": 502, "ENOENT": 404, "ENOTREG": 400,
        "EUNSUPPORTED": 501, "ESTALE": 409, "EWORKSPACE": 409, "EWRITE": 403, "EWRITETYPE": 400,
    }.get(exc.code, 400)
    detail = {
        "EACCES": "File is not readable",
        "ECONN": "SSH workspace is unavailable",
        "EEXIST": "Path already exists",
        "EFBIG": "File too large",
        "EINVAL": "Invalid path",
        "EIO": "SSH workspace request failed",
        "ENOENT": "File not found",
        "ENOTREG": "Only regular files can be read",
        "EUNSUPPORTED": "SSH rename requires Python 3 and atomic no-replace rename support on the remote host",
        "ESTALE": "The SSH file changed before saving. Reopen it and retry.",
    }.get(exc.code, str(exc) or "Filesystem request failed")
    raise HTTPException(status_code=status, detail=detail)


def resolve_remote_fs_request(
    path: str, profile: str | None, session: dict | None, *,
    remote_fs_backend, file_url_path, fs_profile_home, profile_scope, get_hermes_home, is_host_file,
):
    """Resolve an owned staged file or the workspace endpoint and path for this request."""
    from hermes_cli.home_layout import HomeLayout  # health: allow PLC0415 -- lazy import matches web_routers.files
    from hermes_cli.ssh_project_probe import managed_project_access  # health: allow PLC0415 -- lazy import matches web_routers.files

    failure = None
    access = None
    try:
        access = managed_project_access({"TERMINAL_ENV": "ssh"})
        if access is None:
            backend = remote_fs_backend(path, profile)
            cwd = (session or {}).get("cwd")
            if (backend is not None and isinstance(cwd, str) and cwd.startswith("/")
                    and not path.strip().startswith(("/", "~", "\\"))
                    and re.match(r"^[a-z]:", path.strip(), re.IGNORECASE) is None
                    and not path.lower().startswith("file:")):
                path = posixpath.normpath(posixpath.join(cwd, path.strip()))
            return backend, path, None
    except SshWorkspaceFsError as exc:
        failure = exc
    try:
        requested = file_url_path(path) if path.lower().startswith("file:") else path
    except (ValueError, OSError) as exc:
        raise HTTPException(status_code=400, detail="Invalid file path") from exc
    fs_profile_home(profile)  # refuse profiles_run_elsewhere with HTTP 409 before dialing SSH
    with profile_scope(profile):
        home = get_hermes_home()
        caches = HomeLayout.for_home(home).media_cache_dirs()
        staged = staged_file_candidate(requested, home, caches)
    if staged and not Path(requested).is_symlink() and is_host_file(path, profile):
        return None, path, None
    if failure is not None:
        raise_fs_backend_error(failure)
    if access is None:
        raise HTTPException(status_code=503, detail="SSH workspace is unavailable")
    try:
        return managed_file_request(requested, profile, session, home, *access)
    except SshWorkspaceFsError as exc:
        raise_fs_backend_error(exc)


def managed_project_backend(profile, *, fs_profile_home, config_profile_scope):
    from hermes_cli.ssh_project_probe import managed_project_connection as _managed_conn  # health: allow PLC0415 -- late bind for test monkeypatches
    from hermes_constants import get_hermes_home
    from tui_gateway.managed_project_queries import managed_project_config_snapshot, profile_project_access

    active, managed = managed_project_config_snapshot()
    if not active:
        return None
    fs_profile_home(profile)  # refuse profiles_run_elsewhere with HTTP 409 before dialing SSH
    if managed is None:
        raise SshWorkspaceFsError("ECONN", "The managed SSH workspace settings are unavailable.")
    with config_profile_scope(profile):
        access = profile_project_access(managed=managed)
        if not access or not access[0]:
            raise SshWorkspaceFsError("ECONN", "The managed SSH workspace settings are unavailable.")
        roots, terminal = access
        return _managed_conn(terminal, str(get_hermes_home())), roots


def managed_fs_project(profile, path=None, *, fs_profile_home, config_profile_scope):
    from hermes_cli.ssh_project_probe import _absolute_project, _under_roots, managed_project_connection as _managed_conn  # health: allow PLC0415 -- late bind for test monkeypatches
    from hermes_constants import get_hermes_home
    from tui_gateway.managed_project_queries import (
        current_project_facts, managed_project_config_snapshot, profile_project_access, profile_project_location,
    )

    active, managed = managed_project_config_snapshot()
    if not active:
        return None
    fs_profile_home(profile)  # refuse profiles_run_elsewhere with HTTP 409 before dialing SSH
    with config_profile_scope(profile):
        access = ((), {}) if managed is None else (profile_project_access(managed=managed) or ((), {}))
        if path is None:
            return profile_project_location(access)
        if not _absolute_project(path):
            raise HTTPException(status_code=400, detail="An absolute executor project path is required")
        info = current_project_facts(access, [path]).get(path, {})
        if info.get("cwd"):
            return {"root": info.get("worktree_root")}
        roots, terminal = access
        if not _under_roots(path, roots):
            return {"root": None}
        try:
            workspace = _managed_conn(terminal, str(get_hermes_home()))
            resolved, _ = workspace.inspect_file(path)
        except SshWorkspaceFsError:
            return {"root": None}
        if not _under_roots(resolved, roots):
            return {"root": None}
        parent = str(PurePosixPath(resolved).parent)
        return {"root": current_project_facts(access, [parent]).get(parent, {}).get("worktree_root")}


def list_fs_backend(path, profile, *, managed_project_backend, fs_backend, hidden):
    managed = managed_project_backend(profile)
    if managed is not None:
        backend, roots = managed
        return backend.list_project_directory(path, roots, hidden)
    backend = fs_backend(profile)
    if backend is not None:
        return backend.list_dir(path, hidden)
    return None
