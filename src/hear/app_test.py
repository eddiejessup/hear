from __future__ import annotations

import asyncio
import json
import re
import time
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch
from urllib.parse import quote

import pytest
from fastapi.testclient import TestClient
from starlette.types import Message

from hear.app import build_container, create_app
from hear.auth import EnvReader
from hear.gemini import pcm_to_wav_bytes
from hear.geo import GeoSearchUnavailableError
from hear.models.config import AppConfig
from hear.models.events import BackendEventType, EventLevel, EventSource
from hear.models.gemini import GeminiTextResult
from hear.models.geo import PlaceSearchResult
from hear.models.session import AssistantMessage
from hear.paths import AppPaths
from hear.testing import make_geo, make_test_app


def test_api_coordinate_validation_and_duplicate_narrate(tmp_path: Path) -> None:
    test_app = make_test_app(tmp_path)
    with TestClient(test_app) as client:
        # Unauthorized without token
        r_unauth = client.get("/api/state")
        assert r_unauth.status_code == 401

        headers = {"x-hear-token": "test-token", "x-hear-client-id": "testclient"}
        # Out-of-bounds latitude rejected by Pydantic
        r_bad_coords = client.post(
            "/api/ping",
            json={"lat": 95.0, "lon": 0.0},
            headers=headers,
        )
        assert r_bad_coords.status_code == 422

        # Duplicate /api/narrate or /api/chat while is_generating is True -> 409 Conflict
        container = test_app.state.container
        sess = container.session_manager.get("anon:testclient")
        sess.is_generating = True
        try:
            r_conflict = client.post(
                "/api/narrate",
                json={"lat": 51.5142, "lon": -0.0885},
                headers=headers,
            )
            assert r_conflict.status_code == 409

            r_chat_conflict = client.post(
                "/api/chat",
                json={"message": "Tell me more", "lat": 51.5142, "lon": -0.0885},
                headers=headers,
            )
            assert r_chat_conflict.status_code == 409
        finally:
            sess.is_generating = False

        # Authenticated 4xx errors persisted to SQLite; unauthenticated 401 probes skipped
        events = container.db.get_recent_events(limit=20)
        error_statuses = [
            ev["payload"].get("status_code")
            for ev in events
            if ev["event_type"] == BackendEventType.HTTP_ERROR
        ]
        assert 401 not in error_statuses
        assert 409 in error_statuses
        assert 422 in error_statuses


def test_ping_endpoint_accepts_negative_gps_sentinels(tmp_path: Path) -> None:
    container = build_container(
        data_dir=tmp_path,
        config_path=tmp_path / "config.yaml",
        env=EnvReader(environ={}),
        allow_unauthenticated=True,
    )
    with patch.object(container.geo, "reverse_geocode", AsyncMock(return_value=make_geo())):
        test_app = create_app(container=container, configure_logs=False)
        with TestClient(test_app) as client:
            resp = client.post(
                "/api/ping",
                json={
                    "lat": 51.5142,
                    "lon": -0.0885,
                    "accuracy": -1,
                    "heading": -1,
                    "speed": -1,
                    "auto_trigger_enabled": True,
                },
            )
            assert resp.status_code == 200
            loc = resp.json()["location"]
            assert loc["accuracy"] is None
            assert loc["heading"] is None
            assert loc["speed"] is None
            assert resp.json()["trigger_status"]["auto_trigger_enabled"] is True
            assert resp.json()["trigger_status"]["should_trigger"] is True


def test_cookie_auth_and_profile_unquote_url_encoded_values(tmp_path: Path) -> None:
    special_token = "abc+def/123=45@secret:token"
    test_app = make_test_app(tmp_path / "special", auth_token=special_token)
    audio_file = test_app.state.container.paths.audio_dir / "clip.wav"
    audio_file.write_bytes(pcm_to_wav_bytes(b"\x00\x00" * 10))
    ogg_file = test_app.state.container.paths.audio_dir / "clip.ogg"
    ogg_file.write_bytes(b"OggS\x00test")

    with TestClient(test_app) as client:
        client.cookies.set("hear_token", quote(special_token, safe=""))
        client.cookies.set("hear_client_id", quote("elmo/phone", safe=""))

        state_resp = client.get("/api/state")
        assert state_resp.status_code == 200
        assert "anon:elmophone" in test_app.state.container.session_manager._sessions

        audio_resp = client.get("/api/audio/clip.wav")
        assert audio_resp.status_code == 200
        assert audio_resp.headers["content-type"].startswith("audio/wav")

        ogg_resp = client.get("/api/audio/clip.ogg")
        assert ogg_resp.status_code == 200
        assert ogg_resp.headers["content-type"].startswith("audio/ogg")

    # Raw header containing literal %2B is NOT unquoted
    literal_percent_token = "tok%2Ben"
    raw_app = make_test_app(tmp_path / "literal", auth_token=literal_percent_token)
    with TestClient(raw_app) as client:
        ok_resp = client.get(
            "/api/state",
            headers={"x-hear-token": literal_percent_token},
        )
        assert ok_resp.status_code == 200


def test_profiles_per_profile_config_and_cross_device_sharing(tmp_path: Path) -> None:
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text("system_prompt: Server Default Prompt\n", encoding="utf-8")
    test_app = make_test_app(
        tmp_path,
        config_path=cfg_path,
        auth_token=None,
        allow_unauthenticated=True,
    )
    with TestClient(test_app) as client:
        # Anonymous device sees read-only server default and cannot PUT/DELETE /api/config
        anon_headers = {"x-hear-client-id": "device_a"}
        s_anon = client.get("/api/state", headers=anon_headers)
        assert s_anon.status_code == 200
        body = s_anon.json()
        assert body["active_profile"] is None
        assert body["config_editable"] is False
        assert body["config"]["system_prompt"] == "Server Default Prompt"

        r_forbidden_put = client.put(
            "/api/config",
            headers=anon_headers,
            json=AppConfig(system_prompt="Hack default").model_dump(),
        )
        assert r_forbidden_put.status_code == 403
        assert client.delete("/api/config", headers=anon_headers).status_code == 403
        assert "Server Default Prompt" in cfg_path.read_text(encoding="utf-8")

        # Unknown profile header gracefully falls back to anonymous on /api/state,
        # but returns 404 on PUT/DELETE /api/config
        stale_headers = {"x-hear-client-id": "device_a", "x-hear-profile": "nonexistent"}
        s_stale = client.get("/api/state", headers=stale_headers)
        assert s_stale.status_code == 200
        assert s_stale.json()["active_profile"] is None
        assert s_stale.json()["owner_id"] == "anon:device_a"
        assert (
            client.put(
                "/api/config",
                headers=stale_headers,
                json=AppConfig(system_prompt="Stale").model_dump(),
            ).status_code
            == 404
        )
        assert client.delete("/api/config", headers=stale_headers).status_code == 404

        # Overlong profile_id (>48 chars) rejected with 422
        assert client.post("/api/profiles", json={"profile_id": "a" * 49}).status_code == 422

        # Create profile (case-normalized) and verify listing + duplicate rejection
        c_resp = client.post("/api/profiles", json={"profile_id": "Elmo_Walk"})
        assert c_resp.status_code == 201
        assert c_resp.json()["profile_id"] == "elmo_walk"
        assert c_resp.json()["has_custom_config"] is False
        assert client.post("/api/profiles", json={"profile_id": "elmo_walk"}).status_code == 409

        # Two different devices selecting the same profile share one session & custom config
        phone_headers = {"x-hear-client-id": "pixel9", "x-hear-profile": "Elmo_Walk"}
        laptop_headers = {"x-hear-client-id": "macbook", "x-hear-profile": "elmo_walk"}

        phone_state = client.get(
            "/api/state?auto_trigger_enabled=true", headers=phone_headers
        ).json()
        laptop_state = client.get("/api/state", headers=laptop_headers).json()
        assert phone_state["active_profile"] == "elmo_walk"
        assert phone_state["session_id"] == laptop_state["session_id"]
        assert phone_state["config_editable"] is True
        assert phone_state["has_custom_config"] is False
        assert phone_state["trigger_status"]["auto_trigger_enabled"] is True
        assert laptop_state["trigger_status"]["auto_trigger_enabled"] is False

        # Save custom config on laptop -> visible on phone, server default YAML untouched
        put_resp = client.put(
            "/api/config",
            headers=laptop_headers,
            json=AppConfig(system_prompt="Elmo Architecture Prompt").model_dump(),
        )
        assert put_resp.status_code == 200
        assert put_resp.json()["has_custom_config"] is True
        assert put_resp.json()["trigger_status"]["auto_trigger_enabled"] is False
        assert "Server Default Prompt" in cfg_path.read_text(encoding="utf-8")

        phone_cfg = client.get("/api/config", headers=phone_headers).json()
        assert phone_cfg["config"]["system_prompt"] == "Elmo Architecture Prompt"
        assert phone_cfg["is_editable"] is True
        assert phone_cfg["has_custom_config"] is True

        # Anonymous guest still gets server default
        guest_cfg = client.get("/api/config", headers=anon_headers).json()
        assert guest_cfg["config"]["system_prompt"] == "Server Default Prompt"
        assert guest_cfg["is_editable"] is False

        # Reset profile config on phone -> preserves phone's cached auto_trigger_enabled=True
        reset_resp = client.delete("/api/config", headers=phone_headers)
        assert reset_resp.status_code == 200
        assert reset_resp.json()["has_custom_config"] is False
        assert reset_resp.json()["config"]["system_prompt"] == "Server Default Prompt"
        assert reset_resp.json()["trigger_status"]["auto_trigger_enabled"] is True

        # Resetting walk session also preserves phone's cached auto_trigger_enabled=True
        new_walk_resp = client.post("/api/session/reset", headers=phone_headers)
        assert new_walk_resp.status_code == 200
        assert new_walk_resp.json()["trigger_status"]["auto_trigger_enabled"] is True


def test_create_app_isolated_env_ignores_host_auth_token(tmp_path: Path) -> None:
    cfg_path = tmp_path.resolve() / "isolated_config.yaml"
    with patch.dict("os.environ", {"HEAR_AUTH_TOKEN": "host-secret"}):
        test_app = make_test_app(
            tmp_path.resolve(),
            config_path=cfg_path,
            auth_token=None,
            allow_unauthenticated=True,
        )
        with TestClient(test_app) as client:
            state_resp = client.get("/api/state")
            assert state_resp.status_code == 200
            assert not state_resp.json()["has_api_key"]


def test_http_events_preserve_session_and_identity_across_middleware(tmp_path: Path) -> None:
    container = build_container(
        data_dir=tmp_path,
        config_path=tmp_path / "config.yaml",
        env=EnvReader(environ={}),
        allow_unauthenticated=True,
    )
    test_app = create_app(container=container, configure_logs=False)
    logged_requests: list[tuple[str, str | None, str | None, str | None]] = []
    orig_emit = container.events._emit

    def _capture_emit(
        event_type: BackendEventType | str,
        *,
        level: EventLevel,
        session_id: str | None,
        owner_id: str | None,
        profile_id: str | None,
        device_id: str | None,
        payload: dict[str, Any],
    ) -> tuple[str | None, str | None, str | None, str | None]:
        resolved = orig_emit(
            event_type,
            level=level,
            session_id=session_id,
            owner_id=owner_id,
            profile_id=profile_id,
            device_id=device_id,
            payload=payload,
        )
        if event_type == BackendEventType.HTTP_REQUEST:
            logged_requests.append(
                (str(payload.get("path", "")), resolved[0], resolved[2], resolved[3])
            )
        return resolved

    with (
        patch.object(container.events, "_emit", side_effect=_capture_emit),
        TestClient(test_app, raise_server_exceptions=False) as client,
    ):
        assert client.post("/api/profiles", json={"profile_id": "elmo"}).status_code == 201
        headers = {"x-hear-client-id": "pixel9", "x-hear-profile": "elmo"}
        state_resp = client.get("/api/state", headers=headers)
        assert state_resp.status_code == 200
        first_sid = state_resp.json()["session_id"]

        # HTTP_REQUEST for /api/state carries session_id, profile_id & device_id via ContextVar
        assert ("/api/state", first_sid, "elmo", "pixel9") in logged_requests

        # HTTP_ERROR for /api/narrate (400: no coords yet) persists with session_id
        err_resp = client.post("/api/narrate", json={}, headers=headers)
        assert err_resp.status_code == 400

        # HTTP_UNHANDLED_ERROR persists with session_id
        with patch.object(
            container.geo,
            "reverse_geocode",
            AsyncMock(side_effect=RuntimeError("boom")),
        ):
            crash_resp = client.post(
                "/api/ping",
                json={"lat": 51.5142, "lon": -0.0885},
                headers=headers,
            )
            assert crash_resp.status_code == 500

        # /api/session/reset updates ContextVar session_id for SESSION_RESET & HTTP_REQUEST
        reset_resp = client.post("/api/session/reset", headers=headers)
        assert reset_resp.status_code == 200
        new_sid = reset_resp.json()["session_id"]
        assert new_sid != first_sid
        assert ("/api/session/reset", new_sid, "elmo", "pixel9") in logged_requests

        events = container.db.get_recent_events(profile_id="elmo", limit=20)
        http_errors = [ev for ev in events if ev["event_type"] == BackendEventType.HTTP_ERROR]
        assert len(http_errors) == 1
        assert http_errors[0]["session_id"] == first_sid
        assert http_errors[0]["device_id"] == "pixel9"

        unhandled = [
            ev for ev in events if ev["event_type"] == BackendEventType.HTTP_UNHANDLED_ERROR
        ]
        assert len(unhandled) == 1
        assert unhandled[0]["session_id"] == first_sid

        resets = [ev for ev in events if ev["event_type"] == BackendEventType.SESSION_RESET]
        assert len(resets) == 1
        assert resets[0]["session_id"] == new_sid


def test_client_events_endpoint_and_pruning(tmp_path: Path) -> None:
    test_app = make_test_app(tmp_path)
    with TestClient(test_app) as client:
        auth = {"x-hear-token": "test-token"}
        assert (
            client.post("/api/profiles", headers=auth, json={"profile_id": "elmo"}).status_code
            == 201
        )
        resp = client.post(
            "/api/events",
            headers={**auth, "x-hear-client-id": "phone1", "x-hear-profile": "elmo"},
            json={
                "events": [
                    {
                        "level": EventLevel.WARN,
                        "event_type": "gps_gap",
                        "payload": {"gap_seconds": 42},
                    },
                    {
                        "level": EventLevel.INFO,
                        "event_type": "visibility_change",
                        "payload": {"state": "hidden"},
                    },
                ]
            },
        )
        assert resp.status_code == 200
        assert resp.json()["accepted"] == 2

        store = test_app.state.container.db
        events = store.get_recent_events(profile_id="elmo", device_id="phone1", limit=10)
        assert len(events) == 2
        assert events[0]["source"] == EventSource.FRONTEND

        # Insert an expired event and verify pruning removes only the old row
        store.record_event(
            source=EventSource.BACKEND,
            level=EventLevel.INFO,
            event_type="stale_event",
            ts=time.time() - 40 * 86400.0,
        )
        pruned = store.prune_old_events(max_age_days=30)
        assert pruned == 1
        assert len(store.get_recent_events(profile_id="elmo", device_id="phone1", limit=10)) == 2


def test_lifespan_shutdown_closes_db_even_if_geo_close_raises(tmp_path: Path) -> None:
    container = build_container(
        data_dir=tmp_path,
        config_path=tmp_path / "config.yaml",
        env=EnvReader(environ={}),
        allow_unauthenticated=True,
    )
    geo_close = AsyncMock(side_effect=RuntimeError("geo shutdown boom"))
    gemini_close = AsyncMock()
    with (
        patch.object(container.geo, "close", geo_close),
        patch.object(container.gemini, "close", gemini_close),
    ):
        test_app = create_app(container=container, configure_logs=False)
        with TestClient(test_app) as client:
            assert client.get("/api/config").status_code == 200
            assert container.db._conn is not None
        geo_close.assert_awaited_once()
        gemini_close.assert_awaited_once()
        assert container.db._conn is None


def test_static_frontend_modules_served(tmp_path: Path) -> None:
    test_app = make_test_app(tmp_path)
    with TestClient(test_app) as client:
        index_resp = client.get("/")
        assert index_resp.status_code == 200
        assert "/static/app.css" in index_resp.text
        assert "/static/app.js" in index_resp.text

        for asset in (
            "/static/app.css",
            "/static/state.js",
            "/static/api.js",
            "/static/telemetry.js",
            "/static/audio.js",
            "/static/drawers.js",
            "/static/app.js",
        ):
            resp = client.get(asset)
            assert resp.status_code == 200, f"Failed to serve {asset}"


def test_static_frontend_dom_ids_and_imports_integrity() -> None:
    static_dir = AppPaths.from_env().static_dir
    html = (static_dir / "index.html").read_text(encoding="utf-8")
    html_ids = set(re.findall(r'\bid="([^"]+)"', html))

    exports_by_file: dict[Path, set[str]] = {}
    for js_file in sorted(static_dir.glob("*.js")):
        src = js_file.read_text(encoding="utf-8")
        exported = set(
            re.findall(
                r"\bexport\s+(?:async\s+)?(?:function|const|let|var|class)\s+([A-Za-z_$][\w$]*)",
                src,
            )
        )
        for block in re.findall(r"\bexport\s*\{([^}]+)\}", src):
            for item in block.split(","):
                cleaned = item.strip()
                if not cleaned:
                    continue
                parts = re.split(r"\s+as\s+", cleaned)
                exported.add(parts[-1].strip())
        exports_by_file[js_file.resolve()] = exported

    for js_file in sorted(static_dir.glob("*.js")):
        src = js_file.read_text(encoding="utf-8")
        for rel_import in re.findall(r'from\s+["\'](\.[^"\']+)["\']', src):
            target = (js_file.parent / rel_import).resolve()
            assert target.is_file(), f"Broken relative JS import '{rel_import}' in {js_file.name}"
        for names_block, rel_import in re.findall(
            r'import\s*\{([^}]+)\}\s*from\s*["\'](\.[^"\']+)["\']',
            src,
        ):
            target = (js_file.parent / rel_import).resolve()
            target_exports = exports_by_file.get(target, set())
            for item in names_block.split(","):
                cleaned = item.strip()
                if not cleaned:
                    continue
                imported_name = re.split(r"\s+as\s+", cleaned)[0].strip()
                assert imported_name in target_exports, (
                    f"Missing export '{imported_name}' in {target.name} "
                    f"(imported by {js_file.name})"
                )
        for dom_id in re.findall(r'getElementById\(\s*["\']([^"\']+)["\']\s*\)', src):
            assert dom_id in html_ids, (
                f"Missing DOM id='{dom_id}' in index.html (referenced by {js_file.name})"
            )


def _parse_sse_events(body: str) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    for block in body.split("\n\n"):
        data_lines = [line[5:].lstrip() for line in block.splitlines() if line.startswith("data:")]
        if data_lines:
            events.append(json.loads("\n".join(data_lines)))
    return events


def test_narrate_and_chat_sse_streaming_and_json_compat(tmp_path: Path) -> None:
    container = build_container(
        data_dir=tmp_path,
        config_path=tmp_path / "config.yaml",
        env=EnvReader(environ={}),
        allow_unauthenticated=True,
    )
    fake_text = GeminiTextResult(
        text="LENS: architecture\n\nA long historical story about this corner. " * 20,
        sources=[],
        search_queries=[],
    )
    with (
        patch.object(container.geo, "reverse_geocode", AsyncMock(return_value=make_geo())),
        patch.object(container.gemini, "generate_text", AsyncMock(return_value=fake_text)),
        patch.object(
            container.gemini,
            "generate_tts",
            AsyncMock(return_value="/api/audio/clip.ogg"),
        ),
    ):
        test_app = create_app(container=container, configure_logs=False)
        with TestClient(test_app) as client:
            sse_headers = {
                "Accept": "text/event-stream",
                "Accept-Encoding": "gzip",
                "x-hear-client-id": "sse-client",
            }
            resp = client.post(
                "/api/narrate",
                json={"lat": 51.5142, "lon": -0.0885, "reason": "manual"},
                headers=sse_headers,
            )
            assert resp.status_code == 200
            assert resp.headers["content-type"].startswith("text/event-stream")
            assert resp.headers.get("content-encoding") != "gzip"

            events = _parse_sse_events(resp.text)
            assert [ev["phase"] for ev in events] == [
                "geocoding",
                "researching",
                "generating_audio",
                "done",
            ]
            assert events[1]["short_label"] == "Cornhill, City of London"
            preview = events[2]["message"]
            final_msg = events[3]["message"]
            assert preview["id"] == final_msg["id"]
            assert preview["audio_url"] is None
            assert final_msg["audio_url"] == "/api/audio/clip.ogg"
            assert preview["text"] == final_msg["text"]
            assert "trigger_status" in events[3]

            chat_resp = client.post(
                "/api/chat",
                json={"message": "Tell me more", "lat": 51.5142, "lon": -0.0885},
                headers=sse_headers,
            )
            assert chat_resp.status_code == 200
            assert chat_resp.headers["content-type"].startswith("text/event-stream")
            chat_events = _parse_sse_events(chat_resp.text)
            assert [ev["phase"] for ev in chat_events] == [
                "geocoding",
                "replying",
                "generating_audio",
                "done",
            ]
            assert chat_events[2]["message"]["id"] == chat_events[3]["assistant_message"]["id"]
            assert chat_events[2]["message"]["audio_url"] is None
            assert chat_events[3]["assistant_message"]["audio_url"] == "/api/audio/clip.ogg"
            assert chat_events[3]["user_message"]["text"] == "Tell me more"

            # Default JSON mode remains unchanged
            json_resp = client.post(
                "/api/narrate",
                json={"lat": 51.5142, "lon": -0.0885, "reason": "manual"},
                headers={"x-hear-client-id": "sse-client"},
            )
            assert json_resp.status_code == 200
            assert json_resp.headers["content-type"].startswith("application/json")
            assert json_resp.json()["message"]["audio_url"] == "/api/audio/clip.ogg"


def test_narrate_sse_preflight_and_midstream_errors(tmp_path: Path) -> None:
    container = build_container(
        data_dir=tmp_path,
        config_path=tmp_path / "config.yaml",
        env=EnvReader(environ={}),
        allow_unauthenticated=True,
    )
    with (
        patch.object(container.geo, "reverse_geocode", AsyncMock(return_value=make_geo())),
        patch.object(
            container.gemini,
            "generate_text",
            AsyncMock(side_effect=RuntimeError("gemini boom")),
        ),
    ):
        test_app = create_app(container=container, configure_logs=False)
        with TestClient(test_app) as client:
            headers = {"Accept": "text/event-stream", "x-hear-client-id": "err-client"}

            # Missing coords -> HTTP 400 before stream starts, lock released
            r_no_coords = client.post("/api/narrate", json={"reason": "manual"}, headers=headers)
            assert r_no_coords.status_code == 400
            sess = container.session_manager.get("anon:err-client")
            assert sess.is_generating is False

            # Busy session -> HTTP 409 before stream starts
            sess.is_generating = True
            try:
                r_busy = client.post(
                    "/api/narrate",
                    json={"lat": 51.5142, "lon": -0.0885},
                    headers=headers,
                )
                assert r_busy.status_code == 409
            finally:
                sess.is_generating = False

            # Mid-stream failure -> SSE error event and lock released
            r_err = client.post(
                "/api/narrate",
                json={"lat": 51.5142, "lon": -0.0885},
                headers=headers,
            )
            assert r_err.status_code == 200
            events = _parse_sse_events(r_err.text)
            assert events[-1]["phase"] == "error"
            assert "gemini boom" in events[-1]["detail"]
            assert events[-1]["status_code"] == 500
            assert sess.is_generating is False


@pytest.mark.anyio
async def test_narrate_sse_client_disconnect_still_persists_turn(tmp_path: Path) -> None:
    container = build_container(
        data_dir=tmp_path,
        config_path=tmp_path / "config.yaml",
        env=EnvReader(environ={}),
        allow_unauthenticated=True,
    )
    container.db.init()
    tts_started = asyncio.Event()
    allow_tts_finish = asyncio.Event()

    async def slow_tts(*_args: Any, **_kwargs: Any) -> str:
        tts_started.set()
        await allow_tts_finish.wait()
        return "/api/audio/detached.ogg"

    with (
        patch.object(container.geo, "reverse_geocode", AsyncMock(return_value=make_geo())),
        patch.object(
            container.gemini,
            "generate_text",
            AsyncMock(
                return_value=GeminiTextResult(
                    text="Detached narration text.",
                    sources=[],
                    search_queries=[],
                )
            ),
        ),
        patch.object(container.gemini, "generate_tts", slow_tts),
    ):
        test_app = create_app(container=container, configure_logs=False)
        body = json.dumps({"lat": 51.5142, "lon": -0.0885}).encode()
        body_sent = False
        disconnect_ev = asyncio.Event()
        seen_phases: list[str] = []

        async def receive() -> dict[str, Any]:
            nonlocal body_sent
            if not body_sent:
                body_sent = True
                return {"type": "http.request", "body": body, "more_body": False}
            await disconnect_ev.wait()
            return {"type": "http.disconnect"}

        async def send(message: Message) -> None:
            if message["type"] == "http.response.body":
                chunk = message.get("body", b"").decode()
                for ev in _parse_sse_events(chunk):
                    seen_phases.append(ev["phase"])
                    if ev["phase"] == "generating_audio":
                        disconnect_ev.set()

        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "POST",
            "scheme": "http",
            "path": "/api/narrate",
            "raw_path": b"/api/narrate",
            "query_string": b"",
            "headers": [
                (b"content-type", b"application/json"),
                (b"accept", b"text/event-stream"),
                (b"x-hear-client-id", b"detach-client"),
            ],
            "client": ("127.0.0.1", 12345),
            "server": ("testserver", 80),
        }

        await asyncio.wait_for(test_app(scope, receive, send), timeout=5.0)
        assert seen_phases == ["geocoding", "researching", "generating_audio"]

        # Stream disconnected; let TTS finish in the detached background task
        await asyncio.wait_for(tts_started.wait(), timeout=2.0)
        allow_tts_finish.set()

        sess = container.session_manager.get("anon:detach-client")
        for _ in range(50):
            if not sess.is_generating and len(sess.ui_messages) == 1:
                break
            await asyncio.sleep(0.02)

        assert sess.is_generating is False
        assert len(sess.ui_messages) == 1
        saved_msg = sess.ui_messages[0]
        assert isinstance(saved_msg, AssistantMessage)
        assert saved_msg.text == "Detached narration text."
        assert saved_msg.audio_url == "/api/audio/detached.ogg"
        container.db.close()


def test_geo_search_endpoint(tmp_path: Path) -> None:
    container = build_container(
        data_dir=tmp_path,
        config_path=tmp_path / "config.yaml",
        env=EnvReader(environ={}),
        allow_unauthenticated=True,
    )
    fake_results = [
        PlaceSearchResult(
            lat=51.514123,
            lon=-0.107235,
            label="Fleet Street",
            detail="Temple, City of London, UK",
        )
    ]
    mock_search = AsyncMock(return_value=fake_results)
    with patch.object(container.geo, "search_places", mock_search):
        test_app = create_app(container=container, configure_logs=False)
        with TestClient(test_app) as client:
            assert client.get("/api/geo/search", params={"q": ""}).status_code == 422
            assert client.get("/api/geo/search", params={"q": "x", "limit": 0}).status_code == 422
            assert client.get("/api/geo/search", params={"q": "x", "limit": 9}).status_code == 422

            resp = client.get("/api/geo/search", params={"q": "Fleet Street", "limit": 3})
            assert resp.status_code == 200
            mock_search.assert_awaited_once_with("Fleet Street", limit=3)
            body = resp.json()
            assert body["results"] == [
                {
                    "lat": 51.514123,
                    "lon": -0.107235,
                    "label": "Fleet Street",
                    "detail": "Temple, City of London, UK",
                }
            ]

            mock_search.side_effect = GeoSearchUnavailableError("Upstream unavailable")
            r_err = client.get("/api/geo/search", params={"q": "Soho"})
            assert r_err.status_code == 503
            assert "Upstream unavailable" in r_err.json()["detail"]
