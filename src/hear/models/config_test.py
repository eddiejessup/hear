from __future__ import annotations

import pytest
from pydantic import ValidationError

from hear.models.config import GeminiConfig, TriggersConfig


def test_gemini_config_model_id_validation() -> None:
    cfg = GeminiConfig()
    assert cfg.model == "gemini-helium"
    assert cfg.thinking_level == "medium"
    assert cfg.tts_language_code == "en-GB"

    assert GeminiConfig(tts_language_code="").tts_language_code == ""
    assert GeminiConfig(tts_language_code="en-US").tts_language_code == "en-US"

    trig = TriggersConfig()
    assert trig.min_cooldown_seconds == 5.0
    assert trig.max_silence_seconds == 200.0

    with pytest.raises(ValidationError):
        GeminiConfig(model="../bad/model")
    with pytest.raises(ValidationError):
        GeminiConfig(tts_language_code="../bad")
    with pytest.raises(ValidationError):
        GeminiConfig.model_validate({"thinking_level": "minimal"})
