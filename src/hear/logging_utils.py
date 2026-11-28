from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
import time
from collections.abc import Generator
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime
from typing import Any

from hear.db import HearDB
from hear.models.events import BackendEventType, EventLevel, EventSource

_ctx_owner_id: ContextVar[str | None] = ContextVar("hear_owner_id", default=None)
_ctx_profile_id: ContextVar[str | None] = ContextVar("hear_profile_id", default=None)
_ctx_device_id: ContextVar[str | None] = ContextVar("hear_device_id", default=None)
_ctx_session_id: ContextVar[str | None] = ContextVar("hear_session_id", default=None)


@contextmanager
def bind_event_context(
    *,
    owner_id: str | None = None,
    profile_id: str | None = None,
    device_id: str | None = None,
    session_id: str | None = None,
) -> Generator[None]:
    """Bind request/session correlation IDs for nested EventLogger calls."""
    tok_owner = _ctx_owner_id.set(owner_id)
    tok_profile = _ctx_profile_id.set(profile_id)
    tok_device = _ctx_device_id.set(device_id)
    tok_session = _ctx_session_id.set(session_id)
    try:
        yield
    finally:
        _ctx_owner_id.reset(tok_owner)
        _ctx_profile_id.reset(tok_profile)
        _ctx_device_id.reset(tok_device)
        _ctx_session_id.reset(tok_session)


def set_event_session_id(session_id: str | None) -> None:
    """Update the active request's correlated session_id inside a bound context."""
    _ctx_session_id.set(session_id)


_LEVEL_TO_SEVERITY = {
    logging.DEBUG: "DEBUG",
    logging.INFO: "INFO",
    logging.WARNING: "WARNING",
    logging.ERROR: "ERROR",
    logging.CRITICAL: "CRITICAL",
}

_EVENT_LEVEL_TO_PY = {
    EventLevel.DEBUG: logging.DEBUG,
    EventLevel.INFO: logging.INFO,
    EventLevel.WARN: logging.WARNING,
    EventLevel.ERROR: logging.ERROR,
}


class CloudJsonFormatter(logging.Formatter):
    """Formats logs as single-line JSON compatible with Google Cloud Logging."""

    def format(self, record: logging.LogRecord) -> str:
        entry: dict[str, Any] = {
            "timestamp": datetime.fromtimestamp(record.created, tz=UTC).isoformat(),
            "severity": _LEVEL_TO_SEVERITY.get(record.levelno, "INFO"),
            "logger": record.name,
            "message": record.getMessage(),
        }
        for attr in ("event_type", "owner_id", "profile_id", "device_id", "session_id"):
            val = getattr(record, attr, None)
            if val:
                entry[attr] = val
        payload = getattr(record, "payload", None)
        if isinstance(payload, dict) and payload:
            entry["payload"] = payload
        if record.exc_info:
            entry["exc_info"] = self.formatException(record.exc_info)
        return json.dumps(entry, default=str)


def _resolve_log_level(level: int | str | None) -> int:
    if isinstance(level, int):
        return level
    raw = (level if level is not None else os.environ.get("HEAR_LOG_LEVEL", "INFO")).strip().upper()
    return logging.getLevelNamesMapping().get(raw, logging.INFO)


def configure_logging(level: int | str | None = None) -> None:
    """Configure the 'hear' logger hierarchy to emit structured JSON to stdout."""
    hear_logger = logging.getLogger("hear")
    hear_logger.setLevel(_resolve_log_level(level))
    if not any(isinstance(h.formatter, CloudJsonFormatter) for h in hear_logger.handlers):
        handler = logging.StreamHandler(sys.stdout)
        handler.setFormatter(CloudJsonFormatter())
        hear_logger.handlers = [handler]
    hear_logger.propagate = False


class EventLogger:
    """Emits structured backend logs and optionally persists them to an injected HearDB."""

    def __init__(self, store: HearDB | None = None, logger_name: str = "hear.events") -> None:
        self._store = store
        self._logger = logging.getLogger(logger_name)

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
        resolved_session_id = session_id if session_id is not None else _ctx_session_id.get()
        resolved_owner_id = owner_id if owner_id is not None else _ctx_owner_id.get()
        resolved_profile_id = profile_id if profile_id is not None else _ctx_profile_id.get()
        resolved_device_id = device_id if device_id is not None else _ctx_device_id.get()
        py_level = _EVENT_LEVEL_TO_PY.get(level, logging.INFO)
        self._logger.log(
            py_level,
            str(event_type),
            extra={
                "event_type": str(event_type),
                "session_id": resolved_session_id,
                "owner_id": resolved_owner_id,
                "profile_id": resolved_profile_id,
                "device_id": resolved_device_id,
                "payload": payload,
            },
        )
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
                self._logger.warning("Failed to persist event %s to SQLite: %s", event_type, exc)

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
                self._logger.warning("Failed to persist event %s to SQLite: %s", event_type, exc)
