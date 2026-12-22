from __future__ import annotations

import asyncio
import time
from pathlib import Path

import pytest

from hear.db import (
    EventRecord,
    HearDB,
    ProfileAlreadyExistsError,
    ProfileNotFoundError,
    SessionSnapshot,
)
from hear.models.config import AppConfig, LensConfig
from hear.models.events import EventLevel, EventSource
from hear.models.gemini import GeminiTextResult, GroundingSource
from hear.models.session import (
    AssistantMessage,
    CurrentLocation,
    MessageLocation,
    TriggerCause,
    TriggerReason,
)
from hear.session import SessionManager, WalkSession
from hear.testing import FakeGeminiClient, make_geo


def test_profile_crud_clone_and_config_persistence(db_store: HearDB) -> None:
    assert db_store.list_profiles() == []

    p1 = db_store.create_profile("elmo")
    assert p1.profile_id == "elmo"
    assert not p1.has_custom_config
    assert db_store.profile_exists("elmo")
    assert db_store.load_profile_config("elmo") is None

    with pytest.raises(ProfileAlreadyExistsError):
        db_store.create_profile("elmo")

    custom = AppConfig(system_prompt="Deep architecture mode")
    db_store.save_profile_config("elmo", custom)
    loaded = db_store.load_profile_config("elmo")
    assert loaded is not None
    assert loaded.system_prompt == "Deep architecture mode"

    # Cloning carries over the source profile's custom config
    p2 = db_store.create_profile("elmo_arch", clone_from="elmo")
    assert p2.has_custom_config
    cloned_cfg = db_store.load_profile_config("elmo_arch")
    assert cloned_cfg is not None
    assert cloned_cfg.system_prompt == "Deep architecture mode"

    with pytest.raises(ProfileNotFoundError):
        db_store.create_profile("bad_clone", clone_from="nonexistent")

    profiles = db_store.list_profiles()
    assert [p.profile_id for p in profiles] == ["elmo", "elmo_arch"]

    # Reset and delete (also deactivates active sessions so recreating won't resurrect old walks)
    db_store.reset_profile_config("elmo")
    assert db_store.load_profile_config("elmo") is None

    arch_sess = WalkSession(owner_id="profile:elmo_arch", store=db_store)
    asyncio.run(
        arch_sess.record_location_sample_if_needed(
            CurrentLocation(
                lat=51.5142,
                lon=-0.0885,
                short_label="Cornhill",
                full_address="Cornhill, London",
                timestamp=1_700_000_000.0,
            ),
            device_id="phone1",
        )
    )
    assert db_store.load_latest_active_session("profile:elmo_arch") is not None

    assert db_store.delete_profile("elmo_arch") is True
    assert db_store.profile_exists("elmo_arch") is False
    assert db_store.load_latest_active_session("profile:elmo_arch") is None
    assert db_store.delete_profile("elmo_arch") is False


def test_session_rehydration_owner_isolation_and_fts(db_store: HearDB) -> None:
    cfg = AppConfig(
        lenses=[LensConfig(id="econ", name="Economics", enabled=True, prompt="Econ lens")],
    )
    geo = make_geo()
    fake_gemini = FakeGeminiClient(
        [
            GeminiTextResult(
                text="Cornhill sat at the heart of London's mercantile credit networks.",
                search_queries=["Cornhill London credit history"],
                sources=[GroundingSource(title="British History", uri="https://example.com/bh")],
            ),
            GeminiTextResult(
                text="The Royal Exchange was founded by Thomas Gresham in 1565.",
                search_queries=[],
                sources=[],
            ),
        ]
    )

    mgr1 = SessionManager(store=db_store, gemini=fake_gemini)
    elmo = mgr1.get("profile:elmo", profile_id="elmo")
    asyncio.run(
        elmo.execute_narration_turn(
            config=cfg,
            lat=51.5142,
            lon=-0.0885,
            heading=90.0,
            geo=geo,
            trigger_cause=TriggerCause(reason=TriggerReason.MANUAL),
            device_id="phone1",
        )
    )
    asyncio.run(
        elmo.execute_chat_turn(
            config=cfg,
            cleaned_message="Who founded the Royal Exchange?",
            lat=51.5142,
            lon=-0.0885,
            short_label="Cornhill, City of London",
            device_id="laptop1",
        )
    )

    original_session_id = elmo.session_id

    # Simulate server restart with a brand-new SessionManager backed by the same DB
    mgr2 = SessionManager(store=db_store, gemini=fake_gemini)
    restored = mgr2.get("profile:elmo", profile_id="elmo")
    assert restored.session_id == original_session_id
    assert restored.profile_id == "elmo"
    assert len(restored.ui_messages) == 3
    assert len(restored.gemini_contents) == 4
    assert restored.last_trigger_location is not None
    assert restored.last_trigger_location.short_label == "Cornhill, City of London"

    # Anonymous guest stays completely isolated from profile:elmo
    guest = mgr2.get("anon:guest_abc")
    assert guest.session_id != original_session_id
    assert guest.ui_messages == []

    # FTS5 search finds persisted narrations scoped by owner_id / profile_id
    hits = db_store.search_messages("Gresham", owner_id="profile:elmo")
    assert len(hits) == 1
    assert db_store.search_messages("Gresham", profile_id="elmo") == hits
    assert db_store.search_messages("Gresham", owner_id="anon:guest_abc") == []

    # Reset marks the previous session inactive so restart starts fresh
    restored.reset()
    assert restored.session_id != original_session_id
    mgr3 = SessionManager(store=db_store, gemini=fake_gemini)
    fresh = mgr3.get("profile:elmo", profile_id="elmo")
    assert fresh.ui_messages == []


def test_location_sample_downsampling(db_store: HearDB) -> None:
    session = WalkSession("profile:elmo", store=db_store)
    now = 1_700_000_000.0
    loc1 = CurrentLocation(
        lat=51.5142, lon=-0.0885, short_label="A", full_address="A", timestamp=now
    )
    loc_same = CurrentLocation(
        lat=51.51421, lon=-0.0885, short_label="A", full_address="A", timestamp=now + 6.0
    )
    loc_moved = CurrentLocation(
        lat=51.5145, lon=-0.0885, short_label="B", full_address="B", timestamp=now + 12.0
    )
    loc_later = CurrentLocation(
        lat=51.5145, lon=-0.0885, short_label="B", full_address="B", timestamp=now + 50.0
    )

    assert asyncio.run(session.record_location_sample_if_needed(loc1, device_id="phone1"))
    assert not asyncio.run(session.record_location_sample_if_needed(loc_same, device_id="phone1"))
    assert asyncio.run(session.record_location_sample_if_needed(loc_moved, device_id="phone1"))
    assert asyncio.run(session.record_location_sample_if_needed(loc_later, device_id="phone1"))


def test_rehydration_clears_missing_audio_url_and_keeps_existing(
    tmp_path: Path, db_store: HearDB
) -> None:
    audio_dir = tmp_path / "audio"
    audio_dir.mkdir()
    (audio_dir / "present.wav").write_bytes(b"RIFF")

    cfg = AppConfig(
        lenses=[LensConfig(id="l1", name="L1", prompt="P1")],
    )
    geo = make_geo(short_label="Cornhill", full_address="Cornhill, London", neighborhood="City")
    fake_present = FakeGeminiClient(
        [GeminiTextResult(text="One", search_queries=[], sources=[])],
        audio_url="/api/audio/present.wav",
    )
    fake_missing = FakeGeminiClient(
        [GeminiTextResult(text="Two", search_queries=[], sources=[])],
        audio_url="/api/audio/missing.wav",
    )

    mgr1 = SessionManager(store=db_store, audio_dir=audio_dir, gemini=fake_present)
    sess = mgr1.get("profile:elmo")
    asyncio.run(sess.execute_narration_turn(cfg, 51.5142, -0.0885, None, geo))
    sess._gemini = fake_missing
    asyncio.run(sess.execute_narration_turn(cfg, 51.5150, -0.0885, None, geo))

    mgr2 = SessionManager(store=db_store, audio_dir=audio_dir)
    restored = mgr2.get("profile:elmo")
    assert len(restored.ui_messages) == 2
    assert getattr(restored.ui_messages[0], "audio_url", None) == "/api/audio/present.wav"
    assert getattr(restored.ui_messages[1], "audio_url", None) is None


def test_event_ts_normalization_and_payload_truncation(db_store: HearDB) -> None:
    now = time.time()
    db_store.record_events_batch(
        [
            EventRecord(
                ts=(now - 10.0) * 1000.0,  # JS milliseconds
                source=EventSource.FRONTEND,
                level=EventLevel.INFO,
                event_type="js_ms_event",
                owner_id="profile:elmo",
                profile_id="elmo",
                device_id="phone1",
                payload={"ok": True},
            ),
            EventRecord(
                ts=now + 999999.0,  # Far future timestamp
                source=EventSource.FRONTEND,
                level=EventLevel.INFO,
                event_type="future_event",
                owner_id="profile:elmo",
                profile_id="elmo",
                device_id="phone1",
                payload={"blob": "x" * 20000},
            ),
        ]
    )
    events = {e["event_type"]: e for e in db_store.get_recent_events(profile_id="elmo")}
    assert events["js_ms_event"]["ts"] == pytest.approx(now - 10.0, abs=2.0)
    assert events["js_ms_event"]["device_id"] == "phone1"
    assert events["future_event"]["ts"] <= time.time() + 1.0
    assert events["future_event"]["payload"].get("_truncated") is True


def test_last_audio_ended_at_persists_without_creating_row(db_store: HearDB) -> None:
    # Updating a non-existent session should not insert a row
    db_store.update_last_audio_ended_at("missing_session", 1234.5)
    assert db_store.load_latest_active_session("profile:elmo") is None

    # Updating an existing session persists last_audio_ended_at across reload
    cfg = AppConfig(
        lenses=[LensConfig(id="l1", name="L1", prompt="P1")],
    )
    geo = make_geo(short_label="Cornhill", full_address="Cornhill, London", neighborhood="City")
    fake_gemini = FakeGeminiClient(
        [GeminiTextResult(text="Hi", search_queries=[], sources=[])],
        audio_url="/api/audio/clip.wav",
    )
    sess = WalkSession(owner_id="profile:elmo", store=db_store, gemini=fake_gemini)
    asyncio.run(sess.execute_narration_turn(cfg, 51.5142, -0.0885, None, geo))
    changed = sess.update_audio_state(
        lat=51.5142,
        lon=-0.0885,
        is_playing_audio=False,
        audio_just_ended=True,
        device_id="phone1",
        now=5000.0,
    )
    assert changed
    asyncio.run(sess.persist_last_audio_ended_at())

    reloaded = db_store.load_latest_active_session("profile:elmo")
    assert reloaded is not None
    assert reloaded.last_audio_ended_at == pytest.approx(5000.0)


def test_find_nearby_topics_filters_by_distance_age_owner_session_and_exclusions(
    db_store: HearDB,
) -> None:
    now = 1_750_000_000.0

    def _seed(
        msg_id: str,
        *,
        session_id: str,
        owner_id: str = "profile:elmo",
        lat: float,
        lon: float,
        age_days: float,
        topic_summary: str | None,
    ) -> None:
        ts = now - age_days * 86400.0
        snap = SessionSnapshot(
            session_id=session_id,
            owner_id=owner_id,
            profile_id="elmo" if owner_id == "profile:elmo" else "other",
            started_at=ts,
            last_active_at=ts,
            last_trigger_location=None,
            last_trigger_time=ts,
            last_audio_ended_at=None,
        )
        msg = AssistantMessage(
            id=msg_id,
            type="narration",
            timestamp=ts,
            location=MessageLocation(lat=lat, lon=lon, short_label=f"Spot {msg_id}"),
            model="gemini-helium",
            text=f"Body for {msg_id}",
        )
        db_store.save_narration_turn(
            session=snap,
            message=msg,
            prompt_text="Prompt",
            topic_summary=topic_summary,
        )

    # Query point: West End Lane, West Hampstead (51.5470, -0.1910)
    _seed(
        "near_recent",
        session_id="s_old1",
        lat=51.5474,
        lon=-0.1908,
        age_days=2.0,
        topic_summary="W. H. Suttle developing the Greek streets",
    )
    _seed(
        "mid_older",
        session_id="s_old2",
        lat=51.5495,
        lon=-0.1910,
        age_days=18.0,
        topic_summary="Fortune Green cemetery and Hampstead vestry",
    )
    _seed(
        "same_session",
        session_id="s_current",
        lat=51.5470,
        lon=-0.1910,
        age_days=0.01,
        topic_summary="Already in current walk",
    )
    _seed(
        "too_old",
        session_id="s_old3",
        lat=51.5471,
        lon=-0.1910,
        age_days=45.0,
        topic_summary="Expired beyond 30-day lookback",
    )
    _seed(
        "too_far",
        session_id="s_old4",
        lat=51.5140,
        lon=-0.1070,
        age_days=1.0,
        topic_summary="Fleet Street far outside sanity radius",
    )
    _seed(
        "other_owner",
        session_id="s_other",
        owner_id="profile:other",
        lat=51.5471,
        lon=-0.1910,
        age_days=1.0,
        topic_summary="Belongs to another profile",
    )
    _seed(
        "no_summary",
        session_id="s_old5",
        lat=51.5471,
        lon=-0.1910,
        age_days=1.0,
        topic_summary=None,
    )

    topics = db_store.find_nearby_topics(
        "profile:elmo",
        51.5470,
        -0.1910,
        exclude_session_id="s_current",
        max_radius_meters=1500.0,
        max_age_seconds=30.0 * 86400.0,
        limit=10,
        now=now,
    )
    assert [t.message_id for t in topics] == ["near_recent", "mid_older"]
    assert topics[0].distance_m < topics[1].distance_m
    assert topics[0].topic_summary == "W. H. Suttle developing the Greek streets"

    # Excluding an already-injected message ID skips it cleanly
    filtered = db_store.find_nearby_topics(
        "profile:elmo",
        51.5470,
        -0.1910,
        exclude_session_id="s_current",
        exclude_message_ids={"near_recent"},
        max_radius_meters=1500.0,
        max_age_seconds=30.0 * 86400.0,
        limit=10,
        now=now,
    )
    assert [t.message_id for t in filtered] == ["mid_older"]

    # Backfill helpers find the missing summary and update it
    missing = db_store.list_narrations_missing_topic_summary(
        max_age_seconds=30.0 * 86400.0,
        owner_id="profile:elmo",
        now=now,
    )
    assert [c.message_id for c in missing] == ["no_summary"]
    assert db_store.update_topic_summary("no_summary", "Backfilled Decca Studios summary")
    assert (
        db_store.list_narrations_missing_topic_summary(
            max_age_seconds=30.0 * 86400.0,
            owner_id="profile:elmo",
            now=now,
        )
        == []
    )
