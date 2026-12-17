"""Tests for OpenAI-compatible TTS Opus format and sample-rate fallback to MP3."""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from unittest.mock import patch

import httpx
import openai
import pytest

from gateway.platforms.base import build_auto_tts_output_path
from speech.synthesis import openai_compatible as speech
from tools import tts_tool


def _audio_bytes(rate: int, codec: str, container: str) -> bytes:
    return subprocess.check_output([
        "ffmpeg", "-v", "error", "-f", "lavfi", "-i", f"sine=sample_rate={rate}:duration=0.25",
        "-c:a", codec, "-f", container, "pipe:1",
    ])


def _probe(path: str) -> str:
    return subprocess.check_output([
        "ffprobe", "-v", "error", "-show_entries", "stream=codec_name,sample_rate",
        "-of", "csv=p=0", path,
    ], text=True).strip()


def test_openai_tts_opus_fallback_and_retry_gating(tmp_path, monkeypatch):
    if not (shutil.which("ffmpeg") and shutil.which("ffprobe")):
        pytest.skip("ffmpeg/ffprobe unavailable")
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))

    mp3 = _audio_bytes(22050, "libmp3lame", "mp3")
    opus = _audio_bytes(48000, "libopus", "ogg")
    rate_error = (500, {"error": {"message": "Opus only supports sample rates of 8000, 12000, 16000, 24000, and 48000."}})
    calls: list[tuple[str, str]] = []
    errors: tuple = ()

    def respond(request):
        fmt = json.loads(request.content)["response_format"]
        calls.append((fmt, request.headers["x-idempotency-key"]))
        if len(calls) <= len(errors):
            status, body = errors[len(calls) - 1]
            if isinstance(body, str):
                return httpx.Response(status, text=body)
            return httpx.Response(status, json=body)
        return httpx.Response(200, content=opus if fmt == "opus" else mp3)

    def synthesize(platform: str, *failures):
        nonlocal errors
        errors = failures
        calls.clear()
        result = json.loads(tts_tool._text_to_speech_single(
            "test", build_auto_tts_output_path(platform), provider="openai", tts_config={},
            command_provider_config=None, want_opus=tts_tool.wants_opus_voice(platform), instructions=None,
        ))
        assert result.get("success"), result
        return result["file_path"]

    def formats():
        return [fmt for fmt, _key in calls]

    with patch.object(httpx.HTTPTransport, "handle_request", side_effect=respond), \
         patch.object(speech, "_resolve_openai_audio_client_config", return_value=("test", "https://mock.invalid/v1", False)), \
         patch("time.sleep"):
        assert _probe(synthesize("telegram")) == "opus,48000" and formats() == ["opus"]
        for platform in ("telegram", "matrix", "whatsapp", "signal"):
            ogg_path = synthesize(platform, rate_error)
            assert formats() == ["opus", "mp3"] and calls[0][1] != calls[1][1]
            assert _probe(ogg_path) == "opus,48000"

        with patch("gateway.platform_registry.registered_trait", return_value=True):
            synthesize("custom", (500, {"detail": "Unsupported sample rate: 22050 Hz"}))
            assert formats() == ["opus", "mp3"]

        for platform in (
            "bluebubbles", "buzz", "discord", "line", "mattermost", "photon",
            "relay", "simplex", "slack", "teams", "whatsapp_cloud", "google_chat",
        ):
            mp3_path = synthesize(platform)
            assert formats() == ["mp3"] and _probe(mp3_path) == "mp3,22050", (platform, calls)

        with patch.dict("os.environ", {"HERMES_SESSION_PLATFORM": "signal"}), \
             patch.object(tts_tool, "_load_tts_config", return_value={"provider": "openai"}):
            speech_result = json.loads(tts_tool.text_to_speech_tool("test"))
        assert speech_result.get("success"), speech_result
        from gateway.platforms.base import BasePlatformAdapter
        media, _ = BasePlatformAdapter.extract_media(speech_result["media_tag"])
        assert media == [(speech_result["file_path"], True)], media

        for rejection in (
            (500, "Opus encoding failed"),
            (500, "Sample rate 44100 Hz is not supported"),
            (400, {"error": {"code": "unsupported_response_format", "message": "Invalid format"}}),
            (422, {"errors": {"response_format": ["Unsupported value"]}}),
            (422, {"errors": [{"loc": ["body", "response_format"], "msg": "unsupported"}]}),
            (400, {"error": {"message": "Unsupported response_format"}}),
            (422, {"detail": [{"loc": ["body", "response_format"], "msg": "unsupported"}]}),
        ):
            synthesize("telegram", rejection)
            assert formats() == ["opus", "mp3"]

        transient = (500, {"error": {"message": "Worker offline for model opus-reader"}})
        synthesize("telegram", transient, transient)
        assert formats() == ["opus"] * 3
        synthesize("telegram", rate_error, rate_error)
        assert formats() == ["opus", "mp3", "mp3"]
        synthesize("slack", rate_error)
        assert formats() == ["mp3", "mp3"]

        for status, body in (
            (422, {"detail": "Invalid voice OpusReader"}),
            (400, {"message": "Invalid voice", "input": {"response_format": "opus"}}),
            (500, {"message": "timeout", "input": "Unsupported sample rate: 22050 Hz"}),
        ):
            calls.clear()
            errors = ((status, body),) * 3
            with pytest.raises(openai.APIStatusError) as exc_info:
                speech._generate_openai_tts("test", ogg_path, {})
            assert exc_info.value.status_code == status
            assert formats() == ["opus"] * (3 if status == 500 else 1)

        with patch("gateway.platforms.base.transcode_to_ogg_opus", return_value=None):
            renamed = synthesize("telegram", rate_error)
            assert Path(renamed).suffix == ".mp3" and _probe(renamed) == "mp3,22050"
