"""Which of a session's own toolsets cannot run here.

``ToolRegistry.check_tool_availability`` asks every registered toolset, and a check may start a program or
wait on the network. A session's banner shows its enabled toolsets only, so only those are asked.
"""
from __future__ import annotations

from collections.abc import Collection
from typing import Any

from tools import context as tool_context
from tools.registry import registry


def unavailable_toolsets(
    enabled: Collection[str],
    *,
    include_denied: bool = False,
    managed_policy=tool_context.CURRENT_MANAGED_POLICY,
) -> list[dict[str, Any]]:
    """The registry's unavailable-toolset rows for *enabled*, checks of other toolsets not run. An empty
    *enabled* names no restriction: every toolset is asked."""
    permitted = None if include_denied else tool_context.discovery_tool_filter(managed_policy)
    if not enabled:
        return registry.check_tool_availability(quiet=True, permitted=permitted)[1]
    entries = registry._snapshot_entries(permitted=permitted)
    groups = registry._grouped(entries)
    return [
        {"name": name, "env_vars": groups[name][0].requires_env, "tools": [entry.name for entry in groups[name]]}
        for name in sorted(groups)
        if name in enabled and not registry._toolset_has_exposable_tools(name, entries)
    ]
