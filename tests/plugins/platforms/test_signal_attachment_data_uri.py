"""Tests for Signal inline attachment data URIs and AAC/M4A voice notes."""
from __future__ import annotations

import base64
import shutil
import subprocess
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from gateway.config import PlatformConfig
from plugins.platforms.signal.adapter import SignalAdapter, _encode_attachment_data_uri
from plugins.platforms.signal.standalone import _send_signal, standalone_send
from speech.audio_container import sniff_container


@pytest.mark.asyncio
async def test_signal_attachment_data_uri_and_standalone_send(tmp_path):
    audio = tmp_path / "reply.ogg"
    audio.write_bytes(b"OggS-test-voice-payload")
    empty = tmp_path / "empty.ogg"
    empty.write_bytes(b"")
    doc = tmp_path / "report.txt"
    doc.write_bytes(b"hello signal")
    img = tmp_path / "pic.png"
    img.write_bytes(b"\x89PNG\r\n\x1a\npayload")

    uri = _encode_attachment_data_uri(str(audio))
    assert uri == "data:audio/ogg;filename=reply.ogg;base64," + base64.b64encode(b"OggS-test-voice-payload").decode("ascii")
    voice_uri = _encode_attachment_data_uri(str(audio), voice_note=True)
    assert voice_uri == "data:audio/ogg;base64," + base64.b64encode(b"OggS-test-voice-payload").decode("ascii")

    adapter = SignalAdapter(PlatformConfig(
        enabled=True,
        extra={"http_url": "http://localhost:8080", "account": "+15550001111"},
    ))
    events: list[str] = []

    def encode(path, filename=None, *, voice_note=False):
        events.append("encode")
        return _encode_attachment_data_uri(path, filename, voice_note=voice_note)

    sent: list[tuple[str, dict]] = []

    async def fake_stop(_chat_id):
        pass

    async def fake_rpc(method, params, **_kw):
        if method == "listContacts":
            return []
        assert method == "send"
        events.append("send")
        sent.append((method, params))
        return {"timestamp": 123456}

    adapter._stop_typing_indicator = fake_stop
    adapter._rpc = fake_rpc

    res = await adapter.play_tts("+15550002222", str(audio))
    assert res.success, res
    assert sent[-1][1]["attachments"] == [voice_uri]
    assert sent[-1][1]["voiceNote"] is True

    for voice in (False, True):
        res = await adapter.send_voice("+15550002222", str(audio), is_voice=voice)
        assert res.success and sent[-1][1].get("voiceNote", False) is voice

    res_doc = await adapter.send_document("+15550002222", str(doc), filename="a+b;c.txt")
    assert res_doc.success and "voiceNote" not in sent[-1][1]
    assert sent[-1][1]["attachments"][0].startswith("data:text/plain;filename=a%2Bb%3Bc.txt;base64,")

    res_empty = await adapter.send_voice("+15550002222", str(empty))
    assert not res_empty.success and "empty" in (res_empty.error or "").lower()

    events.clear()
    with patch("plugins.platforms.signal.adapter._encode_attachment_data_uri", encode), \
         patch("plugins.platforms.signal.adapter.SIGNAL_MAX_ATTACHMENT_SIZE", img.stat().st_size):
        res_batch = await adapter.send_multiple_images("+15550002222", [(img.as_uri(), "")] * 2)
    assert events == ["encode", "send", "encode", "send"]
    assert res_batch.success
    assert sent[-1][1]["attachments"][0].startswith("data:image/png;filename=pic.png;base64,")

    posted: list[dict] = []

    class FakeResp:
        def raise_for_status(self):
            pass

        def json(self):
            return {"result": {"timestamp": 789}}

    class FakeClient:
        def __init__(self, **_kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_a):
            pass

        async def post(self, _url, json=None):
            events.append("send")
            posted.append(json["params"])
            return FakeResp()

    target = "+15550002222"
    extra = {"http_url": "http://localhost:8080", "account": "+15550001111"}
    voice_item, regular_item = (str(audio), True), (str(audio), False)
    events.clear()
    with patch("httpx.AsyncClient", FakeClient), \
         patch("plugins.platforms.signal.adapter._encode_attachment_data_uri", encode):
        out = await _send_signal(extra, target, "cron voice", [voice_item, regular_item, (str(doc), False), voice_item])
        assert out.get("success"), out
        assert events == ["encode", "send", "encode", "encode", "send", "encode", "send"]
        assert [p.get("voiceNote", False) for p in posted] == [True, False, True]
        assert [p["message"] for p in posted] == ["cron voice", "", ""]
        assert posted[0]["attachments"] == posted[2]["attachments"] == [voice_uri]
        assert posted[1]["attachments"] == [uri, _encode_attachment_data_uri(str(doc))]

        out = await standalone_send(SimpleNamespace(extra=extra), target, "", media_files=[voice_item], force_document=True)
        assert out.get("success") and "voiceNote" not in posted[-1]

        posted.clear()
        bad = [(str(empty), True), (str(tmp_path / "missing"), False), (str(tmp_path), False)]
        out = await _send_signal(extra, target, "", bad)
        assert not posted and "empty" in out["error"].lower()
        assert "No such file" in out["error"] and "directory" in out["error"].lower()
        with patch("plugins.platforms.signal.adapter.SIGNAL_MAX_ATTACHMENT_SIZE", 1):
            out = await _send_signal(extra, target, "caption", [voice_item])
        assert out.get("success") and "too large" in out["warnings"][0].lower()
        assert len(posted) == 1 and posted[0]["message"] == "caption"
        assert "attachments" not in posted[0] and "voiceNote" not in posted[0]

        posted.clear()
        out = await _send_signal(extra, target, "keep me", [bad[0], regular_item])
        assert out.get("success") and "empty" in out["warnings"][0].lower()
        assert len(posted) == 1 and posted[0]["message"] == "keep me"
        assert posted[0]["attachments"] == [uri] and "voiceNote" not in posted[0]

        events.clear()
        with patch.object(FakeClient, "post", side_effect=[TimeoutError(), FakeResp()]) as post:
            out = await _send_signal(extra, target, "", [voice_item])
        assert out.get("success") and events == ["encode"]
        first, retry = [call.kwargs["json"]["params"] for call in post.await_args_list]
        assert first == retry and retry["voiceNote"] is True


def _make_sample_audio(tmp_path: Path) -> tuple[Path, Path]:
    ogg = tmp_path / "clip.ogg"
    ogg.write_bytes(subprocess.check_output([
        "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=sample_rate=48000:duration=0.25",
        "-c:a", "libopus", "-f", "ogg", "pipe:1",
    ]))
    mp3 = tmp_path / "clip.mp3"
    mp3.write_bytes(subprocess.check_output([
        "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=sample_rate=22050:duration=0.25",
        "-c:a", "libmp3lame", "-f", "mp3", "pipe:1",
    ]))
    return ogg, mp3


def _probe_m4a_codec(raw_m4a: bytes) -> str:
    with tempfile.NamedTemporaryFile(suffix=".m4a") as tmp_m4a:
        tmp_m4a.write(raw_m4a)
        tmp_m4a.flush()
        return subprocess.check_output([
            "ffprobe", "-v", "error", "-show_entries", "stream=codec_name,sample_rate",
            "-of", "csv=p=0", tmp_m4a.name,
        ], text=True).strip()


@pytest.mark.asyncio
async def test_signal_voice_note_transcodes_to_aac_m4a(tmp_path):
    if not (shutil.which("ffmpeg") and shutil.which("ffprobe")):
        pytest.skip("ffmpeg/ffprobe unavailable")
    ogg, mp3 = _make_sample_audio(tmp_path)

    adapter = SignalAdapter(PlatformConfig(
        enabled=True,
        extra={"http_url": "http://localhost:8080", "account": "+15550001111"},
    ))
    adapter._stop_typing_indicator = AsyncMock()
    adapter._rpc_send = AsyncMock(return_value=(None, None))
    for path in (str(ogg), str(mp3)):
        result = await adapter.send_voice("group:test", path, is_voice=True)
        assert result.success, result
        params = adapter._rpc_send.await_args.args[0]
        assert params["voiceNote"] is True
        voice_uri, = params["attachments"]
        assert voice_uri.startswith("data:audio/mp4;base64,") and "filename=" not in voice_uri
        raw_m4a = base64.b64decode(voice_uri.split(",", 1)[1])
        assert sniff_container(raw_m4a) == "m4a"
        probed = _probe_m4a_codec(raw_m4a)
        assert probed.startswith("aac,"), probed
