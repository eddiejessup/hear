from __future__ import annotations

import json
import math
import sqlite3
import threading
import time
from collections.abc import Collection, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from hear.models.config import AppConfig
from hear.models.events import BackendEventType, EventLevel, EventSource
from hear.models.gemini import GeminiContent, GeminiPart, GroundingSource
from hear.models.session import (
    AssistantMessage,
    LensSummary,
    MessageLocation,
    TriggerLocation,
    TriggerReason,
    UIMessage,
    UserChatMessage,
)

SCHEMA_VERSION = 2
MAX_EVENT_PAYLOAD_BYTES = 8192
_MAX_FUTURE_TS_SKEW_SECONDS = 300.0


class ProfileAlreadyExistsError(ValueError):
    """Raised when attempting to create a profile that already exists."""


class ProfileNotFoundError(LookupError):
    """Raised when referencing a profile that does not exist."""


_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS profiles (
    profile_id TEXT PRIMARY KEY,
    config_json TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS sessions (
    session_id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL,
    profile_id TEXT,
    started_at REAL NOT NULL,
    last_active_at REAL NOT NULL,
    is_active INTEGER NOT NULL DEFAULT 1,
    last_trigger_lat REAL,
    last_trigger_lon REAL,
    last_trigger_label TEXT,
    last_trigger_ts REAL,
    last_audio_ended_at REAL,
    used_axes_json TEXT NOT NULL DEFAULT '{}'
);

CREATE INDEX IF NOT EXISTS idx_sessions_owner_active
    ON sessions (owner_id, is_active, last_active_at DESC);

CREATE TABLE IF NOT EXISTS messages (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    id TEXT NOT NULL UNIQUE,
    session_id TEXT NOT NULL,
    owner_id TEXT NOT NULL,
    profile_id TEXT,
    role TEXT NOT NULL,
    type TEXT NOT NULL,
    ts REAL NOT NULL,
    lat REAL,
    lon REAL,
    short_label TEXT,
    lens_id TEXT,
    lens_name TEXT,
    era TEXT,
    scale TEXT,
    topic_summary TEXT,
    entities_json TEXT NOT NULL DEFAULT '[]',
    reason TEXT,
    model TEXT,
    text TEXT NOT NULL,
    prompt_text TEXT,
    audio_url TEXT,
    sources_json TEXT NOT NULL DEFAULT '[]',
    search_queries_json TEXT NOT NULL DEFAULT '[]',
    llm_latency_ms INTEGER,
    tts_latency_ms INTEGER,
    FOREIGN KEY (session_id) REFERENCES sessions(session_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_messages_session_seq
    ON messages (session_id, seq);

CREATE INDEX IF NOT EXISTS idx_messages_owner_ts
    ON messages (owner_id, ts DESC);

CREATE INDEX IF NOT EXISTS idx_messages_owner_geo
    ON messages (owner_id, lat, lon)
    WHERE lat IS NOT NULL AND lon IS NOT NULL;

CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5(
    text,
    short_label,
    topic_summary,
    content='messages',
    content_rowid='seq'
);

CREATE TRIGGER IF NOT EXISTS messages_fts_ai AFTER INSERT ON messages BEGIN
    INSERT INTO messages_fts(rowid, text, short_label, topic_summary)
    VALUES (new.seq, new.text, COALESCE(new.short_label, ''), COALESCE(new.topic_summary, ''));
END;

CREATE TRIGGER IF NOT EXISTS messages_fts_ad AFTER DELETE ON messages BEGIN
    INSERT INTO messages_fts(messages_fts, rowid, text, short_label, topic_summary)
    VALUES (
        'delete',
        old.seq,
        old.text,
        COALESCE(old.short_label, ''),
        COALESCE(old.topic_summary, '')
    );
END;

CREATE TRIGGER IF NOT EXISTS messages_fts_au AFTER UPDATE ON messages BEGIN
    INSERT INTO messages_fts(messages_fts, rowid, text, short_label, topic_summary)
    VALUES (
        'delete',
        old.seq,
        old.text,
        COALESCE(old.short_label, ''),
        COALESCE(old.topic_summary, '')
    );
    INSERT INTO messages_fts(rowid, text, short_label, topic_summary)
    VALUES (new.seq, new.text, COALESCE(new.short_label, ''), COALESCE(new.topic_summary, ''));
END;

CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    source TEXT NOT NULL,
    level TEXT NOT NULL,
    session_id TEXT,
    owner_id TEXT,
    profile_id TEXT,
    device_id TEXT,
    event_type TEXT NOT NULL,
    payload_json TEXT NOT NULL DEFAULT '{}'
);

CREATE INDEX IF NOT EXISTS idx_events_ts ON events (ts DESC);
CREATE INDEX IF NOT EXISTS idx_events_owner_ts ON events (owner_id, ts DESC);
CREATE INDEX IF NOT EXISTS idx_events_profile_ts ON events (profile_id, ts DESC);
CREATE INDEX IF NOT EXISTS idx_events_device_ts ON events (device_id, ts DESC);
CREATE INDEX IF NOT EXISTS idx_events_session_ts ON events (session_id, ts DESC);
CREATE INDEX IF NOT EXISTS idx_events_level_ts ON events (level, ts DESC);

CREATE TABLE IF NOT EXISTS location_samples (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL,
    owner_id TEXT NOT NULL,
    profile_id TEXT,
    device_id TEXT,
    ts REAL NOT NULL,
    lat REAL NOT NULL,
    lon REAL NOT NULL,
    accuracy REAL,
    heading REAL,
    speed REAL,
    short_label TEXT,
    FOREIGN KEY (session_id) REFERENCES sessions(session_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_loc_session_ts ON location_samples (session_id, ts);
CREATE INDEX IF NOT EXISTS idx_loc_owner_ts ON location_samples (owner_id, ts DESC);
"""


@dataclass(frozen=True)
class ProfileRecord:
    profile_id: str
    has_custom_config: bool
    created_at: float
    updated_at: float


@dataclass(frozen=True)
class EventRecord:
    event_type: BackendEventType | str
    source: EventSource = EventSource.BACKEND
    level: EventLevel = EventLevel.INFO
    session_id: str | None = None
    owner_id: str | None = None
    profile_id: str | None = None
    device_id: str | None = None
    payload: dict[str, Any] = field(default_factory=dict)
    ts: float | None = None


@dataclass(frozen=True)
class SessionSnapshot:
    session_id: str
    owner_id: str
    profile_id: str | None
    started_at: float
    last_active_at: float
    last_trigger_location: TriggerLocation | None
    last_trigger_time: float | None
    last_audio_ended_at: float | None


@dataclass
class PersistedSessionState:
    session_id: str
    owner_id: str
    profile_id: str | None
    started_at: float
    last_active_at: float
    last_trigger_location: TriggerLocation | None
    last_trigger_time: float | None
    last_audio_ended_at: float | None
    ui_messages: list[UIMessage] = field(default_factory=list)
    gemini_contents: list[GeminiContent] = field(default_factory=list)


@dataclass(frozen=True)
class NearbyTopic:
    # Unique ID of the past narration message
    message_id: str
    # Short headline summary of what was covered in the narration
    topic_summary: str
    # Stored target latitude of the past narration
    lat: float
    # Stored target longitude of the past narration
    lon: float
    # Unix timestamp when the past narration was recorded
    ts: float
    # Great-circle distance in meters from the query point
    distance_m: float
    # Reverse-geocoded short place label, if available
    short_label: str | None = None


@dataclass(frozen=True)
class NarrationTopicCandidate:
    # Unique ID of the narration message missing a topic summary
    message_id: str
    # Owner identifier (profile or anonymous device)
    owner_id: str
    # Unix timestamp when the narration was recorded
    ts: float
    # Reverse-geocoded short place label, if available
    short_label: str | None
    # Chosen lens ID for the narration, if available
    lens_id: str | None
    # Spoken narration text to summarize
    text: str


def _haversine_meters(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Calculate great-circle distance in meters between two (lat, lon) points."""
    earth_radius_m = 6371000.0
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlambda = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2.0) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlambda / 2.0) ** 2
    return 2.0 * earth_radius_m * math.atan2(math.sqrt(a), math.sqrt(1.0 - a))


def format_location_trigger_header(short_label: str | None) -> str:
    return f"[LOCATION TRIGGER — {short_label or 'Unknown'}]"


def format_user_chat_prompt(text: str, *, loc_prefix: str = "") -> str:
    return f"{loc_prefix}User message: {text}"


def _safe_json_loads(raw: str | None, fallback: Any) -> Any:
    if not raw:
        return fallback
    try:
        return json.loads(raw)
    except ValueError:
        return fallback


def _normalize_event_ts(raw_ts: Any, now: float) -> float:
    if isinstance(raw_ts, bool) or not isinstance(raw_ts, (int, float)):
        return now
    ts = float(raw_ts)
    if not math.isfinite(ts):
        return now
    # Normalize JS millisecond timestamps (e.g. Date.now()) into Unix seconds
    if ts > 1e11:
        ts /= 1000.0
    if ts <= 0.0 or ts > now + _MAX_FUTURE_TS_SKEW_SECONDS:
        return now
    return ts


def _serialize_event_payload(payload: Any) -> str:
    raw = json.dumps(payload or {}, default=str)
    if len(raw.encode("utf-8")) <= MAX_EVENT_PAYLOAD_BYTES:
        return raw
    preview_limit = max(0, MAX_EVENT_PAYLOAD_BYTES - 128)
    preview = raw.encode("utf-8")[:preview_limit].decode("utf-8", errors="ignore")
    return json.dumps({"_truncated": True, "_preview": preview})


def _parse_grounding_sources(raw_json: str | None) -> list[GroundingSource]:
    raw_sources = _safe_json_loads(raw_json, [])
    if not isinstance(raw_sources, list):
        return []
    sources: list[GroundingSource] = []
    for item in raw_sources:
        if isinstance(item, dict) and item.get("uri"):
            sources.append(
                GroundingSource(
                    title=str(item.get("title") or item["uri"]),
                    uri=str(item["uri"]),
                )
            )
    return sources


def _parse_stored_reason(raw: str | None) -> TriggerReason | None:
    if not raw:
        return None
    token = raw.strip().split(" ", 1)[0].lower()
    try:
        return TriggerReason(token)
    except ValueError:
        return None


def _row_to_ui_message(row: sqlite3.Row, *, audio_dir: Path | None) -> UIMessage:
    role = str(row["role"])
    text = str(row["text"])
    if role == "user":
        return UserChatMessage(
            id=str(row["id"]),
            timestamp=float(row["ts"]),
            location_label=row["short_label"],
            text=text,
        )

    loc: MessageLocation | None = None
    if row["lat"] is not None and row["lon"] is not None and row["short_label"]:
        loc = MessageLocation(
            lat=float(row["lat"]),
            lon=float(row["lon"]),
            short_label=str(row["short_label"]),
        )
    lens: LensSummary | None = None
    if row["lens_id"] and row["lens_name"]:
        lens = LensSummary(id=str(row["lens_id"]), name=str(row["lens_name"]))

    raw_queries = _safe_json_loads(row["search_queries_json"], [])
    queries = [str(q) for q in raw_queries] if isinstance(raw_queries, list) else []

    audio_url: str | None = row["audio_url"]
    if audio_url and audio_dir is not None and not (audio_dir / Path(audio_url).name).exists():
        audio_url = None

    msg_type = str(row["type"])
    return AssistantMessage(
        id=str(row["id"]),
        type="narration" if msg_type == "narration" else "chat_reply",
        timestamp=float(row["ts"]),
        location=loc,
        lens=lens,
        reason=_parse_stored_reason(row["reason"]),
        model=str(row["model"] or ""),
        text=text,
        audio_url=audio_url,
        sources=_parse_grounding_sources(row["sources_json"]),
        search_queries=queries,
    )


def _append_gemini_turn(contents: list[GeminiContent], row: sqlite3.Row) -> None:
    role = str(row["role"])
    text = str(row["text"])
    prompt_text = row["prompt_text"]

    if role == "user":
        user_prompt = str(prompt_text) if prompt_text else format_user_chat_prompt(text)
        contents.append(GeminiContent(role="user", parts=[GeminiPart(text=user_prompt)]))
        return

    if str(row["type"]) == "narration":
        narration_prompt = (
            str(prompt_text) if prompt_text else format_location_trigger_header(row["short_label"])
        )
        contents.append(GeminiContent(role="user", parts=[GeminiPart(text=narration_prompt)]))
    contents.append(GeminiContent(role="model", parts=[GeminiPart(text=text)]))


def _row_to_trigger_location(row: sqlite3.Row) -> TriggerLocation | None:
    if (
        row["last_trigger_lat"] is None
        or row["last_trigger_lon"] is None
        or not row["last_trigger_label"]
    ):
        return None
    return TriggerLocation(
        lat=float(row["last_trigger_lat"]),
        lon=float(row["last_trigger_lon"]),
        short_label=str(row["last_trigger_label"]),
        timestamp=float(row["last_trigger_ts"] or row["last_active_at"]),
    )


def _row_to_profile(row: sqlite3.Row) -> ProfileRecord:
    return ProfileRecord(
        profile_id=str(row["profile_id"]),
        has_custom_config=row["config_json"] is not None,
        created_at=float(row["created_at"]),
        updated_at=float(row["updated_at"]),
    )


class HearDB:
    """Thread-safe SQLite store (WAL mode) for profiles, sessions, messages, and events."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.RLock()
        self._conn: sqlite3.Connection | None = None
        self._profile_ids_cache: frozenset[str] | None = None

    def _connect(self) -> sqlite3.Connection:
        if self._conn is not None:
            return self._conn
        self.path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.path), check_same_thread=False, timeout=5.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA busy_timeout=5000;")
        conn.execute("PRAGMA foreign_keys=ON;")
        self._migrate(conn)
        self._conn = conn
        return conn

    def _migrate(self, conn: sqlite3.Connection) -> None:
        row = conn.execute("PRAGMA user_version;").fetchone()
        version = int(row[0]) if row else 0
        if version < 2:
            if version == 1:
                # Fresh-slate recreate for incompatible v1 schema
                conn.executescript(
                    """
                    PRAGMA foreign_keys=OFF;
                    DROP TABLE IF EXISTS config_overrides;
                    DROP TABLE IF EXISTS location_samples;
                    DROP TABLE IF EXISTS events;
                    DROP TABLE IF EXISTS messages_fts;
                    DROP TABLE IF EXISTS messages;
                    DROP TABLE IF EXISTS sessions;
                    DROP TABLE IF EXISTS profiles;
                    PRAGMA foreign_keys=ON;
                    """
                )
            conn.executescript(_SCHEMA_SQL)
            conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION};")
            conn.commit()

    def init(self) -> None:
        with self._lock:
            self._connect()

    def close(self) -> None:
        with self._lock:
            self._profile_ids_cache = None
            if self._conn is not None:
                try:
                    self._conn.commit()
                finally:
                    self._conn.close()
                    self._conn = None

    # ------------------------------------------------------------------
    # Profiles & per-profile configs
    # ------------------------------------------------------------------
    def list_profiles(self) -> list[ProfileRecord]:
        with self._lock:
            conn = self._connect()
            rows = conn.execute(
                """
                SELECT profile_id, config_json, created_at, updated_at
                FROM profiles
                ORDER BY profile_id ASC
                """
            ).fetchall()
            return [_row_to_profile(r) for r in rows]

    def profile_exists(self, profile_id: str) -> bool:
        cached = self._profile_ids_cache
        if cached is not None:
            return profile_id in cached
        with self._lock:
            if self._profile_ids_cache is None:
                conn = self._connect()
                rows = conn.execute("SELECT profile_id FROM profiles").fetchall()
                self._profile_ids_cache = frozenset(str(r["profile_id"]) for r in rows)
            return profile_id in self._profile_ids_cache

    def create_profile(
        self,
        profile_id: str,
        *,
        clone_from: str | None = None,
    ) -> ProfileRecord:
        now = time.time()
        with self._lock:
            conn = self._connect()
            with conn:
                existing = conn.execute(
                    "SELECT 1 FROM profiles WHERE profile_id = ?",
                    (profile_id,),
                ).fetchone()
                if existing is not None:
                    raise ProfileAlreadyExistsError(f"Profile '{profile_id}' already exists.")

                config_json: str | None = None
                if clone_from is not None:
                    src = conn.execute(
                        "SELECT config_json FROM profiles WHERE profile_id = ?",
                        (clone_from,),
                    ).fetchone()
                    if src is None:
                        raise ProfileNotFoundError(f"Source profile '{clone_from}' not found.")
                    config_json = src["config_json"]

                conn.execute(
                    """
                    INSERT INTO profiles (profile_id, config_json, created_at, updated_at)
                    VALUES (?, ?, ?, ?)
                    """,
                    (profile_id, config_json, now, now),
                )
            if self._profile_ids_cache is not None:
                self._profile_ids_cache = self._profile_ids_cache | {profile_id}
            return ProfileRecord(
                profile_id=profile_id,
                has_custom_config=config_json is not None,
                created_at=now,
                updated_at=now,
            )

    def delete_profile(self, profile_id: str) -> bool:
        now = time.time()
        with self._lock:
            conn = self._connect()
            with conn:
                cur = conn.execute(
                    "DELETE FROM profiles WHERE profile_id = ?",
                    (profile_id,),
                )
                deleted = cur.rowcount > 0
                if deleted:
                    conn.execute(
                        """
                        UPDATE sessions
                        SET is_active = 0, last_active_at = ?
                        WHERE owner_id = ? AND is_active = 1
                        """,
                        (now, f"profile:{profile_id}"),
                    )
            if deleted and self._profile_ids_cache is not None:
                self._profile_ids_cache = self._profile_ids_cache - {profile_id}
            return deleted

    def load_profile_config_overrides(self, profile_id: str) -> dict[str, Any] | None:
        """Load the raw sparse override dict persisted for a profile, or None if unset."""
        with self._lock:
            conn = self._connect()
            row = conn.execute(
                "SELECT config_json FROM profiles WHERE profile_id = ?",
                (profile_id,),
            ).fetchone()
            if row is None or row["config_json"] is None:
                return None
            data = _safe_json_loads(row["config_json"], None)
            if not isinstance(data, dict) or not data:
                return None
            return data

    def save_profile_config_overrides(
        self,
        profile_id: str,
        overrides: dict[str, Any] | None,
        *,
        updated_at: float | None = None,
    ) -> float:
        """Persist a sparse override dict (or NULL when empty) for an existing profile."""
        ts = updated_at if updated_at is not None else time.time()
        serialized = json.dumps(overrides) if overrides else None
        with self._lock:
            conn = self._connect()
            with conn:
                cur = conn.execute(
                    """
                    UPDATE profiles
                    SET config_json = ?, updated_at = ?
                    WHERE profile_id = ?
                    """,
                    (serialized, ts, profile_id),
                )
                if cur.rowcount == 0:
                    raise ProfileNotFoundError(f"Profile '{profile_id}' not found.")
        return ts

    def load_profile_config(self, profile_id: str) -> AppConfig | None:
        data = self.load_profile_config_overrides(profile_id)
        if data is None:
            return None
        return AppConfig.model_validate(data)

    def save_profile_config(
        self,
        profile_id: str,
        config: AppConfig,
        *,
        updated_at: float | None = None,
    ) -> float:
        return self.save_profile_config_overrides(
            profile_id,
            config.model_dump(),
            updated_at=updated_at,
        )

    def reset_profile_config(
        self,
        profile_id: str,
        *,
        updated_at: float | None = None,
    ) -> float:
        ts = updated_at if updated_at is not None else time.time()
        with self._lock:
            conn = self._connect()
            with conn:
                cur = conn.execute(
                    """
                    UPDATE profiles
                    SET config_json = NULL, updated_at = ?
                    WHERE profile_id = ?
                    """,
                    (ts, profile_id),
                )
                if cur.rowcount == 0:
                    raise ProfileNotFoundError(f"Profile '{profile_id}' not found.")
        return ts

    # ------------------------------------------------------------------
    # Sessions & messages
    # ------------------------------------------------------------------
    @staticmethod
    def _upsert_session_in_tx(
        conn: sqlite3.Connection,
        session: SessionSnapshot,
        *,
        is_active: bool = True,
    ) -> None:
        trig_loc = session.last_trigger_location
        conn.execute(
            """
            INSERT INTO sessions (
                session_id, owner_id, profile_id, started_at, last_active_at, is_active,
                last_trigger_lat, last_trigger_lon, last_trigger_label, last_trigger_ts,
                last_audio_ended_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(session_id) DO UPDATE SET
                last_active_at = excluded.last_active_at,
                is_active = excluded.is_active,
                last_trigger_lat = excluded.last_trigger_lat,
                last_trigger_lon = excluded.last_trigger_lon,
                last_trigger_label = excluded.last_trigger_label,
                last_trigger_ts = excluded.last_trigger_ts,
                last_audio_ended_at = excluded.last_audio_ended_at
            """,
            (
                session.session_id,
                session.owner_id,
                session.profile_id,
                session.started_at,
                session.last_active_at,
                1 if is_active else 0,
                trig_loc.lat if trig_loc else None,
                trig_loc.lon if trig_loc else None,
                trig_loc.short_label if trig_loc else None,
                session.last_trigger_time
                if session.last_trigger_time is not None
                else (trig_loc.timestamp if trig_loc else None),
                session.last_audio_ended_at,
            ),
        )

    def mark_session_inactive(self, session_id: str) -> None:
        if not session_id:
            return
        with self._lock:
            conn = self._connect()
            with conn:
                conn.execute(
                    "UPDATE sessions SET is_active = 0, last_active_at = ? WHERE session_id = ?",
                    (time.time(), session_id),
                )

    def update_last_audio_ended_at(self, session_id: str, ts: float) -> None:
        if not session_id:
            return
        with self._lock:
            conn = self._connect()
            with conn:
                conn.execute(
                    """
                    UPDATE sessions
                    SET last_audio_ended_at = ?, last_active_at = ?
                    WHERE session_id = ?
                    """,
                    (ts, ts, session_id),
                )

    def save_narration_turn(
        self,
        *,
        session: SessionSnapshot,
        message: AssistantMessage,
        prompt_text: str,
        llm_latency_ms: int | None = None,
        tts_latency_ms: int | None = None,
        era: str | None = None,
        scale: str | None = None,
        topic_summary: str | None = None,
        entities: list[str] | None = None,
    ) -> None:
        with self._lock:
            conn = self._connect()
            with conn:
                self._upsert_session_in_tx(conn, session, is_active=True)
                self._insert_assistant_message_in_tx(
                    conn,
                    session_id=session.session_id,
                    owner_id=session.owner_id,
                    profile_id=session.profile_id,
                    message=message,
                    prompt_text=prompt_text,
                    llm_latency_ms=llm_latency_ms,
                    tts_latency_ms=tts_latency_ms,
                    era=era,
                    scale=scale,
                    topic_summary=topic_summary,
                    entities=entities or [],
                )

    def save_chat_turn(
        self,
        *,
        session: SessionSnapshot,
        user_message: UserChatMessage,
        assistant_message: AssistantMessage,
        prompt_text: str,
        lat: float | None = None,
        lon: float | None = None,
        llm_latency_ms: int | None = None,
        tts_latency_ms: int | None = None,
    ) -> None:
        with self._lock:
            conn = self._connect()
            with conn:
                self._upsert_session_in_tx(conn, session, is_active=True)
                conn.execute(
                    """
                    INSERT OR REPLACE INTO messages (
                        id, session_id, owner_id, profile_id, role, type, ts, lat, lon,
                        short_label, text, prompt_text
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        user_message.id,
                        session.session_id,
                        session.owner_id,
                        session.profile_id,
                        user_message.role,
                        user_message.type,
                        user_message.timestamp,
                        lat,
                        lon,
                        user_message.location_label,
                        user_message.text,
                        prompt_text,
                    ),
                )
                self._insert_assistant_message_in_tx(
                    conn,
                    session_id=session.session_id,
                    owner_id=session.owner_id,
                    profile_id=session.profile_id,
                    message=assistant_message,
                    prompt_text=None,
                    llm_latency_ms=llm_latency_ms,
                    tts_latency_ms=tts_latency_ms,
                    era=None,
                    scale=None,
                    topic_summary=None,
                    entities=[],
                )

    @staticmethod
    def _insert_assistant_message_in_tx(
        conn: sqlite3.Connection,
        *,
        session_id: str,
        owner_id: str,
        profile_id: str | None,
        message: AssistantMessage,
        prompt_text: str | None,
        llm_latency_ms: int | None,
        tts_latency_ms: int | None,
        era: str | None,
        scale: str | None,
        topic_summary: str | None,
        entities: list[str],
    ) -> None:
        loc = message.location
        conn.execute(
            """
            INSERT OR REPLACE INTO messages (
                id, session_id, owner_id, profile_id, role, type, ts,
                lat, lon, short_label,
                lens_id, lens_name, era, scale, topic_summary, entities_json,
                reason, model, text, prompt_text, audio_url,
                sources_json, search_queries_json, llm_latency_ms, tts_latency_ms
            ) VALUES (
                ?, ?, ?, ?, ?, ?, ?,
                ?, ?, ?,
                ?, ?, ?, ?, ?, ?,
                ?, ?, ?, ?, ?,
                ?, ?, ?, ?
            )
            """,
            (
                message.id,
                session_id,
                owner_id,
                profile_id,
                message.role,
                message.type,
                message.timestamp,
                loc.lat if loc else None,
                loc.lon if loc else None,
                loc.short_label if loc else None,
                message.lens.id if message.lens else None,
                message.lens.name if message.lens else None,
                era,
                scale,
                topic_summary,
                json.dumps(entities),
                message.reason,
                message.model,
                message.text,
                prompt_text,
                message.audio_url,
                json.dumps([s.model_dump() for s in message.sources]),
                json.dumps(message.search_queries),
                llm_latency_ms,
                tts_latency_ms,
            ),
        )

    def load_latest_active_session(
        self, owner_id: str, *, audio_dir: Path | None = None
    ) -> PersistedSessionState | None:
        with self._lock:
            conn = self._connect()
            row = conn.execute(
                """
                SELECT * FROM sessions
                WHERE owner_id = ? AND is_active = 1
                ORDER BY last_active_at DESC
                LIMIT 1
                """,
                (owner_id,),
            ).fetchone()
            if row is None:
                return None

            session_id = str(row["session_id"])
            msg_rows = conn.execute(
                "SELECT * FROM messages WHERE session_id = ? ORDER BY seq ASC",
                (session_id,),
            ).fetchall()

            ui_messages: list[UIMessage] = []
            gemini_contents: list[GeminiContent] = []
            for msg_row in msg_rows:
                ui_messages.append(_row_to_ui_message(msg_row, audio_dir=audio_dir))
                _append_gemini_turn(gemini_contents, msg_row)

            return PersistedSessionState(
                session_id=session_id,
                owner_id=owner_id,
                profile_id=row["profile_id"],
                started_at=float(row["started_at"]),
                last_active_at=float(row["last_active_at"]),
                last_trigger_location=_row_to_trigger_location(row),
                last_trigger_time=(
                    float(row["last_trigger_ts"]) if row["last_trigger_ts"] is not None else None
                ),
                last_audio_ended_at=(
                    float(row["last_audio_ended_at"])
                    if row["last_audio_ended_at"] is not None
                    else None
                ),
                ui_messages=ui_messages,
                gemini_contents=gemini_contents,
            )

    def record_location_sample(
        self,
        *,
        session_id: str,
        owner_id: str,
        profile_id: str | None = None,
        device_id: str | None = None,
        started_at: float,
        ts: float,
        lat: float,
        lon: float,
        accuracy: float | None = None,
        heading: float | None = None,
        speed: float | None = None,
        short_label: str | None = None,
    ) -> None:
        with self._lock:
            conn = self._connect()
            with conn:
                conn.execute(
                    """
                    INSERT OR IGNORE INTO sessions (
                        session_id, owner_id, profile_id, started_at, last_active_at, is_active
                    ) VALUES (?, ?, ?, ?, ?, 1)
                    """,
                    (session_id, owner_id, profile_id, started_at, ts),
                )
                conn.execute(
                    "UPDATE sessions SET last_active_at = ? WHERE session_id = ?",
                    (ts, session_id),
                )
                conn.execute(
                    """
                    INSERT INTO location_samples (
                        session_id, owner_id, profile_id, device_id, ts,
                        lat, lon, accuracy, heading, speed, short_label
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        session_id,
                        owner_id,
                        profile_id,
                        device_id,
                        ts,
                        lat,
                        lon,
                        accuracy,
                        heading,
                        speed,
                        short_label,
                    ),
                )

    def record_event(
        self,
        *,
        source: EventSource,
        level: EventLevel,
        event_type: BackendEventType | str,
        payload: dict[str, Any] | None = None,
        session_id: str | None = None,
        owner_id: str | None = None,
        profile_id: str | None = None,
        device_id: str | None = None,
        ts: float | None = None,
    ) -> None:
        self.record_events_batch(
            [
                EventRecord(
                    ts=ts if ts is not None else time.time(),
                    source=source,
                    level=level,
                    session_id=session_id,
                    owner_id=owner_id,
                    profile_id=profile_id,
                    device_id=device_id,
                    event_type=event_type,
                    payload=payload or {},
                )
            ]
        )

    def record_events_batch(self, items: Sequence[EventRecord]) -> int:
        if not items:
            return 0
        now = time.time()
        rows: list[
            tuple[float, str, str, str | None, str | None, str | None, str | None, str, str]
        ] = [
            (
                _normalize_event_ts(item.ts, now),
                str(item.source),
                str(item.level),
                item.session_id or None,
                item.owner_id or None,
                item.profile_id or None,
                item.device_id or None,
                str(item.event_type) or "unknown",
                _serialize_event_payload(item.payload),
            )
            for item in items
        ]
        with self._lock:
            conn = self._connect()
            with conn:
                conn.executemany(
                    """
                    INSERT INTO events (
                        ts, source, level, session_id, owner_id, profile_id, device_id,
                        event_type, payload_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    rows,
                )
        return len(rows)

    def prune_old_events(self, max_age_days: int = 30) -> int:
        cutoff = time.time() - max_age_days * 86400.0
        with self._lock:
            conn = self._connect()
            with conn:
                cur = conn.execute("DELETE FROM events WHERE ts < ?", (cutoff,))
                return cur.rowcount

    def search_messages(
        self,
        query: str,
        *,
        owner_id: str | None = None,
        profile_id: str | None = None,
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        clauses = ["messages_fts MATCH ?"]
        params: list[Any] = [query]
        if owner_id:
            clauses.append("m.owner_id = ?")
            params.append(owner_id)
        if profile_id:
            clauses.append("m.profile_id = ?")
            params.append(profile_id)
        params.append(limit)
        with self._lock:
            conn = self._connect()
            rows = conn.execute(
                f"""
                SELECT m.id, m.session_id, m.owner_id, m.profile_id, m.role, m.type, m.ts,
                       m.short_label, m.lens_name, m.text
                FROM messages_fts f
                JOIN messages m ON m.seq = f.rowid
                WHERE {" AND ".join(clauses)}
                ORDER BY m.ts DESC
                LIMIT ?
                """,
                params,
            ).fetchall()
            return [dict(r) for r in rows]

    def get_recent_events(
        self,
        *,
        owner_id: str | None = None,
        profile_id: str | None = None,
        device_id: str | None = None,
        session_id: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if owner_id:
            clauses.append("owner_id = ?")
            params.append(owner_id)
        if profile_id:
            clauses.append("profile_id = ?")
            params.append(profile_id)
        if device_id:
            clauses.append("device_id = ?")
            params.append(device_id)
        if session_id:
            clauses.append("session_id = ?")
            params.append(session_id)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(limit)
        with self._lock:
            conn = self._connect()
            rows = conn.execute(
                f"SELECT * FROM events {where} ORDER BY ts DESC, id DESC LIMIT ?",
                params,
            ).fetchall()
            result: list[dict[str, Any]] = []
            for r in rows:
                d = dict(r)
                d["payload"] = _safe_json_loads(d.pop("payload_json", "{}"), {})
                result.append(d)
            return result

    def find_nearby_topics(
        self,
        owner_id: str,
        lat: float,
        lon: float,
        *,
        exclude_session_id: str | None = None,
        exclude_message_ids: Collection[str] = (),
        max_radius_meters: float = 1500.0,
        max_age_seconds: float = 30.0 * 86400.0,
        limit: int = 10,
        now: float | None = None,
    ) -> list[NearbyTopic]:
        """Return up to `limit` nearest recent narration topic summaries for `owner_id`."""
        if limit <= 0 or max_radius_meters <= 0.0 or max_age_seconds <= 0.0:
            return []

        ref_ts = now if now is not None else time.time()
        min_ts = ref_ts - max_age_seconds

        # Coarse degree bounding box for the SQLite geo index before exact Haversine filtering
        lat_delta = max_radius_meters / 111_320.0
        min_lat = max(-90.0, lat - lat_delta)
        max_lat = min(90.0, lat + lat_delta)
        cos_lat = max(0.01, math.cos(math.radians(lat)))
        lon_delta = min(180.0, max_radius_meters / (111_320.0 * cos_lat))

        clauses = [
            "owner_id = ?",
            "type = 'narration'",
            "lat IS NOT NULL",
            "lon IS NOT NULL",
            "lat BETWEEN ? AND ?",
            "ts >= ?",
            "topic_summary IS NOT NULL",
            "TRIM(topic_summary) != ''",
        ]
        params: list[object] = [owner_id, min_lat, max_lat, min_ts]

        # Skip SQL longitude bounds near the antimeridian so wrap-around points aren't dropped
        if lon - lon_delta >= -180.0 and lon + lon_delta <= 180.0:
            clauses.append("lon BETWEEN ? AND ?")
            params.extend([lon - lon_delta, lon + lon_delta])

        if exclude_session_id:
            clauses.append("session_id != ?")
            params.append(exclude_session_id)

        excluded_ids = set(exclude_message_ids)
        with self._lock:
            conn = self._connect()
            rows = conn.execute(
                f"""
                SELECT id, topic_summary, lat, lon, ts, short_label
                FROM messages
                WHERE {" AND ".join(clauses)}
                """,
                params,
            ).fetchall()

        matches: list[NearbyTopic] = []
        for row in rows:
            msg_id = str(row["id"])
            if msg_id in excluded_ids:
                continue
            row_lat = float(row["lat"])
            row_lon = float(row["lon"])
            dist_m = _haversine_meters(lat, lon, row_lat, row_lon)
            if dist_m > max_radius_meters:
                continue
            summary = str(row["topic_summary"]).strip()
            if not summary:
                continue
            matches.append(
                NearbyTopic(
                    message_id=msg_id,
                    topic_summary=summary,
                    lat=row_lat,
                    lon=row_lon,
                    ts=float(row["ts"]),
                    distance_m=dist_m,
                    short_label=row["short_label"],
                )
            )

        matches.sort(key=lambda item: (item.distance_m, -item.ts))
        return matches[:limit]

    def list_narrations_missing_topic_summary(
        self,
        *,
        max_age_seconds: float | None = None,
        owner_id: str | None = None,
        limit: int | None = None,
        now: float | None = None,
    ) -> list[NarrationTopicCandidate]:
        """Return past narration rows whose `topic_summary` is unset, newest first."""
        clauses = [
            "type = 'narration'",
            "(topic_summary IS NULL OR TRIM(topic_summary) = '')",
            "TRIM(text) != ''",
        ]
        params: list[object] = []
        if max_age_seconds is not None:
            ref_ts = now if now is not None else time.time()
            clauses.append("ts >= ?")
            params.append(ref_ts - max_age_seconds)
        if owner_id:
            clauses.append("owner_id = ?")
            params.append(owner_id)

        limit_clause = ""
        if limit is not None:
            limit_clause = " LIMIT ?"
            params.append(limit)

        with self._lock:
            conn = self._connect()
            rows = conn.execute(
                f"""
                SELECT id, owner_id, ts, short_label, lens_id, text
                FROM messages
                WHERE {" AND ".join(clauses)}
                ORDER BY ts DESC{limit_clause}
                """,
                params,
            ).fetchall()

        return [
            NarrationTopicCandidate(
                message_id=str(row["id"]),
                owner_id=str(row["owner_id"]),
                ts=float(row["ts"]),
                short_label=row["short_label"],
                lens_id=row["lens_id"],
                text=str(row["text"]),
            )
            for row in rows
        ]

    def update_topic_summary(self, message_id: str, topic_summary: str) -> bool:
        """Persist a cleaned `topic_summary` onto an existing message row."""
        cleaned = topic_summary.strip()
        if not message_id or not cleaned:
            return False
        with self._lock:
            conn = self._connect()
            with conn:
                cur = conn.execute(
                    "UPDATE messages SET topic_summary = ? WHERE id = ?",
                    (cleaned, message_id),
                )
                return cur.rowcount > 0
