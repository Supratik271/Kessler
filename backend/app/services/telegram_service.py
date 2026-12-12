"""Telegram early-warning notification service for Kessler Sentinel (Step 5)."""

from __future__ import annotations

import json
import logging
import time
import uuid
from datetime import datetime, timezone
from typing import Callable, Dict, List, Optional, Sequence, Tuple

import hmac
import http.client
import math
import secrets
import threading
from concurrent.futures import ThreadPoolExecutor

from app import config
from app.models.sentinel import (
    SentinelEncounterSummary,
    TelegramAlertRecord,
    TelegramConfigUpdateRequest,
    TelegramStatusResponse,
)
from app.services.sentinel_store import get_json_config, sentinel_transaction

logger = logging.getLogger("kessler.sentinel.telegram")

_RISK_RANK: Dict[str, int] = {
    "LOW": 1,
    "MODERATE": 2,
    "HIGH": 3,
    "CRITICAL": 4,
}
_VALID_LEVELS = set(_RISK_RANK.keys())

# Injectable sender for automated tests: fn(bot_token, chat_id, text) -> (ok, retry_after_s, error_msg)
TelegramSender = Callable[[str, str, str], Tuple[bool, Optional[float], Optional[str]]]


def _proof(chat_id: str) -> str:
    return hmac.digest(config.TELEGRAM_BOT_TOKEN.encode(), chat_id.encode(), "sha256").hex()


def _api(method, payload):
    # Keep token-bearing paths out of HTTP client logs and exception messages.
    connection = http.client.HTTPSConnection("api.telegram.org", timeout=5)
    try:
        connection.request("POST", f"/bot{config.TELEGRAM_BOT_TOKEN}/{method}",
                           json.dumps(payload), {"Content-Type": "application/json"})
        response = connection.getresponse()
        try:
            body = json.loads(response.read())
        except ValueError:
            body = {}
        return response.status, body
    finally:
        connection.close()


def _default_telegram_sender(bot_token, chat_id, text):
    status, body = _api("sendMessage", {"chat_id": chat_id, "text": text,
                                        "disable_web_page_preview": True})
    if status == 200 and body.get("ok") is True:
        result = body.get("result") or {}
        if result.get("message_id") and str(result.get("chat", {}).get("id")) == chat_id:
            return True, None, None
        return False, None, "Rejected Telegram response. Destination unconfirmed."
    code = body.get("error_code", status) if status == 200 else status
    if code == 429:
        delay = float(body.get("parameters", {}).get("retry_after", 5))
        delay = max(1, delay) if math.isfinite(delay) else 60
        with sentinel_transaction() as conn:
            conn.execute("UPDATE telegram_pairing SET retry_at=max(retry_at, ?)", (time.time()+delay,))
        return False, delay, "Telegram rate limit (429)."
    if isinstance(code, int) and code >= 500:
        return False, None, "Telegram temporarily unavailable."
    return False, None, f"Rejected by Telegram ({code if isinstance(code, int) else status})."


def _discover(command):
    status, body = _api("getUpdates", {"timeout": 0, "limit": 100})
    if status != 200 or body.get("ok") is not True:
        raise ValueError("Telegram discovery unavailable. Check credentials and webhook settings.")
    matches = set()
    for update in body["result"]:
        message = update.get("message", {})
        chat = message.get("chat", {})
        user = message.get("from", {})
        if (chat.get("type") == "private" and chat.get("id") == user.get("id")
                and user.get("is_bot") is False and message.get("text") == command
                and not message.get("forward_origin") and isinstance(chat.get("id"), int)):
            matches.add(str(chat["id"]))
    if len(matches) != 1:
        raise ValueError("Expected one matching private chat. Restart pairing.")
    return matches.pop()


def _authorize(chat_id):
    with sentinel_transaction() as conn:
        conn.execute("INSERT OR REPLACE INTO telegram_pairing(id,proof) VALUES(1,?)", (_proof(chat_id),))
        conn.execute("""UPDATE sentinel_config SET telegram_chat_id=?, telegram_verified=1,
                        telegram_enabled=0 WHERE id=1""", (chat_id,))


def pair():
    if not config.TELEGRAM_BOT_TOKEN or not config.KESSLER_DEMO_ACCESS_CODE:
        raise SystemExit("Set TELEGRAM_BOT_TOKEN and KESSLER_DEMO_ACCESS_CODE locally first.")
    command = "/start " + secrets.token_hex(16)
    start = time.monotonic()
    input(f"Send this privately to your bot within five minutes, then press Enter here.\n{command}\n")
    if time.monotonic() - start > 300:
        raise SystemExit("Pairing expired.")
    try:
        chat_id = _discover(command)
    except Exception:
        raise SystemExit("Could not verify one private chat. Check bot settings and retry.") from None
    if input(f"Verified private chat {chat_id}. Type its ID to authorize it, or Enter to cancel. ") == chat_id:
        _authorize(chat_id)
        print("Authorized. Automatic alerts are off. Use Test Notification in Sentinel.")


def _load_telegram_row():
    with sentinel_transaction() as conn:
        return conn.execute(
            """
            SELECT telegram_enabled, telegram_chat_id, proof, retry_at,
                   telegram_verified, telegram_alert_levels_json
            FROM sentinel_config LEFT JOIN telegram_pairing USING(id) WHERE id = 1
            """
        ).fetchone()


def _authorized(row):
    return bool(config.KESSLER_DEMO_ACCESS_CODE and config.TELEGRAM_BOT_TOKEN
                and row["telegram_verified"] and row["telegram_chat_id"]
                and hmac.compare_digest(row["proof"] or "", _proof(row["telegram_chat_id"])))


def get_telegram_status() -> TelegramStatusResponse:
    row = _load_telegram_row()
    token = config.TELEGRAM_BOT_TOKEN if _authorized(row) else ""
    chat_id = (row["telegram_chat_id"] or "").strip()
    levels = get_json_config(row, "telegram_alert_levels_json", list(config.SENTINEL_ALERT_RISK_LEVELS))

    with sentinel_transaction() as conn:
        last_row = conn.execute(
            "SELECT status, sent_at, created_at, last_error FROM sentinel_alerts ORDER BY created_at DESC LIMIT 1"
        ).fetchone()
        total_sent = conn.execute(
            "SELECT COUNT(*) FROM sentinel_alerts WHERE status = 'sent'"
        ).fetchone()[0]

    last_dt: Optional[datetime] = None
    if last_row is not None:
        raw_ts = last_row["sent_at"] or last_row["created_at"]
        if raw_ts:
            last_dt = datetime.fromisoformat(raw_ts)

    return TelegramStatusResponse(
        configured=bool(token and chat_id),
        enabled=bool(token and row["telegram_enabled"]),
        verified=bool(token),
        chat_id=chat_id if token else "",
        alert_risk_levels=[str(x).upper() for x in levels],
        last_delivery_status=last_row["status"] if last_row else None,
        last_delivery_at=last_dt,
        last_error=last_row["last_error"] if last_row else None,
        total_alerts_sent=int(total_sent),
    )


def update_telegram_config(req: TelegramConfigUpdateRequest) -> TelegramStatusResponse:
    levels = [lvl.strip().upper() for lvl in req.alert_risk_levels if lvl.strip()]
    if not levels or any(lvl not in _VALID_LEVELS for lvl in levels):
        raise ValueError("alert_risk_levels must contain valid levels (LOW, MODERATE, HIGH, CRITICAL).")

    row = _load_telegram_row()
    if req.enabled and not _authorized(row):
        raise ValueError("Pair and authorize a private chat locally first.")
    with sentinel_transaction() as conn:
        conn.execute("""UPDATE sentinel_config SET telegram_enabled=?, telegram_alert_levels_json=?,
                        updated_at=? WHERE id=1 AND telegram_chat_id=?""",
                     (req.enabled, json.dumps(levels), datetime.now(timezone.utc).isoformat(),
                      row["telegram_chat_id"]))
    return get_telegram_status()


def _deliver_with_retries(
    *,
    bot_token: str,
    chat_id: str,
    text: str,
    sender: Optional[TelegramSender] = None,
    is_test: bool = False,
    prior_attempts: int = 0,
    expires_at: Optional[datetime] = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> Tuple[bool, int, Optional[str]]:
    max_attempts = 1 if is_test else 3 - prior_attempts
    fn = sender or _default_telegram_sender
    attempts = 0
    last_err: Optional[str] = None
    for idx in range(max_attempts):
        if expires_at and expires_at <= datetime.now(timezone.utc):
            return False, attempts, "Encounter already passed."
        row = _load_telegram_row()
        if not _authorized(row) or row["telegram_chat_id"] != chat_id or (not is_test and not row["telegram_enabled"]):
            return False, attempts, "Recipient disabled or unauthorized."
        if row["retry_at"] > time.time():
            return False, attempts, "Telegram rate limit active."
        attempts += 1
        try:
            ok, retry_after_s, err = fn(bot_token, chat_id, text)
        except TimeoutError:
            return False, attempts, "Timeout. Delivery unconfirmed."
        except (ConnectionRefusedError, http.client.CannotSendRequest):
            ok, retry_after_s, err = False, None, "Telegram connection failed."
        except Exception:
            return False, attempts, "Unconfirmed Telegram delivery."
        if ok:
            return True, attempts, None
        last_err = err or "Telegram delivery failed."
        if last_err.startswith(("Rejected", "Unconfirmed")) or (retry_after_s or 0) > 5:
            break
        if idx < max_attempts - 1:
            delay = retry_after_s if retry_after_s is not None else min(0.5 * (2**idx), 4.0)
            if delay > 0:
                sleep_fn(delay)
    return False, attempts, last_err


def _delivery_status(ok, error):
    if ok:
        return "sent"
    if error and error.startswith(("Timeout", "Unconfirmed")):
        return "unconfirmed"
    return "failed"


def send_test_notification(sender: Optional[TelegramSender] = None) -> TelegramAlertRecord:
    row = _load_telegram_row()
    token = config.TELEGRAM_BOT_TOKEN if _authorized(row) else ""
    chat_id = (row["telegram_chat_id"] or "").strip()
    if not token or not chat_id:
        raise ValueError("Pair and authorize a private chat locally first.")

    now = datetime.now(timezone.utc)
    text = (
        "[TEST] Kessler Sentinel Early-Warning Verification\n"
        "This is a test notification confirming your authorized chat destination.\n"
        "No live conjunction alert is implied."
    )
    ok, attempts, err = _deliver_with_retries(
        bot_token=token,
        chat_id=chat_id,
        text=text,
        sender=sender,
        is_test=True,
    )
    alert_id = f"alrt_test_{uuid.uuid4().hex[:12]}"
    status = _delivery_status(ok, err)
    with sentinel_transaction() as conn:
        conn.execute(
            """
            INSERT INTO sentinel_alerts (
                alert_id, encounter_key, primary_norad_id, primary_name,
                secondary_norad_id, secondary_name, tca_utc, miss_distance_km,
                relative_velocity_km_s, risk_level, risk_score, status, attempts,
                is_test, acknowledged, last_error, created_at, sent_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, 0, ?, ?, ?)
            """,
            (
                alert_id,
                "test_notification",
                0,
                "KESSLER SENTINEL TEST",
                0,
                "TEST DESTINATION",
                now.isoformat(),
                0.0,
                0.0,
                "LOW",
                0.0,
                status,
                attempts,
                err,
                now.isoformat(),
                datetime.now(timezone.utc).isoformat() if ok else None,
            ),
        )
        _prune_old_alerts_locked(conn)
    return get_alert_history(alert_id=alert_id)[0]


def _encounter_key(enc: SentinelEncounterSummary) -> str:
    lo = min(enc.primary_norad_id, enc.secondary_norad_id)
    hi = max(enc.primary_norad_id, enc.secondary_norad_id)
    tol = max(1.0, config.SENTINEL_ALERT_TCA_TOLERANCE_SECONDS)
    bucket = int(round(enc.tca_utc.timestamp() / tol))
    return f"{lo}:{hi}:{bucket}"


def _format_encounter_message(enc: SentinelEncounterSummary, *, freshness: str, escalated: bool) -> str:
    prefix = "[ESCALATED] " if escalated else ""
    demo_tag = "[SIMULATED] " if enc.is_archived_demo else "[LIVE] "
    rem_min = max(0, int(round(enc.time_remaining_seconds / 60.0)))
    lines = [
        f"{demo_tag}{prefix}Kessler Sentinel Conjunction Alert ({enc.risk_level})",
        f"Monitored: {enc.primary_name} (NORAD {enc.primary_norad_id})",
        f"Threat: {enc.secondary_name} (NORAD {enc.secondary_norad_id})",
        f"TCA (UTC): {enc.tca_utc.astimezone(timezone.utc).strftime('%Y-%m-%d %H:%M:%S UTC')} (~{rem_min} min remaining)",
        f"Miss distance: {enc.miss_distance_km:.3f} km | Rel speed: {enc.relative_velocity_km_s:.2f} km/s",
        f"Heuristic risk index: {enc.risk_score:.1f}/100 (not collision probability)",
        f"Data freshness: {freshness} (predicted close approach, not confirmed impact)",
    ]
    if config.SENTINEL_PUBLIC_APP_URL:
        lines.append(f"View: {config.SENTINEL_PUBLIC_APP_URL}/?tab=sentinel")
    return "\n".join(lines)


_MAX_RETAINED_ALERTS = 500


def _prune_old_alerts_locked(conn) -> None:
    """Bound alert history growth while preserving recent and unacknowledged records."""
    conn.execute(
        """
        DELETE FROM sentinel_alerts
        WHERE alert_id IN (
            SELECT alert_id FROM sentinel_alerts
            WHERE acknowledged = 1 OR is_test = 1 OR status = 'failed'
            ORDER BY created_at DESC
            LIMIT -1 OFFSET ?
        )
        """,
        (_MAX_RETAINED_ALERTS,),
    )


_worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="sentinel-telegram")
_slots = threading.BoundedSemaphore(2)


def recover_interrupted_deliveries():
    # A crash after sendMessage cannot be safely retried without a Telegram receipt.
    with sentinel_transaction() as conn:
        conn.execute("""UPDATE sentinel_alerts SET status='unconfirmed',
                        last_error='Backend restarted before delivery was confirmed.'
                        WHERE status='pending'""")


def enqueue_scan(encounters, freshness):
    if (not encounters or not config.TELEGRAM_BOT_TOKEN or not config.KESSLER_DEMO_ACCESS_CODE
            or config.KESSLER_OFFLINE_MODE or config.KESSLER_DEMO_REFERENCE_TIME is not None
            or freshness != "fresh"):
        return
    if not _slots.acquire(blocking=False):
        logger.warning("Telegram worker busy. Skipping this scan's notifications.")
        return

    def dispatch():
        try:
            process_scan_encounters(encounters, freshness=freshness, live_clock=True)
        except Exception:
            logger.warning("Telegram dispatch failed. Monitoring continues.")
        finally:
            _slots.release()

    try:
        _worker.submit(dispatch)
    except RuntimeError:
        _slots.release()


def process_scan_encounters(
    encounters: Sequence[SentinelEncounterSummary],
    *,
    freshness: str = "fresh",
    live_clock: bool = False,
    sender: Optional[TelegramSender] = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> List[TelegramAlertRecord]:
    """Evaluate encounters for Telegram alert delivery with deduplication and escalation."""
    row = _load_telegram_row()
    if not bool(row["telegram_enabled"]):
        return []
    token = config.TELEGRAM_BOT_TOKEN if _authorized(row) else ""
    chat_id = (row["telegram_chat_id"] or "").strip()
    if not token or not chat_id:
        return []

    allowed_levels = set(
        str(x).upper()
        for x in get_json_config(row, "telegram_alert_levels_json", list(config.SENTINEL_ALERT_RISK_LEVELS))
    )
    created: List[TelegramAlertRecord] = []

    for enc in encounters:
        if enc.is_archived_demo or (live_clock and enc.tca_utc <= datetime.now(timezone.utc)):
            # Archived demo encounters must never trigger genuine operational alerts
            continue
        lvl = enc.risk_level.upper()
        if lvl not in allowed_levels:
            continue
        current = _load_telegram_row()
        if (not current["telegram_enabled"] or current["telegram_chat_id"] != chat_id
                or current["retry_at"] > time.time()):
            break
        ekey = _encounter_key(enc)
        now = datetime.now(timezone.utc)
        alert_id = f"alrt_{uuid.uuid4().hex[:12]}"
        # Reserve before network I/O, including across concurrent backend processes.
        with sentinel_transaction() as conn:
            conn.execute("BEGIN IMMEDIATE")
            prev = conn.execute(
                """SELECT risk_level, miss_distance_km, attempts, status, last_error FROM sentinel_alerts
                   WHERE is_test=0 AND (encounter_key=? OR (
                     min(primary_norad_id,secondary_norad_id)=? AND
                     max(primary_norad_id,secondary_norad_id)=? AND
                     abs(julianday(tca_utc)-julianday(?))*86400 <= ?))
                   ORDER BY created_at DESC LIMIT 1""",
                (ekey, *sorted((enc.primary_norad_id, enc.secondary_norad_id)),
                 enc.tca_utc.isoformat(), config.SENTINEL_ALERT_TCA_TOLERANCE_SECONDS),
            ).fetchone()
            prior_attempts = 0
            escalated = prev is not None
            if prev:
                closer = 0 < prev["miss_distance_km"] and enc.miss_distance_km <= prev["miss_distance_km"] * 0.75
                if _RISK_RANK[lvl] <= _RISK_RANK.get(prev["risk_level"], 0) and not closer:
                    # Telegram explicitly rejected a rate-limited send. Carry its
                    # attempt budget across scans and restarts after the cooldown.
                    if (prev["status"] != "failed" or prev["last_error"] != "Telegram rate limit (429)."
                            or prev["attempts"] >= 3):
                        continue
                    prior_attempts = prev["attempts"]
                    escalated = False
            conn.execute(
                """
                INSERT INTO sentinel_alerts (
                    alert_id, encounter_key, primary_norad_id, primary_name,
                    secondary_norad_id, secondary_name, tca_utc, miss_distance_km,
                    relative_velocity_km_s, risk_level, risk_score, status, attempts,
                    is_test, acknowledged, last_error, created_at, sent_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?)
                """,
                (
                    alert_id,
                    ekey,
                    enc.primary_norad_id,
                    enc.primary_name,
                    enc.secondary_norad_id,
                    enc.secondary_name,
                    enc.tca_utc.astimezone(timezone.utc).isoformat(),
                    enc.miss_distance_km,
                    enc.relative_velocity_km_s,
                    lvl,
                    enc.risk_score,
                    "pending",
                    0,
                    1 if enc.is_archived_demo else 0,
                    None,
                    now.isoformat(),
                    None,
                ),
            )

        text = _format_encounter_message(enc, freshness=freshness, escalated=escalated)
        ok, attempts, err = _deliver_with_retries(
            bot_token=token,
            chat_id=chat_id,
            text=text,
            sender=sender,
            prior_attempts=prior_attempts,
            expires_at=enc.tca_utc if live_clock else None,
            sleep_fn=sleep_fn,
        )
        with sentinel_transaction() as conn:
            conn.execute("""UPDATE sentinel_alerts SET status=?, attempts=?, last_error=?, sent_at=?
                            WHERE alert_id=?""",
                         (_delivery_status(ok, err), prior_attempts + attempts, err,
                          datetime.now(timezone.utc).isoformat() if ok else None, alert_id))
            _prune_old_alerts_locked(conn)
        rec = get_alert_history(alert_id=alert_id)[0]
        created.append(rec)

    return created


def get_alert_history(limit: int = 50, *, alert_id=None) -> List[TelegramAlertRecord]:
    with sentinel_transaction() as conn:
        rows = conn.execute(
            "SELECT * FROM sentinel_alerts WHERE (? IS NULL OR alert_id=?) ORDER BY created_at DESC LIMIT ?",
            (alert_id, alert_id, max(1, min(limit, 200)),),
        ).fetchall()
    out: List[TelegramAlertRecord] = []
    for r in rows:
        out.append(
            TelegramAlertRecord(
                alert_id=r["alert_id"],
                encounter_key=r["encounter_key"],
                primary_norad_id=int(r["primary_norad_id"]),
                primary_name=r["primary_name"],
                secondary_norad_id=int(r["secondary_norad_id"]),
                secondary_name=r["secondary_name"],
                tca_utc=datetime.fromisoformat(r["tca_utc"]),
                miss_distance_km=float(r["miss_distance_km"]),
                relative_velocity_km_s=float(r["relative_velocity_km_s"]),
                risk_level=r["risk_level"],
                risk_score=float(r["risk_score"]),
                status=r["status"],
                attempts=int(r["attempts"]),
                is_test=bool(r["is_test"]),
                acknowledged=bool(r["acknowledged"]),
                acknowledged_at=datetime.fromisoformat(r["acknowledged_at"]) if r["acknowledged_at"] else None,
                last_error=r["last_error"],
                created_at=datetime.fromisoformat(r["created_at"]),
                sent_at=datetime.fromisoformat(r["sent_at"]) if r["sent_at"] else None,
            )
        )
    return out


def acknowledge_alert(alert_id: str) -> TelegramAlertRecord:
    now_iso = datetime.now(timezone.utc).isoformat()
    with sentinel_transaction() as conn:
        cur = conn.execute(
            "UPDATE sentinel_alerts SET acknowledged = 1, acknowledged_at = ? WHERE alert_id = ?",
            (now_iso, alert_id),
        )
        if cur.rowcount == 0:
            raise KeyError(f"Alert '{alert_id}' not found.")
        row = conn.execute("SELECT * FROM sentinel_alerts WHERE alert_id = ?", (alert_id,)).fetchone()
    return TelegramAlertRecord(
        alert_id=row["alert_id"],
        encounter_key=row["encounter_key"],
        primary_norad_id=int(row["primary_norad_id"]),
        primary_name=row["primary_name"],
        secondary_norad_id=int(row["secondary_norad_id"]),
        secondary_name=row["secondary_name"],
        tca_utc=datetime.fromisoformat(row["tca_utc"]),
        miss_distance_km=float(row["miss_distance_km"]),
        relative_velocity_km_s=float(row["relative_velocity_km_s"]),
        risk_level=row["risk_level"],
        risk_score=float(row["risk_score"]),
        status=row["status"],
        attempts=int(row["attempts"]),
        is_test=bool(row["is_test"]),
        acknowledged=bool(row["acknowledged"]),
        acknowledged_at=datetime.fromisoformat(row["acknowledged_at"]) if row["acknowledged_at"] else None,
        last_error=row["last_error"],
        created_at=datetime.fromisoformat(row["created_at"]),
        sent_at=datetime.fromisoformat(row["sent_at"]) if row["sent_at"] else None,
    )


if __name__ == "__main__":
    pair()
