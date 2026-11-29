from __future__ import annotations

import io
import json
import logging
from collections.abc import Generator
from typing import Any

import pytest
import structlog

from hear.logging_utils import (
    EventLogger,
    bind_event_context,
    configure_logging,
    get_logger,
    set_event_session_id,
)
from hear.models.events import BackendEventType, EventLevel


class _FakeTtyStream(io.StringIO):
    def __init__(self, *, is_tty: bool) -> None:
        super().__init__()
        self._is_tty = is_tty

    def isatty(self) -> bool:
        return self._is_tty


def _snapshot_logger(name: str) -> tuple[logging.Logger, list[logging.Handler], int, bool]:
    lgr = logging.getLogger(name)
    return lgr, list(lgr.handlers), lgr.level, lgr.propagate


@pytest.fixture
def isolated_logging() -> Generator[logging.Logger]:
    structlog.contextvars.clear_contextvars()
    orig_config: dict[str, Any] = dict(structlog.get_config())
    snapshots = [
        _snapshot_logger(name) for name in ("hear", "uvicorn", "uvicorn.error", "uvicorn.access")
    ]
    try:
        yield logging.getLogger("hear")
    finally:
        structlog.contextvars.clear_contextvars()
        structlog.configure(**orig_config)
        for lgr, handlers, level, propagate in snapshots:
            lgr.handlers = handlers
            lgr.setLevel(level)
            lgr.propagate = propagate


def test_cli_output_standard_and_event_records(isolated_logging: logging.Logger) -> None:
    buf = _FakeTtyStream(is_tty=False)
    configure_logging("DEBUG", log_format="cli", stream=buf)

    mod_logger = get_logger("hear.gemini")
    mod_logger.debug("tts_audio_encoded", route="ffmpeg_ogg")

    ev_logger = EventLogger(store=None)
    with bind_event_context(
        owner_id="profile:alex",
        profile_id="alex",
        device_id="dev1",
        session_id="sess1",
    ):
        ev_logger.log(
            BackendEventType.SERVER_STARTED,
            persist=False,
            pruned_events=3,
            ok=True,
            note="hello world",
        )

    lines = buf.getvalue().strip().splitlines()
    assert len(lines) == 2
    assert "debug" in lines[0]
    assert "[gemini]" in lines[0]
    assert "tts_audio_encoded" in lines[0]
    assert "route=ffmpeg_ogg" in lines[0]

    assert "[events]" in lines[1]
    assert "server_started" in lines[1]
    assert "session_id=sess1" in lines[1]
    assert "profile_id=alex" in lines[1]
    assert "device_id=dev1" in lines[1]
    assert "owner_id=" not in lines[1]
    assert "pruned_events=3" in lines[1]
    assert "ok=True" in lines[1]
    assert "note='hello world'" in lines[1] or 'note="hello world"' in lines[1]


def test_cli_owner_fallback_and_exceptions(isolated_logging: logging.Logger) -> None:
    buf = _FakeTtyStream(is_tty=False)
    configure_logging("INFO", log_format="cli", stream=buf)

    ev_logger = EventLogger(store=None)
    with bind_event_context(owner_id="anon-owner"):
        ev_logger.log("custom_event", level=EventLevel.WARN, persist=False)

    mod_logger = get_logger("hear.app")
    try:
        raise ValueError("boom")
    except ValueError:
        mod_logger.exception("unhandled_failure")

    output = buf.getvalue()
    assert "custom_event" in output
    assert "owner_id=anon-owner" in output
    assert "unhandled_failure" in output
    assert "[app]" in output
    assert "ValueError: boom" in output


def test_cli_ansi_colors_enabled_on_tty(
    isolated_logging: logging.Logger, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.setenv("TERM", "xterm-256color")
    buf = _FakeTtyStream(is_tty=True)
    configure_logging("INFO", log_format="auto", stream=buf)

    get_logger("hear.config").warning("config_reloaded", path="config.yaml")
    output = buf.getvalue()
    assert "\x1b[" in output
    assert "config_reloaded" in output


def test_configure_logging_auto_format_selection(
    isolated_logging: logging.Logger, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("HEAR_LOG_FORMAT", raising=False)
    monkeypatch.delenv("K_SERVICE", raising=False)
    monkeypatch.delenv("NO_COLOR", raising=False)

    tty_buf = _FakeTtyStream(is_tty=True)
    configure_logging(stream=tty_buf)
    get_logger("hear.test").info("tty_line")
    assert not tty_buf.getvalue().lstrip().startswith("{")

    # Non-TTY defaults to Cloud Logging JSON
    pipe_buf = _FakeTtyStream(is_tty=False)
    configure_logging(stream=pipe_buf)
    get_logger("hear.test").info("pipe_line")
    assert json.loads(pipe_buf.getvalue().strip())["message"] == "pipe_line"

    # Cloud Run (K_SERVICE) forces JSON even on a TTY
    tty_json_buf = _FakeTtyStream(is_tty=True)
    monkeypatch.setenv("K_SERVICE", "hear-prod")
    configure_logging(stream=tty_json_buf)
    get_logger("hear.test").info("cloud_line")
    assert json.loads(tty_json_buf.getvalue().strip())["message"] == "cloud_line"

    # Explicit HEAR_LOG_FORMAT=cli + NO_COLOR=1 emits uncolored CLI on non-TTY
    cli_pipe_buf = _FakeTtyStream(is_tty=False)
    monkeypatch.setenv("HEAR_LOG_FORMAT", "cli")
    monkeypatch.setenv("NO_COLOR", "1")
    configure_logging(stream=cli_pipe_buf)
    get_logger("hear.test").info("forced_cli")
    cli_out = cli_pipe_buf.getvalue()
    assert not cli_out.lstrip().startswith("{")
    assert "\x1b[" not in cli_out
    assert "forced_cli" in cli_out


def test_cloud_json_schema_and_error_reporting(isolated_logging: logging.Logger) -> None:
    buf = _FakeTtyStream(is_tty=True)
    configure_logging("INFO", log_format="json", stream=buf)

    ev_logger = EventLogger(store=None)
    with bind_event_context(session_id="s-42"):
        ev_logger.log(BackendEventType.SERVER_STARTED, persist=False, pruned_events=2)

    try:
        raise ValueError("boom")
    except ValueError:
        get_logger("hear.app").exception("unhandled_error", path="/api/narrate")

    lines = buf.getvalue().strip().splitlines()
    assert len(lines) == 2

    ev_record = json.loads(lines[0])
    assert ev_record["severity"] == "INFO"
    assert ev_record["logger"] == "hear.events"
    assert ev_record["message"] == "server_started"
    assert ev_record["session_id"] == "s-42"
    assert ev_record["pruned_events"] == 2
    assert "timestamp" in ev_record
    assert "event" not in ev_record
    assert "level" not in ev_record

    err_record = json.loads(lines[1])
    assert err_record["severity"] == "ERROR"
    assert err_record["path"] == "/api/narrate"
    assert err_record["message"].startswith("unhandled_error\n")
    assert "ValueError: boom" in err_record["message"]


def test_uvicorn_unified_and_access_silenced(isolated_logging: logging.Logger) -> None:
    buf = _FakeTtyStream(is_tty=False)
    configure_logging("INFO", log_format="json", stream=buf)

    logging.getLogger("uvicorn.error").info("Application startup complete.")
    logging.getLogger("uvicorn.access").info('127.0.0.1:8000 - "GET / HTTP/1.1" 200')

    lines = buf.getvalue().strip().splitlines()
    assert len(lines) == 1
    record = json.loads(lines[0])
    assert record["severity"] == "INFO"
    assert record["logger"] == "uvicorn.error"
    assert record["message"] == "Application startup complete."


def test_nested_bind_event_context_and_set_session_id(isolated_logging: logging.Logger) -> None:
    with bind_event_context(owner_id="profile:alex", profile_id="alex", device_id="dev1"):
        set_event_session_id("sess-outer")
        with bind_event_context(owner_id="anon:other", device_id="dev2"):
            ctx_inner = structlog.contextvars.get_contextvars()
            assert ctx_inner["owner_id"] == "anon:other"
            assert ctx_inner["device_id"] == "dev2"
            assert "profile_id" not in ctx_inner
            assert "session_id" not in ctx_inner

        ctx_restored = structlog.contextvars.get_contextvars()
        assert ctx_restored["owner_id"] == "profile:alex"
        assert ctx_restored["profile_id"] == "alex"
        assert ctx_restored["device_id"] == "dev1"
        assert ctx_restored["session_id"] == "sess-outer"

    assert structlog.contextvars.get_contextvars() == {}
