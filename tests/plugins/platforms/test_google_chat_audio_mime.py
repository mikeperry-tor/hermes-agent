"""Tests for Google Chat audio upload MIME type derivation."""
from __future__ import annotations

from unittest.mock import AsyncMock, Mock, patch

import pytest

from plugins.platforms.google_chat import adapter as chat


@pytest.mark.asyncio
async def test_google_chat_play_tts_uses_extension_mime(tmp_path):
    mp3_path = tmp_path / "reply.mp3"
    ogg_path = tmp_path / "reply.ogg"
    mp3_path.write_bytes(b"mp3")
    ogg_path.write_bytes(b"ogg")

    adapter = chat.GoogleChatAdapter.__new__(chat.GoogleChatAdapter)
    adapter._last_sender_by_chat = {}
    adapter._last_inbound_thread = {}
    api = Mock()
    api.media().upload().execute.return_value = {"attachmentDataRef": {"attachmentUploadToken": "test"}}
    api.spaces().messages().create().execute.return_value = {"name": "test"}
    adapter._acquire_user_chat_api = AsyncMock(return_value=(api, "test"))
    adapter._consume_typing_card_with_text = AsyncMock()

    for path, mime in ((str(mp3_path), "audio/mpeg"), (str(ogg_path), "audio/ogg")):
        with patch.object(chat, "MediaFileUpload") as upload:
            result = await adapter.play_tts("spaces/test", path)
            assert result.success, result
            upload.assert_called_once_with(path, mimetype=mime, resumable=False)
