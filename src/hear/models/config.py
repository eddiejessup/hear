from typing import Literal

from pydantic import ConfigDict, Field

from hear.models.common import HearModel

_MODEL_ID_PATTERN = r"^[a-zA-Z0-9._-]+$"
_LANGUAGE_CODE_PATTERN = r"^$|^[a-zA-Z]{2,3}(-[a-zA-Z0-9]{2,8})*$"
ThinkingLevel = Literal["low", "medium", "high", "xhigh"]


class ConfigModel(HearModel):
    """Config models ignore unknown/legacy keys so persisted JSON/YAML survives schema cleanup."""

    model_config = ConfigDict(extra="ignore")


class GeminiConfig(ConfigModel):
    model: str = Field(default="gemini-helium", pattern=_MODEL_ID_PATTERN)
    thinking_level: ThinkingLevel | None = Field(default="medium")
    enable_google_search: bool = True
    tts_model: str = Field(default="gemini-3.8-flash-lite-tts", pattern=_MODEL_ID_PATTERN)
    tts_voice: str = Field(default="Charon", min_length=1, max_length=64)
    tts_language_code: str = Field(default="en-GB", max_length=32, pattern=_LANGUAGE_CODE_PATTERN)
    tts_style_prompt: str = Field(default="", max_length=1000)


class TriggersConfig(ConfigModel):
    min_distance_meters: float = Field(default=120.0, ge=0.0, le=10000.0)
    min_cooldown_seconds: float = Field(default=5.0, ge=0.0, le=86400.0)
    max_silence_seconds: float = Field(default=200.0, ge=0.0, le=86400.0)
    min_drift_for_silence_trigger_meters: float = Field(default=15.0, ge=0.0, le=10000.0)


class LensConfig(ConfigModel):
    id: str = ""
    name: str = "Historical Lens"
    enabled: bool = True
    prompt: str = ""


class AppConfig(ConfigModel):
    gemini: GeminiConfig = Field(default_factory=GeminiConfig)
    triggers: TriggersConfig = Field(default_factory=TriggersConfig)
    # Optional listener background (home area, interests) injected into system prompt
    user_profile: str = Field(default="", max_length=2000)
    system_prompt: str = ""
    lenses: list[LensConfig] = Field(default_factory=list)
