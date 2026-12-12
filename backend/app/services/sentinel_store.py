"""Thread-safe SQLite WAL persistence store for Kessler Sentinel state."""

from __future__ import annotations

import json
import os
import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, Iterator, Optional

from app import config

_db_lock = threading.RLock()
_initialized_db_path: Optional[str] = None


def _db_path() -> Path:
    path = Path(config.SENTINEL_DB_PATH)
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def _connect(*, configure_wal: bool = False) -> sqlite3.Connection:
    path = _db_path()
    conn = sqlite3.connect(str(path), timeout=10.0, check_same_thread=False)
    if os.name != "nt":
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
    conn.row_factory = sqlite3.Row
    if configure_wal:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA busy_timeout=5000")
    return conn


def init_sentinel_db() -> None:
    """Create or migrate Sentinel tables safely."""
    global _initialized_db_path
    with _db_lock:
        target = str(_db_path().resolve())
        if _initialized_db_path == target and Path(target).is_file():
            return
        conn = _connect(configure_wal=True)
        try:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS sentinel_imports (
                    norad INTEGER PRIMARY KEY,
                    record TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS sentinel_import_cache (
                    resource TEXT PRIMARY KEY,
                    expires REAL NOT NULL,
                    retrieved REAL NOT NULL,
                    data TEXT
                );
                CREATE TABLE IF NOT EXISTS telegram_pairing (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    proof TEXT NOT NULL,
                    retry_at REAL NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS sentinel_config (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    enabled INTEGER NOT NULL DEFAULT 0,
                    frequency_preset TEXT NOT NULL DEFAULT '5m',
                    scan_interval_seconds REAL NOT NULL DEFAULT 300.0,
                    horizon_hours REAL NOT NULL DEFAULT 24.0,
                    telegram_enabled INTEGER NOT NULL DEFAULT 0,
                    telegram_bot_token TEXT NOT NULL DEFAULT '',
                    telegram_chat_id TEXT NOT NULL DEFAULT '',
                    telegram_verified INTEGER NOT NULL DEFAULT 0,
                    telegram_alert_levels_json TEXT NOT NULL DEFAULT '["HIGH","CRITICAL"]',
                    updated_at TEXT NOT NULL DEFAULT ''
                );

                CREATE TABLE IF NOT EXISTS sentinel_watchlist (
                    norad_cat_id INTEGER PRIMARY KEY,
                    object_name TEXT NOT NULL,
                    category TEXT NOT NULL,
                    added_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS sentinel_catalog_meta (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    catalog_version TEXT NOT NULL DEFAULT '',
                    data_source TEXT NOT NULL DEFAULT 'unavailable',
                    refresh_status TEXT NOT NULL DEFAULT 'idle',
                    data_freshness TEXT NOT NULL DEFAULT 'unknown',
                    degraded INTEGER NOT NULL DEFAULT 0,
                    last_refresh_attempt_at TEXT,
                    last_successful_refresh_at TEXT,
                    next_eligible_refresh_at TEXT,
                    latest_orbital_epoch TEXT,
                    consecutive_failures INTEGER NOT NULL DEFAULT 0,
                    last_error TEXT,
                    last_changed_count INTEGER NOT NULL DEFAULT 0,
                    record_count INTEGER NOT NULL DEFAULT 0
                );

                CREATE TABLE IF NOT EXISTS sentinel_alerts (
                    alert_id TEXT PRIMARY KEY,
                    encounter_key TEXT NOT NULL,
                    primary_norad_id INTEGER NOT NULL,
                    primary_name TEXT NOT NULL,
                    secondary_norad_id INTEGER NOT NULL,
                    secondary_name TEXT NOT NULL,
                    tca_utc TEXT NOT NULL,
                    miss_distance_km REAL NOT NULL,
                    relative_velocity_km_s REAL NOT NULL,
                    risk_level TEXT NOT NULL,
                    risk_score REAL NOT NULL,
                    status TEXT NOT NULL,
                    attempts INTEGER NOT NULL DEFAULT 0,
                    is_test INTEGER NOT NULL DEFAULT 0,
                    acknowledged INTEGER NOT NULL DEFAULT 0,
                    acknowledged_at TEXT,
                    last_error TEXT,
                    created_at TEXT NOT NULL,
                    sent_at TEXT
                );

                CREATE INDEX IF NOT EXISTS idx_sentinel_alerts_encounter
                    ON sentinel_alerts (encounter_key, created_at DESC);

                CREATE TABLE IF NOT EXISTS sentinel_internal_alerts (
                    alert_id TEXT PRIMARY KEY,
                    encounter_key TEXT NOT NULL,
                    event_id TEXT NOT NULL,
                    dataset_id TEXT NOT NULL,
                    primary_norad_id INTEGER NOT NULL,
                    primary_name TEXT NOT NULL,
                    secondary_norad_id INTEGER NOT NULL,
                    secondary_name TEXT NOT NULL,
                    tca_utc TEXT NOT NULL,
                    miss_distance_km REAL NOT NULL,
                    relative_velocity_km_s REAL NOT NULL,
                    risk_level TEXT NOT NULL,
                    risk_score REAL NOT NULL,
                    is_archived_demo INTEGER NOT NULL DEFAULT 0,
                    acknowledged INTEGER NOT NULL DEFAULT 0,
                    acknowledged_at TEXT,
                    created_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_sentinel_internal_alerts_enc
                    ON sentinel_internal_alerts (encounter_key, created_at DESC);
                """
            )
            conn.execute(
                """
                INSERT OR IGNORE INTO sentinel_config (
                    id, enabled, frequency_preset, scan_interval_seconds, horizon_hours,
                    telegram_alert_levels_json
                ) VALUES (1, 0, ?, ?, ?, ?)
                """,
                (
                    config.SENTINEL_PRESETS.get(config.SENTINEL_DEFAULT_SCAN_INTERVAL_SECONDS, "custom"),
                    config.SENTINEL_DEFAULT_SCAN_INTERVAL_SECONDS,
                    config.SENTINEL_DEFAULT_HORIZON_HOURS,
                    json.dumps(config.SENTINEL_ALERT_RISK_LEVELS),
                ),
            )
            conn.execute("INSERT OR IGNORE INTO sentinel_catalog_meta (id) VALUES (1)")
            if "freshness" not in {r[1] for r in conn.execute("PRAGMA table_info(sentinel_internal_alerts)")}:
                conn.execute("ALTER TABLE sentinel_internal_alerts ADD COLUMN freshness TEXT NOT NULL DEFAULT 'unknown'")
            # Retire legacy dashboard credentials and require fresh local pairing.
            conn.execute("""UPDATE sentinel_config SET telegram_bot_token='', telegram_enabled=0,
                            telegram_verified=0, telegram_chat_id='' WHERE telegram_bot_token != ''""")
            conn.commit()
            _initialized_db_path = target
        finally:
            conn.close()


@contextmanager
def sentinel_transaction() -> Iterator[sqlite3.Connection]:
    """Yield an initialized SQLite connection inside a serialized transaction."""
    with _db_lock:
        init_sentinel_db()
        conn = _connect()
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()


def get_json_config(row: sqlite3.Row, key: str, default: Any) -> Any:
    raw = row[key] if key in row.keys() else None
    if not raw:
        return default
    try:
        return json.loads(raw)
    except Exception:
        return default
