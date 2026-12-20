"""Focused tests for managed SSH tool, spillover, MEDIA:, and cache-sync parity."""
import base64
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

PNG = base64.b64decode(
    b"iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNkYAAAAAYAAjCB0C8AAAAASUVORK5CYII="
)


def test_execute_code_stdout_spill_uses_cache_exec_and_ssh_path(tmp_path, monkeypatch):
    from terminal_backends.credential_files import _CACHE_DIRS
    from tools.code_execution_tool import _spill_full_stdout, build_execute_code_schema

    assert ("cache/exec", "exec_spill") in _CACHE_DIRS
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("TERMINAL_ENV", "ssh")
    spilled = _spill_full_stdout("hello " * 500)
    assert spilled is not None
    assert spilled.startswith("~/.hermes/cache/exec/stdout-")
    assert len(list((tmp_path / "cache" / "exec").glob("stdout-*.txt"))) == 1

    schema = build_execute_code_schema(["terminal"])
    assert "the executor's python" in schema["description"]
    assert "Hermes's own python" not in schema["description"]


def test_results_cold_session_spillover_and_tilde_probe(tmp_path, monkeypatch):
    from tools.results import (
        BudgetConfig,
        _is_host_side_env,
        _sandbox_visible_spillover_path,
        maybe_persist_tool_result,
    )

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("TERMINAL_ENV", "ssh")
    assert _is_host_side_env(None) is False

    big = "x" * 2000
    msg = maybe_persist_tool_result(
        big, "web_extract", "call-1", env=None,
        config=BudgetConfig(default_result_size=200, preview_size=50),
    )
    assert "~/.hermes/cache/spillover/" in msg
    assert str(tmp_path) not in msg

    host_file = tmp_path / "cache" / "spillover" / "probe.txt"
    host_file.parent.mkdir(parents=True, exist_ok=True)
    host_file.write_text("ok", encoding="utf-8")

    commands: list[str] = []

    class FakeEnv:
        _remote_home = "/home/runner"
        _sync_manager = None

        def execute(self, cmd, timeout=15):
            commands.append(cmd)
            return {"returncode": 0, "output": ""}

    visible = _sandbox_visible_spillover_path(str(host_file), FakeEnv())
    assert visible == "~/.hermes/cache/spillover/probe.txt"
    assert commands == ["test -r /home/runner/.hermes/cache/spillover/probe.txt"]


def test_batch_live_transcripts_translate_for_ssh(tmp_path, monkeypatch):
    from agent.subagents.live_log import visible_transcript_path

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("TERMINAL_ENV", "ssh")
    host_log = tmp_path / "cache" / "delegation" / "live" / "deleg_1" / "task-0.log"
    host_log.parent.mkdir(parents=True, exist_ok=True)
    host_log.write_text("log", encoding="utf-8")
    assert visible_transcript_path(str(host_log)) == "~/.hermes/cache/delegation/live/deleg_1/task-0.log"


def test_browser_exec_screenshot_in_tool_produced_media_paths_and_validated_delivery(tmp_path, monkeypatch):
    import gateway.platforms.base as gw_base
    from gateway.media_repair import tool_produced_media_paths
    from gateway.ssh_media import validated_delivery_path

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    shot = tmp_path / "cache" / "browser-use" / "screenshots" / "shot.png"
    shot.parent.mkdir(parents=True, exist_ok=True)
    shot.write_bytes(PNG)

    msgs = [
        {"role": "assistant", "tool_calls": [{"id": "c1", "function": {"name": "browser_exec", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "c1", "content": f'{{"screenshot_path": "{shot}"}}'},
    ]
    assert str(shot) in tool_produced_media_paths([], msgs)

    audio = tmp_path / "cache" / "audio" / "tts_1.mp3"
    audio.parent.mkdir(parents=True, exist_ok=True)
    audio.write_bytes(b"ID3" + b"\x00" * 16)

    vision_tmp = tmp_path / "cache" / "vision" / "tmp.png"
    vision_tmp.parent.mkdir(parents=True, exist_ok=True)
    vision_tmp.write_bytes(PNG)

    monkeypatch.setattr(gw_base, "_managed_media_delivery", lambda: True)
    monkeypatch.setattr(gw_base, "validate_media_delivery_path", lambda raw, session_key="": raw)
    monkeypatch.setattr("gateway.ssh_media.fetch_managed_media", lambda raw, cwd=None: None)

    assert validated_delivery_path(str(shot), "s1", "img", approved=()) == str(shot.resolve())
    assert validated_delivery_path(str(audio), "s1", "audio", approved=()) == str(audio.resolve())
    assert validated_delivery_path(str(vision_tmp), "s1", "tmp", approved=()) is None


def test_read_managed_media_path_uses_workspace_grants(tmp_path, monkeypatch):
    import agent.ssh_context_references as ssh_refs
    from tools.image_source import read_managed_media_path

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    seen_roots: list[tuple[str, ...]] = []

    class FakeBackend:
        def reference_path(self, requested, roots, **_kw):
            seen_roots.append(tuple(roots))
            return requested, "regular", ("base64", base64.b64encode(PNG).decode("ascii"))

    ws = SimpleNamespace(cwd="/workspace/myproj", grants=("/workspace",), backend=FakeBackend())
    monkeypatch.setattr(ssh_refs, "reference_workspace", lambda _cwd=None: ws)

    img, resolved = read_managed_media_path("/workspace/browser-use/downloads/a.png")
    assert img.mime == "image/png"
    assert resolved == "/workspace/browser-use/downloads/a.png"
    assert seen_roots == [("/workspace",)]


def test_ssh_run_bash_force_syncs_for_hermes_cache_and_upload_only_roots(monkeypatch):
    from terminal_backends.ssh import SSHEnvironment

    env = object.__new__(SSHEnvironment)
    env._file_transport = False
    env._passthrough_env = False
    env._sync_manager = MagicMock()
    env.get_temp_dir = lambda: "/tmp"
    env._build_ssh_command = lambda send_env=(): ["ssh"]
    monkeypatch.setattr("terminal_backends.ssh._popen_bash", lambda *_a, **_k: SimpleNamespace())

    env._run_bash("cat ~/.hermes/cache/web/out.txt")
    env._sync_manager.sync.assert_called_once_with(force=True)

    env._sync_manager.reset_mock()
    env._run_bash("ls /workspace")
    env._sync_manager.sync.assert_not_called()


def test_active_profile_line_omits_host_paths_under_managed_ssh(tmp_path, monkeypatch):
    import hermes_cli.main_resume_args as resume_args
    from agent.system_prompt import _active_profile_line

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr(resume_args, "uses_managed_executor", lambda: True)
    line = _active_profile_line(None)
    assert "Active Hermes profile:" in line
    assert str(tmp_path) not in line
    assert "/profiles/" not in line


def test_shell_file_operations_force_syncs_ssh_cache_reads_and_searches():
    from tools.builtin.files.operations import ShellFileOperations

    sync_manager = MagicMock()
    env = SimpleNamespace(_sync_manager=sync_manager)
    ops = ShellFileOperations(env)
    ops._ssh_file_value = lambda _expr: ["/home/runner/.hermes/cache/web/out.txt", "regular", [1, 2, 3, 4, 5], False, False]
    ops._framed_ssh_file_output = lambda _script: '{"total": 0, "truncated": false, "skipped": false, "matches": [], "files": []}'

    ops.inspect_ssh_path("~/.hermes/cache/web/out.txt")
    sync_manager.sync.assert_called_once_with(force=True)

    sync_manager.reset_mock()
    ops.inspect_ssh_path("/workspace/app.py")
    sync_manager.sync.assert_not_called()

    ops.search_ssh("foo", "~/.hermes/cache/computer_use", "content", None, 10, 0, "content", 0, "discovery")
    sync_manager.sync.assert_called_once_with(force=True)

    sync_manager.reset_mock()
    ops.search_ssh("foo", "/workspace", "content", None, 10, 0, "content", 0, "discovery")
    sync_manager.sync.assert_not_called()
