"""API integration tests for Kessler Sentinel router, disablement, and security."""

from __future__ import annotations

import os
import sys

import pytest
from fastapi.testclient import TestClient

from app import config
from app import main as app_main
from app.services import sentinel_service


@pytest.mark.skipif(
    sys.platform == "win32" and os.getenv("KESSLER_RUN_ASGI_TESTS") != "1",
    reason="Windows sandbox blocks TestClient socketpair; run with KESSLER_RUN_ASGI_TESTS=1",
)
def test_sentinel_api_lifecycle_disablement_and_demo_auth(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "SENTINEL_DB_PATH", str(tmp_path / "sentinel_api_test.db"))
    monkeypatch.setattr(config, "SENTINEL_ENABLED", True)
    monkeypatch.setattr(config, "KESSLER_OFFLINE_MODE", True)
    monkeypatch.setattr(config, "KESSLER_DEMO_ACCESS_CODE", "")
    client = TestClient(app_main.app)

    # Status + watchlist + config + telegram endpoints work
    r_st = client.get("/api/sentinel/status")
    assert r_st.status_code == 200
    assert r_st.json()["sentinel_enabled"] is True

    r_cfg = client.post(
        "/api/sentinel/config",
        json={"frequency_preset": "15m", "horizon_hours": 72.0},
    )
    assert r_cfg.status_code == 200
    assert r_cfg.json()["scan_interval_seconds"] == 900.0
    assert r_cfg.json()["horizon_hours"] == 72.0

    for invalid in [0, True, -1, 1000000000]:
        assert client.post("/api/sentinel/watchlist", json={"norad_cat_id": invalid}).status_code == 422
    for invalid in [0, True, -1, 86401]:
        assert client.post("/api/sentinel/config", json={
            "frequency_preset": "custom", "custom_interval_seconds": invalid,
        }).status_code == 422
    assert client.post("/api/sentinel/imports/123456").status_code == 503
    assert client.delete("/api/sentinel/imports/123456").status_code == 503

    r_tg = client.post(
        "/api/sentinel/telegram/config",
        json={"enabled": True},
    )
    assert r_tg.status_code == 503

    # Demo auth protects /api/sentinel/*
    monkeypatch.setattr(config, "KESSLER_DEMO_ACCESS_CODE", "demo-sentinel-2026")
    assert client.get("/api/sentinel/status").status_code == 401
    assert (
        client.get("/api/sentinel/status", headers={"X-Kessler-Demo-Code": "demo-sentinel-2026"}).status_code
        == 200
    )

    assert client.get("/api/sentinel/telegram").status_code == 401
    assert client.post("/api/sentinel/telegram/config", json={"enabled": True}).status_code == 401
    assert client.post("/api/sentinel/telegram/test").status_code == 401
    headers = {"X-Kessler-Demo-Code": "demo-sentinel-2026"}
    assert client.post("/api/sentinel/telegram/test", headers=headers).status_code == 422
    assert "token" not in client.get("/api/sentinel/telegram", headers=headers).text

    # force_refresh lockdown applies to /api/sentinel/catalog/refresh?force=true
    monkeypatch.setattr(config, "KESSLER_DISABLE_FORCE_REFRESH", True)
    r_fr = client.post(
        "/api/sentinel/catalog/refresh?force=true",
        headers={"X-Kessler-Demo-Code": "demo-sentinel-2026"},
    )
    assert r_fr.status_code == 403

    # SENTINEL_ENABLED=0 cleanly disables Sentinel endpoints with 503
    monkeypatch.setattr(config, "SENTINEL_ENABLED", False)
    r_dis = client.get(
        "/api/sentinel/status",
        headers={"X-Kessler-Demo-Code": "demo-sentinel-2026"},
    )
    assert r_dis.status_code == 503
    sentinel_service.stop_monitoring()


@pytest.mark.skipif(
    sys.platform == "win32" and os.getenv("KESSLER_RUN_ASGI_TESTS") != "1",
    reason="Windows sandbox blocks TestClient socketpair; run with KESSLER_RUN_ASGI_TESTS=1",
)
def test_internal_dashboard_alerts_lifecycle_without_telegram(monkeypatch, tmp_path):
    from datetime import datetime, timezone
    from app.models.sentinel import SentinelEncounterSummary

    monkeypatch.setattr(config, "SENTINEL_DB_PATH", str(tmp_path / "internal_alerts_test.db"))
    monkeypatch.setattr(config, "SENTINEL_ENABLED", True)
    monkeypatch.setattr(config, "KESSLER_DEMO_ACCESS_CODE", "")
    client = TestClient(app_main.app)

    tca = datetime(2026, 12, 12, 18, 0, 0, tzinfo=timezone.utc)
    enc_high = SentinelEncounterSummary(
        event_id="evt_int_1",
        dataset_id="ds_int_1",
        primary_norad_id=47385,
        primary_name="STARLINK-2105",
        secondary_norad_id=48454,
        secondary_name="STARLINK-2654",
        tca_utc=tca,
        time_remaining_seconds=3600.0,
        miss_distance_km=1.2,
        relative_velocity_km_s=11.6,
        risk_level="HIGH",
        risk_score=58.0,
        is_archived_demo=True,
    )
    created = sentinel_service.record_internal_alerts([enc_high])
    assert len(created) == 1
    assert created[0].is_archived_demo is True

    # Duplicate scan does not duplicate internal alert
    assert sentinel_service.record_internal_alerts([enc_high]) == []

    # Acknowledge via API
    r_list = client.get("/api/sentinel/internal-alerts")
    assert r_list.status_code == 200
    assert len(r_list.json()) == 1
    aid = r_list.json()[0]["alert_id"]

    r_ack = client.post(f"/api/sentinel/internal-alerts/{aid}/acknowledge")
    assert r_ack.status_code == 200
    assert r_ack.json()["acknowledged"] is True

    # Escalation to CRITICAL triggers a new unacknowledged alert
    enc_crit = enc_high.model_copy(update={"risk_level": "CRITICAL", "miss_distance_km": 0.425, "risk_score": 76.8})
    esc = sentinel_service.record_internal_alerts([enc_crit])
    assert len(esc) == 1
    assert esc[0].risk_level == "CRITICAL"
    assert esc[0].acknowledged is False
