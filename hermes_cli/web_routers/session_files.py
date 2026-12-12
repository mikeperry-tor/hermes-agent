"""Resolve dashboard workspace file requests against the owning SSH chat."""

import hashlib
import json
import posixpath
from pathlib import PurePosixPath

from fastapi import HTTPException

from hermes_cli.ssh_project_probe import _under_roots, managed_project_connection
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
    backend = managed_project_connection(terminal, str(home))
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
