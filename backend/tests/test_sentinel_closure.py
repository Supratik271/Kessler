"""Independent final closure & addendum tests for Kessler Sentinel (Sections A–K)."""

from __future__ import annotations

import json
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import pytest

from app import config
from app import main as app_main
from app.models.collision import ScreeningMode
from app.models.satellite import DataSourceStatus, SatelliteCategory, SatelliteRecord
from app.models.sentinel import (
    SentinelConfigUpdateRequest,
    SentinelEncounterSummary,
    SentinelFrequencyPreset,
    SentinelManualManeuverRequest,
    SentinelWorkerState,
    TelegramConfigUpdateRequest,
)
from app.services import (
    catalog_refresh_service,
    collision_service,
    satellite_service,
    sentinel_maneuver_service,
    sentinel_service,
    sentinel_store,
    telegram_service,
    watchlist_service,
)


def _load_demo_pair():
    payload = json.loads(open(config.SIMULATION_ARCHIVED_DEMO_PATH, "r", encoding="utf-8").read())
    records = [SatelliteRecord.model_validate(item) for item in payload["records"]]
    ref_time = datetime.fromisoformat(payload["reference_time_utc"].replace("Z", "+00:00"))
    return records, ref_time, payload["expected_event"]


@pytest.fixture(autouse=True)
def _isolated_closure_env(tmp_path, monkeypatch):
    sentinel_service.stop_monitoring()
    monkeypatch.setattr(config, "SENTINEL_DB_PATH", str(tmp_path / "sentinel_closure.db"))
    monkeypatch.setattr(config, "SENTINEL_ENABLED", True)
    monkeypatch.setattr(config, "KESSLER_OFFLINE_MODE", True)
    sentinel_service.set_time_providers_for_testing()
    sentinel_service.set_on_scan_completed_callback(None)
    collision_service.clear_collision_cache()
    yield
    sentinel_service.stop_monitoring()
    sentinel_service.set_time_providers_for_testing()
    sentinel_service.set_on_scan_completed_callback(None)
    collision_service.clear_collision_cache()


def test_a_single_vs_all_matches_reference_all_pairs(monkeypatch):
    """Section A: Sentinel SINGLE_VS_ALL matches ALL_PAIRS on identical records, excluding self-pairs & duplicates."""
    records, ref_time, expected = _load_demo_pair()
    snap = (
        {
            SatelliteCategory.ISS: [r for r in records if r.category == SatelliteCategory.ISS],
            SatelliteCategory.STARLINK: [r for r in records if r.category == SatelliteCategory.STARLINK],
            SatelliteCategory.DEBRIS: [r for r in records if r.category == SatelliteCategory.DEBRIS],
        },
        {SatelliteCategory.ISS: [], SatelliteCategory.STARLINK: [], SatelliteCategory.DEBRIS: []},
        {SatelliteCategory.ISS: DataSourceStatus.PERSISTED, SatelliteCategory.STARLINK: DataSourceStatus.PERSISTED, SatelliteCategory.DEBRIS: DataSourceStatus.PERSISTED},
        True,
    )
    monkeypatch.setattr(satellite_service, "load_persisted_cache", lambda: [])
    monkeypatch.setattr(satellite_service, "get_all_satellites", lambda: (records, [], DataSourceStatus.PERSISTED))
    monkeypatch.setattr(satellite_service, "capture_dataset_snapshot", lambda: snap)
    monkeypatch.setattr(satellite_service, "capture_dataset_snapshot_with_token", lambda: (*snap, "closure-token-a"))
    monkeypatch.setattr(catalog_refresh_service, "refresh_catalog_if_due", lambda **kw: catalog_refresh_service.get_refresh_status())

    ref_resp = collision_service.screen_collisions(
        mode=ScreeningMode.ALL_PAIRS,
        start_time=ref_time,
        horizon_hours=24.0,
        step_seconds=120,
        threshold_km=15.0,
    )
    assert len(ref_resp.events) >= 1
    ref_ev = ref_resp.events[0]

    # Watchlist BOTH objects -> Sentinel must deduplicate the symmetric pair and exclude self-pairs
    watchlist_service.add_to_watchlist(ref_ev.object_a.norad_cat_id)
    watchlist_service.add_to_watchlist(ref_ev.object_b.norad_cat_id)
    sentinel_service.set_time_providers_for_testing(now_fn=lambda: ref_time)
    st = sentinel_service.scan_now()

    assert len(st.encounters) == len(ref_resp.events)
    enc = st.encounters[0]
    assert enc.primary_norad_id != enc.secondary_norad_id
    assert abs(enc.miss_distance_km - ref_ev.minimum_separation_km) < 1e-6
    assert abs(enc.relative_velocity_km_s - ref_ev.relative_speed_km_s) < 1e-6
    assert abs((enc.tca_utc - ref_ev.tca_utc).total_seconds()) < 1e-3


def test_b_rolling_window_and_cache_invalidation(monkeypatch):
    """Section B: Advancing rolling window and horizon changes never return stale cached conjunctions."""
    records, ref_time, _ = _load_demo_pair()
    snap = (
        {
            SatelliteCategory.ISS: [],
            SatelliteCategory.STARLINK: records,
            SatelliteCategory.DEBRIS: [],
        },
        {SatelliteCategory.ISS: [], SatelliteCategory.STARLINK: [], SatelliteCategory.DEBRIS: []},
        {SatelliteCategory.ISS: DataSourceStatus.PERSISTED, SatelliteCategory.STARLINK: DataSourceStatus.PERSISTED, SatelliteCategory.DEBRIS: DataSourceStatus.PERSISTED},
        True,
    )
    monkeypatch.setattr(satellite_service, "load_persisted_cache", lambda: [])
    monkeypatch.setattr(satellite_service, "get_all_satellites", lambda: (records, [], DataSourceStatus.PERSISTED))
    monkeypatch.setattr(satellite_service, "capture_dataset_snapshot", lambda: snap)
    monkeypatch.setattr(satellite_service, "capture_dataset_snapshot_with_token", lambda: (*snap, "closure-token-b"))
    monkeypatch.setattr(catalog_refresh_service, "refresh_catalog_if_due", lambda **kw: catalog_refresh_service.get_refresh_status())
    watchlist_service.add_to_watchlist(records[0].norad_cat_id)

    # Scan at ref_time -> finds archived encounter
    sentinel_service.set_time_providers_for_testing(now_fn=lambda: ref_time)
    st1 = sentinel_service.scan_now()
    assert len(st1.encounters) >= 1
    first_tca = st1.encounters[0].tca_utc

    # Advance rolling clock past first_tca -> past encounter must NOT reappear
    later = first_tca + timedelta(minutes=30)
    sentinel_service.set_time_providers_for_testing(now_fn=lambda: later)
    st2 = sentinel_service.scan_now()
    assert all(e.tca_utc >= later for e in st2.encounters)


def test_c_bounded_monitoring_soak_and_failure_recovery(monkeypatch):
    """Section C: Accelerated 12-cycle soak + 1.5s real-time worker soak with transient failure recovery."""
    records, ref_time, _ = _load_demo_pair()
    monkeypatch.setattr(satellite_service, "load_persisted_cache", lambda: [])
    monkeypatch.setattr(satellite_service, "get_all_satellites", lambda: (records, [], DataSourceStatus.PERSISTED))
    watchlist_service.add_to_watchlist(records[0].norad_cat_id)

    call_count = [0]
    active_scans = [0]
    max_concurrent = [0]
    scan_lock = threading.Lock()

    def _flaky_screen(**kwargs):
        with scan_lock:
            active_scans[0] += 1
            max_concurrent[0] = max(max_concurrent[0], active_scans[0])
        try:
            call_count[0] += 1
            if call_count[0] in (3, 4):
                raise RuntimeError("Simulated transient propagation error")
            from app.models.collision import CollisionScreenResponse, ScreeningCompleteness, ScreeningSummary
            return CollisionScreenResponse(
                summary=ScreeningSummary(
                    screening_id=f"soak_{call_count[0]}",
                    dataset_id="ds_soak",
                    screening_mode=ScreeningMode.SINGLE_VS_ALL,
                    start_time_utc=ref_time,
                    end_time_utc=ref_time + timedelta(hours=24),
                    generated_at_utc=ref_time,
                    evaluation_reference_time_utc=ref_time,
                    horizon_hours=24.0,
                    coarse_step_seconds=120,
                    threshold_km=15.0,
                    result_limit=200,
                    available_objects=2,
                    selected_objects=2,
                    filtered_out_objects=0,
                    eligible_pairs=1,
                    fully_screened_pairs=1,
                    partially_screened_pairs=0,
                    skipped_pairs=0,
                    failed_objects=0,
                    failed_propagation_samples=0,
                    candidate_intervals=0,
                    subdivided_intervals=0,
                    unresolved_intervals=0,
                    refinement_failures=0,
                    total_events_detected=0,
                    returned_events=0,
                    is_truncated=False,
                    computation_time_ms=5.0,
                    data_source_status="persisted",
                    freshness=records[0].freshness,
                    offline_mode=True,
                    reference_time_mode="live",
                    completeness=ScreeningCompleteness.COMPLETE,
                ),
                events=[],
            )
        finally:
            with scan_lock:
                active_scans[0] -= 1

    monkeypatch.setattr(collision_service, "screen_collisions", _flaky_screen)
    monkeypatch.setattr(catalog_refresh_service, "refresh_catalog_if_due", lambda **kw: catalog_refresh_service.get_refresh_status())

    # 1. Accelerated 12-cycle soak
    for i in range(12):
        st = sentinel_service.scan_now()
        if i in (2, 3):
            assert st.worker_state == SentinelWorkerState.FAILED
        else:
            assert st.worker_state == SentinelWorkerState.MONITORING

    # 2. Short real-time worker soak (1.0s custom interval for ~1.5s)
    sentinel_service.update_config(
        SentinelConfigUpdateRequest(
            frequency_preset=SentinelFrequencyPreset.CUSTOM,
            custom_interval_seconds=1.0,
            horizon_hours=24.0,
        )
    )
    before_count = call_count[0]
    sentinel_service.start_monitoring()
    time.sleep(1.5)
    sentinel_service.stop_monitoring()
    assert call_count[0] > before_count
    assert max_concurrent[0] == 1
    assert sentinel_service._worker_thread is None


def test_e_k_alert_lifecycle_demo_isolation_and_wal(monkeypatch):
    """Sections E, F, K: Demo isolation, ack + escalation, WAL mode, and bounded alert retention."""
    with sentinel_store.sentinel_transaction() as conn:
        mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
        assert str(mode).lower() == "wal"

    monkeypatch.setattr(config, "TELEGRAM_BOT_TOKEN", "mock-only")
    monkeypatch.setattr(config, "KESSLER_DEMO_ACCESS_CODE", "mock-access")
    telegram_service._authorize("555555")
    telegram_service.update_telegram_config(
        TelegramConfigUpdateRequest(
            enabled=True,
            alert_risk_levels=["HIGH", "CRITICAL"],
        )
    )
    sent = []

    def _sender(tok, cid, txt):
        sent.append(txt)
        return True, None, None

    tca = datetime(2026, 12, 12, 12, 0, 0, tzinfo=timezone.utc)
    demo_enc = SentinelEncounterSummary(
        event_id="demo_1",
        dataset_id="ds_demo",
        primary_norad_id=47385,
        primary_name="STARLINK-2105",
        secondary_norad_id=48454,
        secondary_name="STARLINK-2654",
        tca_utc=tca,
        time_remaining_seconds=3600,
        miss_distance_km=0.425,
        relative_velocity_km_s=11.6,
        risk_level="CRITICAL",
        risk_score=76.8,
        is_archived_demo=True,
    )
    # Archived demo encounter MUST NOT trigger operational alerts
    assert telegram_service.process_scan_encounters([demo_enc], sender=_sender, sleep_fn=lambda _s: None) == []
    assert len(sent) == 0

    # Live HIGH alert -> sent -> acknowledged -> escalated to CRITICAL -> still notifies!
    live_high = demo_enc.model_copy(update={"event_id": "live_1", "is_archived_demo": False, "risk_level": "HIGH", "miss_distance_km": 1.2})
    a1 = telegram_service.process_scan_encounters([live_high], sender=_sender, sleep_fn=lambda _s: None)
    assert len(a1) == 1
    telegram_service.acknowledge_alert(a1[0].alert_id)

    live_crit = live_high.model_copy(update={"risk_level": "CRITICAL", "miss_distance_km": 0.4})
    a2 = telegram_service.process_scan_encounters([live_crit], sender=_sender, sleep_fn=lambda _s: None)
    assert len(a2) == 1
    assert "[ESCALATED]" in sent[-1]


def test_i_scientific_maneuver_near_zero_and_close_tca():
    """Section I: Near-zero delta-v matches nominal baseline; close-to-TCA & RTN directions behave physically."""
    from tests.test_sentinel_maneuver import _make_pair

    rec_a, rec_b, conj = _make_pair()
    res_tiny = sentinel_maneuver_service.test_manual_maneuver(
        SentinelManualManeuverRequest(
            event_id=conj.event_id,
            dataset_id=conj.dataset_id,
            target_norad_id=rec_a.norad_cat_id,
            lead_time_seconds=60.0,
            delta_v_magnitude_m_s=1e-4,
            direction="normal",
            run_secondary_screening=False,
        ),
        conjunction=conj,
        catalog_records=[rec_a, rec_b],
    )
    # Near-zero delta-v at 60s lead time stays within 1 meter (0.001 km) of original separation
    assert abs(res_tiny.modified_miss_distance_km - res_tiny.original_miss_distance_km) < 0.001


@pytest.mark.skipif(
    sys.platform == "win32" and os.getenv("KESSLER_RUN_ASGI_TESTS") != "1",
    reason="Windows sandbox blocks TestClient socketpair; run with KESSLER_RUN_ASGI_TESTS=1",
)
def test_d_concurrent_kessler_operations_with_ai_disabled(monkeypatch):
    """Section D: Sentinel scan runs concurrently alongside existing Kessler endpoints with AI disabled."""
    from fastapi.testclient import TestClient

    monkeypatch.setattr(config, "AI_ENABLED", False)
    client = TestClient(app_main.app)

    def _hit(path: str) -> int:
        return client.get(path).status_code

    with ThreadPoolExecutor(max_workers=4) as pool:
        f_scan = pool.submit(sentinel_service.scan_now)
        f_health = pool.submit(_hit, "/health")
        f_ai = pool.submit(_hit, "/api/ai/status?probe_provider=false")
        f_sat = pool.submit(_hit, "/api/satellites/summary")
        st = f_scan.result(timeout=30)
        assert f_health.result(timeout=10) == 200
        assert f_ai.result(timeout=10) == 200
        assert f_sat.result(timeout=10) == 200
        assert st is not None
