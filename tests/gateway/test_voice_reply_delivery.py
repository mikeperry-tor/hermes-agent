"""Regression tests for voice-directive restoration and auto-TTS sidecar notes."""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import patch

from gateway.config import Platform
from gateway.platforms.base import BasePlatformAdapter
from gateway.platforms.event import MessageEvent, MessageType
from gateway.run import GatewayRunner
from gateway.run_media_append import restore_missing_voice_directive
from gateway.run_turn_runner import TurnRunner
from gateway.session import SessionSource
from gateway.session_state import SessionState


def _tts_turn_messages(
    path: str,
    *,
    tool_name: str = "text_to_speech",
    voice_compatible: bool = True,
    success: bool = True,
    extra_paths: list[str] | None = None,
    raw_content: str | None = None,
) -> list[dict]:
    paths = [path, *(extra_paths or [])]
    media_tag = "\n".join(f"MEDIA:{p}" for p in paths)
    if voice_compatible:
        media_tag = f"[[audio_as_voice]]\n{media_tag}"
    content = raw_content if raw_content is not None else json.dumps({
        "success": success,
        "file_path": paths[0],
        "file_paths": paths,
        "media_tag": media_tag,
        "voice_compatible": voice_compatible,
    })
    return [
        {"role": "user", "content": "speak"},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [{"id": "call_1", "function": {"name": tool_name, "arguments": "{}"}}],
        },
        {"role": "tool", "tool_call_id": "call_1", "name": tool_name, "content": content},
    ]


def _make_turn_runner() -> TurnRunner:
    return TurnRunner.__new__(TurnRunner)


def _make_gateway_runner(*, voice_mode=None, adapter=None) -> GatewayRunner:
    runner = GatewayRunner.__new__(GatewayRunner)
    runner._voice_mode = dict(voice_mode or {})
    runner._session_states = {}
    runner._agent_cache = {}
    runner._agent_cache_lock = None
    runner._delivery_adapter_for = lambda _source: adapter
    runner._voice_key_for_source = lambda source: f"{source.platform.value}:{source.chat_id}"
    runner._running_agent_ids = lambda: set()
    return runner


def _make_event(
    platform: Platform = Platform.SIGNAL,
    chat_id: str = "group:test",
    *,
    message_type: MessageType = MessageType.TEXT,
    internal: bool = False,
) -> MessageEvent:
    source = SessionSource(platform=platform, chat_id=chat_id, chat_type="group", user_id="+15550001111")
    return MessageEvent(text="hi", message_type=message_type, source=source, internal=internal)


class TestRestoreMissingVoiceDirective:
    def test_restores_marker_when_model_echoes_tts_media_without_it(self):
        path = "/tmp/tts_reply.ogg"
        messages = _tts_turn_messages(path)
        result = {"messages": messages}
        out = _make_turn_runner()._append_auto_media_tags(
            f"Here you go.\nMEDIA:{path}", result, [], set(),
        )
        media, cleaned = BasePlatformAdapter.extract_media(out)
        assert media == [(path, True)]
        assert cleaned == "Here you go."

    def test_restores_marker_for_multichunk_and_spaced_paths(self):
        path1 = "/tmp/my audio dir/tts_chunk_1.ogg"
        path2 = "/tmp/my audio dir/tts_chunk_2.ogg"
        messages = _tts_turn_messages(path1, extra_paths=[path2], tool_name="text_to_speech_tool")
        out = restore_missing_voice_directive(f'Done\nMEDIA:"{path2}"', messages)
        media, _ = BasePlatformAdapter.extract_media(out)
        assert media == [(path2, True)]

    def test_restores_marker_for_non_json_tool_fixture(self):
        path = "/tmp/plain_tts.ogg"
        messages = _tts_turn_messages(path, raw_content=f"[[audio_as_voice]]\nMEDIA:{path}")
        out = restore_missing_voice_directive(f"MEDIA:{path}", messages)
        assert "[[audio_as_voice]]" in out

    def test_respects_existing_marker_and_as_document_opt_out(self):
        path = "/tmp/tts_reply.ogg"
        messages = _tts_turn_messages(path)
        already = f"[[audio_as_voice]]\nMEDIA:{path}"
        assert restore_missing_voice_directive(already, messages) == already
        doc_reply = f"[[as_document]]\nMEDIA:{path}"
        assert restore_missing_voice_directive(doc_reply, messages) == doc_reply

    def test_skips_unrelated_non_voice_failed_and_stale_history_paths(self):
        path = "/tmp/tts_reply.ogg"
        assert restore_missing_voice_directive(
            "MEDIA:/tmp/other.mp3", _tts_turn_messages(path),
        ) == "MEDIA:/tmp/other.mp3"
        assert restore_missing_voice_directive(
            f"MEDIA:{path}", _tts_turn_messages(path, voice_compatible=False),
        ) == f"MEDIA:{path}"
        assert restore_missing_voice_directive(
            f"MEDIA:{path}", _tts_turn_messages(path, success=False),
        ) == f"MEDIA:{path}"
        prior_turn = _tts_turn_messages(path)
        current_turn = [{"role": "user", "content": "next"}]
        assert restore_missing_voice_directive(
            f"MEDIA:{path}", prior_turn + current_turn, history_offset=len(prior_turn),
        ) == f"MEDIA:{path}"
        assert restore_missing_voice_directive(
            f"MEDIA:{path}", prior_turn, history_offset=0, history_media_paths={path},
        ) == f"MEDIA:{path}"


class TestAutoTTSSidecarNote:
    def test_silent_by_default_without_allocating_session_state(self):
        runner = _make_gateway_runner()
        event = _make_event()
        assert runner._auto_tts_sidecar_note(event, event.source, "sig:1") is None
        assert runner._peek_session_state("sig:1") is None

    def test_emits_only_on_transitions_and_reemits_after_cache_eviction(self):
        runner = _make_gateway_runner(voice_mode={"signal:group:test": "all"})
        event = _make_event()
        note_all = runner._auto_tts_sidecar_note(event, event.source, "sig:1")
        assert note_all and "ON for all replies" in note_all
        assert runner._auto_tts_sidecar_note(event, event.source, "sig:1") is None

        runner._voice_mode["signal:group:test"] = "voice_only"
        note_vo = runner._auto_tts_sidecar_note(event, event.source, "sig:1")
        assert note_vo and "ON for voice messages" in note_vo and "typed text messages remain text-only" in note_vo
        assert runner._auto_tts_sidecar_note(event, event.source, "sig:1") is None

        runner._voice_mode["signal:group:test"] = "off"
        note_off = runner._auto_tts_sidecar_note(event, event.source, "sig:1")
        assert note_off and "now OFF" in note_off
        assert runner._auto_tts_sidecar_note(event, event.source, "sig:1") is None

        runner._voice_mode["signal:group:test"] = "all"
        assert runner._auto_tts_sidecar_note(event, event.source, "sig:1") is not None
        runner._evict_cached_agent("sig:1")
        state = runner._peek_session_state("sig:1")
        assert state is not None and state.conversation.auto_tts_last is None
        assert runner._auto_tts_sidecar_note(event, event.source, "sig:1") is not None

    def test_adapter_fallback_and_explicit_off_precedence(self):
        adapter = SimpleNamespace(
            _should_auto_tts_for_chat=lambda _cid: True,
            _auto_tts_mode="voice_only",
        )
        runner = _make_gateway_runner(adapter=adapter)
        event = _make_event()
        assert runner._effective_auto_tts_mode(event.source) == "voice_only"
        runner._voice_mode["signal:group:test"] = "off"
        assert runner._effective_auto_tts_mode(event.source) == "off"

    def test_local_a2a_internal_and_bare_runner_safe(self):
        runner = _make_gateway_runner(voice_mode={"local:c1": "all", "signal:group:test": "all"})
        local_ev = _make_event(Platform.LOCAL, "c1")
        assert runner._auto_tts_sidecar_note(local_ev, local_ev.source, "loc:1") is None
        internal_ev = _make_event(internal=True)
        assert runner._auto_tts_sidecar_note(internal_ev, internal_ev.source, "sig:int") is None
        a2a_source = SimpleNamespace(platform=SimpleNamespace(value="a2a"), chat_id="peer")
        assert runner._effective_auto_tts_mode(a2a_source) == "off"

        bare = GatewayRunner.__new__(GatewayRunner)
        bare._session_states = {"sig:bare": SessionState()}
        assert bare._auto_tts_sidecar_note(_make_event(), _make_event().source, "sig:bare") is None


def test_legacy_errors_and_stale_tags_do_not_grant_voice_delivery():
    path = "/tmp/stale.ogg"
    tag = f"[[audio_as_voice]]\nMEDIA:{path}"
    for content in (
        f"Error generating audio: {tag}",
        json.dumps({"success": True, "file_paths": ["/tmp/current.ogg"], "file_path": path,
                    "media_tag": tag, "voice_compatible": True}),
        json.dumps({"success": True, "file_path": path, "media_tag": tag, "voice_compatible": False}),
    ):
        reply = f"MEDIA:{path}"
        assert restore_missing_voice_directive(reply, _tts_turn_messages(path, raw_content=content)) == reply
