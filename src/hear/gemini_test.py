from __future__ import annotations

import asyncio
import base64
import os
import subprocess
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx
import pytest
import structlog.testing
from fastapi import HTTPException

from hear.db import HearDB
from hear.gemini import GeminiClient, encode_tts_audio, pcm_to_wav_bytes, prune_old_audio_files
from hear.logging_utils import EventLogger, bind_event_context, set_event_session_id
from hear.models.config import AppConfig, GeminiConfig, LensConfig
from hear.models.events import BackendEventType
from hear.models.gemini import (
    GeminiContent,
    GeminiPart,
    GeminiTextResult,
    GeminiUsage,
    GroundingSource,
)
from hear.session import WalkSession
from hear.testing import FakeGeminiClient, make_geo


def test_prune_old_audio_files(tmp_path: Path) -> None:
    for i in range(5):
        ext = ".ogg" if i % 2 else ".wav"
        f = tmp_path / f"clip_{i}{ext}"
        f.write_bytes(b"OggS" if ext == ".ogg" else pcm_to_wav_bytes(b"\x00\x00" * 100))
        mtime = 1000.0 + i
        os.utime(f, (mtime, mtime))

    prune_old_audio_files(tmp_path, max_files=3)
    remaining = sorted(p.name for p in tmp_path.iterdir())
    assert remaining == ["clip_2.wav", "clip_3.ogg", "clip_4.wav"]


def test_encode_tts_audio_ffmpeg_and_fallback(tmp_path: Path) -> None:
    pcm = b"\x01\x02" * 50

    with (
        structlog.testing.capture_logs() as cap,
        patch("hear.gemini.shutil.which", return_value=None),
    ):
        wav_bytes, ext = encode_tts_audio(pcm, sample_rate=24000)
    assert ext == ".wav"
    assert wav_bytes.startswith(b"RIFF")
    assert any(
        entry.get("event") == "tts_audio_encoder_selected"
        and entry.get("route") == "wav_fallback"
        and entry.get("is_wav") is False
        for entry in cap
    )

    fake_proc = subprocess.CompletedProcess(args=["ffmpeg"], returncode=0, stdout=b"OggS\x00fake")
    with (
        structlog.testing.capture_logs() as cap,
        patch("hear.gemini.shutil.which", return_value="/usr/bin/ffmpeg"),
        patch("hear.gemini.subprocess.run", return_value=fake_proc) as mock_run,
    ):
        ogg_bytes, ext = encode_tts_audio(pcm, sample_rate=24000)
    assert ext == ".ogg"
    assert ogg_bytes == b"OggS\x00fake"
    cmd = mock_run.call_args.args[0]
    assert "libopus" in cmd
    assert "-f" in cmd
    assert "s16le" in cmd
    assert any(
        entry.get("event") == "tts_audio_encoded"
        and entry.get("route") == "ffmpeg_ogg"
        and isinstance(entry.get("encode_ms"), int)
        for entry in cap
    )

    # Existing RIFF input uses -f wav when ffmpeg is available, and falls back on error
    with (
        structlog.testing.capture_logs() as cap,
        patch("hear.gemini.shutil.which", return_value="/usr/bin/ffmpeg"),
        patch(
            "hear.gemini.subprocess.run",
            side_effect=subprocess.CalledProcessError(1, "ffmpeg", stderr=b"encode err"),
        ) as mock_err_run,
    ):
        fallback_bytes, ext = encode_tts_audio(wav_bytes, sample_rate=24000)
    assert ext == ".wav"
    assert fallback_bytes == wav_bytes
    err_cmd = mock_err_run.call_args.args[0]
    assert "-f" in err_cmd
    assert "wav" in err_cmd
    assert any(
        entry.get("event") == "tts_audio_encoded"
        and entry.get("is_wav") is True
        and str(entry.get("route", "")).startswith("wav_passthrough(")
        for entry in cap
    )

    # End-to-end generate_tts writes .ogg, returns /api/audio/*.ogg, and emits GEMINI_TTS_COMPLETED
    b64_pcm = base64.b64encode(pcm).decode("ascii")
    mock_http = AsyncMock(spec=httpx.AsyncClient)
    mock_http.post.return_value = httpx.Response(
        200,
        json={
            "candidates": [
                {
                    "content": {
                        "parts": [
                            {"inlineData": {"data": b64_pcm, "mimeType": "audio/pcm;rate=24000"}}
                        ]
                    }
                }
            ]
        },
    )
    ev_logger = EventLogger(store=None)
    emitted: list[tuple[str, dict[str, object]]] = []
    orig_emit = ev_logger._emit

    def _capture_emit(event_type, **kwargs):
        emitted.append((str(event_type), dict(kwargs["payload"])))
        return orig_emit(event_type, **kwargs)

    gemini = GeminiClient(
        audio_dir=tmp_path,
        api_key="fake-key",
        event_logger=ev_logger,
        http_client=mock_http,
    )
    with (
        patch.object(ev_logger, "_emit", side_effect=_capture_emit),
        patch("hear.gemini.shutil.which", return_value="/usr/bin/ffmpeg"),
        patch("hear.gemini.subprocess.run", return_value=fake_proc),
    ):
        audio_url = asyncio.run(
            gemini.generate_tts("Hello world", style_prompt="Neutral London accent")
        )
    assert audio_url is not None
    tts_payload = mock_http.post.call_args.kwargs["json"]
    assert tts_payload["contents"][0]["parts"][0]["speechMetadata"] == {
        "style": "Neutral London accent"
    }
    assert tts_payload["generationConfig"]["speechConfig"]["languageCode"] == "en-GB"
    assert audio_url.endswith(".ogg")
    saved = list(tmp_path.glob("*.ogg"))
    assert len(saved) == 1
    assert saved[0].read_bytes() == b"OggS\x00fake"
    assert len(emitted) == 1
    ev_name, ev_payload = emitted[0]
    assert ev_name == BackendEventType.GEMINI_TTS_COMPLETED
    assert ev_payload["language_code"] == "en-GB"
    assert ev_payload["route"] == "ffmpeg_ogg"
    assert ev_payload["format"] == "ogg"
    assert ev_payload["is_wav_input"] is False
    assert ev_payload["raw_bytes"] == len(pcm)
    assert ev_payload["encoded_bytes"] == len(b"OggS\x00fake")
    assert isinstance(ev_payload["encode_latency_ms"], int)
    assert isinstance(ev_payload["tts_api_latency_ms"], int)

    # Blank language_code omits languageCode from speechConfig for auto-detection
    with (
        patch("hear.gemini.shutil.which", return_value="/usr/bin/ffmpeg"),
        patch("hear.gemini.subprocess.run", return_value=fake_proc),
    ):
        asyncio.run(gemini.generate_tts("Bonjour", language_code=""))
    no_lang_payload = mock_http.post.call_args.kwargs["json"]
    assert "languageCode" not in no_lang_payload["generationConfig"]["speechConfig"]


def test_empty_gemini_response_raises_502(tmp_path: Path) -> None:
    fake_resp = httpx.Response(
        200,
        json={"candidates": [{"finishReason": "SAFETY", "content": {"parts": []}}]},
    )
    mock_http = AsyncMock(spec=httpx.AsyncClient)
    mock_http.post.return_value = fake_resp

    gemini = GeminiClient(audio_dir=tmp_path, api_key="fake-key", http_client=mock_http)
    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(
            gemini.generate_text(
                contents=[GeminiContent(role="user", parts=[GeminiPart(text="Hello")])],
                system_prompt="System",
                model="gemini-helium",
            )
        )
    assert exc_info.value.status_code == 502
    assert "SAFETY" in str(exc_info.value.detail)


def test_thought_only_gemini_response_raises_502_and_excludes_thoughts(tmp_path: Path) -> None:
    thought_only_resp = httpx.Response(
        200,
        json={
            "candidates": [
                {
                    "finishReason": "MAX_TOKENS",
                    "content": {
                        "parts": [
                            {"text": "Internal chain-of-thought reasoning...", "thought": True}
                        ]
                    },
                }
            ]
        },
    )
    mixed_resp = httpx.Response(
        200,
        json={
            "candidates": [
                {
                    "finishReason": "STOP",
                    "content": {
                        "parts": [
                            {"text": "Secret reasoning...", "thought": True},
                            {"text": "Visible historical narration."},
                        ]
                    },
                }
            ]
        },
    )
    mock_http = AsyncMock(spec=httpx.AsyncClient)
    mock_http.post.side_effect = [thought_only_resp, mixed_resp]

    gemini = GeminiClient(audio_dir=tmp_path, api_key="fake-key", http_client=mock_http)
    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(
            gemini.generate_text(
                contents=[GeminiContent(role="user", parts=[GeminiPart(text="Hello")])],
                system_prompt="System",
                model="gemini-helium",
                thinking_level="medium",
            )
        )
    assert exc_info.value.status_code == 502
    assert "MAX_TOKENS" in str(exc_info.value.detail)

    result = asyncio.run(
        gemini.generate_text(
            contents=[GeminiContent(role="user", parts=[GeminiPart(text="Hello")])],
            system_prompt="System",
            model="gemini-helium",
            thinking_level="medium",
        )
    )
    assert result.text == "Visible historical narration."


def test_tts_malformed_response_degrades_to_none(tmp_path: Path) -> None:
    bad_json_resp = httpx.Response(200, content=b"not-json")
    bad_b64_resp = httpx.Response(
        200,
        json={
            "candidates": [{"content": {"parts": [{"inlineData": {"data": "!!!not-base64!!!"}}]}}]
        },
    )
    mock_http = AsyncMock(spec=httpx.AsyncClient)
    mock_http.post.side_effect = [bad_json_resp, bad_b64_resp]

    gemini = GeminiClient(audio_dir=tmp_path, api_key="fake-key", http_client=mock_http)
    assert asyncio.run(gemini.generate_tts("Hello")) is None
    assert asyncio.run(gemini.generate_tts("Hello")) is None


def test_gemini_generate_text_payload_thinking(tmp_path: Path) -> None:
    ok_resp = httpx.Response(
        200,
        json={"candidates": [{"content": {"parts": [{"text": "Historical note."}]}}]},
    )
    mock_http = AsyncMock(spec=httpx.AsyncClient)
    mock_http.post.return_value = ok_resp

    gemini = GeminiClient(audio_dir=tmp_path, api_key="fake-key", http_client=mock_http)
    asyncio.run(
        gemini.generate_text(
            contents=[GeminiContent(role="user", parts=[GeminiPart(text="Hello")])],
            system_prompt="System",
            model="gemini-helium",
            thinking_level="medium",
        )
    )
    payload_g4 = mock_http.post.call_args.kwargs["json"]
    assert payload_g4["generationConfig"] == {"thinkingConfig": {"thinkingLevel": "medium"}}
    assert "temperature" not in payload_g4["generationConfig"]


def test_gemini_usage_metadata_parsed_and_logged_on_completion_events(
    tmp_path: Path, db_store: HearDB
) -> None:
    resp_with_usage = httpx.Response(
        200,
        json={
            "candidates": [{"content": {"parts": [{"text": "Historical note."}]}}],
            "usageMetadata": {
                "promptTokenCount": 4200,
                "candidatesTokenCount": 310,
                "thoughtsTokenCount": 680,
                "cachedContentTokenCount": 3900,
                "toolUsePromptTokenCount": 950,
                "totalTokenCount": 6140,
            },
        },
    )
    resp_without_usage = httpx.Response(
        200,
        json={"candidates": [{"content": {"parts": [{"text": "No usage."}]}}]},
    )
    mock_http = AsyncMock(spec=httpx.AsyncClient)
    mock_http.post.side_effect = [resp_with_usage, resp_without_usage]

    gemini = GeminiClient(audio_dir=tmp_path, api_key="fake-key", http_client=mock_http)
    res1 = asyncio.run(
        gemini.generate_text(
            contents=[GeminiContent(role="user", parts=[GeminiPart(text="Hello")])],
            system_prompt="System",
            model="gemini-helium",
            thinking_level="medium",
        )
    )
    assert res1.usage == GeminiUsage(
        prompt_tokens=4200,
        output_tokens=310,
        thought_tokens=680,
        cached_tokens=3900,
        tool_use_prompt_tokens=950,
        total_tokens=6140,
    )

    res2 = asyncio.run(
        gemini.generate_text(
            contents=[GeminiContent(role="user", parts=[GeminiPart(text="Hello")])],
            system_prompt="System",
            model="gemini-helium",
        )
    )
    assert res2.usage is None

    fake_gemini = FakeGeminiClient(
        [
            GeminiTextResult(
                text="Narration text.",
                search_queries=["q1"],
                sources=[GroundingSource(title="BHO", uri="https://example.com")],
                usage=GeminiUsage(
                    prompt_tokens=1200,
                    output_tokens=250,
                    thought_tokens=500,
                    cached_tokens=0,
                    total_tokens=1950,
                ),
            ),
            GeminiTextResult(
                text="Chat reply.",
                search_queries=["q2", "q3"],
                sources=[],
                usage=GeminiUsage(
                    prompt_tokens=5000,
                    output_tokens=180,
                    thought_tokens=320,
                    cached_tokens=4100,
                    total_tokens=5500,
                ),
            ),
        ]
    )
    sess = WalkSession(owner_id="profile:elmo", store=db_store, gemini=fake_gemini)
    sess.reset()
    cfg = AppConfig(
        gemini=GeminiConfig(
            model="gemini-helium",
            thinking_level="medium",
        ),
        lenses=[LensConfig(id="econ", name="Econ", enabled=True, prompt="Econ")],
    )
    geo = make_geo(
        lat=51.5531,
        lon=-0.1977,
        short_label="Achilles Road, West Hampstead",
        full_address="Achilles Road, London",
        road="Achilles Road",
        neighborhood="West Hampstead",
    )
    asyncio.run(sess.execute_narration_turn(cfg, 51.5531, -0.1977, None, geo))
    asyncio.run(
        sess.execute_chat_turn(
            cfg, "Who financed it?", 51.5531, -0.1977, "Achilles Road, West Hampstead"
        )
    )

    events = {
        e["event_type"]: e["payload"]
        for e in db_store.get_recent_events(profile_id="elmo", session_id=sess.session_id)
    }
    nar = events[BackendEventType.NARRATION_COMPLETED]
    assert nar["thinking_level"] == "medium"
    assert nar["prompt_tokens"] == 1200
    assert nar["output_tokens"] == 250
    assert nar["thought_tokens"] == 500
    assert nar["cached_tokens"] == 0
    assert nar["total_tokens"] == 1950
    assert "tool_use_prompt_tokens" not in nar

    chat = events[BackendEventType.CHAT_COMPLETED]
    assert chat["thinking_level"] == "medium"
    assert chat["prompt_tokens"] == 5000
    assert chat["cached_tokens"] == 4100
    assert chat["thought_tokens"] == 320
    assert chat["search_query_count"] == 2


def test_event_logger_contextvar_correlation_and_malformed_text_json(
    tmp_path: Path, db_store: HearDB
) -> None:
    ev_logger = EventLogger(store=db_store)
    mock_http = AsyncMock(spec=httpx.AsyncClient)
    mock_http.post.return_value = httpx.Response(200, content=b"not-json")
    gemini = GeminiClient(
        audio_dir=tmp_path,
        api_key="fake-key",
        http_client=mock_http,
        event_logger=ev_logger,
    )
    with bind_event_context(owner_id="profile:elmo", profile_id="elmo", device_id="dev1"):
        set_event_session_id("sess_ctx_1")
        with pytest.raises(HTTPException) as exc_info:
            asyncio.run(
                gemini.generate_text(
                    contents=[GeminiContent(role="user", parts=[GeminiPart(text="Hi")])],
                    system_prompt="System",
                    model="gemini-helium",
                )
            )
        assert exc_info.value.status_code == 502

    events = db_store.get_recent_events(profile_id="elmo", session_id="sess_ctx_1")
    assert len(events) == 1
    assert events[0]["event_type"] == BackendEventType.GEMINI_TEXT_ERROR
    assert events[0]["device_id"] == "dev1"


def test_gemini_generation_debug_progress_logs(tmp_path: Path) -> None:
    pcm = b"\x01\x02" * 20
    b64_pcm = base64.b64encode(pcm).decode("ascii")
    text_resp = httpx.Response(
        200,
        json={
            "candidates": [
                {
                    "content": {"parts": [{"text": "Kilburn Grange Park history."}]},
                    "groundingMetadata": {"webSearchQueries": ["Kilburn Grange"]},
                }
            ],
            "usageMetadata": {
                "promptTokenCount": 100,
                "candidatesTokenCount": 25,
                "thoughtsTokenCount": 40,
            },
        },
    )
    tts_resp = httpx.Response(
        200,
        json={
            "candidates": [
                {
                    "content": {
                        "parts": [
                            {"inlineData": {"data": b64_pcm, "mimeType": "audio/pcm;rate=24000"}}
                        ]
                    }
                }
            ]
        },
    )
    mock_http = AsyncMock(spec=httpx.AsyncClient)
    mock_http.post.side_effect = [text_resp, tts_resp]
    gemini = GeminiClient(audio_dir=tmp_path, api_key="fake-key", http_client=mock_http)

    with (
        structlog.testing.capture_logs() as cap,
        patch("hear.gemini.shutil.which", return_value=None),
    ):
        result = asyncio.run(
            gemini.generate_text(
                contents=[GeminiContent(role="user", parts=[GeminiPart(text="Tell me")])],
                system_prompt="System",
                model="gemini-helium",
                thinking_level="medium",
            )
        )
        audio_url = asyncio.run(gemini.generate_tts(result.text))

    assert audio_url is not None
    assert any(
        entry.get("event") == "gemini_text_started"
        and entry.get("model") == "gemini-helium"
        and entry.get("thinking") == "medium"
        for entry in cap
    )
    assert any(
        entry.get("event") == "gemini_text_received"
        and entry.get("model") == "gemini-helium"
        and entry.get("thought_tokens") == 40
        and entry.get("queries") == 1
        for entry in cap
    )
    assert any(
        entry.get("event") == "gemini_tts_started"
        and entry.get("model") == "gemini-3.8-flash-lite-tts"
        for entry in cap
    )
    assert any(
        entry.get("event") == "gemini_tts_received"
        and entry.get("model") == "gemini-3.8-flash-lite-tts"
        and isinstance(entry.get("latency_ms"), int)
        for entry in cap
    )
