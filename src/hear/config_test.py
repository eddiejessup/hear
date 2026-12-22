from __future__ import annotations

import os
import time
from pathlib import Path

from hear.config import ConfigManager
from hear.db import HearDB
from hear.models.config import AppConfig


def test_config_manager_hot_reloads_and_survives_corrupt_yaml(tmp_path: Path) -> None:
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text("system_prompt: Initial prompt\n", encoding="utf-8")
    mgr = ConfigManager(cfg_path)
    assert mgr.get_default().system_prompt == "Initial prompt"

    # Valid edit on disk reloads cleanly
    cfg_path.write_text("system_prompt: Updated default\n", encoding="utf-8")
    os.utime(cfg_path, (time.time() + 5.0, time.time() + 5.0))
    assert mgr.get_default().system_prompt == "Updated default"

    # Corrupt YAML falls back to last valid default
    cfg_path.write_text(":::invalid_yaml: [unclosed", encoding="utf-8")
    os.utime(cfg_path, (time.time() + 10.0, time.time() + 10.0))
    assert mgr.get_default().system_prompt == "Updated default"


def test_profile_config_inherits_default_saves_and_resets_without_touching_yaml(
    tmp_path: Path, db_store: HearDB
) -> None:
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text("system_prompt: Deploy default\n", encoding="utf-8")

    db_store.create_profile("elmo")
    mgr = ConfigManager(cfg_path, store=db_store)

    # Profile with no custom config dynamically inherits server default
    cfg, has_custom = mgr.get_with_meta("elmo")
    assert cfg.system_prompt == "Deploy default"
    assert not has_custom

    # Saving profile config persists in SQLite and never writes config.yaml
    mgr.save_for_profile(
        "elmo",
        AppConfig(
            system_prompt="Elmo custom prompt",
            user_profile="Lives in West Hampstead; interested in urban history.",
        ),
    )
    assert "Deploy default" in cfg_path.read_text(encoding="utf-8")

    # Simulate fresh process with same DB -> custom profile config survives
    mgr2 = ConfigManager(cfg_path, store=db_store)
    cfg2, has_custom2 = mgr2.get_with_meta("elmo")
    assert cfg2.system_prompt == "Elmo custom prompt"
    assert cfg2.user_profile == "Lives in West Hampstead; interested in urban history."
    assert has_custom2

    # Anonymous requests still see deploy default
    anon_cfg, anon_custom = mgr2.get_with_meta(None)
    assert anon_cfg.system_prompt == "Deploy default"
    assert not anon_custom

    # Reset clears custom config so profile inherits server default again
    reset_cfg = mgr2.reset_for_profile("elmo")
    assert reset_cfg.system_prompt == "Deploy default"
    _, has_custom_after = mgr2.get_with_meta("elmo")
    assert not has_custom_after


def test_config_models_ignore_legacy_unknown_keys(tmp_path: Path, db_store: HearDB) -> None:
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(
        "system_prompt: Legacy YAML\n"
        "triggers:\n"
        "  auto_trigger_enabled: true\n"
        "  min_distance_meters: 150\n",
        encoding="utf-8",
    )
    mgr = ConfigManager(cfg_path, store=db_store)
    default_cfg = mgr.get_default()
    assert default_cfg.system_prompt == "Legacy YAML"
    assert default_cfg.triggers.min_distance_meters == 150.0
    assert "auto_trigger_enabled" not in default_cfg.triggers.model_dump()

    # Legacy JSON stored directly in SQLite also loads cleanly without falling back to defaults
    db_store.create_profile("legacy")
    legacy_json = (
        '{"system_prompt": "Saved Legacy", "legacy_root": 1, '
        '"triggers": {"auto_trigger_enabled": false, "min_distance_meters": 200}}'
    )
    conn = db_store._connect()
    with conn:
        conn.execute(
            "UPDATE profiles SET config_json = ? WHERE profile_id = 'legacy'",
            (legacy_json,),
        )
    loaded, has_custom = mgr.get_with_meta("legacy")
    assert has_custom
    assert loaded.system_prompt == "Saved Legacy"
    assert loaded.triggers.min_distance_meters == 200.0
    assert "legacy_root" not in loaded.model_dump()


def test_config_manager_loads_bundled_default_when_path_is_none(tmp_path: Path) -> None:
    mgr = ConfigManager(None)
    cfg = mgr.get_default()
    assert cfg.system_prompt
    assert len(cfg.lenses) > 0
    assert cfg.gemini.model == "gemini-helium"
    assert cfg.gemini.tts_language_code == "en-GB"
    assert cfg.triggers.min_cooldown_seconds == 5.0

    missing_mgr = ConfigManager(tmp_path / "missing_config.yaml")
    missing_cfg = missing_mgr.get_default()
    assert missing_cfg == cfg


def test_sparse_profile_overrides_inherit_future_default_updates(
    tmp_path: Path, db_store: HearDB
) -> None:
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(
        "system_prompt: Default v1\n"
        "gemini:\n"
        "  model: gemini-helium\n"
        "  tts_voice: Charon\n"
        "triggers:\n"
        "  min_distance_meters: 120\n"
        "  max_silence_seconds: 200\n",
        encoding="utf-8",
    )

    db_store.create_profile("elmo")
    mgr = ConfigManager(cfg_path, store=db_store)

    # Customize only user_profile and triggers.min_distance_meters
    base = mgr.get("elmo")
    customized = base.model_copy(
        update={
            "user_profile": "Lives in West Hampstead.",
            "triggers": base.triggers.model_copy(update={"min_distance_meters": 160.0}),
        }
    )
    mgr.save_for_profile("elmo", customized)

    # Only the differing keys are persisted in SQLite
    stored = db_store.load_profile_config_overrides("elmo")
    assert stored == {
        "user_profile": "Lives in West Hampstead.",
        "triggers": {"min_distance_meters": 160.0},
    }

    # Update server default -> uncustomized fields flow through to profile:elmo automatically
    cfg_path.write_text(
        "system_prompt: Default v2\n"
        "gemini:\n"
        "  model: gemini-neon\n"
        "  tts_voice: Puck\n"
        "triggers:\n"
        "  min_distance_meters: 120\n"
        "  max_silence_seconds: 260\n",
        encoding="utf-8",
    )
    os.utime(cfg_path, (time.time() + 5.0, time.time() + 5.0))

    effective, has_custom = mgr.get_with_meta("elmo")
    assert has_custom
    assert effective.user_profile == "Lives in West Hampstead."
    assert effective.triggers.min_distance_meters == 160.0
    assert effective.system_prompt == "Default v2"
    assert effective.gemini.model == "gemini-neon"
    assert effective.gemini.tts_voice == "Puck"
    assert effective.triggers.max_silence_seconds == 260.0

    # Saving a config identical to the current default clears overrides completely
    mgr.save_for_profile("elmo", mgr.get_default())
    assert db_store.load_profile_config_overrides("elmo") is None
    _, has_custom_after = mgr.get_with_meta("elmo")
    assert not has_custom_after
