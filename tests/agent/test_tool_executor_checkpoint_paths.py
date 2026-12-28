"""Behavioral coverage for checkpoint path resolution across terminal backends."""

import json
import os
import threading
from types import SimpleNamespace

import pytest

from agent.tool_executor import _ToolCallRef, _begin_tool_execution, _ensure_file_checkpoint
from agent.turn_explainers import TurnExplainersMixin
from agent.checkpoints.manager import CheckpointManager
from tools.terminal_tool import _active_environments, _env_lock
from hermes_constants import get_hermes_home


@pytest.fixture
def manager(tmp_path, monkeypatch):
    return CheckpointManager(enabled=True)


@pytest.fixture(params=("docker", "ssh"))
def remote_task_id(monkeypatch, request):
    environment = SimpleNamespace(_hermes_backend_name=request.param)
    task_id = "remote-checkpoint-task"
    with _env_lock:
        monkeypatch.setitem(_active_environments, task_id, environment)
    yield task_id
    with _env_lock:
        _active_environments.pop(task_id, None)


def test_relative_file_checkpoint_uses_task_workspace(tmp_path, monkeypatch):
    """Checkpoint lookup must use the same cwd as a relative file mutation."""
    process_cwd = tmp_path / "opt" / "hermes"
    workspace_cwd = tmp_path / "opt" / "data" / "workspace"
    process_cwd.mkdir(parents=True)
    workspace_cwd.mkdir(parents=True)

    # Both directories contain content so checkpointing the wrong one would
    # still succeed and remain observable as the regression did in Docker.
    (process_cwd / "pyproject.toml").write_text("[project]\nname = 'hermes'\n")
    (workspace_cwd / "pyproject.toml").write_text("[project]\nname = 'workspace'\n")
    (workspace_cwd / "existing.txt").write_text("before\n")

    monkeypatch.chdir(process_cwd)
    monkeypatch.setenv("TERMINAL_CWD", str(workspace_cwd))

    manager = CheckpointManager(enabled=True)
    agent = SimpleNamespace(_checkpoint_mgr=manager)

    _ensure_file_checkpoint(
        agent,
        "write_file",
        {"path": "test_permissions2.txt"},
        "gateway-session",
    )

    assert manager.list_checkpoints(str(workspace_cwd))
    assert manager.list_checkpoints(str(process_cwd)) == []


def test_remote_backend_task_leaves_host_store_untouched(tmp_path, manager, remote_task_id):
    """A remote write leaves the local checkpoint store untouched even at a matching path."""
    host_file = tmp_path / "workspace" / "project" / "a.txt"
    host_file.parent.mkdir(parents=True)
    host_file.write_text("host content\n", encoding="utf-8")
    path = str(host_file)
    agent = SimpleNamespace(
        _checkpoint_mgr=manager, _turn_file_mutation_paths=set(),
        quiet_mode=True, tool_progress_callback=None, tool_start_callback=None, _touch_activity=lambda *_: None,
    )

    _ensure_file_checkpoint(agent, "write_file", {"path": path}, remote_task_id)
    ref = _ToolCallRef("terminal", {"command": f"rm -rf {host_file.parent}"}, remote_task_id, "call-1", [])
    _begin_tool_execution(agent, ref, None)
    TurnExplainersMixin._record_file_mutation_result(
        agent, "write_file", {"path": path, "content": "x"},
        json.dumps({"bytes_written": 1, "resolved_path": path}), False, task_id=remote_task_id,
    )
    assert manager.list_checkpoints(str(host_file.parent)) == []
    assert not (get_hermes_home() / "checkpoints").exists()

    _ensure_file_checkpoint(agent, "write_file", {"path": path}, "local-task")
    assert len(manager.list_checkpoints(str(host_file.parent))) == 1


def test_ssh_file_mutation_skips_host_checkpoint_ledger(monkeypatch):
    monkeypatch.setenv("TERMINAL_ENV", "ssh")
    recorded = []
    mgr = SimpleNamespace(enabled=True, record_agent_write=recorded.append)
    agent = SimpleNamespace(_turn_file_mutation_paths=set(), _checkpoint_mgr=mgr)
    TurnExplainersMixin._record_file_mutation_result(
        agent, "write_file", {"path": "/workspace/a.txt"}, '{"error": "SSH unreachable"}', True,
    )
    assert agent._turn_file_mutation_paths == set()
    TurnExplainersMixin._record_file_mutation_result(
        agent, "write_file", {"path": "/workspace/a.txt"}, '{"bytes_written": 5, "path": "/workspace/a.txt"}', False,
    )
    assert agent._turn_file_mutation_paths == {"/workspace/a.txt"}
    assert recorded == []


def test_checkpoints_follow_resolved_terminal_policy(monkeypatch):
    from tools import terminal_tool
    from terminal_backends.terminal_scope import reset_terminal_scope, set_terminal_scope

    monkeypatch.setenv("TERMINAL_ENV", "ssh")
    monkeypatch.setattr(terminal_tool, "_get_env_config", lambda: {"env_type": "local"})
    assert CheckpointManager.unsupported_backend_reason() is None

    token = set_terminal_scope({"TERMINAL_ENV": "ssh"})
    try:
        assert "terminal.backend=ssh" in CheckpointManager.unsupported_backend_reason()
    finally:
        reset_terminal_scope(token)


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", ("docker", "ssh"))
async def test_remote_session_refuses_host_rollback_on_every_surface(tmp_path, monkeypatch, manager, capsys, backend):
    """A host checkpoint left by an earlier local session is never restored or diffed from a
    container-backed session: CLI /rollback + /diff session, gateway /rollback + /diff session,
    and the rollback.restore RPC all answer with the backend reason instead."""
    from gateway import run as gateway_run
    from gateway.config import Platform
    from gateway.platforms.event import MessageEvent
    from gateway.session import SessionSource
    from hermes_cli.cli_commands_mixin import CLICommandsMixin
    from tui_gateway import server

    host_dir = tmp_path / "workspace" / "project"
    host_dir.mkdir(parents=True)
    (host_dir / "a.txt").write_text("before\n", encoding="utf-8")
    manager.ensure_checkpoint(str(host_dir), "earlier local session")
    monkeypatch.setenv("TERMINAL_ENV", backend)
    monkeypatch.setenv("TERMINAL_CWD", str(host_dir))

    def refuse(*_args, **_kwargs):
        raise AssertionError("host checkpoint operation reached from a container-backed session")

    monkeypatch.setattr(manager, "restore", refuse)
    monkeypatch.setattr(manager, "diff", refuse)
    monkeypatch.setattr(manager, "session_diff", refuse)
    list_checkpoints = manager.list_checkpoints
    if backend == "ssh":
        monkeypatch.setattr(manager, "list_checkpoints", refuse)

    cli = SimpleNamespace(
        _checkpoint_manager=lambda _lines: manager,
        _resolve_checkpoint_ref=lambda ref, cps: cps[int(ref) - 1]["hash"],
        _rollback_restore=refuse, _rollback_diff=refuse,
    )
    for command in ("/rollback 1 --all", "/rollback diff 1"):
        CLICommandsMixin._handle_rollback_command(cli, command)
        assert backend in "".join(capsys.readouterr())
    CLICommandsMixin._print_session_diff(cli, str(host_dir), False)
    assert backend in "".join(capsys.readouterr())

    runner = object.__new__(gateway_run.GatewayRunner)
    runner._checkpoint_manager = lambda source=None: manager
    source = SessionSource(platform=Platform.TELEGRAM, user_id="u", chat_id="c", user_name="t", chat_type="dm")
    for text in ("/rollback 1", "/rollback 1 --all"):
        assert backend in await runner._handle_rollback_command(MessageEvent(text=text, source=source))
    assert backend in await runner._handle_diff_command(MessageEvent(text="/diff session", source=source))
    listing = await runner._handle_rollback_command(MessageEvent(text="/rollback", source=source))
    assert backend in listing
    if backend == "docker":
        assert "earlier local session" in listing
    else:
        CLICommandsMixin._handle_rollback_command(cli, "/rollback")
        assert backend in capsys.readouterr().out

    session = {
        "agent": SimpleNamespace(_checkpoint_mgr=manager), "cwd": str(host_dir), "running": False,
        "session_key": "container-key", "history": [], "history_lock": threading.Lock(), "history_version": 0,
    }
    monkeypatch.setitem(server._sessions, "container-sid", session)
    resp = server.handle_request(
        {"id": "1", "method": "rollback.restore", "params": {"session_id": "container-sid", "hash": "1"}}
    )
    assert resp["result"]["success"] is False and backend in resp["result"]["error"]
    if backend == "ssh":
        resp = server.handle_request(
            {"id": "list", "method": "rollback.list", "params": {"session_id": "container-sid"}}
        )
        assert backend in resp["error"]["message"]

    monkeypatch.setenv("TERMINAL_ENV", "local")  # control: a local session still dispatches
    monkeypatch.setattr(manager, "list_checkpoints", list_checkpoints)
    monkeypatch.setattr(manager, "restore", lambda *a, **k: {"success": True, "restored_to": "x", "reason": "r"})
    resp = server.handle_request(
        {"id": "2", "method": "rollback.restore", "params": {"session_id": "container-sid", "hash": "1"}}
    )
    assert resp["result"]["success"] is True
    assert (host_dir / "a.txt").read_text(encoding="utf-8") == "before\n"
    assert os.environ["TERMINAL_ENV"] == "local"
