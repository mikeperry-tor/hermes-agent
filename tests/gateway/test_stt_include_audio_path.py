"""Tests for stt.include_audio_path and Slack/Mattermost audio upload retention."""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from gateway.config import GatewayConfig, load_gateway_config
from gateway.run import GatewayRunner
from gateway.session_identity import RoutingIdentity
from hermes_cli.config import _validate_config_key
from plugins.platforms.mattermost.adapter import MattermostAdapter
from plugins.platforms.slack.adapter import SlackAdapter


def test_stt_include_audio_path_defaults_and_precedence(tmp_path, monkeypatch):
    monkeypatch.delenv("HERMES_STT_INCLUDE_AUDIO_PATH", raising=False)
    assert GatewayConfig().stt_include_audio_path is True
    assert GatewayConfig.from_dict({}).stt_include_audio_path is True

    monkeypatch.setenv("HERMES_STT_INCLUDE_AUDIO_PATH", "false")
    assert GatewayConfig.from_dict({}).stt_include_audio_path is False
    assert GatewayConfig.from_dict({"stt": {"include_audio_path": True}}).stt_include_audio_path is True
    assert GatewayConfig.from_dict({"stt_include_audio_path": True}).stt_include_audio_path is True

    monkeypatch.setenv("HERMES_STT_INCLUDE_AUDIO_PATH", "")
    assert GatewayConfig.from_dict({}).stt_include_audio_path is True

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("HERMES_STT_INCLUDE_AUDIO_PATH", "false")
    (tmp_path / "config.yaml").write_text("stt:\n  enabled: true\n")
    assert load_gateway_config().stt_include_audio_path is False
    (tmp_path / "config.yaml").write_text("stt:\n  enabled: true\n  include_audio_path: true\n")
    assert load_gateway_config().stt_include_audio_path is True
    (tmp_path / "config.yaml").write_text("stt_include_audio_path: true\n")
    assert load_gateway_config().stt_include_audio_path is True

    for key in ("stt.include_audio_path", "stt_include_audio_path"):
        assert _validate_config_key(key) == (True, None), key


@pytest.mark.asyncio
async def test_stt_include_audio_path_enrichment_and_multiplex(tmp_path):
    runner = GatewayRunner.__new__(GatewayRunner)
    runner.config = GatewayConfig(stt_enabled=True, stt_include_audio_path=False)
    runner._has_setup_skill = lambda: False
    with patch("speech.transcription.transcriber.transcribe_audio",
               return_value={"success": True, "transcript": "voice test", "provider": "local"}):
        enriched, transcripts = await runner._enrich_message_with_transcription("", ["/tmp/a.m4a"])
    assert enriched == '"voice test"'
    assert transcripts == ["voice test"]

    with patch("speech.transcription.transcriber.transcribe_audio",
               return_value={"success": False, "error": "boom"}), \
         patch("speech.transcription.transcriber.transcribe_audio_local_fallback",
               return_value={"success": False, "error": "boom"}):
        failed, transcripts = await runner._enrich_message_with_transcription("", ["/tmp/a.m4a"])
    assert "/tmp/a.m4a" in failed and transcripts == []

    runner.config = GatewayConfig(stt_enabled=False, stt_include_audio_path=False)
    disabled, transcripts = await runner._enrich_message_with_transcription("", ["/tmp/a.m4a"])
    assert "/tmp/a.m4a" in disabled and transcripts == []

    for include in (True, False):
        runner.config = GatewayConfig(
            multiplex_profiles=True, stt_echo_transcripts=False, stt_include_audio_path=not include,
        )
        runner._profile_configs = {"work": GatewayConfig(stt_include_audio_path=include)}
        source = SimpleNamespace(
            profile="default",
            _identity=RoutingIdentity("default", "work", tmp_path, tmp_path / "profiles/work"),
        )
        event = SimpleNamespace(source=source, text="caption", media_urls=["/tmp/a.m4a"], media_types=["audio/mp4"])

        def note(path, _include=include):
            marker = f"\n[User sent audio: {path}]" if _include else ""
            return '"voice test"' + marker

        def transcribe(path, *_):
            if path == "/tmp/a.m4a" and len(event.media_urls) == 1:
                event.media_urls.append("/tmp/b.m4a")
                event.media_types.append("audio/mp4")
            return {"success": True, "transcript": "voice test"}

        with patch("speech.transcription.transcriber.transcribe_audio",
                   return_value={"success": True, "transcript": "voice test"}):
            direct = await runner._enrich_inbound_voice(event, source, event.text, event.media_urls)
            single, _ = await runner._transcribe_pending_audio_event_once(SimpleNamespace(**vars(event)))
        assert direct == single == note("/tmp/a.m4a") + "\n\ncaption"

        with patch("speech.transcription.transcriber.transcribe_audio", side_effect=transcribe) as stt:
            pending, transcripts = await runner._transcribe_pending_audio_event_once(event)
        assert pending == "\n\n".join([note("/tmp/a.m4a"), note("/tmp/b.m4a"), "caption"])
        assert transcripts == ["voice test", "voice test"] and stt.call_count == 2


@pytest.mark.asyncio
async def test_slack_and_mattermost_audio_uploads_retain_path(tmp_path):
    runner = GatewayRunner.__new__(GatewayRunner)
    runner.config = GatewayConfig(stt_include_audio_path=False, stt_echo_transcripts=False)
    slack = SlackAdapter.__new__(SlackAdapter)
    voice = tmp_path / "voice.m4a"
    upload = tmp_path / "upload.m4a"
    voice.write_bytes(b"clip")
    upload.write_bytes(b"clip")
    source = SimpleNamespace(profile="default")

    async def cached(info, mime, path):
        slack._download_slack_file = AsyncMock(return_value=str(path))
        kind = slack._slack_file_kind(info, mime)
        _, media_type, _ = await slack._cache_slack_file(kind, info, "unused", mime, "team")
        assert media_type.startswith("audio/")
        return media_type

    mm = MattermostAdapter.__new__(MattermostAdapter)
    mm._base_url = "https://unused.invalid"
    mm._auth_header = dict
    mm._api_get = AsyncMock(return_value={"name": "clip.m4a", "mime_type": "audio/mp4"})
    mm._session = MagicMock()
    mm._session.get.return_value.__aenter__.return_value = MagicMock(status=200)
    with patch("gateway.platforms.base.read_httpx_body_with_limit", return_value=b"clip"), \
         patch("gateway.platforms.base.cache_audio_from_bytes_async", return_value=str(upload)):
        paths, types = await mm._download_attachments(["id"])
    assert paths == [str(upload)] and types[0].startswith("audio/")

    regular = await cached({"name": "song.m4a"}, "audio/mp4", upload)
    memo = await cached({"subtype": "slack_audio"}, "audio/mp4", voice)
    video = await cached({"name": "audio_message.mp4"}, "video/mp4", voice)
    for mime, path in ((types[0], upload), (regular, upload), (memo, voice), (video, voice)):
        event = SimpleNamespace(source=source, text="caption", media_urls=[str(path)], media_types=[mime])
        with patch("speech.transcription.transcriber.transcribe_audio",
                   return_value={"success": True, "transcript": "speech"}):
            text = await runner._enrich_inbound_voice(event, source, event.text, event.media_urls)
        assert "speech" in text and "caption" in text and (str(path) in text) == (path == upload)

    for order in ([(voice, memo), (upload, regular)], [(upload, types[0]), (voice, memo)]):
        event = SimpleNamespace(
            source=source, text="", media_urls=[str(p) for p, _ in order], media_types=[m for _, m in order],
        )
        with patch("speech.transcription.transcriber.transcribe_audio",
                   return_value={"success": True, "transcript": "speech"}) as stt:
            text, transcripts = await runner._transcribe_pending_audio_event_once(event)
        assert transcripts == ["speech"] and stt.call_count == 1
        assert text.count(str(upload)) == 1 and str(voice) not in text


@pytest.mark.asyncio
async def test_deduplicated_upload_without_terminal_access(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("TERMINAL_ENV", "docker")
    monkeypatch.setenv("TERMINAL_CONTAINER_PERSISTENT", "false")
    runner = GatewayRunner.__new__(GatewayRunner)
    runner.config = GatewayConfig(stt_include_audio_path=False, stt_echo_transcripts=False)
    audio = tmp_path / "cache" / "audio"
    audio.mkdir(parents=True)
    paths = [audio / "voice.m4a", audio / "upload.m4a"]
    for path in paths:
        path.write_bytes(b"clip")
    event = SimpleNamespace(
        source=SimpleNamespace(profile="default"), text="caption",
        media_urls=list(map(str, paths)), media_types=["audio/mp4", "audio/mp4; disposition=attachment"],
    )
    with patch("speech.transcription.transcriber.transcribe_audio",
               return_value={"success": True, "transcript": "speech"}) as stt:
        text, transcripts = await runner._transcribe_pending_audio_event_once(event)
    assert transcripts == ["speech"] and stt.call_count == 1
    assert "[User sent audio: unavailable in this sandbox]" in text
    assert str(tmp_path) not in text and "None" not in text
