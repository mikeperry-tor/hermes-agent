"""A message has one voice directive for all its audio attachments."""
import json

import pytest

from gateway.platforms.base import BasePlatformAdapter
from gateway.run_turn_runner import TurnRunner


def _speech(call, path, voice):
    return [
        {"role": "assistant", "tool_calls": [{"id": call, "function": {"name": "text_to_speech"}}]},
        {"role": "tool", "tool_call_id": call, "content": json.dumps({
            "success": True, "file_path": path, "voice_compatible": voice,
        })},
    ]


@pytest.mark.parametrize("reply,expected", [
    ("[[as_document]]", [("/tmp/note.ogg", False), ("/tmp/song.mp3", False)]),
    ("Done", [("/tmp/note.ogg", False), ("/tmp/song.mp3", False)]),
    ("MEDIA:/tmp/note.ogg\nMEDIA:/tmp/song.mp3", [("/tmp/note.ogg", False), ("/tmp/song.mp3", False)]),
    ("MEDIA:/tmp/note.ogg\nMEDIA:/tmp/other.wav", [("/tmp/note.ogg", False), ("/tmp/other.wav", False)]),
    ("MEDIA:/tmp/song.mp3", [("/tmp/song.mp3", False)]),
    ("MEDIA:/tmp/note.ogg\nMEDIA:/tmp/cover.png", [("/tmp/note.ogg", True), ("/tmp/cover.png", False)]),
])
def test_only_add_voice_when_every_delivered_audio_file_qualifies(reply, expected):
    messages = _speech("a", "/tmp/note.ogg", True) + _speech("b", "/tmp/song.mp3", False)
    output = object.__new__(TurnRunner)._append_auto_media_tags(reply, {"messages": messages}, [], set())
    assert BasePlatformAdapter.extract_media(output)[0] == expected


def test_automatic_speech_respects_document_request():
    output = object.__new__(TurnRunner)._append_auto_media_tags(
        "[[as_document]]", {"messages": _speech("a", "/tmp/note.ogg", True)}, [], set(),
    )
    assert BasePlatformAdapter.extract_media(output)[0] == [("/tmp/note.ogg", False)]


@pytest.mark.parametrize("reply,expected", [
    ("media:/tmp/song.mp3", [("/tmp/song.mp3", False)]),
    ("Media:/tmp/note.ogg", [("/tmp/note.ogg", True)]),
])
def test_mixed_case_media_uses_only_restated_files(reply, expected):
    output = object.__new__(TurnRunner)._append_auto_media_tags(
        reply, {"messages": _speech("a", "/tmp/note.ogg", True)}, [], set(),
    )
    assert BasePlatformAdapter.extract_media(output)[0] == expected


def test_mixed_case_history_suppresses_repeated_speech():
    from gateway.run_media_append import _collect_history_media_paths

    history = [{"role": "assistant", "content": "media:/tmp/note.ogg"}]
    paths = _collect_history_media_paths(history)
    output = object.__new__(TurnRunner)._append_auto_media_tags(
        "Done", {"messages": history + _speech("a", "/tmp/note.ogg", True)}, history, paths,
    )
    assert output == "Done"


@pytest.mark.parametrize("reply", ["Related media:", "Platforms on social media: Twitter, Mastodon"])
def test_prose_does_not_choose_attachments(reply):
    output = object.__new__(TurnRunner)._append_auto_media_tags(
        reply, {"messages": _speech("a", "/tmp/note.ogg", True)}, [], set(),
    )
    assert BasePlatformAdapter.extract_media(output)[0] == [("/tmp/note.ogg", True)]


def test_invalid_path_does_not_substitute_another_attachment():
    reply = "media:/missing/unknown.ext"
    output = object.__new__(TurnRunner)._append_auto_media_tags(
        reply, {"messages": _speech("a", "/tmp/note.ogg", True)}, [], set(),
    )
    assert output == reply
