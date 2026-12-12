"""Unit tests for Kessler Sentinel Step 5: Telegram Early-Warning Alerts."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from app import config
from app.models.sentinel import SentinelEncounterSummary, TelegramConfigUpdateRequest
from app.services import telegram_service


@pytest.fixture(autouse=True)
def _isolated_telegram(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "SENTINEL_DB_PATH", str(tmp_path / "telegram_test.db"))
    monkeypatch.setattr(config, "SENTINEL_PUBLIC_APP_URL", "")
    monkeypatch.setattr(config, "TELEGRAM_BOT_TOKEN", "mock-only")
    monkeypatch.setattr(config, "KESSLER_DEMO_ACCESS_CODE", "mock-access")
    monkeypatch.setattr(telegram_service, "_api", lambda *_: pytest.fail("Unexpected HTTP"))
    yield


def _enc(miss_km: float, risk_level: str = "HIGH", tca_offset_s: float = 0.0) -> SentinelEncounterSummary:
    tca = datetime(2026, 12, 10, 20, 0, 0, tzinfo=timezone.utc) + timedelta(seconds=tca_offset_s)
    return SentinelEncounterSummary(
        event_id="evt_tg_1",
        dataset_id="ds_tg",
        primary_norad_id=47385,
        primary_name="STARLINK-2105",
        secondary_norad_id=48454,
        secondary_name="STARLINK-2654",
        tca_utc=tca,
        time_remaining_seconds=3600.0,
        miss_distance_km=miss_km,
        relative_velocity_km_s=11.6,
        risk_level=risk_level,
        risk_score=76.8 if risk_level == "CRITICAL" else 55.0,
    )


def test_local_authorization_test_notification_dedup_escalation_and_retry():
    telegram_service._authorize("987654321")
    st = telegram_service.update_telegram_config(
        TelegramConfigUpdateRequest(
            enabled=True,
            alert_risk_levels=["HIGH", "CRITICAL"],
        )
    )
    assert st.configured is True
    assert "mock-only" not in str(st)
    sent_texts = []

    def _ok_sender(tok, cid, text):
        sent_texts.append((tok, cid, text))
        return True, None, None

    test_alert = telegram_service.send_test_notification(sender=_ok_sender)
    assert test_alert.is_test is True
    assert test_alert.status == "sent"
    assert "[TEST]" in sent_texts[0][2]

    # First HIGH alert sent; no localhost link when SENTINEL_PUBLIC_APP_URL=""
    a1 = telegram_service.process_scan_encounters([_enc(1.2, "HIGH")], sender=_ok_sender, sleep_fn=lambda _s: None)
    assert len(a1) == 1
    assert "localhost" not in sent_texts[-1][2]

    # Small TCA shift (45s) with same tier -> deduplicated
    a_dup = telegram_service.process_scan_encounters(
        [_enc(1.15, "HIGH", tca_offset_s=45.0)], sender=_ok_sender, sleep_fn=lambda _s: None
    )
    assert len(a_dup) == 0

    # Escalation to CRITICAL -> re-notified
    a_esc = telegram_service.process_scan_encounters(
        [_enc(0.42, "CRITICAL")], sender=_ok_sender, sleep_fn=lambda _s: None
    )
    assert len(a_esc) == 1
    assert "[ESCALATED]" in sent_texts[-1][2]

    # Acknowledge alert
    ack = telegram_service.acknowledge_alert(a_esc[0].alert_id)
    assert ack.acknowledged is True

    # Failure + bounded retry isolation
    attempts_seen = [0]

    def _flaky_then_fail(tok, cid, text):
        attempts_seen[0] += 1
        return False, 0.0, "HTTP 502"

    a_fail = telegram_service.process_scan_encounters(
        [_enc(0.20, "CRITICAL")], sender=_flaky_then_fail, sleep_fn=lambda _s: None
    )
    assert len(a_fail) == 1
    assert a_fail[0].status == "failed"
    assert a_fail[0].attempts == 3
    assert attempts_seen[0] == 3


def test_discovery_requires_private_nonce_and_separate_authorization(monkeypatch):
    msg = {"text": "/start nonce", "chat": {"type": "private", "id": 42},
           "from": {"id": 42, "is_bot": False}}
    monkeypatch.setattr(telegram_service, "_api", lambda *_: (200, {"ok": True, "result": [{"message": msg}]}))
    with pytest.raises(ValueError):
        telegram_service._discover("/start other")
    assert telegram_service._discover("/start nonce") == "42"
    with pytest.raises(ValueError):
        telegram_service.send_test_notification()
    msg["chat"]["type"] = "group"
    with pytest.raises(ValueError):
        telegram_service._discover("/start nonce")
    telegram_service._authorize("42")
    monkeypatch.setattr(config, "TELEGRAM_BOT_TOKEN", "rotated")
    with pytest.raises(ValueError):
        telegram_service.send_test_notification()


@pytest.mark.parametrize("code", [401, 403, 429, 200])
def test_rejected_or_wrong_recipient(monkeypatch, code):
    telegram_service._authorize("42")
    telegram_service.update_telegram_config(TelegramConfigUpdateRequest(enabled=True))
    def respond(*_):
        return code, {"ok": True, "result": {"chat": {"id": 77}, "message_id": 1},
                      "parameters": {"retry_after": 90}, "description": "mock-only"}
    monkeypatch.setattr(telegram_service, "_api", respond)
    record, = telegram_service.process_scan_encounters([_enc(1)])
    assert record.status == "failed" and record.attempts == 1
    assert "mock-only" not in record.last_error
    if code == 429:
        assert telegram_service.send_test_notification().attempts == 0


def test_timeout_is_unconfirmed(monkeypatch):
    telegram_service._authorize("42")
    def timeout(*_):
        raise TimeoutError("mock-only")
    monkeypatch.setattr(telegram_service, "_api", timeout)
    record = telegram_service.send_test_notification()
    assert record.status == "unconfirmed" and record.attempts == 1
    assert record.last_error == "Timeout. Delivery unconfirmed."


def test_retry_to_confirmed_success(monkeypatch):
    telegram_service._authorize("42")
    telegram_service.update_telegram_config(TelegramConfigUpdateRequest(enabled=True))
    responses = iter([(502, {}), (200, {"ok": True, "result": {"message_id": 1, "chat": {"id": 42}}})])
    def respond(method, payload):
        assert method == "sendMessage"
        for field in ("[LIVE]", "HIGH", "STARLINK-2105", "47385", "48454", "UTC", "1.000 km", "stale"):
            assert field in payload["text"]
        return next(responses)
    monkeypatch.setattr(telegram_service, "_api", respond)
    delays = []
    record, = telegram_service.process_scan_encounters([_enc(1)], freshness="stale", sleep_fn=delays.append)
    assert record.status == "sent" and record.attempts == 2 and delays == [0.5]
    assert not telegram_service.process_scan_encounters([_enc(1, tca_offset_s=100)])


def test_disabled_expired_and_restart_dedup(monkeypatch):
    from app.services import sentinel_store
    telegram_service._authorize("42")
    event = _enc(0.6)
    assert not telegram_service.process_scan_encounters([event])
    telegram_service.update_telegram_config(TelegramConfigUpdateRequest(enabled=True))
    expired = event.model_copy(update={"tca_utc": datetime.now(timezone.utc)-timedelta(minutes=1)})
    assert not telegram_service.process_scan_encounters([expired], live_clock=True)
    sent, = telegram_service.process_scan_encounters([event], sender=lambda *_: (True, None, None))
    monkeypatch.setattr(sentinel_store, "_initialized_db_path", None)
    assert not telegram_service.process_scan_encounters([event])
    with sentinel_store.sentinel_transaction() as db:
        db.execute("UPDATE sentinel_alerts SET status='pending',sent_at=NULL WHERE alert_id=?", (sent.alert_id,))
    telegram_service.recover_interrupted_deliveries()
    assert telegram_service.get_alert_history()[0].status == "unconfirmed"
    assert not telegram_service.process_scan_encounters([event])


def test_rate_limit_budget_across_scans(monkeypatch):
    from app.services.sentinel_store import sentinel_transaction
    telegram_service._authorize("42")
    telegram_service.update_telegram_config(TelegramConfigUpdateRequest(enabled=True))
    monkeypatch.setattr(telegram_service, "_api", lambda *_: (429, {"parameters": {"retry_after": 60}}))
    for attempt in range(1, 4):
        record, = telegram_service.process_scan_encounters([_enc(1)])
        assert record.attempts == attempt
        assert not telegram_service.process_scan_encounters([_enc(1)])
        with sentinel_transaction() as db:
            db.execute("UPDATE telegram_pairing SET retry_at=0")
    assert not telegram_service.process_scan_encounters([_enc(1)])
    assert len(telegram_service.get_alert_history()) == 3


def test_delayed_retry_after_restart(monkeypatch):
    from app.services import sentinel_store
    telegram_service._authorize("42")
    telegram_service.update_telegram_config(TelegramConfigUpdateRequest(enabled=True))
    replies = iter([(429, {"parameters": {"retry_after": 90}}),
                    (200, {"ok": True, "result": {"chat": {"id": 42}, "message_id": 52}})])
    monkeypatch.setattr(telegram_service, "_api", lambda *_: next(replies))
    first, = telegram_service.process_scan_encounters([_enc(1)])
    assert first.status == "failed"
    monkeypatch.setattr(sentinel_store, "_initialized_db_path", None)
    with sentinel_store.sentinel_transaction() as db:
        db.execute("UPDATE telegram_pairing SET retry_at=0")
    second, = telegram_service.process_scan_encounters([_enc(1)])
    assert second.status == "sent" and second.attempts == 2
    assert not telegram_service.process_scan_encounters([_enc(1)])
