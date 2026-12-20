"""The settled combined result names the call's delegation id (#136532).

The desktop delegate card joins live subagent state onto a call's rows. The
background dispatch handle already names ``delegation_id``; the settled
(sync/inline) combined payload must name it too, or a card whose goal string
repeats an earlier delegation's goal falls back to a fuzzy join and re-adopts
the other call's workers.
"""

from __future__ import annotations

import threading
import time
from types import SimpleNamespace

import pytest

from agent.subagents import registry
from agent.subagents.batch import _Batch, _dispatched_payload, _execute_and_aggregate
from agent.subagents.live_log import create_live_transcripts


@pytest.mark.parametrize("persistent", [False, True])
def test_docker_live_transcript_visibility(monkeypatch, tmp_path, persistent):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("TERMINAL_ENV", "docker")
    monkeypatch.setenv("TERMINAL_CONTAINER_PERSISTENT", str(persistent))
    monkeypatch.setattr("agent.subagents.child_run._get_child_timeout", lambda: None)
    monkeypatch.setattr("agent.subagents.child_run._get_worktree_isolation", lambda: False)
    batch = _batch(None)
    batch.live_deleg_id, batch.live_writers, batch.live_paths = create_live_transcripts(batch.task_list, home=tmp_path)
    assert batch.live_deleg_id and batch.live_writers[0] and batch.live_writers[0].path
    child = batch.children[0][2]
    child._live_transcript_path = batch.live_paths[0]
    record = {"owner_agent_session_id": "parent", "agent": child, "subagent_id": "child"}
    monkeypatch.setattr(registry, "_active_subagents", {"child": record})
    listed = registry._list_payload(batch.parent_agent)["subagents"][0]
    dispatched = _dispatched_payload(batch, [(batch, batch.live_deleg_id)])
    completed = _execute_and_aggregate(batch)
    assert batch.live_writers[0].path.is_file()
    assert bool(dispatched.get("live_transcripts_hint")) == persistent
    assert bool(dispatched.get("live_transcripts")) == persistent
    assert bool(listed.get("live_transcript")) == persistent
    assert bool(completed.get("live_transcripts")) == persistent
    assert bool(completed["results"][0].get("live_transcript")) == persistent


class _CompletingChild:
    """Minimal worker double: returns a finished result immediately."""

    def __init__(self, session_id: str) -> None:
        self.tool_progress_callback = None
        self._credential_pool = None
        self._delegate_saved_tool_names = []
        self._delegate_role = "leaf"
        self._delegate_depth = 1
        self._subagent_id = None
        self.session_id = session_id

    def run_conversation(self, **_kwargs):
        return {"final_response": "DONE", "completed": True, "api_calls": 1, "messages": []}

    def get_activity_summary(self):
        return {"api_call_count": 1, "current_tool": None, "last_activity_ts": 1000.0, "max_iterations": 50}

    def hard_interrupt(self, *_args, **_kwargs):
        pass

    def close(self):
        pass


def _parent():
    return SimpleNamespace(
        session_id="parent",
        _current_task_id=None,
        _active_children=[],
        _active_children_lock=threading.Lock(),
        _touch_activity=lambda _desc: None,
        _interrupt_requested=False,
    )


def _batch(live_deleg_id):
    return _Batch(
        task_list=[{"goal": "A"}],
        children=[(0, {"goal": "A"}, _CompletingChild("child"))],
        parent_agent=_parent(),
        creds={"model": "test"},
        context=None,
        top_role="leaf",
        max_children=1,
        live_deleg_id=live_deleg_id,
        live_writers=[None],
        live_paths=[],
        origin_wake_sid="",
        origin_ui_session_id="",
        origin_owner_transport=None,
        origin_owner_session_record=None,
        origin_session_history_delivery=False,
        overall_start=time.monotonic(),
    )


def test_combined_result_names_the_live_delegation_id(monkeypatch):
    monkeypatch.setattr("agent.subagents.child_run._get_child_timeout", lambda: None)
    monkeypatch.setattr("agent.subagents.child_run._get_worktree_isolation", lambda: False)

    combined = _execute_and_aggregate(_batch("deleg_join1"))

    assert combined["delegation_id"] == "deleg_join1"


def test_combined_result_omits_the_key_when_live_transcripts_were_unavailable(monkeypatch):
    monkeypatch.setattr("agent.subagents.child_run._get_child_timeout", lambda: None)
    monkeypatch.setattr("agent.subagents.child_run._get_worktree_isolation", lambda: False)

    combined = _execute_and_aggregate(_batch(None))

    assert "delegation_id" not in combined


@pytest.mark.parametrize("enabled", [True, False])
def test_ssh_transcript_keeps_task_index_when_first_writer_fails(monkeypatch, tmp_path, enabled):
    import json
    from agent.subagents import background, batch as batches, live_log

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("TERMINAL_ENV", "ssh")
    monkeypatch.setenv("TERMINAL_SSH_SYNC_FILES", str(enabled))
    batch = _batch(None)
    batch.task_list.append({"goal": "B"})
    batch.children.append((1, batch.task_list[1], _CompletingChild("second")))
    batch.unit_id = "unit"
    original = live_log.LiveTranscriptWriter

    def writer(delegation_id, index, *args, **kwargs):
        if index == 0:
            return SimpleNamespace(path=None)
        return original(delegation_id, index, *args, **kwargs)

    noticed = []
    ready = threading.Event()

    def run_child(index, task, child):
        if index == 0:
            assert ready.wait(5)
        return {"task_index": index, "status": "error", "error": "failed"}

    def notice(unit, entry, **kwargs):
        noticed.append(entry)
        ready.set()

    monkeypatch.setattr(live_log, "LiveTranscriptWriter", writer)
    monkeypatch.setattr(batches, "record_unit_child", lambda *args: None)
    monkeypatch.setattr(background, "push_task_failure_notice", notice)
    monkeypatch.setattr(batch, "run_child", run_child)
    batch.max_children = 2
    batch.live_deleg_id, batch.live_writers, batch.live_paths = create_live_transcripts(batch.task_list)
    path = batch.live_writers[1].path
    remote = f"~/.hermes/{path.relative_to(tmp_path).as_posix()}" if enabled else None
    child = batch.children[1][2]
    child._live_transcript_path = str(path)
    record = {"owner_agent_session_id": "parent", "agent": child, "subagent_id": "child"}
    monkeypatch.setattr(registry, "_active_subagents", {"child": record})
    listed = registry._list_payload(batch.parent_agent)["subagents"][0]
    dispatched = _dispatched_payload(batch, [(batch, batch.unit_id)])
    completed = _execute_and_aggregate(batch, honor_parent_interrupt=False)
    assert noticed[0]["task_index"] == 1 and noticed[0].get("live_transcript") == remote
    assert listed.get("live_transcript") == remote
    assert "live_transcript" not in completed["results"][0]
    assert completed["results"][1].get("live_transcript") == remote
    assert dispatched.get("live_transcripts", []) == completed.get("live_transcripts", []) == ([remote] if remote else [])
    manifest = json.loads((path.parent / "manifest.json").read_text())
    assert [task["log"] for task in manifest["tasks"]] == [None, str(path)]
