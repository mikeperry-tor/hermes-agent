"""Tests for SimpleX opt-in shared transfer directory handling."""
from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from plugins.platforms.simplex.adapter import SimplexAdapter, _standalone_send


@pytest.mark.asyncio
async def test_simplex_transfer_directory_staging_and_validation(tmp_path, monkeypatch):
    shared = tmp_path / "simplex-files"
    shared.mkdir()
    hermes_root = tmp_path / "hermes-home"
    hermes_root.mkdir()
    folder = tmp_path / "work"
    folder.mkdir()
    monkeypatch.setattr("plugins.platforms.simplex.adapter._SHARED_FILES", str(shared))
    monkeypatch.setattr("gateway.platforms.base._HERMES_ROOT", hermes_root)
    monkeypatch.setattr("gateway.platforms.base.MEDIA_DELIVERY_SAFE_ROOTS", (str(folder), str(shared)))

    adapter = SimplexAdapter.__new__(SimplexAdapter)
    adapter.files_folder = str(shared)
    adapter._is_sender_authorized = lambda sender, kind, chat: sender == "42"

    def direct(sender):
        return {"chatInfo": {"type": "direct", "contact": {"contactId": sender}}}

    adapter._send_command = AsyncMock(return_value={"type": "newChatItems"})
    for method, suffix, kind in (
        (adapter.send_voice, ".ogg", "voice"),
        (adapter.send_document, ".txt", "file"),
        (adapter.send_video, ".mp4", "file"),
    ):
        original = folder / ("original" + suffix)
        original.write_bytes(b"attachment")
        result = await method("42", str(original), caption="caption")
        assert result.success, result.error
        original.unlink()
        command = adapter._send_command.await_args.args[0]
        item, = json.loads(command.split(" json ")[1])
        assert item["msgContent"]["type"] == kind and item["msgContent"]["text"] == "caption"
        name = item["fileSource"]["filePath"]
        assert name == Path(name).name and name.endswith(suffix) and str(folder) not in command
        staged = shared / name
        assert staged.read_bytes() == b"attachment"
        completed = {"fileSource": {"filePath": name}, "fileStatus": {"type": "rcvComplete"}}
        with patch("plugins.platforms.simplex.adapter._cache_transfer") as cache:
            assert await adapter._resolve_chat_attachment(direct(43), completed) == ([], [], [])
            cache.assert_not_called()
        paths, types, _ = await adapter._resolve_chat_attachment(direct(42), completed)
        assert Path(paths[0]).parent != shared and Path(paths[0]).read_bytes() == staged.read_bytes()
        if kind == "voice":
            assert types[0].startswith("audio/")

    original = folder / "original.mp4"
    original.write_bytes(b"file")
    adapter._send_command.return_value = {"type": "chatCmdError"}
    assert not (await adapter.send_document("42", str(original))).success
    assert "error" in await _standalone_send(None, "42", "caption", media_files=[str(original)])

    (shared / "link").symlink_to(original)
    adapter.build_source = MagicMock()
    adapter._enqueue_text_event = MagicMock()
    for bad in ("../outside", str(original), "link", "missing"):
        await adapter._handle_chat_item({
            **direct(42),
            "chatItem": {
                "content": {"type": "rcvMsgContent", "msgContent": {"type": "file", "text": "caption"}},
                "file": {"fileSource": {"filePath": bad}},
            },
        })
        event = adapter._enqueue_text_event.call_args.args[0]
        assert not event.media_urls and "caption" in event.text and "unavailable" in event.text
        adapter._enqueue_text_event.reset_mock()
