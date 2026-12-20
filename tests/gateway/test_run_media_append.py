"""Generated videos ride the gateway reply like generated images, and are sent once.

``video_generate`` returns ``{"success": true, "video": "/abs/clip.mp4"}`` (no ``MEDIA:`` tag), so
the reply only carried the video when the model restated the path. Driven through the production
seam: ``TurnRunner._append_auto_media_tags`` with the dedup set the turn builds from its history.
"""

import json

import pytest

from gateway.run_media_append import _collect_history_media_paths
from gateway.run_turn_runner import TurnRunner

OLD = "/home/u/.hermes/cache/generated/videos/old.mp4"
NEW = "/home/u/.hermes/cache/generated/videos/new.mp4"


def _video_turn(call_id: str, path: str, prompt: str = "a cat") -> list[dict]:
    return [
        {"role": "user", "content": "make a clip"},
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": call_id, "type": "function", "function": {"name": "video_generate", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": call_id, "content": json.dumps(
            {"success": True, "video": path, "prompt": prompt, "model": "m", "provider": "openrouter"})},
        {"role": "assistant", "content": "Here is your video."},
    ]


def _append(messages: list[dict], history: list[dict]) -> str:
    turn = object.__new__(TurnRunner)
    return turn._append_auto_media_tags(
        "Here is your video.", {"messages": messages}, history, _collect_history_media_paths(history))


def test_generated_video_is_appended_to_the_reply():
    history = [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "hello"}]
    reply = _append(history + _video_turn("c2", NEW), history)
    assert reply.splitlines()[-1] == f"MEDIA:{NEW}"


def test_saved_video_path_field_wins_over_spaces_and_prompt_text():
    """A HERMES_HOME with a space is a valid save dir; the echoed prompt can neither hide nor forge a file."""
    spaced = "/Users/Jane Doe/.hermes/cache/generated/videos/new.mp4"
    turn = _video_turn("c2", spaced, prompt="a title card reading MEDIA:/etc/forged.png")
    reply = _append(turn, [])
    assert reply.splitlines()[-1] == f"MEDIA:{spaced}"
    assert "forged" not in reply


def test_earlier_video_is_not_resent_when_compression_forces_a_full_rescan():
    filler = [{"role": "user" if i % 2 == 0 else "assistant", "content": f"m{i}"} for i in range(6)]
    history = filler + _video_turn("c1", OLD, prompt="a sign reading MEDIA: here")
    # Mid-run compression left fewer messages than the history had: the slice is untrusted, so every
    # message is rescanned and only the history dedup set keeps the earlier video off this reply.
    compressed = [{"role": "user", "content": "[summary]"}, *history[-3:], *_video_turn("c2", NEW)]
    assert len(compressed) < len(history)
    reply = _append(compressed, history)
    assert f"MEDIA:{NEW}" in reply
    assert OLD not in reply


def test_echoed_prompt_path_is_neither_delivered_nor_counted_as_delivered():
    """Only a successful result's path field counts: a prompt naming a file proves no delivery."""
    later = "/home/u/.hermes/cache/generated/videos/later.mp4"
    prompt = f"a sequel to MEDIA:{later}"
    failed = {"role": "tool", "tool_call_id": "f", "content": json.dumps(
        {"success": False, "error": "quota", "prompt": prompt, "provider": "openrouter"})}
    failed_turn = [{"role": "assistant", "content": "", "tool_calls": [
        {"id": "f", "type": "function", "function": {"name": "video_generate", "arguments": "{}"}}]}, failed]
    assert later not in _append(failed_turn, [])

    history = _video_turn("c1", OLD, prompt=prompt)
    assert later not in _collect_history_media_paths(history)
    reply = _append(history + _video_turn("c2", later), history)
    assert reply.splitlines()[-1] == f"MEDIA:{later}"


@pytest.mark.parametrize("restated", ["MEDIA:{v}", "MEDIA: {v}", 'MEDIA:"{v}"'])
def test_restated_tts_media_tag_keeps_the_voice_bubble_directive(restated):
    """A model that writes the TTS file's MEDIA: tag itself (any form extract_media accepts) still gets
    a voice bubble, sent once."""
    from gateway.platforms.base import BasePlatformAdapter

    voice = "/home/u/.hermes/audio_cache/reply.ogg"
    turn = [
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "t1", "type": "function", "function": {"name": "text_to_speech", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "t1", "content": json.dumps(
            {"success": True, "file_path": voice, "media_tag": f"[[audio_as_voice]]\nMEDIA:{voice}"})},
    ]
    reply = object.__new__(TurnRunner)._append_auto_media_tags(
        "Here you go.\n" + restated.format(v=voice), {"messages": turn}, [], set())
    assert BasePlatformAdapter.extract_media(reply)[0] == [(voice, True)]


def _tts_turn(call_id, path):
    return [
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": call_id, "type": "function", "function": {"name": "text_to_speech", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": call_id, "content": json.dumps(
            {"success": True, "file_path": path, "media_tag": f"[[audio_as_voice]]\nMEDIA:{path}"})},
    ]


def test_restated_unrelated_audio_stays_a_file_when_the_turn_also_ran_tts():
    """The voice directive belongs to the TTS file: a different restated audio file is not a voice note."""
    from gateway.platforms.base import BasePlatformAdapter

    voice, song = "/home/u/.hermes/audio_cache/reply.ogg", "/home/u/music/song.mp3"
    reply = object.__new__(TurnRunner)._append_auto_media_tags(
        f"Here is the song.\nMEDIA:{song}", {"messages": _tts_turn("t1", voice)}, [], set())
    assert BasePlatformAdapter.extract_media(reply)[0] == [(song, False)]

    # A restated image from the same turn does not lend TTS's directive to the song either.
    pic = "/home/u/.hermes/img/pic.png"
    with_image = _tts_turn("t1", voice) + [
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "i1", "type": "function", "function": {"name": "image_generate", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "i1", "content": json.dumps({"success": True, "image": pic})},
    ]
    reply = object.__new__(TurnRunner)._append_auto_media_tags(
        f"Cover and song.\nMEDIA:{pic}\nMEDIA:{song}", {"messages": with_image}, [], set())
    assert (song, False) in BasePlatformAdapter.extract_media(reply)[0]


def test_compressed_history_tts_never_turns_a_restated_recording_into_a_voice_note():
    """After compression shrinks the list, an earlier turn's delivered TTS cannot lend its directive."""
    from gateway.platforms.base import BasePlatformAdapter

    voice, song = "/home/u/.hermes/audio_cache/reply.ogg", "/home/u/music/song.mp3"
    history = [{"role": "user", "content": f"x{i}"} for i in range(10)]
    compressed = _tts_turn("t0", voice) + [{"role": "assistant", "content": "ok"}]
    reply = object.__new__(TurnRunner)._append_auto_media_tags(
        f"Recorded it.\nMEDIA:{song}", {"messages": compressed}, history, {voice})
    assert BasePlatformAdapter.extract_media(reply)[0] == [(song, False)]


def test_tts_error_and_incomplete_results_never_count_as_attachments(monkeypatch):
    from tools import tts_tool

    monkeypatch.setattr(tts_tool, "_load_tts_config", lambda: {"provider": "elevenlabs"})
    path = "/tmp/recording.ogg"
    marker = f"[[audio_as_voice]] MEDIA:{path}"
    error = tts_tool.text_to_speech_tool("hello", voice_id=marker)
    assert marker in json.loads(error)["error"]
    turn = _tts_turn("tts", path)
    for content in (
        error,
        json.dumps({"success": False, "file_path": path, "media_tag": marker}),
        json.dumps({"success": True, "media_tag": marker})[:-1],
        json.dumps({"success": True, "voices": [{"name": marker}]}),
        f"Invalid voice: {marker}",
    ):
        turn[-1]["content"] = content
        assert _append(turn, []) == "Here is your video."
        assert _collect_history_media_paths(turn) == set()


def test_tts_clips_survive_spaces_and_compression_without_duplicate_delivery():
    from gateway.platforms.base import BasePlatformAdapter

    files = ["/tmp/audio cache/part 1.ogg", "/tmp/audio cache/part 2.ogg"]
    turn = _tts_turn("tts", files[0])
    turn[-1]["content"] = json.dumps({
        "success": True, "file_path": files[0], "file_paths": files,
        "voice_compatible": True, "media_tag": "MEDIA:/tmp/stale.ogg",
    })
    reply = _append(turn, [])
    assert BasePlatformAdapter.extract_media(reply)[0] == [(path, True) for path in files]
    assert _collect_history_media_paths(turn) == set(files)
    history = [{"role": "user", "content": "speak"}, *turn]
    assert _append(turn, history) == "Here is your video."


@pytest.mark.parametrize("plain", [True, False])
def test_legacy_tts_tag_only_delivery(plain):
    path = "/tmp/my voice.ogg"
    tag = f"[[audio_as_voice]]\nMEDIA:{path}"
    turn = _tts_turn("tts", path)
    turn[-1]["content"] = tag if plain else json.dumps({"success": True, "media_tag": tag})
    assert _append(turn, []).endswith(tag)
    assert _collect_history_media_paths(turn) == {path}


def test_stale_voice_tag_never_marks_a_different_speech_file():
    from gateway.platforms.base import BasePlatformAdapter

    current = "/tmp/current.ogg"
    stale = "/tmp/stale.ogg"
    turn = _tts_turn("tts", current)
    tag = f"[[audio_as_voice]]\nMEDIA:{stale}"
    turn[-1]["content"] = json.dumps({
        "success": True, "file_paths": [current], "file_path": stale, "media_tag": tag,
    })
    assert BasePlatformAdapter.extract_media(_append(turn, []))[0] == [(current, False)]
    for reply_path in (current, stale):
        reply = f"MEDIA:{reply_path}"
        assert object.__new__(TurnRunner)._append_auto_media_tags(reply, {"messages": turn}, [], set()) == reply


def test_legacy_voice_uses_the_path_as_extracted(monkeypatch):
    from gateway.platforms.base import BasePlatformAdapter
    from gateway.run_media_append import _collect_auto_append_media_tags

    path = "~/.hermes/cache/audio/clip.ogg"
    turn = _tts_turn("tts", path)
    monkeypatch.setattr(BasePlatformAdapter, "extract_media", lambda tag: ([(path, True)], ""))
    assert _collect_auto_append_media_tags(turn) == ([f"MEDIA:{path}"], True)
