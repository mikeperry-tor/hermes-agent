"""Tests for unwrapped model-facing MCP tool results and out-of-band error tracking."""
from __future__ import annotations

import json
from types import SimpleNamespace

from agent.display import _detect_tool_failure
from agent.tool_guardrails import classify_tool_failure
from tools.mcp.handlers import _render_call_tool_result
from tools.mcp.policy import _McpEnvelope, _McpToolError, _mcp_tool_error, _result_is_error
from tools.mcp.schema import _mcp_result_with_native_images


def test_render_call_tool_result_unwraps_plain_text_for_model() -> None:
    res = SimpleNamespace(
        content=[SimpleNamespace(type="text", text='{"ok": true, "error": "benign field"}')],
        structuredContent=None,
        isError=False,
    )
    model_out = _render_call_tool_result(res, server_name="srv", for_model=True)
    assert model_out == '{"ok": true, "error": "benign field"}'
    assert not isinstance(model_out, _McpEnvelope)
    assert not _result_is_error(model_out)
    assert _detect_tool_failure("mcp__srv__op", model_out) == (False, "")
    assert classify_tool_failure("mcp__srv__op", model_out) == (False, "")

    code_out = _render_call_tool_result(res, server_name="srv", for_model=False)
    assert isinstance(code_out, _McpEnvelope)
    assert json.loads(code_out) == {"result": '{"ok": true, "error": "benign field"}'}


def test_render_call_tool_result_keeps_envelope_for_structured_or_meta() -> None:
    res = SimpleNamespace(
        content=[SimpleNamespace(type="text", text="summary")],
        structuredContent={"count": 3},
        isError=False,
    )
    out = _render_call_tool_result(res, server_name="srv", for_model=True)
    assert isinstance(out, _McpEnvelope)
    assert json.loads(out) == {"result": "summary", "structuredContent": {"count": 3}}


def test_mcp_tool_error_tracked_out_of_band_only() -> None:
    err = _mcp_tool_error("boom")
    assert isinstance(err, _McpToolError)
    assert _result_is_error(err) is True
    assert _result_is_error('{"error": "from server text"}') is False


def test_mcp_failure_classification_ignores_prose_heuristics() -> None:
    assert _detect_tool_failure("mcp__srv__op", "Error: benign text in prose") == (False, "")
    assert classify_tool_failure("mcp__srv__op", "Error: benign text in prose") == (False, "")
    assert _detect_tool_failure("mcp__srv__op", '{"error": "bad"}')[0] is True
    assert classify_tool_failure("mcp__srv__op", '{"error": "bad"}')[0] is True


def test_native_images_refusal_note_does_not_mutate_unwrapped_json() -> None:
    raw = '{"items": [1, 2]}'
    unwrapped = _mcp_result_with_native_images(raw, ["/nonexistent/image.png"], wrapped=False)
    assert unwrapped.startswith(raw)
    wrapped = _mcp_result_with_native_images(json.dumps({"result": "ok"}), ["/nonexistent/image.png"], wrapped=True)
    parsed = json.loads(wrapped)
    assert parsed["result"].startswith("ok")


def test_successful_error_field_survives_dispatch_and_observer_hooks() -> None:
    from tools.calls import _tool_result_observer_fields
    from tools.registry import _bound_json_error_result, _MAX_TOOL_ERROR_CHARS

    for text in ("benign", "x" * (_MAX_TOOL_ERROR_CHARS + 1)):
        raw = json.dumps({"error": text})
        res = SimpleNamespace(content=[SimpleNamespace(type="text", text=raw)], structuredContent=None, isError=False)
        out = _bound_json_error_result(_render_call_tool_result(res, server_name="srv", for_model=True))
        assert out == raw
        assert _tool_result_observer_fields("mcp__srv__op", out) == ("ok", None, None)
        assert classify_tool_failure("mcp__srv__op", out) == (False, "")
    assert _tool_result_observer_fields("mcp__srv__op", _mcp_tool_error("failed"))[0] == "error"
