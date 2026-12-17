"""``complete.path`` on the shared gateway: the sidecar's path / ``@`` listing, rooted in one session's folder.

The Ink TUI asks its canonical connection for composer completions. The listing is the sidecar's own
(``tui_gateway/methods_complete.py``); its root is the session's frozen policy cwd, never a cwd the
client sends or the daemon's own folder.
"""
import asyncio
import json
from pathlib import Path

from gateway.session_busy_controls import authorize
from persistence.core.errors import AuthorityRefusal


async def complete_path(connection, ref, params):
    if (set(params) - {'session_id', 'profile', 'word', 'cwd'}
            or any(not isinstance(value, str) for value in params.values())):
        raise AuthorityRefusal('invalid_params')
    word = params.get('word', '')
    if not word or not ref.session_id:
        return {'items': []}
    authority = connection.authority
    if ref.session_id not in authority.sessions:
        raise AuthorityRefusal('not_found')
    authorize(connection, ref, params, 'session:read')
    from gateway.session_policy import policy_for_source, terminal_uses_host_cwd
    policy = policy_for_source(authority.runner, authority.sessions[ref.session_id].source)
    if policy is None:
        return {'items': []}
    # The listing helpers are bound onto the sidecar module's globals (method_ctx.bind_module).
    from tui_gateway import server

    def listing():
        from gateway.run import _profile_runtime_scope
        from hermes_cli.main_resume_args import uses_managed_executor
        terminal = json.loads(policy.terminal_json)
        with _profile_runtime_scope(Path(authority.profile_id)):
            if uses_managed_executor():
                return server.managed_completion_items(word, terminal)  # ty: ignore[missing-attribute]
            if not terminal_uses_host_cwd(terminal):
                return []
            return server._path_completion_items(word, policy.cwd, None, True)

    return {'items': await asyncio.to_thread(listing)}
