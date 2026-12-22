from __future__ import annotations

import asyncio
import random
import re
import time
import uuid
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, Protocol

from hear.db import (
    HearDB,
    NearbyTopic,
    PersistedSessionState,
    SessionSnapshot,
    format_location_trigger_header,
    format_user_chat_prompt,
)
from hear.geo import (
    angular_diff_degrees,
    bearing_between,
    compass_bearing_label,
    haversine_meters,
    project_point,
)
from hear.logging_utils import EventLogger, bind_event_context, get_logger
from hear.models.config import AppConfig, LensConfig
from hear.models.events import BackendEventType
from hear.models.gemini import GeminiContent, GeminiPart, GeminiTextResult
from hear.models.geo import GeoContext
from hear.models.session import (
    AssistantMessage,
    CurrentLocation,
    LensSummary,
    MessageLocation,
    TriggerCause,
    TriggerLocation,
    TriggerReason,
    TriggerStatus,
    UIMessage,
    UserChatMessage,
)
from hear.weather import WeatherContext, format_local_context_line

# LRU cap on concurrent in-memory WalkSession instances
MAX_ACTIVE_SESSIONS = 64
# Max distinct devices tracked per session
MAX_TRACKED_DEVICES_PER_SESSION = 32

# Min paused time (seconds) before a mid-clip pause hold can expire
PAUSE_HOLD_MAX_SECONDS = 180.0
# Min distance walked while paused (meters) to expire a pause hold
PAUSE_HOLD_MAX_DISTANCE_METERS = 150.0
# Short cooldown after an opening chat turn before the first narration triggers
INITIAL_LOCATION_CHAT_GRACE_SECONDS = 15.0

# Always persist a GPS sample after moving at least this far (meters)
LOCATION_SAMPLE_MIN_DISTANCE_METERS = 20.0
# Persist a stationary GPS heartbeat after this many seconds
LOCATION_SAMPLE_MIN_INTERVAL_SECONDS = 30.0

# Minimum walking speed (m/s, ~2.5 km/h) required to project forward
PROJECTION_MIN_SPEED_MPS = 0.7
# Skip projection if the computed lookahead distance is smaller than this (meters)
PROJECTION_MIN_DISTANCE_METERS = 12.0
# Cap forward projection distance (meters) to avoid overshooting junctions/corners
PROJECTION_MAX_DISTANCE_METERS = 55.0
# Initial EMA seed for combined LLM + TTS generation latency (seconds)
PROJECTION_DEFAULT_GEN_SECONDS = 18.0
# Extra lead time (seconds) added to generation EMA so landmarks sit ahead during the opening line
PROJECTION_OPENING_BUFFER_SECONDS = 4.0
# Lower clamp on effective lookahead window (seconds)
PROJECTION_MIN_GEN_SECONDS = 12.0
# Upper clamp on effective lookahead window (seconds)
PROJECTION_MAX_GEN_SECONDS = 34.0
# Skip projection if instantaneous heading diverges from recent path by more than this (degrees)
PROJECTION_MAX_TURN_DIFF_DEGREES = 45.0
# Min distance between fixes (meters) to estimate recent walking path bearing
PROJECTION_PATH_MIN_DISTANCE_METERS = 10.0
# Ignore fixes older than this (seconds) when estimating recent path bearing
PROJECTION_PATH_MAX_AGE_SECONDS = 45.0
# Rolling window of recent GPS fixes kept per device for turn detection
_RECENT_FIXES_MAX = 6
# Trigger reasons that should not project forward (stationary or user-anchored)
_NO_PROJECTION_REASONS = frozenset(
    {TriggerReason.INITIAL_LOCATION, TriggerReason.MANUAL, TriggerReason.MAX_SILENCE}
)

# Number of lens options offered to the model per narration turn
MAX_CANDIDATE_LENSES = 3
# Consecutive stops on one lens before forcing a fresh chapter
MAX_LENS_STREAK = 3
# Distinct recently chosen lenses excluded when sampling fresh options
_RECENT_LENS_COOLDOWN = 3
# Max nearby past topic summaries injected into a single narration prompt
NEARBY_TOPICS_MAX_COUNT = 10
# Lookback window (days) for cross-session nearby topic deduplication
NEARBY_TOPICS_LOOKBACK_DAYS = 30
# Sanity-check distance cap (meters) for cross-session nearby topic lookups
NEARBY_TOPICS_MAX_RADIUS_METERS = 1500.0
# Max character length persisted for a single topic summary
MAX_TOPIC_SUMMARY_CHARS = 180
_SAFE_ID_RE = re.compile(r"[^a-z0-9_-]+")
_LENS_HEADER_RE = re.compile(
    r"^\s*(?:[*_`#>\s]*)LENS(?:\s+ID)?\s*:\s*(.+?)\s*$",
    re.IGNORECASE,
)
_TOPIC_HEADER_RE = re.compile(
    r"^\s*(?:[*_`#>\s]*)TOPIC(?:\s+SUMMARY)?\s*:\s*(.+?)\s*$",
    re.IGNORECASE,
)
_OWNER_PROFILE_PREFIX = "profile:"
_OWNER_ANON_PREFIX = "anon:"
logger = get_logger(__name__)


class SessionBusyError(Exception):
    """Raised when a narration or chat generation turn is already in progress."""


PhaseCallback = Callable[[str, dict[str, Any]], Awaitable[None]]


@dataclass(frozen=True)
class TurnResult:
    llm: GeminiTextResult
    audio_url: str | None
    timestamp: float
    llm_latency_ms: int
    tts_latency_ms: int | None


@dataclass(frozen=True)
class LensMenu:
    candidates: list[LensConfig]
    current_lens: LensConfig | None = None
    current_streak: int = 0


@dataclass(frozen=True)
class ProjectedLocation:
    # Projected latitude ahead of the current GPS fix
    lat: float
    # Projected longitude ahead of the current GPS fix
    lon: float
    # Lookahead distance projected forward (meters)
    distance_m: float
    # Compass heading used for projection (degrees, 0=N)
    heading: float
    # Current walking speed at trigger time (m/s)
    speed_mps: float
    # Effective lookahead window used for projection, including opening buffer (seconds)
    lookahead_s: float
    # Reverse-geocoded address context at the projected point
    geo: GeoContext | None = None


@dataclass
class DevicePlaybackState:
    auto_trigger_enabled: bool = False
    is_playing_audio: bool = False
    is_paused_audio: bool = False
    paused_at: float | None = None
    paused_location: tuple[float, float] | None = None
    current_location: CurrentLocation | None = None
    # Last N (lat, lon, ts) GPS readings for turn detection
    recent_fixes: list[tuple[float, float, float]] = field(default_factory=list)
    last_seen_at: float = 0.0


class TextAndTtsClient(Protocol):
    async def generate_text(
        self,
        contents: list[GeminiContent],
        system_prompt: str,
        model: str,
        enable_google_search: bool = True,
        thinking_level: str | None = None,
    ) -> GeminiTextResult: ...

    async def generate_tts(
        self,
        text: str,
        tts_model: str = "gemini-3.8-flash-lite-tts",
        voice_name: str = "Charon",
        style_prompt: str = "",
        language_code: str = "en-GB",
    ) -> str | None: ...


def sanitize_device_id(raw_device_id: str | None) -> str:
    if not raw_device_id:
        return "default"
    cleaned = _SAFE_ID_RE.sub("", raw_device_id.strip().lower())[:48]
    return cleaned or "default"


def sanitize_profile_id(raw_profile_id: str | None) -> str | None:
    if not raw_profile_id:
        return None
    cleaned = _SAFE_ID_RE.sub("", raw_profile_id.strip().lower())[:48]
    return cleaned or None


def make_owner_id(*, profile_id: str | None = None, device_id: str = "default") -> str:
    clean_profile = sanitize_profile_id(profile_id)
    if clean_profile is not None:
        return f"{_OWNER_PROFILE_PREFIX}{clean_profile}"
    return f"{_OWNER_ANON_PREFIX}{sanitize_device_id(device_id)}"


def sanitize_owner_id(raw_owner_id: str | None) -> str:
    if not raw_owner_id:
        return make_owner_id()
    stripped = raw_owner_id.strip()
    lower = stripped.lower()
    if lower.startswith(_OWNER_PROFILE_PREFIX):
        pid = sanitize_profile_id(stripped[len(_OWNER_PROFILE_PREFIX) :])
        return f"{_OWNER_PROFILE_PREFIX}{pid}" if pid else make_owner_id()
    if lower.startswith(_OWNER_ANON_PREFIX):
        did = sanitize_device_id(stripped[len(_OWNER_ANON_PREFIX) :])
        return f"{_OWNER_ANON_PREFIX}{did}"
    return f"{_OWNER_ANON_PREFIX}{sanitize_device_id(stripped)}"


def owner_display_tag(owner_id: str) -> str:
    if owner_id.startswith(_OWNER_PROFILE_PREFIX):
        return owner_id[len(_OWNER_PROFILE_PREFIX) :]
    if owner_id.startswith(_OWNER_ANON_PREFIX):
        return owner_id[len(_OWNER_ANON_PREFIX) :]
    return owner_id


class WalkSession:
    def __init__(
        self,
        owner_id: str = "anon:default",
        *,
        profile_id: str | None = None,
        store: HearDB | None = None,
        gemini: TextAndTtsClient | None = None,
        event_logger: EventLogger | None = None,
    ) -> None:
        resolved_profile = sanitize_profile_id(profile_id)
        if resolved_profile is not None and owner_id == "anon:default":
            self.owner_id = make_owner_id(profile_id=resolved_profile)
            self.profile_id: str | None = resolved_profile
        else:
            self.owner_id = sanitize_owner_id(owner_id)
            if resolved_profile is not None:
                self.profile_id = resolved_profile
            elif self.owner_id.startswith(_OWNER_PROFILE_PREFIX):
                self.profile_id = self.owner_id[len(_OWNER_PROFILE_PREFIX) :]
            else:
                self.profile_id = None

        self._store: HearDB | None = store
        self._gemini: TextAndTtsClient | None = gemini
        self._events: EventLogger = (
            event_logger if event_logger is not None else EventLogger(store=store)
        )
        self.lock = asyncio.Lock()
        self.session_id: str = ""
        self.started_at: float = 0.0
        self.last_active_at: float = time.time()
        self.gemini_contents: list[GeminiContent] = []
        self.ui_messages: list[UIMessage] = []
        self.current_location: CurrentLocation | None = None
        self.last_trigger_location: TriggerLocation | None = None
        self.last_trigger_time: float | None = None
        self.last_audio_ended_at: float | None = None
        self.is_generating: bool = False
        self._device_playback: dict[str, DevicePlaybackState] = {}
        self._last_recorded_loc: tuple[float, float, float] | None = None
        self._gen_latency_ema_s: float = PROJECTION_DEFAULT_GEN_SECONDS
        # Past topic message IDs already injected into this walk's conversation context
        self._injected_topic_ids: set[str] = set()
        self.reset(persist_deactivate=False)

    @classmethod
    def from_persisted(
        cls,
        persisted: PersistedSessionState,
        *,
        store: HearDB | None = None,
        gemini: TextAndTtsClient | None = None,
        event_logger: EventLogger | None = None,
    ) -> WalkSession:
        session = cls(
            owner_id=persisted.owner_id,
            profile_id=persisted.profile_id,
            store=store,
            gemini=gemini,
            event_logger=event_logger,
        )
        session.session_id = persisted.session_id
        session.started_at = persisted.started_at
        session.last_active_at = persisted.last_active_at
        session.last_trigger_location = persisted.last_trigger_location
        session.last_trigger_time = persisted.last_trigger_time
        session.last_audio_ended_at = persisted.last_audio_ended_at
        session.ui_messages = list(persisted.ui_messages)
        session.gemini_contents = list(persisted.gemini_contents)
        return session

    def reset(self, *, persist_deactivate: bool = True) -> None:
        previous_id = self.session_id
        if persist_deactivate and previous_id and self._store is not None:
            self._store.mark_session_inactive(previous_id)

        ts = datetime.now(UTC).strftime("%Y%m%d_%H%M%S")
        suffix = owner_display_tag(self.owner_id)[:8]
        tag = uuid.uuid4().hex[:6]
        self.session_id = f"{ts}_{suffix}_{tag}" if suffix != "default" else f"{ts}_{tag}"
        self.started_at = time.time()
        self.last_active_at = self.started_at
        self.gemini_contents = []
        self.ui_messages = []
        self.current_location = None
        self.last_trigger_location = None
        self.last_trigger_time = None
        self.last_audio_ended_at = None
        self.is_generating = False
        self._device_playback = {
            dev_id: DevicePlaybackState(
                auto_trigger_enabled=pb.auto_trigger_enabled,
                last_seen_at=pb.last_seen_at,
            )
            for dev_id, pb in self._device_playback.items()
        }
        self._last_recorded_loc = None
        self._injected_topic_ids = set()

    async def reset_async(self) -> str:
        """Mark the previous session inactive off the event loop, then reset in-memory state."""
        previous_id = self.session_id
        if previous_id and self._store is not None:
            await asyncio.to_thread(self._store.mark_session_inactive, previous_id)
        self.reset(persist_deactivate=False)
        return previous_id

    def _get_device_playback(self, device_id: str, *, now: float) -> DevicePlaybackState:
        key = sanitize_device_id(device_id)
        state = self._device_playback.get(key)
        if state is None:
            if len(self._device_playback) >= MAX_TRACKED_DEVICES_PER_SESSION:
                oldest = min(
                    self._device_playback,
                    key=lambda k: self._device_playback[k].last_seen_at,
                )
                self._device_playback.pop(oldest, None)
            state = DevicePlaybackState(last_seen_at=now)
            self._device_playback[key] = state
        else:
            state.last_seen_at = now
        return state

    def get_device_playback(self, device_id: str = "default") -> DevicePlaybackState | None:
        return self._device_playback.get(sanitize_device_id(device_id))

    def set_device_auto_trigger(
        self, device_id: str, enabled: bool, *, now: float | None = None
    ) -> None:
        ts = now if now is not None else time.time()
        playback = self._get_device_playback(device_id, now=ts)
        playback.auto_trigger_enabled = enabled

    def update_device_location(self, loc: CurrentLocation, *, device_id: str = "default") -> None:
        self.current_location = loc
        playback = self._get_device_playback(device_id, now=loc.timestamp)
        playback.current_location = loc
        playback.recent_fixes.append((loc.lat, loc.lon, loc.timestamp))
        if len(playback.recent_fixes) > _RECENT_FIXES_MAX:
            del playback.recent_fixes[:-_RECENT_FIXES_MAX]

    def resolve_speed(self, *, device_id: str | None = None) -> float | None:
        playback = self.get_device_playback(device_id) if device_id is not None else None
        cur = (playback.current_location if playback is not None else None) or self.current_location
        return cur.speed if cur is not None else None

    def compute_projected_location(
        self,
        lat: float,
        lon: float,
        heading: float | None,
        *,
        reason: TriggerReason | None = None,
        device_id: str | None = None,
    ) -> ProjectedLocation | None:
        """Project forward along walking heading to compensate for generation latency."""
        # Require a valid compass heading and an eligible moving trigger reason.
        if heading is None or heading < 0.0 or heading > 360.0:
            return None
        if reason in _NO_PROJECTION_REASONS:
            return None

        # Only project when the user is actually walking at a steady pace.
        speed = self.resolve_speed(device_id=device_id)
        if speed is None or speed < PROJECTION_MIN_SPEED_MPS:
            return None

        # Turn check: compare instantaneous heading against the recent walking path bearing
        # over the last >=10m; skip projection if the user just turned a corner.
        playback = self.get_device_playback(device_id) if device_id is not None else None
        if playback is not None and playback.recent_fixes:
            now_ts = (
                playback.current_location.timestamp
                if playback.current_location is not None
                else time.time()
            )
            for prev_lat, prev_lon, prev_ts in reversed(playback.recent_fixes):
                if (now_ts - prev_ts) > PROJECTION_PATH_MAX_AGE_SECONDS:
                    break
                if (
                    haversine_meters(prev_lat, prev_lon, lat, lon)
                    >= PROJECTION_PATH_MIN_DISTANCE_METERS
                ):
                    path_bearing = bearing_between(prev_lat, prev_lon, lat, lon)
                    if (
                        angular_diff_degrees(heading, path_bearing)
                        > PROJECTION_MAX_TURN_DIFF_DEGREES
                    ):
                        return None
                    break

        # Scale lookahead by recent generation latency plus opening-line buffer, capped for corners.
        lookahead_s = max(
            PROJECTION_MIN_GEN_SECONDS,
            min(
                PROJECTION_MAX_GEN_SECONDS,
                self._gen_latency_ema_s + PROJECTION_OPENING_BUFFER_SECONDS,
            ),
        )
        dist_m = min(PROJECTION_MAX_DISTANCE_METERS, speed * lookahead_s)
        if dist_m < PROJECTION_MIN_DISTANCE_METERS:
            return None
        proj_lat, proj_lon = project_point(lat, lon, heading, dist_m)
        return ProjectedLocation(
            lat=proj_lat,
            lon=proj_lon,
            distance_m=dist_m,
            heading=heading,
            speed_mps=speed,
            lookahead_s=lookahead_s,
        )

    def should_record_location_sample(self, lat: float, lon: float, now: float) -> bool:
        if self._last_recorded_loc is None:
            return True
        prev_lat, prev_lon, prev_ts = self._last_recorded_loc
        if (now - prev_ts) >= LOCATION_SAMPLE_MIN_INTERVAL_SECONDS:
            return True
        return haversine_meters(prev_lat, prev_lon, lat, lon) >= LOCATION_SAMPLE_MIN_DISTANCE_METERS

    async def record_location_sample_if_needed(
        self, loc: CurrentLocation, *, device_id: str | None = None
    ) -> bool:
        if self._store is None:
            return False
        if not self.should_record_location_sample(loc.lat, loc.lon, loc.timestamp):
            return False
        self._last_recorded_loc = (loc.lat, loc.lon, loc.timestamp)
        await asyncio.to_thread(
            self._store.record_location_sample,
            session_id=self.session_id,
            owner_id=self.owner_id,
            profile_id=self.profile_id,
            device_id=sanitize_device_id(device_id) if device_id is not None else None,
            started_at=self.started_at,
            ts=loc.timestamp,
            lat=loc.lat,
            lon=loc.lon,
            accuracy=loc.accuracy,
            heading=loc.heading,
            speed=loc.speed,
            short_label=loc.short_label,
        )
        return True

    def update_audio_state(
        self,
        *,
        lat: float,
        lon: float,
        is_playing_audio: bool,
        is_paused_audio: bool = False,
        audio_just_ended: bool = False,
        auto_trigger_enabled: bool | None = None,
        device_id: str = "default",
        now: float | None = None,
    ) -> bool:
        ts = now if now is not None else time.time()
        playback = self._get_device_playback(device_id, now=ts)
        if auto_trigger_enabled is not None:
            playback.auto_trigger_enabled = auto_trigger_enabled
        audio_ended_updated = False
        if audio_just_ended or (
            playback.is_playing_audio and not is_playing_audio and not is_paused_audio
        ):
            self.last_audio_ended_at = ts
            audio_ended_updated = True

        if is_paused_audio and not is_playing_audio:
            if not playback.is_paused_audio or playback.paused_at is None:
                playback.paused_at = ts
                playback.paused_location = (lat, lon)
        else:
            playback.paused_at = None
            playback.paused_location = None

        playback.is_playing_audio = is_playing_audio
        playback.is_paused_audio = is_paused_audio and not is_playing_audio
        return audio_ended_updated

    async def persist_last_audio_ended_at(self) -> None:
        if self._store is None or self.last_audio_ended_at is None:
            return
        await asyncio.to_thread(
            self._store.update_last_audio_ended_at,
            self.session_id,
            self.last_audio_ended_at,
        )

    def is_pause_hold_active(self, now: float, *, device_id: str = "default") -> bool:
        """Return True if audio is paused mid-clip on this device and hasn't expired."""
        playback = self.get_device_playback(device_id)
        if playback is None or not playback.is_paused_audio:
            return False
        loc = playback.current_location or self.current_location
        if playback.paused_at is None or playback.paused_location is None or loc is None:
            return True
        paused_elapsed_s = now - playback.paused_at
        dist_from_pause_m = haversine_meters(
            loc.lat,
            loc.lon,
            playback.paused_location[0],
            playback.paused_location[1],
        )
        return not (
            paused_elapsed_s >= PAUSE_HOLD_MAX_SECONDS
            and dist_from_pause_m >= PAUSE_HOLD_MAX_DISTANCE_METERS
        )

    def resolve_coords(
        self,
        lat: float | None,
        lon: float | None,
        heading: float | None = None,
        *,
        device_id: str | None = None,
    ) -> tuple[float | None, float | None, float | None]:
        playback = self.get_device_playback(device_id) if device_id is not None else None
        cur = (playback.current_location if playback is not None else None) or self.current_location
        resolved_lat = lat if lat is not None else (cur.lat if cur else None)
        resolved_lon = lon if lon is not None else (cur.lon if cur else None)
        resolved_heading = heading if heading is not None else (cur.heading if cur else None)
        return resolved_lat, resolved_lon, resolved_heading

    async def acquire_generation_turn(self) -> Callable[[], None]:
        """Acquire the generation lock and return an idempotent release callback."""
        if self.is_generating or self.lock.locked():
            raise SessionBusyError("Narration or response generation is already in progress.")
        await self.lock.acquire()
        if self.is_generating:
            self.lock.release()
            raise SessionBusyError("Narration or response generation is already in progress.")
        self.is_generating = True
        released = False

        def _release() -> None:
            nonlocal released
            if released:
                return
            released = True
            self.is_generating = False
            self.lock.release()

        return _release

    @asynccontextmanager
    async def generation_turn(self) -> AsyncGenerator[None]:
        """Serialize narration/chat turns and reject overlapping requests immediately."""
        release = await self.acquire_generation_turn()
        try:
            yield
        finally:
            release()

    def _snapshot(self, *, last_active_at: float) -> SessionSnapshot:
        return SessionSnapshot(
            session_id=self.session_id,
            owner_id=self.owner_id,
            profile_id=self.profile_id,
            started_at=self.started_at,
            last_active_at=last_active_at,
            last_trigger_location=self.last_trigger_location,
            last_trigger_time=self.last_trigger_time,
            last_audio_ended_at=self.last_audio_ended_at,
        )

    async def run_gemini_turn(
        self,
        config: AppConfig,
        user_prompt_text: str,
        *,
        device_id: str | None = None,
        transform_text: Callable[[str], str] | None = None,
        on_text_ready: Callable[[GeminiTextResult], Awaitable[None]] | None = None,
    ) -> TurnResult:
        """Run a Gemini text + optional TTS turn and append it to session history."""
        if self._gemini is None:
            raise RuntimeError("WalkSession requires a GeminiClient to run generation turns.")

        gemini_cfg = config.gemini
        user_turn = GeminiContent(role="user", parts=[GeminiPart(text=user_prompt_text)])
        trial_contents: list[GeminiContent] = [*self.gemini_contents, user_turn]

        with bind_event_context(
            owner_id=self.owner_id,
            profile_id=self.profile_id,
            device_id=device_id,
            session_id=self.session_id,
        ):
            t_llm = time.monotonic()
            llm_result = await self._gemini.generate_text(
                contents=trial_contents,
                system_prompt=self.build_system_prompt(config),
                model=gemini_cfg.model,
                enable_google_search=gemini_cfg.enable_google_search,
                thinking_level=gemini_cfg.thinking_level,
            )
            llm_latency_ms = int((time.monotonic() - t_llm) * 1000)

            if transform_text is not None:
                transformed_text = transform_text(llm_result.text)
                if transformed_text != llm_result.text:
                    llm_result = llm_result.model_copy(update={"text": transformed_text})

            if on_text_ready is not None:
                await on_text_ready(llm_result)

            t_tts = time.monotonic()
            audio_url = await self._gemini.generate_tts(
                text=llm_result.text,
                tts_model=gemini_cfg.tts_model,
                voice_name=gemini_cfg.tts_voice,
                style_prompt=gemini_cfg.tts_style_prompt,
                language_code=gemini_cfg.tts_language_code,
            )
            tts_latency_ms = int((time.monotonic() - t_tts) * 1000)

        now = time.time()
        total_gen_s = (llm_latency_ms + (tts_latency_ms or 0)) / 1000.0
        if total_gen_s > 0.0:
            self._gen_latency_ema_s = 0.7 * self._gen_latency_ema_s + 0.3 * total_gen_s
        model_turn = GeminiContent(role="model", parts=[GeminiPart(text=llm_result.text)])
        self.gemini_contents = [*trial_contents, model_turn]
        self.last_trigger_time = now
        self.last_active_at = now
        if device_id is not None:
            target = self.get_device_playback(device_id)
            if target is not None:
                target.is_paused_audio = False
                target.paused_at = None
                target.paused_location = None
        else:
            for playback in self._device_playback.values():
                playback.is_paused_audio = False
                playback.paused_at = None
                playback.paused_location = None
        if audio_url is None:
            self.last_audio_ended_at = now

        return TurnResult(
            llm=llm_result,
            audio_url=audio_url,
            timestamp=now,
            llm_latency_ms=llm_latency_ms,
            tts_latency_ms=tts_latency_ms,
        )

    @staticmethod
    def active_lenses(config: AppConfig) -> list[LensConfig]:
        all_lenses = config.lenses
        enabled_lenses = [lens for lens in all_lenses if lens.enabled]
        if enabled_lenses:
            return enabled_lenses
        if all_lenses:
            return list(all_lenses)
        return [
            LensConfig(
                id="general_history",
                name="Deep Local History",
                prompt=(
                    "Explore the structural, economic, and political history "
                    "of this immediate location."
                ),
            )
        ]

    @classmethod
    def build_system_prompt(cls, config: AppConfig) -> str:
        base = config.system_prompt.strip()
        user_profile = config.user_profile.strip()
        lenses = cls.active_lenses(config)
        lens_lines = "\n".join(
            f"- {lens.id} ({lens.name}): {lens.prompt.strip()}" for lens in lenses
        )
        sections: list[str] = []
        if base:
            sections.append(base)
        if user_profile:
            sections.append(
                "LISTENER PROFILE (background context for calibrating depth and local "
                "familiarity — never force references or awkward analogies to it):\n"
                f"{user_profile}"
            )
        sections.append(f"AVAILABLE LENSES:\n{lens_lines}")
        if len(lenses) > 1:
            sections.append(
                "LENS SELECTION:\n"
                "- On location-triggered turns, you are given either `Candidate Lenses` or a "
                "`Current Lens` (with consecutive stop count) plus `Switch Candidates`.\n"
                "- Stay on `Current Lens` when this spot naturally extends or contrasts the "
                "thread; switch to a `Switch Candidate` when a fresh angle fits better.\n"
                "- Choose your lens first, then run at most 1–2 focused searches for that chosen "
                "lens to verify specific local facts or names—avoid broad or repetitive queries.\n"
                "- Start location-triggered replies with two exact header lines:\n"
                "  LENS: <lens_id>\n"
                "  TOPIC: <6-10 word headline of the specific local subject or landmark>\n"
                "  followed by a blank line and the spoken commentary.\n"
                "- On direct user chat messages, reply naturally without `LENS:` or `TOPIC:` "
                "headers."
            )
        else:
            sections.append(
                "TOPIC HEADER:\n"
                "- Start location-triggered replies with one exact line:\n"
                "  TOPIC: <6-10 word headline of the specific local subject or landmark>\n"
                "  followed by a blank line and the spoken commentary.\n"
                "- On direct user chat messages, reply naturally without a `TOPIC:` header."
            )
        return "\n\n".join(sections)

    def _recent_chosen_lens_ids(self) -> list[str]:
        """Return chosen narration lens IDs in chronological order (oldest -> newest)."""
        return [
            msg.lens.id
            for msg in self.ui_messages
            if isinstance(msg, AssistantMessage)
            and msg.type == "narration"
            and msg.lens is not None
        ]

    @staticmethod
    def _sample_fresh_lenses(
        pool: list[LensConfig],
        count: int,
        recent_ids: set[str],
    ) -> list[LensConfig]:
        if count >= len(pool):
            return list(pool)
        fresh = [lens for lens in pool if lens.id not in recent_ids]
        if len(fresh) >= count:
            return random.sample(fresh, count)
        stale = [lens for lens in pool if lens.id in recent_ids]
        return [*fresh, *random.sample(stale, count - len(fresh))]

    def select_lens_menu(
        self, config: AppConfig, max_count: int = MAX_CANDIDATE_LENSES
    ) -> LensMenu:
        lenses = self.active_lenses(config)
        count = max(1, min(max_count, len(lenses)))
        if count == 1:
            return LensMenu(candidates=[lenses[0]])

        history = self._recent_chosen_lens_ids()
        recent_distinct: list[str] = []
        for lid in reversed(history):
            if lid not in recent_distinct:
                recent_distinct.append(lid)
                if len(recent_distinct) >= _RECENT_LENS_COOLDOWN:
                    break
        recent_set = set(recent_distinct)

        current_lens: LensConfig | None = None
        current_streak = 0
        if history:
            last_id = history[-1]
            for lens in lenses:
                if lens.id == last_id:
                    current_lens = lens
                    break
            if current_lens is not None:
                for lid in reversed(history):
                    if lid == last_id:
                        current_streak += 1
                    else:
                        break

        if current_lens is not None:
            remaining = [lens for lens in lenses if lens.id != current_lens.id]
            if current_streak >= MAX_LENS_STREAK and remaining:
                sampled = self._sample_fresh_lenses(
                    remaining, min(count, len(remaining)), recent_set
                )
                return LensMenu(candidates=sampled)
            switch_count = min(count - 1, len(remaining))
            switch_candidates = self._sample_fresh_lenses(remaining, switch_count, recent_set)
            return LensMenu(
                candidates=[current_lens, *switch_candidates],
                current_lens=current_lens,
                current_streak=current_streak,
            )

        sampled = self._sample_fresh_lenses(lenses, count, recent_set)
        return LensMenu(candidates=sampled)

    def sample_lenses(
        self, config: AppConfig, max_count: int = MAX_CANDIDATE_LENSES
    ) -> list[LensConfig]:
        return self.select_lens_menu(config, max_count=max_count).candidates

    @staticmethod
    def _clean_topic_summary(raw_value: str) -> str | None:
        collapsed = " ".join(raw_value.strip(" \t\r\n`*_\"'").split())
        if not collapsed:
            return None
        return collapsed[:MAX_TOPIC_SUMMARY_CHARS]

    @classmethod
    def parse_narration_headers(
        cls,
        raw_text: str,
        candidates: list[LensConfig],
        *,
        fallback_catalog: list[LensConfig] | None = None,
    ) -> tuple[LensConfig, str | None, str]:
        """Extract and strip leading `LENS:` and `TOPIC:` headers from a narration reply."""
        if not candidates:
            raise ValueError("candidates must contain at least one lens")
        stripped = raw_text.strip()
        if not stripped:
            return candidates[0], None, stripped

        lines = stripped.splitlines()
        raw_lens_token: str | None = None
        topic_summary: str | None = None
        idx = 0

        # Accept LENS and TOPIC headers in either order, with optional blank lines between them
        while idx < len(lines):
            line = lines[idx]
            if not line.strip():
                idx += 1
                continue
            lens_match = _LENS_HEADER_RE.match(line) if raw_lens_token is None else None
            if lens_match is not None:
                raw_lens_token = lens_match.group(1).strip().strip("`*_\"'()[].,:")
                idx += 1
                continue
            topic_match = _TOPIC_HEADER_RE.match(line) if topic_summary is None else None
            if topic_match is not None:
                topic_summary = cls._clean_topic_summary(topic_match.group(1))
                idx += 1
                continue
            break

        if raw_lens_token is None and topic_summary is None:
            return candidates[0], None, stripped

        body = "\n".join(lines[idx:]).strip()
        if not body:
            return candidates[0], None, stripped

        chosen_lens = candidates[0]
        if raw_lens_token is not None:
            token_lower = raw_lens_token.lower()
            search_groups = [candidates]
            if fallback_catalog:
                search_groups.append(fallback_catalog)
            matched = False
            for group in search_groups:
                for lens in group:
                    if lens.id.lower() == token_lower:
                        chosen_lens = lens
                        matched = True
                        break
                if matched:
                    break
                for lens in group:
                    if lens.name.lower() == token_lower:
                        chosen_lens = lens
                        matched = True
                        break
                if matched:
                    break
        return chosen_lens, topic_summary, body

    @classmethod
    def parse_chosen_lens(
        cls,
        raw_text: str,
        candidates: list[LensConfig],
        *,
        fallback_catalog: list[LensConfig] | None = None,
    ) -> tuple[LensConfig, str]:
        chosen_lens, _, body = cls.parse_narration_headers(
            raw_text,
            candidates,
            fallback_catalog=fallback_catalog,
        )
        return chosen_lens, body

    def compute_trigger_status(
        self,
        config: AppConfig,
        *,
        auto_trigger_enabled: bool | None = None,
        device_id: str = "default",
    ) -> TriggerStatus:
        trig = config.triggers
        min_dist_m = trig.min_distance_meters
        min_cooldown_s = trig.min_cooldown_seconds
        max_silence_s = trig.max_silence_seconds
        min_drift_m = trig.min_drift_for_silence_trigger_meters

        now = time.time()
        playback = self.get_device_playback(device_id)
        effective_loc = (
            playback.current_location if playback is not None else None
        ) or self.current_location
        dist_moved_m: float | None = None
        if effective_loc and self.last_trigger_location:
            dist_moved_m = haversine_meters(
                effective_loc.lat,
                effective_loc.lon,
                self.last_trigger_location.lat,
                self.last_trigger_location.lon,
            )

        ref_time = max(
            (t for t in (self.last_audio_ended_at, self.last_trigger_time) if t is not None),
            default=None,
        )
        silence_elapsed_s = (now - ref_time) if ref_time is not None else None
        effective_cooldown_s = (
            min(min_cooldown_s, INITIAL_LOCATION_CHAT_GRACE_SECONDS)
            if self.last_trigger_location is None
            else min_cooldown_s
        )
        cooldown_remaining_s = 0.0
        if silence_elapsed_s is not None:
            cooldown_remaining_s = max(0.0, effective_cooldown_s - silence_elapsed_s)

        effective_auto = (
            auto_trigger_enabled
            if auto_trigger_enabled is not None
            else (playback.auto_trigger_enabled if playback is not None else False)
        )
        is_playing_audio = playback.is_playing_audio if playback is not None else False
        pause_hold_active = self.is_pause_hold_active(now, device_id=device_id)
        should_trigger = False
        trigger_cause: TriggerCause | None = None

        if (
            effective_auto
            and not self.is_generating
            and not is_playing_audio
            and not pause_hold_active
            and effective_loc
            and cooldown_remaining_s <= 0
        ):
            if self.last_trigger_location is None:
                should_trigger = True
                trigger_cause = TriggerCause(reason=TriggerReason.INITIAL_LOCATION)
            elif dist_moved_m is not None and dist_moved_m >= min_dist_m:
                should_trigger = True
                trigger_cause = TriggerCause(
                    reason=TriggerReason.DISTANCE,
                    detail=f"{int(dist_moved_m)}m >= {int(min_dist_m)}m",
                )
            elif (
                silence_elapsed_s is not None
                and silence_elapsed_s >= max_silence_s
                and (dist_moved_m is None or dist_moved_m >= min_drift_m)
            ):
                should_trigger = True
                trigger_cause = TriggerCause(
                    reason=TriggerReason.MAX_SILENCE,
                    detail=f"{int(silence_elapsed_s)}s >= {int(max_silence_s)}s",
                )

        return TriggerStatus(
            auto_trigger_enabled=effective_auto,
            should_trigger=should_trigger,
            trigger_cause=trigger_cause,
            distance_moved_m=round(dist_moved_m, 1) if dist_moved_m is not None else None,
            min_distance_m=min_dist_m,
            silence_elapsed_s=(
                round(silence_elapsed_s, 1) if silence_elapsed_s is not None else None
            ),
            cooldown_remaining_s=round(cooldown_remaining_s, 1),
            min_cooldown_s=min_cooldown_s,
            max_silence_s=max_silence_s,
            is_generating=self.is_generating,
            is_playing_audio=is_playing_audio,
            is_paused_audio=pause_hold_active,
        )

    @staticmethod
    def _format_topic_age(age_seconds: float) -> str:
        clamped = max(0.0, age_seconds)
        if clamped < 3600.0:
            return "<1h ago"
        if clamped < 86400.0:
            return f"{int(clamped // 3600.0)}h ago"
        return f"{max(1, int(clamped // 86400.0))}d ago"

    @classmethod
    def _format_nearby_topics_block(cls, nearby_topics: list[NearbyTopic], *, now: float) -> str:
        if not nearby_topics:
            return ""
        lines = [
            (
                "Previously covered nearby "
                "(prefer fresh topics; older ones are fine from a genuinely new angle):"
            )
        ]
        for topic in nearby_topics:
            age_label = cls._format_topic_age(now - topic.ts)
            dist_label = f"~{round(topic.distance_m)}m away"
            lines.append(f"- {age_label} ({dist_label}): {topic.topic_summary}")
        return "\n".join(lines) + "\n\n"

    @classmethod
    def build_narration_prompt(
        cls,
        lat: float,
        lon: float,
        heading: float | None,
        geo: GeoContext,
        lenses: list[LensConfig],
        delta_meters: float | None = None,
        elapsed_seconds: float | None = None,
        trigger_cause: TriggerCause | None = None,
        current_lens: LensConfig | None = None,
        current_streak: int = 0,
        speed_mps: float | None = None,
        projected: ProjectedLocation | None = None,
        nearby_topics: list[NearbyTopic] | None = None,
        weather: WeatherContext | None = None,
        now: float | None = None,
    ) -> str:
        if not lenses:
            raise ValueError("lenses must contain at least one lens")
        compass = compass_bearing_label(heading)
        heading_str = f" | Heading: {compass}" if compass else ""
        speed_str = (
            f" | Speed: {speed_mps:.1f} m/s" if speed_mps is not None and speed_mps >= 0.3 else ""
        )

        # Promote the projected spot to the primary target location when available;
        # keep the actual trigger point as brief trailing context.
        if projected is not None:
            target_lat = projected.lat
            target_lon = projected.lon
            target_geo = projected.geo if projected.geo is not None else geo
            coords_suffix = f" (projected ~{projected.lookahead_s:.0f}s ahead)"
            if geo.short_label and geo.short_label != target_geo.short_label:
                coming_from_line = (
                    f"Coming from: {geo.short_label} (~{projected.distance_m:.0f}m behind)\n"
                )
            else:
                coming_from_line = (
                    f"Coming from: ~{projected.distance_m:.0f}m behind on the same stretch\n"
                )
        else:
            target_lat = lat
            target_lon = lon
            target_geo = geo
            coords_suffix = ""
            coming_from_line = ""

        motion_parts = []
        if delta_meters is not None and elapsed_seconds is not None:
            motion_parts.append(f"+{delta_meters:.0f}m in {elapsed_seconds:.0f}s")
        if trigger_cause is not None:
            motion_parts.append(f"trigger: {trigger_cause.format_label()}")
        motion_line = f"Motion: {' | '.join(motion_parts)}\n" if motion_parts else ""

        coords_line = (
            f"Coordinates: {target_lat:.5f}, {target_lon:.5f}"
            f"{coords_suffix}{heading_str}{speed_str}\n"
        )
        ref_now = now if now is not None else time.time()
        context_line = f"{format_local_context_line(weather, now=ref_now)}\n"
        nearby_block = cls._format_nearby_topics_block(
            nearby_topics or [],
            now=ref_now,
        )
        header = (
            f"{format_location_trigger_header(target_geo.short_label)}\n"
            f"{coords_line}"
            f"{coming_from_line}"
            f"{motion_line}"
            f"{context_line}"
            f"Full address context: {target_geo.full_address}\n\n"
            f"{nearby_block}"
        )

        if len(lenses) == 1:
            lens = lenses[0]
            return (
                f"{header}"
                f"Selected Lens: {lens.id}\n\n"
                "Continue the walk's spoken commentary for this spot through this lens."
            )

        if current_lens is not None:
            switch_ids = ", ".join(lens.id for lens in lenses if lens.id != current_lens.id)
            stop_word = "stop" if current_streak == 1 else "stops"
            streak_suffix = f" ({current_streak} {stop_word})" if current_streak > 0 else ""
            return (
                f"{header}"
                f"Current Lens: {current_lens.id}{streak_suffix}\n"
                f"Switch Candidates: {switch_ids}"
            )

        candidate_ids = ", ".join(lens.id for lens in lenses)
        return f"{header}Candidate Lenses: {candidate_ids}"

    @staticmethod
    def _build_assistant_message(
        *,
        msg_type: Literal["narration", "chat_reply"],
        config: AppConfig,
        turn: TurnResult,
        location: MessageLocation | None = None,
        lens: LensSummary | None = None,
        reason: TriggerReason | None = None,
        message_id: str | None = None,
    ) -> AssistantMessage:
        return AssistantMessage(
            id=message_id or uuid.uuid4().hex[:10],
            type=msg_type,
            timestamp=turn.timestamp,
            location=location,
            lens=lens,
            reason=reason,
            model=config.gemini.model,
            text=turn.llm.text,
            audio_url=turn.audio_url,
            sources=turn.llm.sources,
            search_queries=turn.llm.search_queries,
        )

    async def _log_turn_completed(
        self,
        event_type: BackendEventType,
        *,
        config: AppConfig,
        message: AssistantMessage,
        turn: TurnResult,
        short_label: str | None,
        device_id: str | None = None,
        **extra: Any,
    ) -> None:
        usage_payload = turn.llm.usage.model_dump(exclude_none=True) if turn.llm.usage else {}
        await self._events.log_async(
            event_type,
            session_id=self.session_id,
            owner_id=self.owner_id,
            profile_id=self.profile_id,
            device_id=device_id,
            message_id=message.id,
            model=config.gemini.model,
            thinking_level=config.gemini.thinking_level,
            short_label=short_label,
            word_count=len(turn.llm.text.split()),
            has_audio=turn.audio_url is not None,
            source_count=len(turn.llm.sources),
            search_query_count=len(turn.llm.search_queries),
            llm_latency_ms=turn.llm_latency_ms,
            tts_latency_ms=turn.tts_latency_ms,
            **extra,
            **usage_payload,
        )

    async def execute_narration_turn(
        self,
        config: AppConfig,
        lat: float,
        lon: float,
        heading: float | None,
        geo: GeoContext,
        trigger_cause: TriggerCause | None = None,
        device_id: str | None = None,
        on_phase: PhaseCallback | None = None,
        projected: ProjectedLocation | None = None,
        weather: WeatherContext | None = None,
    ) -> AssistantMessage:
        effective_cause = trigger_cause or TriggerCause(reason=TriggerReason.MANUAL)
        active_lenses = self.active_lenses(config)
        lens_menu = self.select_lens_menu(config)
        candidate_lenses = lens_menu.candidates
        chosen_lens = candidate_lenses[0]
        topic_summary: str | None = None
        message_id = uuid.uuid4().hex[:10]
        target_lat = projected.lat if projected is not None else lat
        target_lon = projected.lon if projected is not None else lon
        target_geo = projected.geo if projected is not None and projected.geo is not None else geo
        target_location = MessageLocation(
            lat=target_lat,
            lon=target_lon,
            short_label=target_geo.short_label,
        )
        logger.debug(
            "narration_lenses_sampled",
            candidates=[lens.id for lens in candidate_lenses],
            current_lens=lens_menu.current_lens.id if lens_menu.current_lens else None,
            current_streak=lens_menu.current_streak,
            location=target_geo.short_label,
        )

        def _extract_headers(raw_text: str) -> str:
            nonlocal chosen_lens, topic_summary
            chosen_lens, topic_summary, cleaned = self.parse_narration_headers(
                raw_text,
                candidate_lenses,
                fallback_catalog=active_lenses,
            )
            logger.debug(
                "narration_lens_selected",
                lens=chosen_lens.id,
                topic_summary=topic_summary,
                words=len(cleaned.split()),
            )
            return cleaned

        async def _on_text_ready(llm_result: GeminiTextResult) -> None:
            if on_phase is None:
                return
            preview = AssistantMessage(
                id=message_id,
                type="narration",
                timestamp=time.time(),
                location=target_location,
                lens=LensSummary(id=chosen_lens.id, name=chosen_lens.name),
                reason=effective_cause.reason,
                model=config.gemini.model,
                text=llm_result.text,
                audio_url=None,
                sources=llm_result.sources,
                search_queries=llm_result.search_queries,
            )
            await on_phase("generating_audio", {"message": preview.model_dump(mode="json")})

        delta_meters: float | None = None
        elapsed_seconds: float | None = None
        if self.last_trigger_location is not None:
            delta_meters = haversine_meters(
                self.last_trigger_location.lat,
                self.last_trigger_location.lon,
                lat,
                lon,
            )
            elapsed_seconds = max(0.0, time.time() - self.last_trigger_location.timestamp)

        prompt_now = time.time()
        nearby_topics: list[NearbyTopic] = []
        if self._store is not None:
            nearby_topics = await asyncio.to_thread(
                self._store.find_nearby_topics,
                self.owner_id,
                target_lat,
                target_lon,
                exclude_session_id=self.session_id,
                exclude_message_ids=self._injected_topic_ids,
                max_radius_meters=NEARBY_TOPICS_MAX_RADIUS_METERS,
                max_age_seconds=NEARBY_TOPICS_LOOKBACK_DAYS * 86400.0,
                limit=NEARBY_TOPICS_MAX_COUNT,
                now=prompt_now,
            )

        location_prompt = self.build_narration_prompt(
            lat=lat,
            lon=lon,
            heading=heading,
            geo=geo,
            lenses=candidate_lenses,
            delta_meters=delta_meters,
            elapsed_seconds=elapsed_seconds,
            trigger_cause=effective_cause,
            current_lens=lens_menu.current_lens,
            current_streak=lens_menu.current_streak,
            speed_mps=self.resolve_speed(device_id=device_id),
            projected=projected,
            nearby_topics=nearby_topics,
            weather=weather,
            now=prompt_now,
        )
        if on_phase is not None:
            await on_phase("researching", {"short_label": geo.short_label})
        turn = await self.run_gemini_turn(
            config,
            location_prompt,
            device_id=device_id,
            transform_text=_extract_headers,
            on_text_ready=_on_text_ready if on_phase is not None else None,
        )
        if nearby_topics:
            self._injected_topic_ids.update(topic.message_id for topic in nearby_topics)

        self.last_trigger_location = TriggerLocation(
            lat=lat,
            lon=lon,
            short_label=geo.short_label,
            timestamp=turn.timestamp,
        )

        msg_record = self._build_assistant_message(
            msg_type="narration",
            config=config,
            turn=turn,
            location=target_location,
            lens=LensSummary(id=chosen_lens.id, name=chosen_lens.name),
            reason=effective_cause.reason,
            message_id=message_id,
        )
        self.ui_messages.append(msg_record)
        if self._store is not None:
            await asyncio.to_thread(
                self._store.save_narration_turn,
                session=self._snapshot(last_active_at=turn.timestamp),
                message=msg_record,
                prompt_text=location_prompt,
                llm_latency_ms=turn.llm_latency_ms,
                tts_latency_ms=turn.tts_latency_ms,
                topic_summary=topic_summary,
            )
        projection_log_fields: dict[str, object] = {
            "projected": projected is not None,
            "nearby_topic_count": len(nearby_topics),
            "topic_summary": topic_summary,
        }
        if projected is not None:
            projection_log_fields.update(
                {
                    "projected_distance_m": round(projected.distance_m, 1),
                    "projected_lookahead_s": round(projected.lookahead_s, 1),
                    "trigger_short_label": geo.short_label,
                    "trigger_lat": round(lat, 5),
                    "trigger_lon": round(lon, 5),
                }
            )
        await self._log_turn_completed(
            BackendEventType.NARRATION_COMPLETED,
            config=config,
            message=msg_record,
            turn=turn,
            short_label=target_geo.short_label,
            device_id=device_id,
            reason=effective_cause.reason,
            reason_detail=effective_cause.detail,
            lens_id=chosen_lens.id,
            lat=round(target_lat, 5),
            lon=round(target_lon, 5),
            **projection_log_fields,
        )
        return msg_record

    async def execute_chat_turn(
        self,
        config: AppConfig,
        cleaned_message: str,
        lat: float | None,
        lon: float | None,
        short_label: str | None,
        device_id: str | None = None,
        on_phase: PhaseCallback | None = None,
    ) -> tuple[UserChatMessage, AssistantMessage]:
        loc_prefix = (
            f"[User current location: {short_label} ({lat:.5f}, {lon:.5f})]\n"
            if short_label and lat is not None and lon is not None
            else ""
        )
        user_msg_ui = UserChatMessage(
            id=uuid.uuid4().hex[:10],
            timestamp=time.time(),
            location_label=short_label,
            text=cleaned_message,
        )
        user_prompt_text = format_user_chat_prompt(cleaned_message, loc_prefix=loc_prefix)
        message_id = uuid.uuid4().hex[:10]
        location = (
            MessageLocation(lat=lat, lon=lon, short_label=short_label)
            if short_label and lat is not None and lon is not None
            else None
        )

        async def _on_text_ready(llm_result: GeminiTextResult) -> None:
            if on_phase is None:
                return
            preview = AssistantMessage(
                id=message_id,
                type="chat_reply",
                timestamp=time.time(),
                location=location,
                model=config.gemini.model,
                text=llm_result.text,
                audio_url=None,
                sources=llm_result.sources,
                search_queries=llm_result.search_queries,
            )
            await on_phase("generating_audio", {"message": preview.model_dump(mode="json")})

        if on_phase is not None:
            payload: dict[str, Any] = {"short_label": short_label} if short_label else {}
            await on_phase("replying", payload)
        turn = await self.run_gemini_turn(
            config,
            user_prompt_text,
            device_id=device_id,
            on_text_ready=_on_text_ready if on_phase is not None else None,
        )

        assistant_msg_ui = self._build_assistant_message(
            msg_type="chat_reply",
            config=config,
            turn=turn,
            location=location,
            message_id=message_id,
        )
        self.ui_messages.append(user_msg_ui)
        self.ui_messages.append(assistant_msg_ui)
        if self._store is not None:
            await asyncio.to_thread(
                self._store.save_chat_turn,
                session=self._snapshot(last_active_at=turn.timestamp),
                user_message=user_msg_ui,
                assistant_message=assistant_msg_ui,
                prompt_text=user_prompt_text,
                lat=lat,
                lon=lon,
                llm_latency_ms=turn.llm_latency_ms,
                tts_latency_ms=turn.tts_latency_ms,
            )
        await self._log_turn_completed(
            BackendEventType.CHAT_COMPLETED,
            config=config,
            message=assistant_msg_ui,
            turn=turn,
            short_label=short_label,
            device_id=device_id,
        )
        return user_msg_ui, assistant_msg_ui


class SessionManager:
    """Manages isolated WalkSession instances per owner_id, backed by an optional HearDB."""

    def __init__(
        self,
        *,
        max_sessions: int = MAX_ACTIVE_SESSIONS,
        store: HearDB | None = None,
        audio_dir: Path | None = None,
        gemini: TextAndTtsClient | None = None,
        event_logger: EventLogger | None = None,
    ) -> None:
        self._sessions: dict[str, WalkSession] = {}
        self._max_sessions = max_sessions
        self._store = store
        self._audio_dir = audio_dir
        self._gemini = gemini
        self._events = event_logger if event_logger is not None else EventLogger(store=store)

    def _store_session(self, owner_id: str, walk_session: WalkSession) -> WalkSession:
        if len(self._sessions) >= self._max_sessions:
            oldest_key = min(
                self._sessions,
                key=lambda k: self._sessions[k].last_active_at,
            )
            self._sessions.pop(oldest_key, None)
        self._sessions[owner_id] = walk_session
        return walk_session

    def _build_session(
        self,
        owner_id: str,
        *,
        profile_id: str | None,
        persisted: PersistedSessionState | None,
    ) -> WalkSession:
        if persisted is not None:
            return WalkSession.from_persisted(
                persisted,
                store=self._store,
                gemini=self._gemini,
                event_logger=self._events,
            )
        return WalkSession(
            owner_id=owner_id,
            profile_id=profile_id,
            store=self._store,
            gemini=self._gemini,
            event_logger=self._events,
        )

    def get(
        self,
        raw_owner_id: str | None,
        *,
        profile_id: str | None = None,
    ) -> WalkSession:
        owner_id = sanitize_owner_id(raw_owner_id)
        walk_session = self._sessions.get(owner_id)
        if walk_session is None:
            persisted = (
                self._store.load_latest_active_session(owner_id, audio_dir=self._audio_dir)
                if self._store is not None
                else None
            )
            walk_session = self._store_session(
                owner_id,
                self._build_session(owner_id, profile_id=profile_id, persisted=persisted),
            )
        walk_session.last_active_at = time.time()
        return walk_session

    async def get_async(
        self,
        raw_owner_id: str | None,
        *,
        profile_id: str | None = None,
    ) -> WalkSession:
        """Async variant of get() that offloads SQLite rehydration off the event loop."""
        owner_id = sanitize_owner_id(raw_owner_id)
        walk_session = self._sessions.get(owner_id)
        if walk_session is None:
            persisted = (
                await asyncio.to_thread(
                    self._store.load_latest_active_session,
                    owner_id,
                    audio_dir=self._audio_dir,
                )
                if self._store is not None
                else None
            )
            # Re-check cache in case a concurrent coroutine populated it while awaiting
            walk_session = self._sessions.get(owner_id)
            if walk_session is None:
                walk_session = self._store_session(
                    owner_id,
                    self._build_session(owner_id, profile_id=profile_id, persisted=persisted),
                )
                logger.debug(
                    "session_initialized",
                    source="db" if persisted is not None else "new",
                    session_id=walk_session.session_id,
                    history_turns=len(walk_session.gemini_contents),
                )
        walk_session.last_active_at = time.time()
        return walk_session

    def evict(self, raw_owner_id: str | None) -> None:
        """Remove a cached WalkSession from memory (e.g. after deleting a profile)."""
        owner_id = sanitize_owner_id(raw_owner_id)
        self._sessions.pop(owner_id, None)
