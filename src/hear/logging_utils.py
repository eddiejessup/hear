from __future__ import annotations

import asyncio
import logging
import os
import sys
import time
from collections.abc import Generator
from contextlib import contextmanager
from typing import Any, TextIO

import structlog
from structlog.types import EventDict, Processor

from hear.db import HearDB
from hear.models.events import BackendEventType, EventLevel, EventSource

_CONTEXT_KEYS = ("owner_id", "profile_id", "device_id", "session_id")

_EVENT_LEVEL_TO_PY = {
    EventLevel.DEBUG: logging.DEBUG,
    EventLevel.INFO: logging.INFO,
    EventLevel.WARN: logging.WARNING,
    EventLevel.ERROR: logging.ERROR,
}

_LEVEL_NAME_TO_SEVERITY = {
    "DEBUG": "DEBUG",
    "INFO": "INFO",
    "WARN": "WARNING",
    "WARNING": "WARNING",
    "ERROR": "ERROR",
    "CRITICAL": "CRITICAL",
}


def get_logger(name: str | None = None) -> structlog.stdlib.BoundLogger:
    """Return a structlog stdlib-bound logger."""
    return structlog.stdlib.get_logger(name)


@contextmanager
def bind_event_context(
    *,
    owner_id: str | None = None,
    profile_id: str | None = None,
    device_id: str | None = None,
    session_id: str | None = None,
) -> Generator[None]:
    """Bind request/session correlation IDs for nested structlog and EventLogger calls."""
    current = structlog.contextvars.get_contextvars()
    previous = {key: current[key] for key in _CONTEXT_KEYS if key in current}

    updates = {
        "owner_id": owner_id,
        "profile_id": profile_id,
        "device_id": device_id,
        "session_id": session_id,
    }
    to_bind = {k: v for k, v in updates.items() if v is not None}
    to_unbind = [k for k, v in updates.items() if v is None and k in current]
    if to_unbind:
        structlog.contextvars.unbind_contextvars(*to_unbind)
    if to_bind:
        structlog.contextvars.bind_contextvars(**to_bind)

    try:
        yield
    finally:
        active_now = structlog.contextvars.get_contextvars()
        keys_to_clear = [k for k in _CONTEXT_KEYS if k in active_now]
        if keys_to_clear:
            structlog.contextvars.unbind_contextvars(*keys_to_clear)
        if previous:
            structlog.contextvars.bind_contextvars(**previous)


def set_event_session_id(session_id: str | None) -> None:
    """Update the active request's correlated session_id inside a bound context."""
    if session_id is None:
        structlog.contextvars.unbind_contextvars("session_id")
    else:
        structlog.contextvars.bind_contextvars(session_id=session_id)


def _resolve_log_level(level: int | str | None) -> int:
    if isinstance(level, int):
        return level
    raw = (level if level is not None else os.environ.get("HEAR_LOG_LEVEL", "INFO")).strip().upper()
    return logging.getLevelNamesMapping().get(raw, logging.INFO)


def _stream_is_tty(stream: TextIO) -> bool:
    isatty = getattr(stream, "isatty", None)
    return bool(isatty()) if callable(isatty) else False


def _resolve_log_format(log_format: str | None, stream: TextIO) -> str:
    raw = (
        (log_format if log_format is not None else os.environ.get("HEAR_LOG_FORMAT", "auto"))
        .strip()
        .lower()
    )
    if raw in {"json", "cloud"}:
        return "json"
    if raw in {"cli", "console", "pretty"}:
        return "cli"
    if os.environ.get("K_SERVICE"):
        return "json"
    return "cli" if _stream_is_tty(stream) else "json"


def _should_use_color(stream: TextIO) -> bool:
    if os.environ.get("NO_COLOR") or os.environ.get("TERM") == "dumb":
        return False
    return _stream_is_tty(stream)


def _adapt_cli_event(_logger: Any, _method_name: str, event_dict: EventDict) -> EventDict:
    logger_name = event_dict.get("logger")
    if isinstance(logger_name, str) and logger_name.startswith("hear."):
        event_dict["logger"] = logger_name.removeprefix("hear.")
    if event_dict.get("profile_id") or event_dict.get("device_id"):
        event_dict.pop("owner_id", None)
    return event_dict


def _adapt_cloud_logging(_logger: Any, _method_name: str, event_dict: EventDict) -> EventDict:
    level = str(event_dict.pop("level", "info")).upper()
    event_dict["severity"] = _LEVEL_NAME_TO_SEVERITY.get(level, level)
    message = str(event_dict.pop("event", ""))
    exc_text = event_dict.pop("exception", None)
    if exc_text:
        message = f"{message}\n{exc_text}" if message else str(exc_text)
    event_dict["message"] = message
    return event_dict


def _build_shared_processors(*, fmt_mode: str) -> list[Processor]:
    return [
        structlog.contextvars.merge_contextvars,
        structlog.stdlib.add_log_level,
        structlog.stdlib.add_logger_name,
        structlog.stdlib.PositionalArgumentsFormatter(),
        structlog.processors.TimeStamper(
            fmt="iso" if fmt_mode == "json" else "%H:%M:%S",
            utc=(fmt_mode == "json"),
            key="timestamp",
        ),
        structlog.processors.StackInfoRenderer(),
    ]


def _configure_structlog_pipeline(shared_processors: list[Processor]) -> None:
    structlog.configure(
        processors=[
            *shared_processors,
            structlog.stdlib.ProcessorFormatter.wrap_for_formatter,
        ],
        logger_factory=structlog.stdlib.LoggerFactory(),
        wrapper_class=structlog.stdlib.BoundLogger,
        cache_logger_on_first_use=False,
    )


def configure_logging(
    level: int | str | None = None,
    *,
    log_format: str | None = None,
    stream: TextIO | None = None,
) -> None:
    """Configure structlog and stdlib loggers for CLI or Google Cloud Logging JSON output."""
    target_stream = stream if stream is not None else sys.stdout
    fmt_mode = _resolve_log_format(log_format, target_stream)
    shared_processors = _build_shared_processors(fmt_mode=fmt_mode)
    _configure_structlog_pipeline(shared_processors)

    if fmt_mode == "json":
        renderer_processors: list[Processor] = [
            structlog.stdlib.ProcessorFormatter.remove_processors_meta,
            structlog.processors.format_exc_info,
            _adapt_cloud_logging,
            structlog.processors.JSONRenderer(default=str),
        ]
    else:
        use_color = _should_use_color(target_stream)
        exc_formatter = (
            structlog.dev.default_exception_formatter
            if use_color
            else structlog.dev.plain_traceback
        )
        renderer_processors = [
            structlog.stdlib.ProcessorFormatter.remove_processors_meta,
            _adapt_cli_event,
            structlog.dev.ConsoleRenderer(
                colors=use_color,
                force_colors=use_color,
                pad_event_to=28,
                sort_keys=False,
                exception_formatter=exc_formatter,
            ),
        ]

    formatter = structlog.stdlib.ProcessorFormatter(
        foreign_pre_chain=shared_processors,
        processors=renderer_processors,
    )
    handler = logging.StreamHandler(target_stream)
    handler.setFormatter(formatter)

    hear_logger = logging.getLogger("hear")
    hear_logger.setLevel(_resolve_log_level(level))
    hear_logger.handlers = [handler]
    hear_logger.propagate = False

    for uvicorn_name in ("uvicorn", "uvicorn.error"):
        uv_logger = logging.getLogger(uvicorn_name)
        uv_logger.setLevel(logging.INFO)
        uv_logger.handlers = [handler]
        uv_logger.propagate = False

    access_logger = logging.getLogger("uvicorn.access")
    access_logger.handlers = []
    access_logger.setLevel(logging.WARNING)
    access_logger.propagate = False


# Ensure structlog uses stdlib LoggerFactory even before create_app() runs (e.g. tests).
_configure_structlog_pipeline(_build_shared_processors(fmt_mode="cli"))


class EventLogger:
    """Emits structured backend logs via structlog and optionally persists them to HearDB."""

    def __init__(self, store: HearDB | None = None, logger_name: str = "hear.events") -> None:
        self._store = store
        self._logger = get_logger(logger_name)

    def _emit(
        self,
        event_type: BackendEventType | str,
        *,
        level: EventLevel,
        session_id: str | None,
        owner_id: str | None,
        profile_id: str | None,
        device_id: str | None,
        payload: dict[str, Any],
    ) -> tuple[str | None, str | None, str | None, str | None]:
        ctx = structlog.contextvars.get_contextvars()
        resolved_session_id = session_id if session_id is not None else ctx.get("session_id")
        resolved_owner_id = owner_id if owner_id is not None else ctx.get("owner_id")
        resolved_profile_id = profile_id if profile_id is not None else ctx.get("profile_id")
        resolved_device_id = device_id if device_id is not None else ctx.get("device_id")

        log_fields: dict[str, Any] = dict(payload)
        if session_id is not None:
            log_fields["session_id"] = session_id
        if owner_id is not None:
            log_fields["owner_id"] = owner_id
        if profile_id is not None:
            log_fields["profile_id"] = profile_id
        if device_id is not None:
            log_fields["device_id"] = device_id

        py_level = _EVENT_LEVEL_TO_PY.get(level, logging.INFO)
        self._logger.log(py_level, str(event_type), **log_fields)
        return resolved_session_id, resolved_owner_id, resolved_profile_id, resolved_device_id

    def log(
        self,
        event_type: BackendEventType | str,
        *,
        level: EventLevel = EventLevel.INFO,
        session_id: str | None = None,
        owner_id: str | None = None,
        profile_id: str | None = None,
        device_id: str | None = None,
        persist: bool = True,
        **payload: Any,
    ) -> None:
        resolved_session_id, resolved_owner_id, resolved_profile_id, resolved_device_id = (
            self._emit(
                event_type,
                level=level,
                session_id=session_id,
                owner_id=owner_id,
                profile_id=profile_id,
                device_id=device_id,
                payload=payload,
            )
        )
        if persist and self._store is not None:
            try:
                self._store.record_event(
                    source=EventSource.BACKEND,
                    level=level,
                    event_type=event_type,
                    payload=payload,
                    session_id=resolved_session_id,
                    owner_id=resolved_owner_id,
                    profile_id=resolved_profile_id,
                    device_id=resolved_device_id,
                    ts=time.time(),
                )
            except Exception as exc:  # noqa: BLE001
                self._logger.warning(
                    "event_persist_failed",
                    event_type=str(event_type),
                    error=str(exc),
                )

    async def log_async(
        self,
        event_type: BackendEventType | str,
        *,
        level: EventLevel = EventLevel.INFO,
        session_id: str | None = None,
        owner_id: str | None = None,
        profile_id: str | None = None,
        device_id: str | None = None,
        persist: bool = True,
        **payload: Any,
    ) -> None:
        resolved_session_id, resolved_owner_id, resolved_profile_id, resolved_device_id = (
            self._emit(
                event_type,
                level=level,
                session_id=session_id,
                owner_id=owner_id,
                profile_id=profile_id,
                device_id=device_id,
                payload=payload,
            )
        )
        if persist and self._store is not None:
            try:
                await asyncio.to_thread(
                    self._store.record_event,
                    source=EventSource.BACKEND,
                    level=level,
                    event_type=event_type,
                    payload=payload,
                    session_id=resolved_session_id,
                    owner_id=resolved_owner_id,
                    profile_id=resolved_profile_id,
                    device_id=resolved_device_id,
                    ts=time.time(),
                )
            except Exception as exc:  # noqa: BLE001
                self._logger.warning(
                    "event_persist_failed",
                    event_type=str(event_type),
                    error=str(exc),
                )
