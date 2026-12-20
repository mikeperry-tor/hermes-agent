"""Auto-append of producer-tool media to gateway replies (facade: ``gateway/run.py``).

A producer tool's artifact reaches the chat only as a ``MEDIA:<path>`` tag in the final reply. When the
model omits it, ``_collect_auto_append_media_tags`` adds it back from this turn's tool results, and
``_collect_history_media_paths`` lists what earlier turns already delivered so a rescan after
compression never re-sends it (#46627). Both read ``_JSON_MEDIA_TOOL_PATH_FIELDS``, so a JSON-payload
producer added there is appended and deduped alike.
"""

from __future__ import annotations

import json
import os
import re
from typing import Any, Optional

from gateway.media_repair import tool_name_by_call_id as _tool_name_by_call_id
from gateway.platforms.base import BasePlatformAdapter, _AUDIO_EXTS
from utils.path_safety import has_unsafe_path_chars

# JSON-payload producers: tool name -> path fields in priority order (``{"success": true, "image": "/abs.png"}``).
# A remote URL in a field fails ``_TOOL_MEDIA_RE`` and still needs the model to restate it.
_JSON_MEDIA_TOOL_PATH_FIELDS: dict[str, tuple[str, ...]] = {
    "image_generate": ("host_image", "image", "agent_visible_image"),
    "video_generate": ("video",),
}
_TTS_TOOL_NAMES = frozenset({"text_to_speech", "text_to_speech_tool"})

# Tool output may hold literal MEDIA: examples (docs, logs); only deliberate media producers may auto-append.
_AUTO_APPEND_MEDIA_TOOL_NAMES = {*_TTS_TOOL_NAMES, *_JSON_MEDIA_TOOL_PATH_FIELDS}

_ABS_PATH_PREFIX = r'(?:[A-Za-z]:[/\\]|/|~\/)'
_MEDIA_EXTENSION = (r'\.(?:png|jpe?g|gif|webp|'
                    r'mp4|mov|avi|mkv|webm|ogg|opus|mp3|wav|m4a|'
                    r'flac|epub|pdf|zip|rar|7z|docx?|xlsx?|pptx?|'
                    r'txt|csv|apk|ipa)')
# Extension-anchored MEDIA: matcher (mirrors the dispatch site); a bare ``MEDIA:`` in prose never auto-appends.
_TOOL_MEDIA_RE = re.compile(r'MEDIA:(' + _ABS_PATH_PREFIX + r'\S+' + _MEDIA_EXTENSION + ')', re.IGNORECASE)
# A JSON path field is already delimited, so spaces are legal there (a HERMES_HOME under "/Users/Jane Doe").
_JSON_MEDIA_PATH_RE = re.compile(_ABS_PATH_PREFIX + r'.+' + _MEDIA_EXTENSION, re.IGNORECASE)


def _json_payload_media_paths(tool_name: Optional[str], content: str) -> list[str]:
    """Non-empty path fields, in priority order, of a successful JSON-payload producer result."""
    fields = _JSON_MEDIA_TOOL_PATH_FIELDS.get(tool_name or "")
    if not fields:
        return []
    try:
        payload = json.loads(content)
    except ValueError:
        return []
    if not (isinstance(payload, dict) and payload.get("success")):
        return []
    return [path for path in (payload.get(field) for field in fields) if isinstance(path, str) and path]


def _tts_media_paths(content: str) -> tuple[list[str], bool]:
    """Read audio artifacts and voice intent without interpreting error text as media."""
    try:
        payload = json.loads(content)
    except ValueError:
        # Only a standalone legacy tag block can bypass JSON parsing. A clipped
        # result or an error mentioning a tag must never become an attachment.
        if not content.lstrip().startswith(("MEDIA:", "[[audio_as_voice]]")):
            return [], False
        payload = {"success": True, "media_tag": content}
    if not isinstance(payload, dict) or payload.get("success") is not True:
        return [], False

    # Legacy results may omit the structured paths or the voice flag. Only a
    # standalone tag block can supply either, and only for the files it names.
    tagged = {}
    if "voice_compatible" not in payload or not ("file_paths" in payload or "file_path" in payload):
        tag = payload.get("media_tag")
        if isinstance(tag, str):
            media, remainder = BasePlatformAdapter.extract_media(tag)
            if not remainder.strip():
                tagged = dict(media)
    if "file_paths" in payload:
        paths = payload["file_paths"]
        if not isinstance(paths, list):
            return [], False
    elif "file_path" in payload:
        paths = [payload["file_path"]]
    else:
        paths = list(tagged)

    audio = list(dict.fromkeys(
        path for path in paths if isinstance(path, str)
        and re.match(_ABS_PATH_PREFIX, path) and os.path.splitext(path)[1].lower() in _AUDIO_EXTS
        and not has_unsafe_path_chars(path) and "media:" not in path.lower()
    ))
    voice = payload.get("voice_compatible") is True
    if "voice_compatible" not in payload:
        voice = all(tagged.get(path, tagged.get(os.path.expanduser(path), False)) for path in audio)
    return audio, bool(audio) and voice


def _collect_auto_append_media_tags(
    messages: list[dict[str, Any]], history_offset: int = 0,
    history_media_paths: Optional[set] = None) -> tuple[list[str], bool]:
    """Collect real media tags from current-turn producer-tool results only.

    Producer allowlist: docs/logs/search results contain example MEDIA: strings that must never become
    attachments. If mid-run compression shrank the list below the history length the slice is
    untrustworthy, so scan every message (dedup via history_media_paths).

    1. Producer-tool allowlist: only tools that intentionally emit deliverable artifacts (TTS) are eligible.
    (Fixes the original report behind #16721.) 2. Current-turn isolation: only messages produced this turn
    are scanned, so a tool result from an earlier turn (still present in the full message list) cannot leak
    onto a later text-only reply (#34608).
    When that happens the slice boundary is no longer trustworthy, so fall back to scanning every message
    and rely on ``history_media_paths`` for dedup, preserving the compression-safe behaviour of #160. The
    producer-tool allowlist still applies on the fallback path.
    """
    history_media_paths = history_media_paths or set()
    new_messages = (messages[history_offset:]
                    if history_offset and len(messages) >= history_offset else messages)

    tool_name_by_call_id = _tool_name_by_call_id(new_messages)

    media_tags: list[str] = []
    has_voice_directive = False
    for msg in new_messages:
        if msg.get("role") not in ("tool", "function"):
            continue
        call_id = str(msg.get("tool_call_id") or msg.get("call_id") or "")
        tool_name = tool_name_by_call_id.get(call_id)
        if tool_name not in _AUTO_APPEND_MEDIA_TOOL_NAMES:
            continue
        content = str(msg.get("content") or "")
        # JSON-payload producers deliver only a successful result's path field. Their text also echoes the
        # prompt, so a "MEDIA:" there (even on a failed call) can neither hide nor forge an attachment.
        if tool_name in _JSON_MEDIA_TOOL_PATH_FIELDS:
            path = next((path for path in _json_payload_media_paths(tool_name, content)
                         if _JSON_MEDIA_PATH_RE.fullmatch(path) and path not in history_media_paths), "")
            if path:
                media_tags.append(f"MEDIA:{path}")
            continue
        paths, voice = _tts_media_paths(content)
        for path in paths:
            if path not in history_media_paths:
                media_tags.append(f"MEDIA:{path}")
                has_voice_directive |= voice

    return media_tags, has_voice_directive


def _collect_history_media_paths(agent_history: list[dict[str, Any]]) -> set:
    """Dedup set of media paths already delivered (JSON-payload and assistant-message shapes alike).

    Missing the JSON-payload shape caused #46627; missing the assistant-message shape caused repeated
    delivery when the model echoed a previous MEDIA tag.
    """
    paths: set = set()
    tool_name_by_call_id = _tool_name_by_call_id(agent_history)

    def _add_text_media_paths(content: str) -> None:
        for match in _TOOL_MEDIA_RE.finditer(content):
            path = match.group(1).strip().rstrip('",}')
            if path:
                paths.add(path)
        # The regex misses quoted/spaced paths extract_media accepts; use the same extractor to dedup.
        media_files, _ = BasePlatformAdapter.extract_media(content)
        paths.update(path for path, _is_voice in media_files)

    for msg in agent_history:
        role = msg.get("role")
        if role not in ("assistant", "tool", "function"):
            continue
        content = str(msg.get("content", "") or "")
        if role != "assistant":
            tool_name = tool_name_by_call_id.get(str(msg.get("tool_call_id") or msg.get("call_id") or ""))
            if tool_name in _TTS_TOOL_NAMES:
                paths.update(_tts_media_paths(content)[0])
                continue
            if tool_name in _JSON_MEDIA_TOOL_PATH_FIELDS:
                # Same structured-only rule as delivery: an echoed prompt path was never sent.
                paths.update(_json_payload_media_paths(tool_name, content)[:1])
                continue
        if "MEDIA:" in content:
            _add_text_media_paths(content)
    return paths


def _voice_compatible_tts_paths(
    messages: list[dict[str, Any]], history_offset: int = 0,
    history_media_paths: Optional[set] = None,
) -> set[str]:
    """Expanded paths produced by current-turn voice-compatible ``text_to_speech`` calls."""
    history_norm = {os.path.expanduser(p) for p in (history_media_paths or ()) if isinstance(p, str)}
    new_messages = (messages[history_offset:]
                    if history_offset and len(messages) >= history_offset else messages)
    tool_name_by_call_id = _tool_name_by_call_id(new_messages)
    voice_paths: set[str] = set()
    for msg in new_messages:
        if msg.get("role") not in ("tool", "function"):
            continue
        call_id = str(msg.get("tool_call_id") or msg.get("call_id") or "")
        if tool_name_by_call_id.get(call_id) not in _TTS_TOOL_NAMES:
            continue
        paths, voice = _tts_media_paths(str(msg.get("content") or ""))
        if not voice:
            continue
        for path in paths:
            expanded = os.path.expanduser(path)
            if path not in history_norm and expanded not in history_norm:
                voice_paths.add(expanded)
    return voice_paths


def restore_missing_voice_directive(
    final_response: str, messages: list[dict[str, Any]], history_offset: int = 0,
    history_media_paths: Optional[set] = None,
) -> str:
    """Restore ``[[audio_as_voice]]`` when the model echoes a voice-compatible TTS ``MEDIA:``
    path from this turn without the marker, unless ``[[as_document]]`` opts out."""
    if ("MEDIA:" not in final_response
            or "[[audio_as_voice]]" in final_response
            or "[[as_document]]" in final_response):
        return final_response
    voice_paths = _voice_compatible_tts_paths(
        messages, history_offset=history_offset, history_media_paths=history_media_paths,
    )
    if not voice_paths:
        return final_response
    emitted_media, _ = BasePlatformAdapter.extract_media(final_response)
    if any(os.path.expanduser(path) in voice_paths for path, _ in emitted_media):
        return f"{final_response}\n[[audio_as_voice]]"
    return final_response
