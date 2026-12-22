from __future__ import annotations

import asyncio
import time
from pathlib import Path

import pytest
from fastapi import HTTPException

from hear.db import HearDB
from hear.models.config import AppConfig, GeminiConfig, LensConfig
from hear.models.gemini import GeminiTextResult
from hear.models.session import CurrentLocation, TriggerCause, TriggerLocation, TriggerReason
from hear.session import (
    ProjectedLocation,
    SessionManager,
    WalkSession,
    make_owner_id,
    owner_display_tag,
    sanitize_device_id,
    sanitize_profile_id,
)
from hear.testing import FakeGeminiClient, make_geo
from hear.weather import WeatherContext


def test_identity_sanitization() -> None:
    assert sanitize_device_id(None) == "default"
    assert sanitize_device_id("  ../Bad/Id!@# ") == "badid"
    assert sanitize_device_id("Pixel_9_Pro-1") == "pixel_9_pro-1"

    assert sanitize_profile_id(None) is None
    assert sanitize_profile_id("   !@# ") is None
    assert sanitize_profile_id("  Elmo_Arch-1 ") == "elmo_arch-1"

    assert make_owner_id(profile_id="Elmo", device_id="dev1") == "profile:elmo"
    assert make_owner_id(profile_id=None, device_id="Dev1") == "anon:dev1"
    assert owner_display_tag("profile:elmo") == "elmo"
    assert owner_display_tag("anon:dev1") == "dev1"


def test_sample_lenses_picks_up_to_three_enabled_lenses(walk_config: AppConfig) -> None:
    session = WalkSession("anon:test")
    # walk_config has 2 enabled lenses and 1 disabled -> returns both enabled, never disabled
    sampled = session.sample_lenses(walk_config)
    assert len(sampled) == 2
    assert {lens.id for lens in sampled} == {"econ", "pol"}

    # More than 3 enabled lenses -> caps at 3 distinct enabled lenses
    five_lenses = AppConfig(
        lenses=[
            LensConfig(id=f"lens_{i}", name=f"Lens {i}", enabled=True, prompt=f"Prompt {i}")
            for i in range(5)
        ]
    )
    sampled_three = session.sample_lenses(five_lenses)
    assert len(sampled_three) == 3
    assert len({lens.id for lens in sampled_three}) == 3

    # Fallback to all lenses when every configured lens is disabled
    all_disabled = AppConfig(
        lenses=[lens.model_copy(update={"enabled": False}) for lens in walk_config.lenses]
    )
    assert {lens.id for lens in session.sample_lenses(all_disabled)} == {"econ", "pol", "off"}

    # Fallback to default general_history lens when no lenses are configured
    fallback = session.sample_lenses(AppConfig())
    assert [lens.id for lens in fallback] == ["general_history"]


def test_narration_turn_parses_chosen_lens_and_strips_header_before_tts(
    walk_config: AppConfig,
) -> None:
    geo = make_geo()
    fake_gemini = FakeGeminiClient(
        [
            GeminiTextResult(
                text="LENS: pol\n\nBeneath these paving stones lies a political history.",
                search_queries=[],
                sources=[],
            ),
            GeminiTextResult(
                text="No header here, just narration.",
                search_queries=[],
                sources=[],
            ),
            GeminiTextResult(
                text="LENS: nonexistent_lens\n\nNarration with unknown lens tag.",
                search_queries=[],
                sources=[],
            ),
        ]
    )
    session = WalkSession("anon:test_multi_lens", gemini=fake_gemini)

    # 1. Valid LENS: header selects matching candidate and strips header before TTS & history
    msg1 = asyncio.run(session.execute_narration_turn(walk_config, 51.5142, -0.0885, None, geo))
    assert msg1.lens is not None
    assert msg1.lens.id == "pol"
    assert msg1.lens.name == "Politics"
    assert msg1.text == "Beneath these paving stones lies a political history."
    assert fake_gemini.tts_calls[0] == "Beneath these paving stones lies a political history."
    assert session.gemini_contents[-1].parts[0].text == msg1.text
    assert "Candidate Lenses:" in str(fake_gemini.text_calls[0]["prompt"])

    # 2. Missing header falls back cleanly to a candidate lens and keeps full text
    msg2 = asyncio.run(session.execute_narration_turn(walk_config, 51.5142, -0.0885, None, geo))
    assert msg2.lens is not None
    assert msg2.lens.id in {"econ", "pol"}
    assert msg2.text == "No header here, just narration."
    assert fake_gemini.tts_calls[1] == "No header here, just narration."

    # 3. Unknown lens ID still strips the header before TTS and falls back to a candidate
    msg3 = asyncio.run(session.execute_narration_turn(walk_config, 51.5142, -0.0885, None, geo))
    assert msg3.lens is not None
    assert msg3.lens.id in {"econ", "pol"}
    assert msg3.text == "Narration with unknown lens tag."
    assert fake_gemini.tts_calls[2] == "Narration with unknown lens tag."


def test_narration_turn_single_enabled_lens_uses_direct_prompt() -> None:
    single_cfg = AppConfig(
        lenses=[LensConfig(id="econ", name="Economics", enabled=True, prompt="Econ prompt")]
    )
    geo = make_geo()
    fake_gemini = FakeGeminiClient(
        [GeminiTextResult(text="Direct narration.", search_queries=[], sources=[])]
    )
    session = WalkSession("anon:test_single_lens", gemini=fake_gemini)

    msg = asyncio.run(session.execute_narration_turn(single_cfg, 51.5142, -0.0885, None, geo))
    assert msg.lens is not None
    assert msg.lens.id == "econ"
    assert msg.text == "Direct narration."
    assert "Selected Lens: econ" in str(fake_gemini.text_calls[0]["prompt"])
    assert "Econ prompt" not in str(fake_gemini.text_calls[0]["prompt"])
    assert "Econ prompt" in str(fake_gemini.text_calls[0]["system_prompt"])
    assert "LENS SELECTION:" not in str(fake_gemini.text_calls[0]["system_prompt"])
    assert "Candidate Lenses:" not in str(fake_gemini.text_calls[0]["prompt"])


def test_build_system_prompt_and_prefix_stability_across_narration_and_chat(
    walk_config: AppConfig,
) -> None:
    cfg = walk_config.model_copy(update={"system_prompt": "Base walking instructions."})
    system_prompt = WalkSession.build_system_prompt(cfg)
    assert "Base walking instructions." in system_prompt
    assert "AVAILABLE LENSES:" in system_prompt
    assert "- econ (Economics): Econ prompt" in system_prompt
    assert "- pol (Politics): Pol prompt" in system_prompt
    assert "- off (Disabled)" not in system_prompt
    assert "LENS SELECTION:" in system_prompt

    geo = make_geo()
    fake_gemini = FakeGeminiClient(
        [
            GeminiTextResult(text="LENS: econ\n\nFirst stop.", search_queries=[], sources=[]),
            GeminiTextResult(text="Chat reply here.", search_queries=[], sources=[]),
            GeminiTextResult(text="LENS: pol\n\nSecond stop.", search_queries=[], sources=[]),
        ]
    )
    session = WalkSession("anon:test_cache_prefix", gemini=fake_gemini)

    asyncio.run(session.execute_narration_turn(cfg, 51.5142, -0.0885, None, geo))
    asyncio.run(session.execute_chat_turn(cfg, "Tell me more", 51.5142, -0.0885, geo.short_label))
    asyncio.run(session.execute_narration_turn(cfg, 51.5155, -0.0885, None, geo))

    sys_prompts = [call["system_prompt"] for call in fake_gemini.text_calls]
    assert sys_prompts[0] == sys_prompts[1] == sys_prompts[2] == system_prompt
    # Full lens descriptions must stay in system_prompt, not be repeated in user turns
    assert "Econ prompt" not in str(fake_gemini.text_calls[0]["prompt"])
    assert "Pol prompt" not in str(fake_gemini.text_calls[2]["prompt"])


def test_lens_state_machine_stay_switch_streak_and_hard_cap() -> None:
    cfg = AppConfig(
        lenses=[
            LensConfig(id=f"l{i}", name=f"Lens {i}", enabled=True, prompt=f"Prompt {i}")
            for i in range(6)
        ]
    )
    geo = make_geo()
    fake_gemini = FakeGeminiClient(
        [
            GeminiTextResult(text="LENS: l0\n\nStop 1.", search_queries=[], sources=[]),
            GeminiTextResult(text="Quick chat reply.", search_queries=[], sources=[]),
            GeminiTextResult(text="LENS: l0\n\nStop 2 (stay).", search_queries=[], sources=[]),
            GeminiTextResult(text="LENS: l0\n\nStop 3 (stay).", search_queries=[], sources=[]),
            GeminiTextResult(text="LENS: l3\n\nStop 4 (pivot).", search_queries=[], sources=[]),
            GeminiTextResult(text="LENS: l3\n\nStop 5 (stay l3).", search_queries=[], sources=[]),
        ]
    )
    session = WalkSession("anon:test_state_machine", gemini=fake_gemini)

    # Turn 1: open 3-candidate menu
    msg1 = asyncio.run(session.execute_narration_turn(cfg, 51.5142, -0.0885, None, geo))
    assert msg1.lens is not None
    assert msg1.lens.id == "l0"
    p1 = str(fake_gemini.text_calls[0]["prompt"])
    assert "Candidate Lenses:" in p1
    assert "Current Lens:" not in p1

    # Interleaved chat turn must not reset the narration lens streak
    asyncio.run(
        session.execute_chat_turn(cfg, "Who built that?", 51.5142, -0.0885, geo.short_label)
    )

    # Turn 2: stay-or-switch with l0 (1 stop) + 2 switch candidates
    msg2 = asyncio.run(session.execute_narration_turn(cfg, 51.5152, -0.0885, None, geo))
    assert msg2.lens is not None
    assert msg2.lens.id == "l0"
    p2 = str(fake_gemini.text_calls[2]["prompt"])
    assert "Current Lens: l0 (1 stop)\nSwitch Candidates:" in p2
    switch_line_2 = p2.split("Switch Candidates: ", 1)[1].splitlines()[0]
    switch_ids_2 = [tok.strip() for tok in switch_line_2.split(",")]
    assert len(switch_ids_2) == 2
    assert "l0" not in switch_ids_2

    # Turn 3: streak incremented to 2 stops
    msg3 = asyncio.run(session.execute_narration_turn(cfg, 51.5162, -0.0885, None, geo))
    assert msg3.lens is not None
    assert msg3.lens.id == "l0"
    p3 = str(fake_gemini.text_calls[3]["prompt"])
    assert "Current Lens: l0 (2 stops)\nSwitch Candidates:" in p3

    # Turn 4: hit MAX_LENS_STREAK (3) -> forced fresh 3-candidate menu excluding l0
    msg4 = asyncio.run(session.execute_narration_turn(cfg, 51.5172, -0.0885, None, geo))
    assert msg4.lens is not None
    assert msg4.lens.id == "l3"
    p4 = str(fake_gemini.text_calls[4]["prompt"])
    assert "Candidate Lenses:" in p4
    assert "Current Lens:" not in p4
    cand_line_4 = p4.split("Candidate Lenses: ", 1)[1].splitlines()[0]
    cand_ids_4 = [tok.strip() for tok in cand_line_4.split(",")]
    assert len(cand_ids_4) == 3
    assert "l0" not in cand_ids_4

    # Turn 5: streak reset to 1 stop on l3; switch candidates exclude recently used l0
    msg5 = asyncio.run(session.execute_narration_turn(cfg, 51.5182, -0.0885, None, geo))
    assert msg5.lens is not None
    assert msg5.lens.id == "l3"
    p5 = str(fake_gemini.text_calls[5]["prompt"])
    assert "Current Lens: l3 (1 stop)\nSwitch Candidates:" in p5
    switch_line_5 = p5.split("Switch Candidates: ", 1)[1].splitlines()[0]
    switch_ids_5 = [tok.strip() for tok in switch_line_5.split(",")]
    assert len(switch_ids_5) == 2
    assert "l3" not in switch_ids_5
    assert "l0" not in switch_ids_5


def test_select_lens_menu_handles_disabled_current_lens_and_catalog_fallback() -> None:
    lenses = [
        LensConfig(id="a", name="Lens A", enabled=True, prompt="Prompt A"),
        LensConfig(id="b", name="Lens B", enabled=True, prompt="Prompt B"),
        LensConfig(id="c", name="Lens C", enabled=True, prompt="Prompt C"),
        LensConfig(id="d", name="Lens D", enabled=True, prompt="Prompt D"),
    ]
    cfg = AppConfig(lenses=lenses)
    geo = make_geo()
    fake_gemini = FakeGeminiClient(
        [GeminiTextResult(text="LENS: a\n\nStop 1.", search_queries=[], sources=[])]
    )
    session = WalkSession("anon:test_disabled_current", gemini=fake_gemini)
    asyncio.run(session.execute_narration_turn(cfg, 51.5142, -0.0885, None, geo))

    # Disable current lens "a" -> falls back to open Candidate Lenses menu without "a"
    cfg_without_a = AppConfig(lenses=[lenses[0].model_copy(update={"enabled": False}), *lenses[1:]])
    menu = session.select_lens_menu(cfg_without_a)
    assert menu.current_lens is None
    assert menu.current_streak == 0
    assert {lens.id for lens in menu.candidates} == {"b", "c", "d"}

    # parse_chosen_lens matches fallback_catalog when model picks another active lens
    chosen, body = WalkSession.parse_chosen_lens(
        "LENS: d\n\nCatalog lens body.",
        candidates=lenses[:2],
        fallback_catalog=lenses,
    )
    assert chosen.id == "d"
    assert body == "Catalog lens body."


def test_two_lens_pool_honors_max_streak_and_strips_header(walk_config: AppConfig) -> None:
    # walk_config has 2 enabled lenses: econ and pol
    geo = make_geo()
    fake_gemini = FakeGeminiClient(
        [
            GeminiTextResult(text="LENS: econ\n\nStop 1.", search_queries=[], sources=[]),
            GeminiTextResult(text="LENS: econ\n\nStop 2.", search_queries=[], sources=[]),
            GeminiTextResult(text="LENS: econ\n\nStop 3.", search_queries=[], sources=[]),
            GeminiTextResult(
                text="LENS: pol\n\nStop 4 forced switch.", search_queries=[], sources=[]
            ),
        ]
    )
    session = WalkSession("anon:test_two_lens_cap", gemini=fake_gemini)

    for _ in range(3):
        asyncio.run(session.execute_narration_turn(walk_config, 51.5142, -0.0885, None, geo))

    msg4 = asyncio.run(session.execute_narration_turn(walk_config, 51.5152, -0.0885, None, geo))
    assert msg4.lens is not None
    assert msg4.lens.id == "pol"
    assert msg4.text == "Stop 4 forced switch."
    assert fake_gemini.tts_calls[3] == "Stop 4 forced switch."
    assert "Selected Lens: pol" in str(fake_gemini.text_calls[3]["prompt"])


def test_narration_turn_includes_motion_and_trigger_reason() -> None:
    single_cfg = AppConfig(
        lenses=[LensConfig(id="econ", name="Economics", enabled=True, prompt="Econ prompt")]
    )
    geo = make_geo()
    fake_gemini = FakeGeminiClient(
        [
            GeminiTextResult(text="First stop.", search_queries=[], sources=[]),
            GeminiTextResult(text="Second stop.", search_queries=[], sources=[]),
        ]
    )
    session = WalkSession("anon:test_motion", gemini=fake_gemini)

    asyncio.run(
        session.execute_narration_turn(
            single_cfg,
            51.5142,
            -0.0885,
            None,
            geo,
            trigger_cause=TriggerCause(reason=TriggerReason.INITIAL_LOCATION),
        )
    )
    prompt1 = str(fake_gemini.text_calls[0]["prompt"])
    assert "Motion: trigger: initial_location\n" in prompt1

    asyncio.run(
        session.execute_narration_turn(
            single_cfg,
            51.5155,
            -0.0885,
            None,
            geo,
            trigger_cause=TriggerCause(reason=TriggerReason.DISTANCE, detail="145m >= 120m"),
        )
    )
    prompt2 = str(fake_gemini.text_calls[1]["prompt"])
    assert "Motion: +145m in " in prompt2
    assert "| trigger: distance (145m >= 120m)\n" in prompt2


def test_failed_gemini_turn_leaves_session_state_untouched(walk_config: AppConfig) -> None:
    cfg = walk_config
    geo = make_geo()
    fake_gemini = FakeGeminiClient(
        [
            HTTPException(status_code=502, detail="Transient Gemini error"),
            GeminiTextResult(text="Recovered narration.", search_queries=[], sources=[]),
        ]
    )
    session = WalkSession("anon:test_fail_lens", gemini=fake_gemini)

    with pytest.raises(HTTPException):
        asyncio.run(session.execute_narration_turn(cfg, 51.5142, -0.0885, None, geo))
    assert session.ui_messages == []
    assert session.gemini_contents == []
    assert session.last_trigger_location is None

    msg = asyncio.run(session.execute_narration_turn(cfg, 51.5142, -0.0885, None, geo))
    assert msg.lens is not None
    assert len(session.ui_messages) == 1
    assert session.last_trigger_location is not None


def test_trigger_heuristics(walk_config: AppConfig) -> None:
    session = WalkSession("anon:test")
    # No location yet -> should not trigger
    status = session.compute_trigger_status(walk_config, auto_trigger_enabled=True)
    assert not status.should_trigger

    # First GPS lock -> initial_location trigger when auto is enabled, not when disabled
    now = time.time()
    session.current_location = CurrentLocation(
        lat=51.5142,
        lon=-0.0885,
        short_label="Start",
        full_address="Start",
        timestamp=now,
    )
    assert not session.compute_trigger_status(
        walk_config, auto_trigger_enabled=False
    ).should_trigger
    status = session.compute_trigger_status(walk_config, auto_trigger_enabled=True)
    assert status.should_trigger
    assert status.trigger_cause == TriggerCause(reason=TriggerReason.INITIAL_LOCATION)

    # After triggering at Start, cooldown blocks immediate re-trigger
    session.last_trigger_location = TriggerLocation(
        lat=51.5142, lon=-0.0885, short_label="Start", timestamp=now
    )
    session.last_audio_ended_at = now
    # Move ~150m north while still in cooldown
    session.current_location = CurrentLocation(
        lat=51.5156,
        lon=-0.0885,
        short_label="Moved",
        full_address="Moved",
        timestamp=now + 10,
    )
    status_cooldown = session.compute_trigger_status(walk_config, auto_trigger_enabled=True)
    assert not status_cooldown.should_trigger
    assert status_cooldown.cooldown_remaining_s > 0

    # Once cooldown expires (100s ago) and moved >= 120m -> distance trigger
    session.last_audio_ended_at = now - 100.0
    session.last_trigger_time = now - 110.0
    status_ready = session.compute_trigger_status(walk_config, auto_trigger_enabled=True)
    assert status_ready.should_trigger
    assert status_ready.trigger_cause is not None
    assert status_ready.trigger_cause.reason == TriggerReason.DISTANCE
    assert status_ready.trigger_cause.detail is not None


def test_initial_location_respects_grace_window_after_opening_chat(walk_config: AppConfig) -> None:
    session = WalkSession("anon:test_chat_first")
    now = time.time()
    session.current_location = CurrentLocation(
        lat=51.5142,
        lon=-0.0885,
        short_label="Start",
        full_address="Start",
        timestamp=now,
    )
    # Simulate an opening chat turn before any narration (last_trigger_location is None)
    session.last_trigger_time = now
    session.last_audio_ended_at = now
    status = session.compute_trigger_status(walk_config, auto_trigger_enabled=True)
    assert not status.should_trigger
    # Uses short 15s grace window instead of full 90s min_cooldown_seconds
    assert 0 < status.cooldown_remaining_s <= 15.0

    # After 16s (well before 90s), initial_location is allowed to fire
    session.last_trigger_time = now - 16.0
    session.last_audio_ended_at = now - 16.0
    status_after_grace = session.compute_trigger_status(walk_config, auto_trigger_enabled=True)
    assert status_after_grace.should_trigger
    assert status_after_grace.trigger_cause == TriggerCause(reason=TriggerReason.INITIAL_LOCATION)


def test_pause_hold_and_per_device_playback_isolation(walk_config: AppConfig) -> None:
    session = WalkSession("profile:elmo")
    now = time.time()
    start_lat, start_lon = 51.5142, -0.0885
    moved_lat, moved_lon = 51.5160, -0.0885  # ~200m north

    session.last_trigger_location = TriggerLocation(
        lat=start_lat, lon=start_lon, short_label="Start", timestamp=now - 120.0
    )
    session.last_trigger_time = now - 120.0
    session.last_audio_ended_at = now - 120.0
    session.current_location = CurrentLocation(
        lat=moved_lat,
        lon=moved_lon,
        short_label="Moved",
        full_address="Moved",
        timestamp=now,
    )

    # Phone starts playing audio; idle laptop pinging is_playing_audio=False must not end it
    session.update_audio_state(
        lat=start_lat,
        lon=start_lon,
        is_playing_audio=True,
        device_id="phone",
        now=now - 70.0,
    )
    laptop_ended = session.update_audio_state(
        lat=start_lat,
        lon=start_lon,
        is_playing_audio=False,
        device_id="laptop",
        now=now - 65.0,
    )
    assert not laptop_ended
    phone_status = session.compute_trigger_status(
        walk_config, auto_trigger_enabled=True, device_id="phone"
    )
    assert phone_status.is_playing_audio
    assert not phone_status.should_trigger

    # Phone pauses mid-clip at start_lat, start_lon
    session.update_audio_state(
        lat=start_lat,
        lon=start_lon,
        is_playing_audio=False,
        is_paused_audio=True,
        device_id="phone",
        now=now - 60.0,
    )
    # Walked 200m (>150m), but only paused for 60s (<180s) -> hold stays active
    status_recent = session.compute_trigger_status(
        walk_config, auto_trigger_enabled=True, device_id="phone"
    )
    assert not status_recent.should_trigger
    assert status_recent.is_paused_audio

    # Paused for 200s (>180s), but still standing near pause spot (<150m) -> hold stays active
    phone_pb = session.get_device_playback("phone")
    assert phone_pb is not None
    phone_pb.paused_at = now - 200.0
    phone_pb.paused_location = (moved_lat, moved_lon)
    status_nearby = session.compute_trigger_status(
        walk_config, auto_trigger_enabled=True, device_id="phone"
    )
    assert not status_nearby.should_trigger
    assert status_nearby.is_paused_audio

    # Paused for 200s (>180s) AND walked ~200m (>150m) from pause spot -> hold expires!
    phone_pb.paused_location = (start_lat, start_lon)
    status_expired = session.compute_trigger_status(
        walk_config, auto_trigger_enabled=True, device_id="phone"
    )
    assert not status_expired.is_paused_audio
    assert status_expired.should_trigger

    # Per-device current_location isolation: laptop pinging far away must not skew phone distance
    session.update_device_location(
        CurrentLocation(
            lat=start_lat,
            lon=start_lon,
            short_label="Start",
            full_address="Start",
            timestamp=now,
        ),
        device_id="phone",
    )
    session.update_device_location(
        CurrentLocation(
            lat=moved_lat,
            lon=moved_lon,
            short_label="Home",
            full_address="Home",
            timestamp=now + 1.0,
        ),
        device_id="laptop",
    )
    phone_dist_status = session.compute_trigger_status(
        walk_config, auto_trigger_enabled=True, device_id="phone"
    )
    assert phone_dist_status.distance_moved_m == pytest.approx(0.0, abs=1.0)
    assert not phone_dist_status.should_trigger
    assert session.resolve_coords(None, None, device_id="phone") == (start_lat, start_lon, None)
    assert session.resolve_coords(None, None, device_id="laptop") == (moved_lat, moved_lon, None)

    # Reset preserves per-device auto_trigger_enabled while clearing playback/location state
    session.set_device_auto_trigger("phone", True)
    session.reset(persist_deactivate=False)
    after_reset = session.compute_trigger_status(walk_config, device_id="phone")
    assert after_reset.auto_trigger_enabled is True
    assert not after_reset.is_playing_audio
    assert not after_reset.is_paused_audio


def test_session_manager_eviction() -> None:
    mgr = SessionManager(max_sessions=2)
    s1 = mgr.get("anon:c1")
    s1.last_active_at = 100.0
    s2 = mgr.get("anon:c2")
    s2.last_active_at = 200.0
    mgr.get("anon:c3")
    assert "anon:c1" not in mgr._sessions
    assert "anon:c2" in mgr._sessions
    assert "anon:c3" in mgr._sessions

    mgr.evict("anon:c2")
    assert "anon:c2" not in mgr._sessions
    s_async = asyncio.run(mgr.get_async("profile:elmo", profile_id="elmo"))
    assert s_async.owner_id == "profile:elmo"
    assert s_async.profile_id == "elmo"


def test_walk_session_forwards_thinking_level() -> None:
    fake_gemini = FakeGeminiClient(
        [GeminiTextResult(text="Narration text.", search_queries=[], sources=[])]
    )
    sess = WalkSession(owner_id="profile:elmo", gemini=fake_gemini)
    cfg = AppConfig(
        gemini=GeminiConfig(
            model="gemini-helium",
            thinking_level="high",
            tts_language_code="en-GB",
            tts_style_prompt="Neutral London accent",
        )
    )
    asyncio.run(sess.run_gemini_turn(cfg, "Tell me about this street."))
    assert len(fake_gemini.text_calls) == 1
    assert fake_gemini.text_calls[0]["model"] == "gemini-helium"
    assert fake_gemini.text_calls[0]["thinking_level"] == "high"
    assert fake_gemini.tts_call_kwargs[0]["language_code"] == "en-GB"
    assert fake_gemini.tts_call_kwargs[0]["style_prompt"] == "Neutral London accent"


def test_same_second_multiple_resets_produce_unique_readable_session_ids() -> None:
    session = WalkSession(owner_id="profile:elmo")
    assert "_elmo_" in session.session_id
    seen = {session.session_id}
    for _ in range(5):
        session.reset(persist_deactivate=False)
        assert "_elmo_" in session.session_id
        assert session.session_id not in seen
        seen.add(session.session_id)


def test_projected_location_lookahead_turn_dampening_and_prompt_formatting() -> None:
    session = WalkSession(owner_id="profile:elmo")
    now = time.time()
    # Two steady northbound fixes ~20m apart
    session.update_device_location(
        CurrentLocation(
            lat=51.5140,
            lon=-0.0885,
            heading=0.0,
            speed=1.4,
            short_label="Start",
            full_address="Start",
            timestamp=now - 14.0,
        ),
        device_id="phone",
    )
    session.update_device_location(
        CurrentLocation(
            lat=51.51418,
            lon=-0.0885,
            heading=5.0,
            speed=1.4,
            short_label="Current",
            full_address="Current",
            timestamp=now,
        ),
        device_id="phone",
    )

    # Distance trigger while walking steadily north -> projects ~31m north (18s EMA + 4s buffer)
    proj = session.compute_projected_location(
        51.51418, -0.0885, 5.0, reason=TriggerReason.DISTANCE, device_id="phone"
    )
    assert proj is not None
    assert proj.lookahead_s == pytest.approx(22.0)
    assert 29.0 <= proj.distance_m <= 33.0
    assert proj.lat > 51.51418

    # High latency + brisk walk clamps lookahead at 34s and caps distance at 55m
    session._gen_latency_ema_s = 35.0
    session.update_device_location(
        CurrentLocation(
            lat=51.51420,
            lon=-0.0885,
            heading=5.0,
            speed=2.0,
            short_label="Brisk",
            full_address="Brisk",
            timestamp=now + 1.0,
        ),
        device_id="phone",
    )
    capped_proj = session.compute_projected_location(
        51.51420, -0.0885, 5.0, reason=TriggerReason.DISTANCE, device_id="phone"
    )
    assert capped_proj is not None
    assert capped_proj.lookahead_s == pytest.approx(34.0)
    assert capped_proj.distance_m == pytest.approx(55.0)
    session._gen_latency_ema_s = 18.0

    # Sharp turn (>45° disagreement between heading and recent path) -> skips projection
    assert (
        session.compute_projected_location(
            51.51418, -0.0885, 95.0, reason=TriggerReason.DISTANCE, device_id="phone"
        )
        is None
    )

    # Manual / initial / max_silence triggers skip projection
    assert (
        session.compute_projected_location(
            51.51418, -0.0885, 5.0, reason=TriggerReason.MANUAL, device_id="phone"
        )
        is None
    )
    assert (
        session.compute_projected_location(
            51.51418, -0.0885, 5.0, reason=TriggerReason.INITIAL_LOCATION, device_id="phone"
        )
        is None
    )
    assert (
        session.compute_projected_location(
            51.51418, -0.0885, 5.0, reason=TriggerReason.MAX_SILENCE, device_id="phone"
        )
        is None
    )

    # Prompt promotes projected spot to primary target and demotes trigger to Coming from
    geo = make_geo(
        short_label="41 Abbey Road, St. John's Wood",
        full_address="41 Abbey Road, St. John's Wood, London, UK",
    )
    proj_geo = make_geo(
        short_label="33 Abbey Road, St. John's Wood",
        full_address="33 Abbey Road, St. John's Wood, London, UK",
    )
    proj_with_geo = proj.__class__(
        lat=proj.lat,
        lon=proj.lon,
        distance_m=proj.distance_m,
        heading=proj.heading,
        speed_mps=proj.speed_mps,
        lookahead_s=proj.lookahead_s,
        geo=proj_geo,
    )
    prompt = WalkSession.build_narration_prompt(
        lat=51.51418,
        lon=-0.0885,
        heading=5.0,
        geo=geo,
        lenses=[LensConfig(id="arch", name="Arch", prompt="Arch")],
        speed_mps=1.4,
        projected=proj_with_geo,
    )
    assert "[LOCATION TRIGGER — 33 Abbey Road, St. John's Wood]" in prompt
    assert f"Coordinates: {proj.lat:.5f}, {proj.lon:.5f} (projected ~22s ahead)" in prompt
    assert "Speed: 1.4 m/s" in prompt
    assert "Coming from: 41 Abbey Road, St. John's Wood (~31m behind)" in prompt
    assert "Full address context: 33 Abbey Road, St. John's Wood, London, UK" in prompt

    # Same-stretch label collapses Coming from to a concise distance note
    same_stretch_proj = proj.__class__(
        lat=proj.lat,
        lon=proj.lon,
        distance_m=proj.distance_m,
        heading=proj.heading,
        speed_mps=proj.speed_mps,
        lookahead_s=proj.lookahead_s,
        geo=geo,
    )
    same_stretch_prompt = WalkSession.build_narration_prompt(
        lat=51.51418,
        lon=-0.0885,
        heading=5.0,
        geo=geo,
        lenses=[LensConfig(id="arch", name="Arch", prompt="Arch")],
        speed_mps=1.4,
        projected=same_stretch_proj,
    )
    assert "Coming from: ~31m behind on the same stretch" in same_stretch_prompt


def test_projected_narration_turn_splits_target_and_trigger_locations(tmp_path: Path) -> None:
    store = HearDB(tmp_path / "hear.db")
    fake_gemini = FakeGeminiClient(
        [GeminiTextResult(text="Billy Fury Way narration.", search_queries=[], sources=[])]
    )
    session = WalkSession(owner_id="profile:elmo", store=store, gemini=fake_gemini)
    cfg = AppConfig(lenses=[LensConfig(id="arch", name="Arch", prompt="Arch")])

    trigger_geo = make_geo(short_label="Lithos Road, Hampstead")
    target_geo = make_geo(short_label="Billy Fury Way, Hampstead")
    projected = ProjectedLocation(
        lat=51.54942,
        lon=-0.18185,
        distance_m=32.4,
        heading=160.0,
        speed_mps=1.4,
        lookahead_s=22.0,
        geo=target_geo,
    )
    phases: list[tuple[str, dict[str, object]]] = []

    async def _on_phase(phase: str, payload: dict[str, object]) -> None:
        phases.append((phase, payload))

    msg = asyncio.run(
        session.execute_narration_turn(
            cfg,
            lat=51.54970,
            lon=-0.18200,
            heading=160.0,
            geo=trigger_geo,
            trigger_cause=TriggerCause(reason=TriggerReason.DISTANCE, detail="125m >= 120m"),
            on_phase=_on_phase,
            projected=projected,
        )
    )

    # Message card stores projected target location; last_trigger_location stays on actual GPS
    assert msg.location is not None
    assert msg.location.short_label == "Billy Fury Way, Hampstead"
    assert msg.location.lat == pytest.approx(51.54942)
    assert session.last_trigger_location is not None
    assert session.last_trigger_location.short_label == "Lithos Road, Hampstead"
    assert session.last_trigger_location.lat == pytest.approx(51.54970)

    # Researching phase reports actual GPS label; generating_audio preview uses target card label
    assert phases[0][0] == "researching"
    assert phases[0][1]["short_label"] == "Lithos Road, Hampstead"
    assert phases[1][0] == "generating_audio"
    preview_msg = phases[1][1]["message"]
    assert isinstance(preview_msg, dict)
    assert preview_msg["location"]["short_label"] == "Billy Fury Way, Hampstead"

    # NARRATION_COMPLETED event logs target + projection diagnostics
    events = store.get_recent_events(session_id=session.session_id)
    completed = [e for e in events if e["event_type"] == "narration_completed"]
    assert len(completed) == 1
    payload = completed[0]["payload"]
    assert payload["projected"] is True
    assert payload["short_label"] == "Billy Fury Way, Hampstead"
    assert payload["trigger_short_label"] == "Lithos Road, Hampstead"
    assert payload["projected_distance_m"] == pytest.approx(32.4)
    assert payload["projected_lookahead_s"] == pytest.approx(22.0)
    assert payload["trigger_lat"] == pytest.approx(51.54970)
    assert payload["trigger_lon"] == pytest.approx(-0.18200)


def test_build_system_prompt_includes_listener_profile_and_topic_protocol() -> None:
    multi_cfg = AppConfig(
        system_prompt="Base rules.",
        user_profile="Lives in West Hampstead; enjoys urbanism.",
        lenses=[
            LensConfig(id="arch", name="Arch", prompt="Arch prompt"),
            LensConfig(id="eco", name="Eco", prompt="Eco prompt"),
        ],
    )
    multi_prompt = WalkSession.build_system_prompt(multi_cfg)
    assert "LISTENER PROFILE" in multi_prompt
    assert "Lives in West Hampstead; enjoys urbanism." in multi_prompt
    assert "LENS: <lens_id>" in multi_prompt
    assert "TOPIC:" in multi_prompt

    single_cfg = AppConfig(
        system_prompt="Base rules.",
        user_profile="",
        lenses=[LensConfig(id="arch", name="Arch", prompt="Arch prompt")],
    )
    single_prompt = WalkSession.build_system_prompt(single_cfg)
    assert "LISTENER PROFILE" not in single_prompt
    assert "LENS SELECTION:" not in single_prompt
    assert "TOPIC HEADER:" in single_prompt


def test_parse_narration_headers_handles_both_orders_and_single_header() -> None:
    lenses = [
        LensConfig(id="arch", name="Architecture", prompt="Arch"),
        LensConfig(id="eco", name="Ecology", prompt="Eco"),
    ]

    # Standard LENS then TOPIC
    lens, topic, body = WalkSession.parse_narration_headers(
        "LENS: eco\nTOPIC: Street trees along West End Lane\n\nLook at the plane trees here.",
        lenses,
    )
    assert lens.id == "eco"
    assert topic == "Street trees along West End Lane"
    assert body == "Look at the plane trees here."

    # Reversed order (TOPIC then LENS) with markdown emphasis
    lens2, topic2, body2 = WalkSession.parse_narration_headers(
        "**TOPIC:** *Decca Studios Beatles audition*\n"
        "LENS: arch\n\n"
        "Broadhurst Gardens hides a lot.",
        lenses,
    )
    assert lens2.id == "arch"
    assert topic2 == "Decca Studios Beatles audition"
    assert body2 == "Broadhurst Gardens hides a lot."

    # Single-lens turn with only TOPIC header
    lens3, topic3, body3 = WalkSession.parse_narration_headers(
        "TOPIC: Sherriff Road railway cutting\n\nNotice the brick retaining wall.",
        [lenses[0]],
    )
    assert lens3.id == "arch"
    assert topic3 == "Sherriff Road railway cutting"
    assert body3 == "Notice the brick retaining wall."


def test_cross_session_nearby_topics_injected_once_per_walk_and_persisted(
    tmp_path: Path,
) -> None:
    store = HearDB(tmp_path / "hear.db")
    cfg = AppConfig(
        lenses=[
            LensConfig(id="arch", name="Arch", prompt="Arch"),
            LensConfig(id="eco", name="Eco", prompt="Eco"),
        ]
    )
    geo = make_geo(short_label="West End Lane, West Hampstead")

    # Walk 1: model emits LENS + TOPIC; topic_summary is stripped from text and saved to SQLite
    walk1_gemini = FakeGeminiClient(
        [
            GeminiTextResult(
                text=(
                    "LENS: arch\n"
                    "TOPIC: W. H. Suttle developing the Greek streets\n\n"
                    "Agamemnon and Ajax Roads were built by W. H. Suttle."
                ),
                search_queries=[],
                sources=[],
            )
        ]
    )
    walk1 = WalkSession(owner_id="profile:elmo", store=store, gemini=walk1_gemini)
    msg1 = asyncio.run(walk1.execute_narration_turn(cfg, 51.5470, -0.1910, None, geo))
    assert msg1.text == "Agamemnon and Ajax Roads were built by W. H. Suttle."
    assert "TOPIC:" not in msg1.text

    # Walk 2 (new session nearby): first stop injects walk 1's topic; second stop deduplicates it
    walk2_gemini = FakeGeminiClient(
        [
            GeminiTextResult(
                text="LENS: eco\nTOPIC: London plane trees on West End Lane\n\nFresh stop one.",
                search_queries=[],
                sources=[],
            ),
            GeminiTextResult(
                text="LENS: eco\nTOPIC: Railway embankment wildflowers\n\nFresh stop two.",
                search_queries=[],
                sources=[],
            ),
        ]
    )
    walk2 = WalkSession(owner_id="profile:elmo", store=store, gemini=walk2_gemini)
    asyncio.run(walk2.execute_narration_turn(cfg, 51.5475, -0.1910, None, geo))
    asyncio.run(walk2.execute_narration_turn(cfg, 51.5480, -0.1910, None, geo))

    first_prompt = str(walk2_gemini.text_calls[0]["prompt"])
    second_prompt = str(walk2_gemini.text_calls[1]["prompt"])
    assert "Previously covered nearby" in first_prompt
    assert "W. H. Suttle developing the Greek streets" in first_prompt
    assert "m away):" in first_prompt
    # Already injected in turn 1 of walk2 -> should not be repeated in turn 2
    assert "W. H. Suttle developing the Greek streets" not in second_prompt


def test_build_narration_prompt_includes_local_time_and_weather_context() -> None:
    geo = make_geo(short_label="West End Lane, West Hampstead")
    lenses = [LensConfig(id="eco", name="Eco", prompt="Eco")]
    weather = WeatherContext(
        temperature_c=6.6,
        condition="overcast",
        is_day=True,
        timezone_name="Europe/London",
    )
    prompt = WalkSession.build_narration_prompt(
        lat=51.5470,
        lon=-0.1910,
        heading=None,
        geo=geo,
        lenses=lenses,
        weather=weather,
        now=1766399100.0,  # 2025-12-22 10:25:00 UTC (GMT)
    )
    assert "Context: Mon 22 Dec, 10:25 | 7°C, overcast" in prompt
