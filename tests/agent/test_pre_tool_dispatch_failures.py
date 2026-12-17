"""The outer tool dispatchers must block without publishing private exception text."""

from types import SimpleNamespace
from unittest.mock import patch

import pytest

from agent.agent_runtime_helpers import _pre_tool_block_message
from agent.tool_executor import _pre_tool_block
from tools.calls import CallIds, _pre_dispatch_guards


@pytest.mark.parametrize("caller", ["direct", "executor", "runtime"])
def test_dispatch_failure_blocks_without_exception_text(caller, caplog):
    agent = SimpleNamespace(session_id="s1", _current_turn_id="", _current_api_request_id="")
    args = {"command": "ls"}
    ref = SimpleNamespace(name="terminal", args=args, task_id="t1", call_id="c1", trace=[])
    private = "private-dispatch-sentinel"
    with patch("hermes_cli.plugins._dispatch_pre_tool_call_hooks", side_effect=RuntimeError(private)) as dispatch:
        if caller == "direct":
            final_args, blocked = _pre_dispatch_guards("terminal", args, False, CallIds(), [])
            result, kind, message = blocked
            assert kind == "plugin_block"
            assert private not in str(result)
        elif caller == "executor":
            message, final_args = _pre_tool_block(agent, ref)
        else:
            message, final_args = _pre_tool_block_message(agent, "terminal", args, "t1", "c1", [])
    dispatch.assert_called_once()
    assert final_args == {"command": "ls"}
    assert "BLOCKED" in message and "RuntimeError" in message
    assert "terminal" in caplog.text and "RuntimeError" in caplog.text
    assert private not in message and private not in caplog.text
