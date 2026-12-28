"""Managed SSH attachment paths from WebApp admission through tool use."""

import base64
import hashlib
from pathlib import Path

import pytest


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("TERMINAL_ENV", "ssh")
    monkeypatch.setattr("hermes_cli.main_resume_args.uses_managed_executor", lambda: True)
    monkeypatch.setattr("agent.ssh_context_references.reference_workspace", lambda _: None)
    return tmp_path


@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.asyncio
async def test_retained_image_and_upload_snapshot(home, legacy, monkeypatch):
    from gateway.session_ingress_media import capture_native_media, restore_native_media
    from terminal_backends.credential_files import iter_cache_files
    from tools.image_source import ResolveContext, SourceNotFound, resolve_image_source

    if legacy:
        (home / "document_cache").mkdir()
        (home / "document_cache" / "existing").touch()
    source = home / "upload.png"
    image = base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNkYAAAAAYAAjCB0C8AAAAASUVORK5CYII="
    )
    source.write_bytes(image)
    retained = Path(restore_native_media(capture_native_media([source]))[0])
    source.unlink()
    alias = f"~/.hermes/cache/documents/native-inputs/{hashlib.sha256(image).hexdigest()}/upload.png"
    (retained.parent.parent / ".capture-incomplete").write_bytes(b"partial")
    files = {entry["container_path"] for entry in iter_cache_files("~/.hermes")}
    assert alias in files
    assert not any(".capture-incomplete" in name for name in files)
    monkeypatch.setenv("TERMINAL_SSH_SYNC_FILES", "false")
    for path in (str(retained), alias):
        assert (await resolve_image_source(path, ResolveContext())).data == image
    retained.write_bytes(image + b"changed")
    with pytest.raises(SourceNotFound):
        await resolve_image_source(alias, ResolveContext())
    source.write_bytes(image)
    retained.unlink()
    retained.symlink_to(source)
    with pytest.raises(SourceNotFound):
        await resolve_image_source(str(retained), ResolveContext())


@pytest.mark.parametrize("sync", [True, False])
def test_staged_file_and_image_guidance(home, monkeypatch, sync):
    from agent import prompt_builder
    from agent.context_references import ContextReference
    from agent.ssh_staged_references import attachment_directory, attachment_reference, expand_staged_reference

    monkeypatch.setenv("TERMINAL_SSH_SYNC_FILES", str(sync).lower())
    monkeypatch.setattr(prompt_builder, "_remote_backend_hint", lambda _: "SSH")
    monkeypatch.setattr("tools.context.host_feature_enabled", lambda _: True)
    hints = prompt_builder.build_environment_hints()
    assert "vision_analyze" in hints
    assert ("~/.hermes/cache/" in hints) == sync
    file = attachment_directory(home, "chat") / ("a" * 32 + "-notes.txt")
    file.parent.mkdir(parents=True)
    file.write_text("example")
    target = attachment_reference(file)
    ref = ContextReference("@file:" + target, "file", target, 0, len(target) + 6)
    error, block = expand_staged_reference(ref, "chat", 1000)
    assert not error and "example" in block
    assert (f"~/.hermes/{file.relative_to(home)}" in block) == sync
    assert expand_staged_reference(ref, "other", 1000)[1] is None


def test_read_file_refreshes_ssh_attachments_before_inspecting(monkeypatch):
    from unittest.mock import MagicMock
    from tools.builtin.files import tool as file_tool

    synced = []
    env = MagicMock()
    env.sync_attachment_paths.side_effect = lambda p: synced.append(p)
    file_ops = MagicMock(env=env)
    inspected = MagicMock(kind="file", path="/home/runner/.hermes/attachments/pdf_1.pdf", secret_file=False)
    monkeypatch.setattr(file_tool, "uses_ssh_for_task", lambda _: True)
    monkeypatch.setattr(file_tool, "_get_ssh_file_ops", lambda _: file_ops)
    monkeypatch.setattr(file_tool, "_anchor_ssh_path", lambda p, _: p)
    monkeypatch.setattr(file_tool, "_validated_ssh_read_state", lambda _ops, _p: inspected)

    ops, resolved, state, _variant, _secret, early = file_tool._prepare_read_target(
        "~/.hermes/attachments/pdf_1.pdf", "t1",
    )
    assert early is None and ops is file_ops and state is inspected
    assert str(resolved) == "/home/runner/.hermes/attachments/pdf_1.pdf"
    assert synced == ["~/.hermes/attachments/pdf_1.pdf"]


@pytest.mark.asyncio
async def test_managed_ssh_preserves_native_input_path_across_shortening_and_vision(home, monkeypatch):
    from agent.image_replay import shorten_attachment_text
    from gateway.session_ingress_media import capture_native_media, restore_native_media, short_media_path
    from tools.image_source import ResolveContext, resolve_image_source

    source = home / "upload.png"
    image = base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNkYAAAAAYAAjCB0C8AAAAASUVORK5CYII="
    )
    source.write_bytes(image)
    retained = Path(restore_native_media(capture_native_media([source]))[0])
    # Capture must not publish a second hard-linked alias under cache/documents/files in managed SSH.
    assert not (home / "cache" / "documents" / "files").exists()
    # Even if a pre-existing short alias exists, request-time shortening keeps the verified native-inputs path.
    assert short_media_path(retained, publish=True) is not None
    alias = f"~/.hermes/cache/documents/native-inputs/{hashlib.sha256(image).hexdigest()}/upload.png"
    prompt = f"[Image attached at: {alias} — use vision_analyze with image_url: {alias}]"
    shortened = shorten_attachment_text(prompt, native_images=0)
    assert shortened == prompt
    assert "/cache/documents/files/" not in shortened
    monkeypatch.setenv("TERMINAL_SSH_SYNC_FILES", "true")
    assert (await resolve_image_source(alias, ResolveContext())).data == image


def test_ssh_sync_attachment_paths_forces_sync_for_composer_pastes():
    from unittest.mock import MagicMock
    from terminal_backends.ssh import SSHEnvironment

    env = SSHEnvironment.__new__(SSHEnvironment)
    env._sync_manager = MagicMock()
    env.sync_attachment_paths("cat /workspace/app.py")
    env._sync_manager.sync.assert_not_called()
    env.sync_attachment_paths("cat ~/.hermes/composer-pastes/paste-1.txt")
    env._sync_manager.sync.assert_called_once_with(force=True)
