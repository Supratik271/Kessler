"""Unit tests for Kessler Sentinel Step 4: 24/7 Monitoring Engine."""

from __future__ import annotations

import threading
import time
from datetime import datetime, timedelta, timezone

import pytest

from app import config
from app.models.collision import (
    CollisionScreenResponse,
    ConjunctionEvent,
    ConjunctionObjectState,
    ScreeningCompleteness,
    ScreeningMode,
    ScreeningSummary,
)
from app.models.orbit import CartesianPosition, CartesianVelocity
from app.models.risk import (
    BatchRiskAssessmentResponse,
    BatchRiskAssessmentSummary,
    ConjunctionRiskAssessment,
    DataConfidenceAssessment,
    DataConfidenceLevel,
    RecommendedAction,
    RiskComponentContributions,
    RiskLevel,
)
from app.models.satellite import DataFreshness, DataSourceStatus, SatelliteCategory, SatelliteRecord
from app.models.sentinel import (
    SentinelConfigUpdateRequest,
    SentinelFrequencyPreset,
    SentinelWorkerState,
)
from app.services import (
    catalog_refresh_service,
    collision_service,
    risk_service,
    satellite_service,
    sentinel_service,
    watchlist_service,
)


def _sat(norad_id: int, name: str) -> SatelliteRecord:
    return SatelliteRecord(
        norad_cat_id=norad_id,
        object_name=name,
        object_id=f"2026-{norad_id:03d}A",
        category=SatelliteCategory.STARLINK,
        epoch="2026-12-10T10:00:00Z",
        inclination=53.0,
        eccentricity=0.0004,
        ra_of_asc_node=100.0,
        arg_of_pericenter=50.0,
        mean_anomaly=10.0,
        mean_motion=15.1,
        bstar=0.0001,
        retrieved_at=datetime(2026, 12, 10, 12, 0, 0, tzinfo=timezone.utc),
        source_provider="CelesTrak",
        source_category="starlink",
        freshness=DataFreshness.FRESH,
        skyfield_valid=True,
        raw_omm={"OBJECT_NAME": name, "NORAD_CAT_ID": str(norad_id)},
    )


@pytest.fixture(autouse=True)
def _isolated_sentinel_engine(tmp_path, monkeypatch):
    sentinel_service.stop_monitoring()
    monkeypatch.setattr(config, "SENTINEL_DB_PATH", str(tmp_path / "sentinel_engine_test.db"))
    monkeypatch.setattr(config, "SENTINEL_ENABLED", True)
    monkeypatch.setattr(config, "KESSLER_OFFLINE_MODE", True)
    sentinel_service.set_time_providers_for_testing()
    sentinel_service.set_on_scan_completed_callback(None)
    yield
    sentinel_service.stop_monitoring()
    sentinel_service.set_time_providers_for_testing()
    sentinel_service.set_on_scan_completed_callback(None)


def test_presets_custom_interval_and_horizon_validation():
    for preset, expected_s in [
        (SentinelFrequencyPreset.ONE_MIN, 60.0),
        (SentinelFrequencyPreset.FIVE_MIN, 300.0),
        (SentinelFrequencyPreset.FIFTEEN_MIN, 900.0),
        (SentinelFrequencyPreset.THIRTY_MIN, 1800.0),
    ]:
        st = sentinel_service.update_config(
            SentinelConfigUpdateRequest(frequency_preset=preset, horizon_hours=24.0)
        )
        assert st.scan_interval_seconds == expected_s

    st_custom = sentinel_service.update_config(
        SentinelConfigUpdateRequest(
            frequency_preset=SentinelFrequencyPreset.CUSTOM,
            custom_interval_seconds=2.5,
            horizon_hours=168.0,
        )
    )
    assert st_custom.scan_interval_seconds == 2.5
    assert st_custom.horizon_hours == 168.0

    with pytest.raises(ValueError):
        sentinel_service.update_config(
            SentinelConfigUpdateRequest(
                frequency_preset=SentinelFrequencyPreset.CUSTOM,
                custom_interval_seconds=None,
                horizon_hours=24.0,
            )
        )

    with pytest.raises(ValueError):
        sentinel_service.update_config(
            SentinelConfigUpdateRequest(frequency_preset=SentinelFrequencyPreset.FIVE_MIN, horizon_hours=48.0)
        )


def test_scan_now_dedup_slow_scan_warning_and_restart_recovery(monkeypatch):
    records = [_sat(47385, "STARLINK-2105"), _sat(48454, "STARLINK-2654")]
    monkeypatch.setattr(satellite_service, "load_persisted_cache", lambda: [])
    monkeypatch.setattr(satellite_service, "get_all_satellites", lambda: (records, [], DataSourceStatus.PERSISTED))
    monkeypatch.setattr(catalog_refresh_service, "refresh_catalog_if_due", lambda **kwargs: catalog_refresh_service.get_refresh_status())

    watchlist_service.add_to_watchlist(47385)
    watchlist_service.add_to_watchlist(48454)

    now = datetime(2026, 12, 10, 18, 0, 0, tzinfo=timezone.utc)
    mono_t = [100.0]
    sentinel_service.set_time_providers_for_testing(now_fn=lambda: now, monotonic_fn=lambda: mono_t[0])

    def _mock_screen(**kwargs):
        # Advance simulated monotonic clock by 2.5s per watchlisted sat (5s total > 2s interval)
        mono_t[0] += 2.5
        tca = now + timedelta(hours=3)
        obj_a = ConjunctionObjectState(
            object_name="STARLINK-2105",
            norad_cat_id=47385,
            category=SatelliteCategory.STARLINK,
            orbital_epoch_utc="2026-12-10T10:00:00Z",
            retrieved_at_utc=now,
            position_gcrs_km=CartesianPosition(x_km=6800.0, y_km=0.0, z_km=0.0),
            velocity_gcrs_km_s=CartesianVelocity(vx_km_s=0.0, vy_km_s=7.6, vz_km_s=0.0, speed_km_s=7.6),
            freshness=DataFreshness.FRESH,
            data_source_status="persisted",
        )
        obj_b = ConjunctionObjectState(
            object_name="STARLINK-2654",
            norad_cat_id=48454,
            category=SatelliteCategory.STARLINK,
            orbital_epoch_utc="2026-12-10T10:00:00Z",
            retrieved_at_utc=now,
            position_gcrs_km=CartesianPosition(x_km=6800.4, y_km=0.0, z_km=0.0),
            velocity_gcrs_km_s=CartesianVelocity(vx_km_s=0.0, vy_km_s=-4.0, vz_km_s=0.0, speed_km_s=4.0),
            freshness=DataFreshness.FRESH,
            data_source_status="persisted",
        )
        ev = ConjunctionEvent(
            event_id="evt_sentinel_1",
            dataset_id="ds_sentinel_test",
            tca_utc=tca,
            minimum_separation_km=0.425,
            relative_speed_km_s=11.6,
            relative_position_gcrs_km=CartesianPosition(x_km=-0.4, y_km=0.0, z_km=0.0),
            relative_velocity_gcrs_km_s=CartesianVelocity(vx_km_s=0.0, vy_km_s=11.6, vz_km_s=0.0, speed_km_s=11.6),
            time_until_tca_seconds=10800.0,
            has_passed=False,
            refinement_status="converged",
            object_a=obj_a,
            object_b=obj_b,
        )
        summary = ScreeningSummary(
            screening_id="scr_sentinel_1",
            dataset_id="ds_sentinel_test",
            screening_mode=ScreeningMode.SINGLE_VS_ALL,
            start_time_utc=now,
            end_time_utc=now + timedelta(hours=24),
            generated_at_utc=now,
            evaluation_reference_time_utc=now,
            horizon_hours=24.0,
            coarse_step_seconds=120,
            threshold_km=15.0,
            result_limit=200,
            available_objects=2000,
            selected_objects=2000,
            filtered_out_objects=0,
            eligible_pairs=1999,
            fully_screened_pairs=1999,
            partially_screened_pairs=0,
            skipped_pairs=0,
            failed_objects=0,
            failed_propagation_samples=0,
            candidate_intervals=1,
            subdivided_intervals=0,
            unresolved_intervals=0,
            refinement_failures=0,
            total_events_detected=1,
            returned_events=1,
            is_truncated=False,
            computation_time_ms=250.0,
            data_source_status="persisted",
            freshness=DataFreshness.FRESH,
            offline_mode=True,
            reference_time_mode="live",
            completeness=ScreeningCompleteness.COMPLETE,
        )
        return CollisionScreenResponse(summary=summary, events=[ev])

    monkeypatch.setattr(collision_service, "screen_collisions", _mock_screen)

    sentinel_service.update_config(
        SentinelConfigUpdateRequest(
            frequency_preset=SentinelFrequencyPreset.CUSTOM,
            custom_interval_seconds=2.0,
            horizon_hours=24.0,
        )
    )
    status = sentinel_service.scan_now()
    assert status.last_error is None
    assert status.worker_state == SentinelWorkerState.MONITORING
    assert len(status.encounters) == 1  # symmetric pair deduplicated across both watchlisted sats
    assert status.encounters[0].risk_level == "CRITICAL"
    assert status.interval_performance_warning is not None
    assert status.effective_interval_seconds >= 5.0

    # Duplicate worker prevention + restart recovery
    st1 = sentinel_service.start_monitoring()
    t1 = sentinel_service._worker_thread
    st2 = sentinel_service.start_monitoring()
    t2 = sentinel_service._worker_thread
    assert t1 is not None and t1 is t2
    assert st2.monitoring_enabled is True

    # Shutdown preserves persisted enabled=True; restore brings worker back
    sentinel_service.shutdown_sentinel()
    assert sentinel_service._worker_thread is None
    sentinel_service.restore_sentinel_on_startup()
    assert sentinel_service._worker_thread is not None and sentinel_service._worker_thread.is_alive()
    sentinel_service.stop_monitoring()


def test_busy_manual_admission_and_stop_during_scan(monkeypatch):
    entered, release = threading.Event(), threading.Event()
    calls = []

    def blocked(**kw):
        calls.append(kw)
        entered.set()
        release.wait(2)
        return []

    monkeypatch.setattr(sentinel_service, "_execute_single_scan", blocked)
    sentinel_service.start_monitoring()
    try:
        assert entered.wait(1)
        original = sentinel_service._worker_thread
        sentinel_service.start_monitoring()
        sentinel_service.scan_now()
        assert sentinel_service._worker_thread is original and len(calls) == 1
        with monkeypatch.context() as context:
            context.setattr(original, "join", lambda timeout: None)
            stopped = sentinel_service.stop_monitoring()
            assert not stopped.monitoring_enabled and stopped.next_scheduled_scan_at is None
            assert sentinel_service._worker_thread is original
            with pytest.raises(RuntimeError, match="stopping"):
                sentinel_service.start_monitoring()
    finally:
        release.set()
        sentinel_service.stop_monitoring()
    assert len(calls) == 1


def test_cadence_and_recovery(monkeypatch):
    times = [0.]
    delays = []
    monkeypatch.setattr(sentinel_service, "_monotonic_fn", lambda: times[0])
    monkeypatch.setattr(sentinel_service, "_load_persisted_config",
                        lambda: (True, SentinelFrequencyPreset.CUSTOM, 5, 24))
    def execute(**kwargs):
        times[0] += 2
        if not delays:
            raise RuntimeError("provider failure")
        return []
    def wait(timeout):
        delays.append(timeout)
        times[0] += timeout
        if len(delays) == 2:
            sentinel_service._stop_event.set()
    monkeypatch.setattr(sentinel_service, "_execute_single_scan", execute)
    monkeypatch.setattr(sentinel_service._wakeup_event, "wait", wait)
    sentinel_service._stop_event.clear()
    sentinel_service._worker_loop()
    assert delays == [3, 3]
    assert sentinel_service._measured_interval_seconds == 5
