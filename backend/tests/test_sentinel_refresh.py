"""Unit tests for Kessler Sentinel Step 2: Automatic CelesTrak Data Refresh."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from app import config
from app.models.satellite import DataFreshness, SatelliteCategory, SatelliteRecord
from app.services import catalog_refresh_service, satellite_service


def _make_record(
    norad_id: int,
    name: str,
    category: SatelliteCategory,
    epoch: str,
    mean_motion: float = 15.5,
    skyfield_valid: bool = True,
) -> SatelliteRecord:
    return SatelliteRecord(
        norad_cat_id=norad_id,
        object_name=name,
        object_id=f"2026-{norad_id:03d}A",
        category=category,
        epoch=epoch,
        inclination=51.6,
        eccentricity=0.0005,
        ra_of_asc_node=120.0,
        arg_of_pericenter=45.0,
        mean_anomaly=10.0,
        mean_motion=mean_motion,
        bstar=0.0001,
        retrieved_at=datetime(2026, 12, 10, 12, 0, 0, tzinfo=timezone.utc),
        source_provider="CelesTrak",
        source_category=category.value,
        freshness=DataFreshness.FRESH,
        skyfield_valid=skyfield_valid,
        raw_omm={"OBJECT_NAME": name, "NORAD_CAT_ID": str(norad_id), "EPOCH": epoch},
    )


@pytest.fixture(autouse=True)
def _isolated_sentinel_refresh_state(tmp_path, monkeypatch):
    cat_db = str(tmp_path / "catalog_refresh_test.db")
    monkeypatch.setattr(config, "SENTINEL_DB_PATH", str(tmp_path / "sentinel_refresh_test.db"))
    monkeypatch.setattr(config, "KESSLER_CACHE_DB_PATH", cat_db)
    monkeypatch.setattr(satellite_service, "KESSLER_CACHE_DB_PATH", cat_db)
    monkeypatch.setattr(satellite_service, "_persisted_loaded", True)
    monkeypatch.setattr(config, "KESSLER_OFFLINE_MODE", False)
    catalog_refresh_service.set_on_catalog_changed_callback(None)
    for cat in (SatelliteCategory.ISS, SatelliteCategory.STARLINK, SatelliteCategory.DEBRIS):
        entry = satellite_service._cache[cat]
        with entry.lock:
            entry.records = []
            entry.last_retrieved_at = None
            entry.generation = 0
    yield
    catalog_refresh_service.set_on_catalog_changed_callback(None)


def test_normal_refresh_epoch_merge_and_unchanged_detection():
    t0 = datetime(2026, 12, 10, 12, 0, 0, tzinfo=timezone.utc)
    rec_iss = _make_record(25544, "ISS (ZARYA)", SatelliteCategory.ISS, "2026-12-10T10:00:00Z")
    rec_sl = _make_record(47385, "STARLINK-2105", SatelliteCategory.STARLINK, "2026-12-10T10:00:00Z")

    changed_events = []
    catalog_refresh_service.set_on_catalog_changed_callback(lambda ver, cnt: changed_events.append((ver, cnt)))

    status1 = catalog_refresh_service.refresh_catalog_if_due(
        fetcher=lambda: (
            {
                SatelliteCategory.ISS: [rec_iss],
                SatelliteCategory.STARLINK: [rec_sl],
                SatelliteCategory.DEBRIS: [],
            },
            [],
        ),
        now_utc=t0,
    )
    assert status1.refresh_status == "updated"
    assert status1.last_changed_count == 2
    assert status1.record_count == 2
    assert status1.degraded is False
    assert len(changed_events) == 1

    # Unchanged refresh 2h1m later -> unchanged, callback NOT fired
    t1 = t0 + timedelta(hours=2, minutes=1)
    status2 = catalog_refresh_service.refresh_catalog_if_due(
        fetcher=lambda: (
            {
                SatelliteCategory.ISS: [rec_iss],
                SatelliteCategory.STARLINK: [rec_sl],
                SatelliteCategory.DEBRIS: [],
            },
            [],
        ),
        now_utc=t1,
    )
    assert status2.refresh_status == "unchanged"
    assert status2.last_changed_count == 0
    assert status2.catalog_version == status1.catalog_version
    assert len(changed_events) == 1


def test_older_and_invalid_records_rejected_and_missing_preserved():
    t0 = datetime(2026, 12, 10, 12, 0, 0, tzinfo=timezone.utc)
    newer_iss = _make_record(25544, "ISS (ZARYA)", SatelliteCategory.ISS, "2026-12-10T11:00:00Z", mean_motion=15.50)
    valid_sl = _make_record(47385, "STARLINK-2105", SatelliteCategory.STARLINK, "2026-12-10T11:00:00Z")

    catalog_refresh_service.apply_provider_records(
        {
            SatelliteCategory.ISS: [newer_iss],
            SatelliteCategory.STARLINK: [valid_sl],
            SatelliteCategory.DEBRIS: [],
        },
        now_utc=t0,
    )

    # Incoming has: older ISS, invalid Skyfield ISS-2, and omits STARLINK-2105
    older_iss = _make_record(25544, "ISS (ZARYA)", SatelliteCategory.ISS, "2026-12-09T11:00:00Z", mean_motion=14.99)
    invalid_deb = _make_record(99999, "BAD-DEB", SatelliteCategory.DEBRIS, "2026-12-10T12:00:00Z", skyfield_valid=False)

    status, changed = catalog_refresh_service.apply_provider_records(
        {
            SatelliteCategory.ISS: [older_iss],
            SatelliteCategory.STARLINK: [],  # partial response omits valid_sl
            SatelliteCategory.DEBRIS: [invalid_deb],
        },
        now_utc=t0 + timedelta(hours=3),
    )
    assert changed == 0
    assert status.record_count == 2
    assert satellite_service._cache[SatelliteCategory.ISS].records[0].mean_motion == 15.50
    assert len(satellite_service._cache[SatelliteCategory.STARLINK].records) == 1


def test_failed_download_backoff_and_restart_recovery():
    t0 = datetime(2026, 12, 10, 12, 0, 0, tzinfo=timezone.utc)
    rec_iss = _make_record(25544, "ISS (ZARYA)", SatelliteCategory.ISS, "2026-12-10T10:00:00Z")
    catalog_refresh_service.apply_provider_records({SatelliteCategory.ISS: [rec_iss]}, now_utc=t0)

    def _fail_fetch():
        raise RuntimeError("HTTP 429 Too Many Requests")

    t_fail = t0 + timedelta(hours=3)
    s1 = catalog_refresh_service.refresh_catalog_if_due(fetcher=_fail_fetch, now_utc=t_fail)
    assert s1.refresh_status == "failed"
    assert s1.degraded is True
    assert s1.consecutive_failures == 1
    assert s1.record_count == 1  # last-known-good preserved
    assert s1.next_eligible_refresh_at == t_fail + timedelta(seconds=config.SENTINEL_REFRESH_RETRY_BASE_SECONDS)

    # Calling before backoff elapses skips provider call
    called = False

    def _should_not_run():
        nonlocal called
        called = True
        return {}, []

    s_skip = catalog_refresh_service.refresh_catalog_if_due(
        fetcher=_should_not_run,
        now_utc=t_fail + timedelta(seconds=10),
    )
    assert called is False
    assert s_skip.consecutive_failures == 1

    # Simulated restart: persisted metadata still readable from SQLite
    reloaded = catalog_refresh_service.get_refresh_status()
    assert reloaded.degraded is True
    assert reloaded.consecutive_failures == 1
    assert reloaded.catalog_version == s1.catalog_version


def test_celestrak_403_not_updated_body_unified_cooldown_and_restart(monkeypatch):
    import httpx

    t0 = datetime(2026, 12, 11, 16, 0, 0, tzinfo=timezone.utc)
    old_sl = _make_record(44714, "STARLINK-1008", SatelliteCategory.STARLINK, "2026-12-10T10:00:00Z")
    catalog_refresh_service.apply_provider_records({SatelliteCategory.STARLINK: [old_sl]}, now_utc=t0)

    # Simulate CelesTrak 403 "GP data has not updated since your last successful download..."
    dl_ts = (datetime.now(timezone.utc) - timedelta(minutes=20)).strftime("%Y-%m-%d %H:%M:%S")
    body_403 = (
        f"GP data has not updated since your last successful\r\n"
        f"download of GROUP=starlink at {dl_ts} UTC.\r\n"
        f"Data is updated once every 2 hours."
    )
    req = httpx.Request("GET", "https://celestrak.org/NORAD/elements/gp.php?GROUP=starlink&FORMAT=CSV")
    resp_403 = httpx.Response(403, text=body_403, request=req)

    def _mock_fetch_csv(_url: str) -> str:
        raise httpx.HTTPStatusError("403 Forbidden", request=req, response=resp_403)

    monkeypatch.setattr(satellite_service, "_fetch_csv", _mock_fetch_csv)

    # 1. Verify satellite_service parses 403 policy body and sets >300s (near 6000s) cooldown
    recs, warns, retry_after, not_updated = satellite_service._fetch_starlink_with_meta()
    assert recs == []
    assert not_updated is True
    assert retry_after is not None and retry_after > 300
    assert any("2-hour policy block" in w for w in warns)

    # 2. Verify unified cooldown persisted in SQLite & restored across restart
    satellite_service._execute_fetch_and_persist(
        SatelliteCategory.STARLINK,
        lambda: ([], warns, retry_after, not_updated),
        satellite_service._cache[SatelliteCategory.STARLINK],
    )
    entry = satellite_service._cache[SatelliteCategory.STARLINK]
    assert entry.in_failure_cooldown is True
    assert entry.cooldown_seconds >= 300

    # Clear in-memory entry to simulate restart, reload from SQLite, and sync Sentinel meta
    with entry.lock:
        entry.records = []
        entry.last_failed_at = None
        entry.cooldown_seconds = 300
    monkeypatch.setattr(satellite_service, "_persisted_loaded", False)
    synced = catalog_refresh_service.sync_meta_from_loaded_cache()
    assert synced.degraded is True
    assert synced.next_eligible_refresh_at is not None
    assert synced.next_eligible_refresh_at > datetime.now(timezone.utc) + timedelta(seconds=300)

    # 3. Manual force=True cannot bypass active provider cooldown
    blocked = catalog_refresh_service.refresh_catalog_if_due(force=True)
    assert blocked.degraded is True
    assert "cooldown" in (blocked.last_error or "").lower() or "policy" in (blocked.last_error or "").lower()

    # 4. When newer valid data arrives later, outdated orbital record is replaced
    newer_sl = _make_record(44714, "STARLINK-1008", SatelliteCategory.STARLINK, "2026-12-11T16:30:00Z", mean_motion=15.55)
    updated, changed = catalog_refresh_service.apply_provider_records(
        {SatelliteCategory.STARLINK: [newer_sl]},
        now_utc=datetime.now(timezone.utc),
    )
    assert changed == 1
    assert updated.degraded is False
    assert satellite_service._cache[SatelliteCategory.STARLINK].records[0].mean_motion == 15.55


def test_slow_background_refresh_does_not_block_catalog_or_sentinel_reads(monkeypatch):
    import threading
    import time

    t0 = datetime(2026, 12, 11, 12, 0, 0, tzinfo=timezone.utc)
    rec_sl = _make_record(44714, "STARLINK-1008", SatelliteCategory.STARLINK, "2026-12-11T10:00:00Z")
    catalog_refresh_service.apply_provider_records({SatelliteCategory.STARLINK: [rec_sl]}, now_utc=t0)

    # Mark entry expired so get_starlink() triggers _trigger_background_refresh
    entry = satellite_service._cache[SatelliteCategory.STARLINK]
    with entry.lock:
        entry.last_retrieved_at = t0 - timedelta(hours=3)
        entry.last_failed_at = None

    fetch_started = threading.Event()
    release_fetch = threading.Event()

    def _slow_fetcher():
        fetch_started.set()
        release_fetch.wait(timeout=3.0)
        return [], ["CelesTrak slow timeout"], None, False

    monkeypatch.setattr(satellite_service, "_fetch_starlink_with_meta", _slow_fetcher)
    try:
        recs, _ = satellite_service.get_starlink(force=False)
        assert len(recs) == 1
        assert fetch_started.wait(timeout=1.0)

        # Concurrent read while background fetch is blocked must return immediately (< 0.5s)
        t_read = time.perf_counter()
        recs2, _ = satellite_service.get_starlink(force=False)
        st = catalog_refresh_service.sync_meta_from_loaded_cache(skip_db_load=True)
        elapsed = time.perf_counter() - t_read
        assert len(recs2) == 1
        assert st.record_count == 1
        assert elapsed < 0.5
    finally:
        release_fetch.set()
        satellite_service.shutdown_background_tasks(timeout_seconds=2.0)
        satellite_service._shutdown_event.clear()


def test_stale_provider_snapshot_never_promoted_to_fresh(monkeypatch):
    monkeypatch.setattr(config, "KESSLER_OFFLINE_MODE", False)
    monkeypatch.setattr(satellite_service, "_persisted_loaded", True)
    rec = _make_record(25544, "Fixture", SatelliteCategory.ISS, "2026-12-10T10:00:00Z")
    assert not catalog_refresh_service.is_valid_orbital_record(rec.model_copy(update={"epoch": None}))
    stale = rec.model_copy(update={"freshness": DataFreshness.STALE})
    for getter in ["get_iss", "get_starlink", "get_debris"]:
        monkeypatch.setattr(satellite_service, getter, lambda **_: ([stale], []))
    status = catalog_refresh_service.refresh_catalog_if_due()
    assert status.degraded and status.refresh_status == "failed"
    assert status.last_successful_refresh_at is None
