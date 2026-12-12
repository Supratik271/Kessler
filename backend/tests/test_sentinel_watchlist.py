"""Unit tests for Kessler Sentinel Step 3: Persistent Satellite Watchlist."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

import pytest

from app import config
from app.models.satellite import DataFreshness, DataSourceStatus, SatelliteCategory, SatelliteRecord
from app.services import satellite_service, watchlist_service


def _sat(norad_id: int, name: str, valid: bool = True, freshness: DataFreshness = DataFreshness.FRESH) -> SatelliteRecord:
    return SatelliteRecord(
        norad_cat_id=norad_id,
        object_name=name,
        object_id=f"2026-{norad_id:03d}A",
        category=SatelliteCategory.STARLINK if norad_id != 25544 else SatelliteCategory.ISS,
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
        freshness=freshness,
        skyfield_valid=valid,
        raw_omm={"OBJECT_NAME": name, "NORAD_CAT_ID": str(norad_id)},
    )


@pytest.fixture(autouse=True)
def _isolated_watchlist(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "SENTINEL_DB_PATH", str(tmp_path / "watchlist_test.db"))
    monkeypatch.setattr(config, "SENTINEL_WATCHLIST_MAX_SATELLITES", 5)
    watchlist_service.set_on_watchlist_changed_callback(None)
    yield
    watchlist_service.set_on_watchlist_changed_callback(None)


def test_watchlist_crud_persistence_limits_duplicates_and_status(monkeypatch):
    records = [_sat(25544, "ISS (ZARYA)"), _sat(47385, "STARLINK-2105"), _sat(48454, "STARLINK-2654")]
    monkeypatch.setattr(satellite_service, "load_persisted_cache", lambda: [])
    monkeypatch.setattr(
        satellite_service,
        "get_all_satellites",
        lambda: (records, [], DataSourceStatus.PERSISTED),
    )

    changes = []
    watchlist_service.set_on_watchlist_changed_callback(lambda: changes.append("changed"))

    # Empty watchlist
    wl0 = watchlist_service.get_watchlist()
    assert wl0.count == 0
    assert wl0.max_satellites == 5

    # Invalid & missing IDs
    with pytest.raises(watchlist_service.WatchlistError):
        watchlist_service.add_to_watchlist(0)
    with pytest.raises(watchlist_service.WatchlistError) as exc_nf:
        watchlist_service.add_to_watchlist(999999)
    assert exc_nf.value.status_code == 404

    # Add valid
    wl1 = watchlist_service.add_to_watchlist(25544)
    assert wl1.count == 1
    assert wl1.items[0].monitoring_status == "ready"
    assert len(changes) == 1

    # Duplicate rejected
    with pytest.raises(watchlist_service.WatchlistError) as exc_dup:
        watchlist_service.add_to_watchlist(25544)
    assert exc_dup.value.status_code == 409

    # Snapshot + persistence
    snap = watchlist_service.get_watchlist_snapshot()
    assert snap == (25544,)

    # Missing/stale catalog state reflected cleanly
    monkeypatch.setattr(
        satellite_service,
        "get_all_satellites",
        lambda: ([_sat(25544, "ISS (ZARYA)", valid=False)], [], DataSourceStatus.PERSISTED),
    )
    wl_invalid = watchlist_service.get_watchlist()
    assert wl_invalid.items[0].monitoring_status == "invalid_orbital_record"

    monkeypatch.setattr(satellite_service, "get_all_satellites", lambda: ([], [], DataSourceStatus.UNAVAILABLE))
    wl_missing = watchlist_service.get_watchlist()
    assert wl_missing.items[0].monitoring_status == "missing_from_catalog"

    # Remove
    wl_empty = watchlist_service.remove_from_watchlist(25544)
    assert wl_empty.count == 0
    assert len(changes) == 2


def test_watchlist_limit_and_concurrent_updates(monkeypatch):
    records = [_sat(1000 + i, f"SAT-{i}") for i in range(10)]
    monkeypatch.setattr(satellite_service, "load_persisted_cache", lambda: [])
    monkeypatch.setattr(
        satellite_service,
        "get_all_satellites",
        lambda: (records, [], DataSourceStatus.PERSISTED),
    )

    def _try_add(nid: int) -> bool:
        try:
            watchlist_service.add_to_watchlist(nid)
            return True
        except watchlist_service.WatchlistError:
            return False

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(_try_add, [1000 + i for i in range(10)]))

    assert results.count(True) == 5
    assert watchlist_service.get_watchlist().count == 5
