"""Isolated synthetic OMM fixtures. Never use the real provider or Telegram."""
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from fastapi.testclient import TestClient

from app import config
from app.models.satellite import SatelliteCategory as Cat, DataFreshness
from app.models.sentinel import TelegramConfigUpdateRequest
from app.services import (catalog_refresh_service as refresh, collision_service as collision,
                          import_service as imports, satellite_service as satellites,
                          sentinel_service as engine, sentinel_store, telegram_service as telegram,
                          watchlist_service as watch)


def fixture(n, kind="PAY", age=0):
    epoch = (datetime.now(timezone.utc)-timedelta(days=age)).strftime("%Y-%m-%dT00:00:00.000000")
    meta = dict(NORAD_CAT_ID=n, OBJECT_TYPE=kind, OPS_STATUS_CODE="+" if kind == "PAY" else "",
                OBJECT_ID=f"2026-001{n}", ORBIT_CENTER="EA", ORBIT_TYPE="ORB")
    gp = dict(OBJECT_NAME=f"Fixture {n}", NORAD_CAT_ID=n, OBJECT_ID=meta["OBJECT_ID"],
              EPOCH=epoch, INCLINATION=51.6 if kind == "PAY" else 52.6, ECCENTRICITY=0.0001,
              RA_OF_ASC_NODE=10, ARG_OF_PERICENTER=0, MEAN_ANOMALY=0, MEAN_MOTION=15.5,
              BSTAR=0, MEAN_MOTION_DOT=0, MEAN_MOTION_DDOT=0, EPHEMERIS_TYPE=0,
              ELEMENT_SET_NO=999, REV_AT_EPOCH=1, CLASSIFICATION_TYPE="U")
    return gp, meta


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "SENTINEL_DB_PATH", str(tmp_path/"imports.db"))
    monkeypatch.setattr(config, "KESSLER_OFFLINE_MODE", False)
    monkeypatch.setattr(config, "KESSLER_DEMO_REFERENCE_TIME", None)
    monkeypatch.setattr(config, "SENTINEL_ENABLED", True)
    monkeypatch.setattr(config, "KESSLER_DEMO_ACCESS_CODE", "local-test")
    monkeypatch.setattr(config, "TELEGRAM_BOT_TOKEN", "mock-only")
    monkeypatch.setattr(telegram, "_api", lambda *_: pytest.fail("No Telegram"))
    monkeypatch.setattr(satellites, "_persisted_loaded", True)
    monkeypatch.setattr(satellites, "load_persisted_cache", lambda: [])
    monkeypatch.setattr(satellites, "_cache", {c: satellites._CacheEntry() for c in satellites._cache})
    monkeypatch.setattr(satellites, "KESSLER_OFFLINE_MODE", False)
    monkeypatch.setattr(engine, "_on_scan_completed_callback", None)
    monkeypatch.setattr(engine, "_latest_encounters", [])
    for name in ("get_iss", "get_starlink", "get_debris"):
        monkeypatch.setattr(satellites, name, lambda **_: ([], []))
    calls = []

    def provider(url, accept, params):
        calls.append((url, params))
        n = params["CATNR"]
        gp, meta = fixture(n, {123457: "DEB", 123458: "R/B"}.get(n, "PAY"))
        return httpx.Response(200, json=[meta if url == imports.SATCAT else gp])
    monkeypatch.setattr(satellites, "_provider_get", provider)
    yield calls
    collision.clear_collision_cache()


def test_registry_refresh_restart_cache_and_removal(isolated, monkeypatch):
    rec = imports.add(123456)
    assert len(isolated) == 2 and rec.imported and rec.object_type == "payload"
    assert isolated[-1][1] == {"CATNR": 123456, "FORMAT": "JSON"}
    with pytest.raises(imports.ImportFailure, match="Already"):
        imports.add(123456)
    assert len(isolated) == 2
    monkeypatch.setattr(sentinel_store, "_initialized_db_path", None)
    assert imports.records() == [rec]
    assert imports.add(123458).object_type == "rocket body"
    assert imports.add(123457).object_type == "debris"
    with pytest.raises(watch.WatchlistError):
        watch.add_to_watchlist(123457)
    assert watch.add_to_watchlist(123456).count == 1
    with pytest.raises(imports.ImportFailure, match="watchlist"):
        imports.remove(123456)
    watch.remove_from_watchlist(123456)
    collision._fast_cache_key_map[("fixture",)] = "old"
    imports.remove(123456)
    assert not collision._fast_cache_key_map
    assert imports.add(123456).norad_cat_id == 123456 and len(isolated) == 6
    with sentinel_store.sentinel_transaction() as db:
        rec.retrieved_at -= timedelta(hours=4)
        db.execute("UPDATE sentinel_imports SET record=? WHERE norad=123456", (rec.model_dump_json(),))
        db.execute("DELETE FROM sentinel_import_cache WHERE resource='gp:123456'")
    assert imports.records()[0].freshness == DataFreshness.STALE
    refresh.refresh_catalog_if_due()
    assert len(imports.records()) == 3 and imports.records()[0].freshness == DataFreshness.FRESH
    assert len(isolated) == 7


@pytest.mark.parametrize("id_", [0, -1, 1000000000, True])
def test_invalid(id_, isolated):
    with pytest.raises(imports.ImportFailure):
        imports.add(id_)
    assert not isolated


@pytest.mark.parametrize("change", [{"NORAD_CAT_ID": 5}, {"MEAN_MOTION": None}, {"INCLINATION": "nan"},
                                    {"EPOCH": "2000-01-01T00:00:00"}, {"OBJECT_ID": "wrong"}])
def test_reject_bad_elements(change):
    gp, meta = fixture(123456)
    with pytest.raises(imports.ImportFailure):
        imports.validate(123456, {**gp, **change}, meta, datetime.now(timezone.utc))


@pytest.mark.parametrize("mode", ["timeout", "429", "invalid", "missing"])
def test_provider_failure_cooldown(mode, monkeypatch):
    seen = []
    def fail(*args):
        seen.append(1)
        if mode == "timeout":
            raise httpx.ReadTimeout("timeout")
        if mode == "429":
            httpx.Response(429, request=httpx.Request("GET", "https://example.invalid"),
                           headers={"Retry-After": "1800"}).raise_for_status()
        return httpx.Response(200, text="[]" if mode == "missing" else "bad")
    monkeypatch.setattr(satellites, "_provider_get", fail)
    for _ in range(2):
        with pytest.raises(imports.ImportFailure):
            imports.add(123456)
    assert len(seen) == 1 and imports.records() == []


def test_capacity_and_base_selection(monkeypatch):
    monkeypatch.setattr(config, "CATALOG_MAX_OBJECTS", 1)
    for n in range(10):
        imports.add(200000+n)
    with pytest.raises(imports.ImportFailure, match="capacity"):
        imports.add(300000)
    base = imports.records()[0].model_copy(update={"category": Cat.ISS, "norad_cat_id": 10, "imported": False})
    satellites._cache[Cat.ISS].records = [base]
    snapshot, *_ = satellites.capture_dataset_snapshot()
    assert {r.norad_cat_id for group in snapshot.values() for r in group} == {10, *range(200000, 200010)}
    assert engine.get_status().screened_object_count == 11
    collision._compute_window_and_memory_budget(2010, 2009, 10081, 10)


def test_authentication():
    from app.main import app
    client = TestClient(app)
    path = "/api/sentinel/imports/123456"
    assert client.post(path).status_code == client.delete(path).status_code == 401
    headers = {"X-Kessler-Demo-Code": "local-test"}
    assert client.post(path, headers=headers).status_code == 200
    assert client.delete(path, headers=headers).status_code == 200


def populate_base():
    # SINGLE_VS_ALL requires both base payload categories as well as debris.
    for norad, category, motion in ((10, Cat.ISS, 14.0), (11, Cat.STARLINK, 13.0)):
        gp, meta = fixture(norad)
        gp["MEAN_MOTION"] = motion
        rec = imports.validate(norad, gp, meta, datetime.now(timezone.utc))
        entry = satellites._cache[category]
        entry.records = [rec.model_copy(update={"category": category, "imported": False})]
        entry.last_retrieved_at = rec.retrieved_at
        entry.freshness = DataFreshness.FRESH


def test_end_to_end_imported_pair(monkeypatch):
    primary = imports.add(123456)
    imports.add(123457)
    assert len(satellites.get_all_satellites()[0]) == 2
    populate_base()
    watch.add_to_watchlist(primary.norad_cat_id)
    telegram._authorize("42")
    telegram.update_telegram_config(TelegramConfigUpdateRequest(enabled=True))
    sent = []
    def deliver(events):
        telegram.process_scan_encounters(events, sender=lambda *args: (sent.append(args[2]) is None, None, None))
    monkeypatch.setattr(engine, "_on_scan_completed_callback", deliver)
    monkeypatch.setattr(refresh, "refresh_catalog_if_due", lambda **_: refresh.get_refresh_status())
    monkeypatch.setattr(engine, "_now_fn", lambda: datetime.fromisoformat(primary.epoch).replace(tzinfo=timezone.utc))
    status = engine.scan_now()
    assert status.last_scan_complete and status.encounters, status.last_error
    assert status.encounters[0].secondary_norad_id == 123457
    assert any(e.risk_level in ["HIGH", "CRITICAL"] for e in status.encounters)
    assert sent and engine.get_internal_alerts()
    count = len(sent)
    # Run exactly one scheduled iteration without starting a real background worker.
    with monkeypatch.context() as worker:
        worker.setattr(engine, "_load_persisted_config", lambda: (True, "5m", 300, 24))
        worker.setattr(engine._wakeup_event, "wait", lambda timeout: engine._stop_event.set())
        engine._worker_loop()
        engine._stop_event.clear()
    assert len(sent) == count
    deliver([status.encounters[0].model_copy(update={"risk_level": "LOW", "secondary_norad_id": 101010})])
    assert len(sent) == count
    monkeypatch.setattr(collision, "screen_collisions", lambda **_: (_ for _ in ()).throw(ValueError("failed")))
    assert engine.scan_now().worker_health == "failed"
    primary.retrieved_at -= timedelta(hours=5)
    imports.publish([primary], refresh=True)
    stale = engine.scan_now()
    assert stale.worker_health == "failed" and "stale" in stale.last_error
    assert len(sent) == count


def test_partial_results_never_marked_successful(monkeypatch):
    populate_base()
    primary = imports.add(123456)
    imports.add(123457)
    watch.add_to_watchlist(123456)
    monkeypatch.setattr(refresh, "refresh_catalog_if_due", lambda **_: refresh.get_refresh_status())
    monkeypatch.setattr(engine, "_now_fn", lambda: datetime.fromisoformat(primary.epoch).replace(tzinfo=timezone.utc))
    previous = datetime(2020, 1, 1, tzinfo=timezone.utc)
    monkeypatch.setattr(engine, "_last_successful_scan_at", previous)
    monkeypatch.setattr(engine, "_on_scan_completed_callback", lambda _: pytest.fail("Incomplete scan dispatched"))
    original = collision.screen_collisions
    def incomplete(**kwargs):
        response = original(**kwargs)
        response.summary.failed_propagation_samples = 1
        return response
    monkeypatch.setattr(collision, "screen_collisions", incomplete)
    result = engine.scan_now()
    assert not result.last_scan_complete and result.worker_health == "degraded"
    assert result.last_successful_scan_at == previous


def test_scope_change_and_expired_events(monkeypatch):
    populate_base()
    primary = imports.add(123456)
    imports.add(123457)
    watch.add_to_watchlist(123456)
    monkeypatch.setattr(refresh, "refresh_catalog_if_due", lambda **_: refresh.get_refresh_status())
    start = datetime.fromisoformat(primary.epoch).replace(tzinfo=timezone.utc)
    monkeypatch.setattr(engine, "_now_fn", lambda: start)
    monkeypatch.setattr(engine, "_on_scan_completed_callback", lambda _: pytest.fail("Scope changed"))
    original = collision.screen_collisions
    def mutate(**kwargs):
        result = original(**kwargs)
        imports.remove(123457)
        return result
    monkeypatch.setattr(collision, "screen_collisions", mutate)
    status = engine.scan_now()
    assert not status.last_scan_complete and not status.encounters and "discarded" in status.last_error
    imports.add(123457)
    monkeypatch.setattr(collision, "screen_collisions", original)
    monkeypatch.setattr(engine, "_on_scan_completed_callback", lambda _: (_ for _ in ()).throw(RuntimeError()))
    assert engine.scan_now().last_scan_complete
    monkeypatch.setattr(engine, "_now_fn", lambda: start + timedelta(days=2))
    assert not engine.get_status().encounters and not engine.get_status().last_scan_complete
