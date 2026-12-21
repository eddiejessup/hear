import math
from typing import Any

from pydantic import Field, field_validator

from hear.models.common import HearModel
from hear.models.config import AppConfig
from hear.models.events import EventLevel
from hear.models.geo import PlaceSearchResult
from hear.models.session import (
    AssistantMessage,
    CurrentLocation,
    DebugInfo,
    TriggerLocation,
    TriggerReason,
    TriggerStatus,
    UIMessage,
    UserChatMessage,
)


def _normalize_non_negative(value: Any) -> Any:
    if (
        isinstance(value, int | float)
        and not isinstance(value, bool)
        and (not math.isfinite(value) or value < 0.0)
    ):
        return None
    return value


def _normalize_heading(value: Any) -> Any:
    if (
        isinstance(value, int | float)
        and not isinstance(value, bool)
        and (not math.isfinite(value) or value < 0.0 or value > 360.0)
    ):
        return None
    return value


class PingRequest(HearModel):
    lat: float = Field(ge=-90.0, le=90.0)
    lon: float = Field(ge=-180.0, le=180.0)
    accuracy: float | None = Field(default=None, ge=0.0)
    heading: float | None = Field(default=None, ge=0.0, le=360.0)
    speed: float | None = Field(default=None, ge=0.0)
    auto_trigger_enabled: bool = False
    is_playing_audio: bool = False
    is_paused_audio: bool = False
    audio_just_ended: bool = False

    @field_validator("accuracy", "speed", mode="before")
    @classmethod
    def _clean_non_negative(cls, value: Any) -> Any:
        return _normalize_non_negative(value)

    @field_validator("heading", mode="before")
    @classmethod
    def _clean_heading(cls, value: Any) -> Any:
        return _normalize_heading(value)


class NarrateRequest(HearModel):
    lat: float | None = Field(default=None, ge=-90.0, le=90.0)
    lon: float | None = Field(default=None, ge=-180.0, le=180.0)
    heading: float | None = Field(default=None, ge=0.0, le=360.0)
    # Canonical reason category that triggered this narration
    reason: TriggerReason = TriggerReason.MANUAL
    # Optional human-readable trigger detail (e.g. "145m >= 120m")
    reason_detail: str | None = Field(default=None, max_length=128)

    @field_validator("heading", mode="before")
    @classmethod
    def _clean_heading(cls, value: Any) -> Any:
        return _normalize_heading(value)


class ChatRequest(HearModel):
    message: str = Field(max_length=4000)
    lat: float | None = Field(default=None, ge=-90.0, le=90.0)
    lon: float | None = Field(default=None, ge=-180.0, le=180.0)


class ProfileSummary(HearModel):
    profile_id: str
    has_custom_config: bool
    created_at: float
    updated_at: float


class CreateProfileRequest(HearModel):
    profile_id: str = Field(min_length=1, max_length=48)
    clone_from: str | None = Field(default=None, max_length=48)


class ProfilesResponse(HearModel):
    profiles: list[ProfileSummary]


class ConfigResponse(HearModel):
    config: AppConfig
    active_profile: str | None
    is_editable: bool
    has_custom_config: bool


class StateResponse(HearModel):
    session_id: str
    active_profile: str | None
    device_id: str
    owner_id: str
    has_api_key: bool
    current_location: CurrentLocation | None
    last_trigger_location: TriggerLocation | None
    messages: list[UIMessage]
    trigger_status: TriggerStatus
    config: AppConfig
    config_editable: bool
    has_custom_config: bool
    profiles: list[ProfileSummary]
    debug_info: DebugInfo


class PingResponse(HearModel):
    location: CurrentLocation
    trigger_status: TriggerStatus


class NarrateResponse(HearModel):
    message: AssistantMessage
    trigger_status: TriggerStatus


class ChatResponse(HearModel):
    user_message: UserChatMessage
    assistant_message: AssistantMessage
    trigger_status: TriggerStatus


class UpdateConfigResponse(HearModel):
    config: AppConfig
    active_profile: str
    has_custom_config: bool
    trigger_status: TriggerStatus


class ResetSessionResponse(HearModel):
    session_id: str
    trigger_status: TriggerStatus


class ClientEventInput(HearModel):
    ts: float | None = None
    level: EventLevel = EventLevel.INFO
    session_id: str | None = Field(default=None, max_length=128)
    event_type: str = Field(min_length=1, max_length=64)
    payload: dict[str, Any] = Field(default_factory=dict)


class ClientEventsRequest(HearModel):
    events: list[ClientEventInput] = Field(default_factory=list, max_length=100)


class ClientEventsResponse(HearModel):
    accepted: int


class GeoSearchResponse(HearModel):
    results: list[PlaceSearchResult]
