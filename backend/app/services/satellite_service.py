"""
Satellite data collection and caching service.

Fetches OMM CSV data from the CelesTrak GP API, parses it, validates it,
and maintains a simple in-memory cache with configurable refresh intervals.

Key design decisions
--------------------
* CSV format is used instead of TLE because it supports 6+ digit NORAD IDs
  and contains standardised OMM fields that Skyfield can consume directly.
* The raw OMM dict is preserved on every record so Skyfield can build an
  EarthSatellite later without a second download.
* CelesTrak's usage policy mandates ≥ 2-hour intervals between refreshes;
  the cache enforces this as a hard floor.
"""

import csv
import io
import json
import logging
import math
import os
import re
import sqlite3
import threading
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote, urlencode

import httpx
from skyfield.api import EarthSatellite, load as sf_load

from app import config
from app.config import (
    CACHE_DURATION_SECONDS,
    CELESTRAK_BASE_URL,
    CELESTRAK_FAILURE_COOLDOWN_SECONDS,
    ISS_NORAD_ID,
    KESSLER_CACHE_DB_PATH,
    KESSLER_OFFLINE_MODE,
    REQUEST_TIMEOUT_SECONDS,
    STARLINK_SAMPLE_SIZE,
)
from app.models.satellite import (
    DataFreshness,
    DataSourceStatus,
    SatelliteCategory,
    SatelliteRecord,
)

logger = logging.getLogger("kessler.service")

# ---------------------------------------------------------------------------
# Expected CSV headers (a subset — we only require these to be present)
# ---------------------------------------------------------------------------

REQUIRED_CSV_HEADERS = {
    "OBJECT_NAME",
    "NORAD_CAT_ID",
}

# Fields we try to read but that may legitimately be absent
OPTIONAL_ORBITAL_FIELDS = {
    "OBJECT_ID",
    "EPOCH",
    "INCLINATION",
    "ECCENTRICITY",
    "RA_OF_ASC_NODE",
    "ARG_OF_PERICENTER",
    "MEAN_ANOMALY",
    "MEAN_MOTION",
    "BSTAR",
}


# ---------------------------------------------------------------------------
# In-memory cache
# ---------------------------------------------------------------------------

class _CacheEntry:
    """Holds cached satellite records for a single category."""

    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.records: List[SatelliteRecord] = []
        self.last_retrieved_at: Optional[datetime] = None
        self.freshness: DataFreshness = DataFreshness.UNKNOWN
        self.data_origin: DataSourceStatus = DataSourceStatus.UNAVAILABLE
        self.last_failed_at: Optional[datetime] = None
        self.cooldown_seconds: int = CELESTRAK_FAILURE_COOLDOWN_SECONDS
        self.last_error_warnings: List[str] = []
        self.last_success_warnings: List[str] = []
        self.refresh_in_progress: bool = False
        self.generation: int = 0

    @property
    def is_expired(self) -> bool:
        if self.last_retrieved_at is None:
            return True
        age = (datetime.now(timezone.utc) - self.last_retrieved_at).total_seconds()
        return age >= CACHE_DURATION_SECONDS

    @property
    def age_seconds(self) -> float:
        if self.last_retrieved_at is None:
            return float("inf")
        return (datetime.now(timezone.utc) - self.last_retrieved_at).total_seconds()

    @property
    def in_failure_cooldown(self) -> bool:
        if self.last_failed_at is None or self.cooldown_seconds <= 0:
            return False
        elapsed = (datetime.now(timezone.utc) - self.last_failed_at).total_seconds()
        return elapsed < self.cooldown_seconds


_cache: Dict[SatelliteCategory, _CacheEntry] = {
    SatelliteCategory.ISS: _CacheEntry(),
    SatelliteCategory.STARLINK: _CacheEntry(),
    SatelliteCategory.DEBRIS: _CacheEntry(),
}

_db_lock = threading.RLock()
_persisted_loaded = False
_refresh_threads: Dict[SatelliteCategory, threading.Thread] = {}
_shutdown_event = threading.Event()


_INITIAL_CONFIG_DB_PATH = KESSLER_CACHE_DB_PATH
_INITIAL_ENV_DB_PATH = os.environ.get("KESSLER_CACHE_DB_PATH")


def _get_db_path() -> Path:
    if KESSLER_CACHE_DB_PATH != _INITIAL_CONFIG_DB_PATH:
        return Path(KESSLER_CACHE_DB_PATH)
    env_override = os.environ.get("KESSLER_CACHE_DB_PATH")
    if env_override and env_override != _INITIAL_ENV_DB_PATH:
        return Path(config._resolve_db_path(env_override))
    return Path(KESSLER_CACHE_DB_PATH)


def _is_offline_mode() -> bool:
    return bool(KESSLER_OFFLINE_MODE)


def _parse_iso_utc(raw: Optional[str]) -> Optional[datetime]:
    if not raw:
        return None
    cleaned = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
    try:
        dt = datetime.fromisoformat(cleaned)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _init_db(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS category_state (
            category TEXT PRIMARY KEY,
            last_retrieved_at TEXT,
            last_failed_at TEXT,
            cooldown_seconds INTEGER NOT NULL DEFAULT 300,
            freshness TEXT NOT NULL DEFAULT 'unknown',
            data_origin TEXT NOT NULL DEFAULT 'unavailable',
            last_error_warnings_json TEXT NOT NULL DEFAULT '[]',
            last_success_warnings_json TEXT NOT NULL DEFAULT '[]'
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS satellite_records (
            category TEXT NOT NULL,
            norad_cat_id INTEGER NOT NULL,
            object_name TEXT NOT NULL,
            object_id TEXT,
            epoch TEXT,
            inclination REAL,
            eccentricity REAL,
            ra_of_asc_node REAL,
            arg_of_pericenter REAL,
            mean_anomaly REAL,
            mean_motion REAL,
            bstar REAL,
            retrieved_at TEXT NOT NULL,
            source_provider TEXT NOT NULL,
            source_category TEXT NOT NULL,
            freshness TEXT NOT NULL,
            skyfield_valid INTEGER NOT NULL,
            raw_omm_json TEXT NOT NULL,
            row_order INTEGER NOT NULL,
            PRIMARY KEY (category, norad_cat_id)
        )
        """
    )


def _open_db() -> sqlite3.Connection:
    db_path = _get_db_path()
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=10.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 5000")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA synchronous = NORMAL")
    _init_db(conn)
    return conn


def _save_category_success_to_db(category: SatelliteCategory, entry: _CacheEntry) -> Optional[str]:
    with _db_lock:
        try:
            conn = _open_db()
            try:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    "DELETE FROM satellite_records WHERE category = ?",
                    (category.value,),
                )
                for idx, rec in enumerate(entry.records):
                    conn.execute(
                        """
                        INSERT INTO satellite_records (
                            category, norad_cat_id, object_name, object_id, epoch,
                            inclination, eccentricity, ra_of_asc_node, arg_of_pericenter,
                            mean_anomaly, mean_motion, bstar, retrieved_at,
                            source_provider, source_category, freshness, skyfield_valid,
                            raw_omm_json, row_order
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            category.value,
                            rec.norad_cat_id,
                            rec.object_name,
                            rec.object_id,
                            rec.epoch,
                            rec.inclination,
                            rec.eccentricity,
                            rec.ra_of_asc_node,
                            rec.arg_of_pericenter,
                            rec.mean_anomaly,
                            rec.mean_motion,
                            rec.bstar,
                            rec.retrieved_at.astimezone(timezone.utc).isoformat(),
                            rec.source_provider,
                            rec.source_category,
                            rec.freshness.value,
                            1 if rec.skyfield_valid else 0,
                            json.dumps(rec.raw_omm),
                            idx,
                        ),
                    )
                conn.execute(
                    """
                    INSERT INTO category_state (
                        category, last_retrieved_at, last_failed_at, cooldown_seconds,
                        freshness, data_origin, last_error_warnings_json, last_success_warnings_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(category) DO UPDATE SET
                        last_retrieved_at = excluded.last_retrieved_at,
                        last_failed_at = excluded.last_failed_at,
                        cooldown_seconds = excluded.cooldown_seconds,
                        freshness = excluded.freshness,
                        data_origin = excluded.data_origin,
                        last_error_warnings_json = excluded.last_error_warnings_json,
                        last_success_warnings_json = excluded.last_success_warnings_json
                    """,
                    (
                        category.value,
                        entry.last_retrieved_at.astimezone(timezone.utc).isoformat()
                        if entry.last_retrieved_at
                        else None,
                        None,
                        entry.cooldown_seconds,
                        entry.freshness.value,
                        entry.data_origin.value,
                        "[]",
                        json.dumps(entry.last_success_warnings),
                    ),
                )
                conn.commit()
                return None
            finally:
                conn.close()
        except (sqlite3.Error, OSError, TypeError, ValueError) as exc:
            logger.warning("SQLite save failed for '%s': %s", category.value, exc)
            return f"Persistent cache save error for '{category.value}': {exc}"


def _save_category_failure_to_db(category: SatelliteCategory, entry: _CacheEntry) -> Optional[str]:
    with _db_lock:
        try:
            conn = _open_db()
            try:
                conn.execute("BEGIN IMMEDIATE")
                if entry.records:
                    conn.execute(
                        "UPDATE satellite_records SET freshness = ? WHERE category = ?",
                        (entry.freshness.value, category.value),
                    )
                conn.execute(
                    """
                    INSERT INTO category_state (
                        category, last_retrieved_at, last_failed_at, cooldown_seconds,
                        freshness, data_origin, last_error_warnings_json, last_success_warnings_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(category) DO UPDATE SET
                        last_failed_at = excluded.last_failed_at,
                        cooldown_seconds = excluded.cooldown_seconds,
                        freshness = excluded.freshness,
                        data_origin = excluded.data_origin,
                        last_error_warnings_json = excluded.last_error_warnings_json
                    """,
                    (
                        category.value,
                        entry.last_retrieved_at.astimezone(timezone.utc).isoformat()
                        if entry.last_retrieved_at
                        else None,
                        entry.last_failed_at.astimezone(timezone.utc).isoformat()
                        if entry.last_failed_at
                        else None,
                        entry.cooldown_seconds,
                        entry.freshness.value,
                        entry.data_origin.value,
                        json.dumps(entry.last_error_warnings),
                        json.dumps(entry.last_success_warnings),
                    ),
                )
                conn.commit()
                return None
            finally:
                conn.close()
        except (sqlite3.Error, OSError, TypeError, ValueError) as exc:
            logger.warning("SQLite failure-state save failed for '%s': %s", category.value, exc)
            return f"Persistent cache state error for '{category.value}': {exc}"


def load_persisted_cache() -> List[str]:
    global _persisted_loaded
    warnings: List[str] = []
    with _db_lock:
        db_path = _get_db_path()
        if not db_path.exists():
            _persisted_loaded = True
            return warnings
        try:
            conn = _open_db()
            try:
                state_rows = {
                    row["category"]: row
                    for row in conn.execute("SELECT * FROM category_state").fetchall()
                }
                rec_rows_by_cat: Dict[str, List[sqlite3.Row]] = {
                    cat.value: [] for cat in SatelliteCategory
                }
                for row in conn.execute(
                    "SELECT * FROM satellite_records ORDER BY category, row_order ASC"
                ).fetchall():
                    if row["category"] in rec_rows_by_cat:
                        rec_rows_by_cat[row["category"]].append(row)
            finally:
                conn.close()
        except (sqlite3.Error, OSError) as exc:
            _persisted_loaded = True
            logger.warning("SQLite cache load failed (%s): %s", db_path, exc)
            warnings.append(f"Persistent cache database could not be read: {exc}")
            return warnings

        for cat in (SatelliteCategory.ISS, SatelliteCategory.STARLINK, SatelliteCategory.DEBRIS):
            entry = _cache[cat]
            with entry.lock:
                st = state_rows.get(cat.value)
                loaded_records: List[SatelliteRecord] = []
                for row in rec_rows_by_cat.get(cat.value, []):
                    try:
                        raw_omm = json.loads(row["raw_omm_json"])
                        retrieved_dt = _parse_iso_utc(row["retrieved_at"])
                        if retrieved_dt is None:
                            raise ValueError("Missing retrieved_at")
                        loaded_records.append(
                            SatelliteRecord(
                                object_name=row["object_name"],
                                norad_cat_id=row["norad_cat_id"],
                                object_id=row["object_id"],
                                category=cat,
                                epoch=row["epoch"],
                                inclination=row["inclination"],
                                eccentricity=row["eccentricity"],
                                ra_of_asc_node=row["ra_of_asc_node"],
                                arg_of_pericenter=row["arg_of_pericenter"],
                                mean_anomaly=row["mean_anomaly"],
                                mean_motion=row["mean_motion"],
                                bstar=row["bstar"],
                                retrieved_at=retrieved_dt,
                                source_provider=row["source_provider"],
                                source_category=row["source_category"],
                                freshness=DataFreshness(row["freshness"]),
                                skyfield_valid=bool(row["skyfield_valid"]),
                                raw_omm=raw_omm,
                            )
                        )
                    except Exception as exc:
                        warnings.append(
                            f"Skipped corrupt persisted record in '{cat.value}': {exc}"
                        )

                if st is not None:
                    entry.last_retrieved_at = _parse_iso_utc(st["last_retrieved_at"])
                    entry.last_failed_at = _parse_iso_utc(st["last_failed_at"])
                    entry.cooldown_seconds = int(st["cooldown_seconds"])
                    try:
                        entry.last_error_warnings = json.loads(st["last_error_warnings_json"])
                    except Exception:
                        entry.last_error_warnings = []
                    try:
                        entry.last_success_warnings = json.loads(st["last_success_warnings_json"])
                    except Exception:
                        entry.last_success_warnings = []
                    try:
                        saved_origin = DataSourceStatus(st["data_origin"])
                    except ValueError:
                        saved_origin = DataSourceStatus.PERSISTED

                    if loaded_records:
                        entry.records = loaded_records
                        if saved_origin == DataSourceStatus.DEMONSTRATION:
                            entry.data_origin = DataSourceStatus.DEMONSTRATION
                            entry.freshness = (
                                DataFreshness.STALE if entry.is_expired else DataFreshness.FRESH
                            )
                        elif entry.is_expired:
                            entry.data_origin = DataSourceStatus.STALE
                            entry.freshness = DataFreshness.STALE
                            entry.records = [
                                r.model_copy(update={"freshness": DataFreshness.STALE})
                                for r in entry.records
                            ]
                        else:
                            entry.data_origin = DataSourceStatus.PERSISTED
                            entry.freshness = DataFreshness.FRESH
                    else:
                        entry.records = []
                        entry.freshness = DataFreshness.UNKNOWN
                        entry.data_origin = DataSourceStatus.UNAVAILABLE
                    entry.generation += 1

        _persisted_loaded = True
        return warnings


def _ensure_persisted_loaded() -> None:
    if not _persisted_loaded:
        load_persisted_cache()


# ---------------------------------------------------------------------------
# Helpers — HTTP fetching
# ---------------------------------------------------------------------------

def _build_url(params: Dict[str, str]) -> str:
    """Build a CelesTrak GP API URL with properly encoded query parameters."""
    query = urlencode(params, quote_via=quote)
    return f"{CELESTRAK_BASE_URL}?{query}"


# Cached Skyfield builtin timescale (avoids repeated initialization or network calls)
_timescale = None
_timescale_lock = threading.Lock()


def _get_timescale():
    """Return a cached Skyfield builtin timescale."""
    global _timescale
    if _timescale is None:
        with _timescale_lock:
            if _timescale is None:
                _timescale = sf_load.timescale(builtin=True)
    return _timescale


def validate_skyfield_omm(raw_omm: Dict[str, Any]) -> Tuple[bool, Optional[str]]:
    """
    Verify that a parsed OMM CSV row can be loaded by Skyfield's
    ``EarthSatellite.from_omm()``.

    Returns (is_valid, error_message).
    """
    try:
        ts = _get_timescale()
        sat = EarthSatellite.from_omm(ts, raw_omm)
        if not all(
            math.isfinite(val)
            for val in (
                sat.model.ecco,
                sat.model.inclo,
                sat.model.nodeo,
                sat.model.argpo,
                sat.model.mo,
                sat.model.no_kozai,
                sat.model.bstar,
                sat.model.ndot,
                sat.model.nddot,
            )
        ):
            return False, "Non-finite orbital element in OMM record."
        return True, None
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"


def _fetch_csv(url: str) -> str:
    """
    Download CSV text from *url* with proper error handling.

    Raises
    ------
    httpx.HTTPStatusError  – for 4xx / 5xx responses.
    httpx.TimeoutException – on network timeout.
    httpx.RequestError     – for connection failures.
    """
    response = _provider_get(url, "text/csv")
    return "__CELESTRAK_NOT_UPDATED__" if response.status_code == 304 else response.text


def _provider_get(url: str, accept: str, params=None) -> httpx.Response:
    headers = {
        "Accept": accept,
        "Accept-Encoding": "gzip, deflate",  # prefer compressed responses
    }
    with httpx.Client(timeout=REQUEST_TIMEOUT_SECONDS) as client:
        response = client.get(url, params=params, headers=headers, follow_redirects=True)
        if response.status_code != 304 or accept != "text/csv":
            response.raise_for_status()
        return response


# ---------------------------------------------------------------------------
# Helpers — CSV parsing
# ---------------------------------------------------------------------------

def _safe_float(value: Optional[str]) -> Optional[float]:
    """Convert a string to float, returning None for empty / invalid values."""
    if value is None or value.strip() == "":
        return None
    try:
        parsed = float(value)
    except (ValueError, TypeError):
        return None
    if not math.isfinite(parsed):
        return None
    return parsed


def _parse_epoch_for_dedup(epoch_str: Optional[str]) -> Optional[datetime]:
    if not epoch_str:
        return None
    cleaned = epoch_str.strip()
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(cleaned)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _safe_int(value: Optional[str]) -> Optional[int]:
    """Convert a string to int, returning None for empty / invalid values."""
    if value is None or value.strip() == "":
        return None
    try:
        return int(value)
    except (ValueError, TypeError):
        return None


def _parse_csv(
    csv_text: str,
    category: SatelliteCategory,
    source_category: str,
) -> Tuple[List[SatelliteRecord], List[str]]:
    """
    Parse OMM CSV text into a list of SatelliteRecord objects.

    Returns (records, warnings).
    """
    warnings: List[str] = []
    records: List[SatelliteRecord] = []
    now_utc = datetime.now(timezone.utc)

    # Handle empty responses
    stripped = csv_text.strip()
    if not stripped:
        warnings.append(f"Empty CSV response for category '{source_category}'.")
        return records, warnings

    reader = csv.DictReader(io.StringIO(stripped))

    # Validate headers
    if reader.fieldnames is None:
        warnings.append(f"No CSV headers found for category '{source_category}'.")
        return records, warnings

    headers_set = set(reader.fieldnames)
    missing_headers = REQUIRED_CSV_HEADERS - headers_set
    if missing_headers:
        warnings.append(
            f"CSV for '{source_category}' is missing required headers: "
            f"{sorted(missing_headers)}"
        )
        return records, warnings

    records_by_id: Dict[int, SatelliteRecord] = {}
    ordered_ids: List[int] = []
    numeric_fields = (
        "INCLINATION",
        "ECCENTRICITY",
        "RA_OF_ASC_NODE",
        "ARG_OF_PERICENTER",
        "MEAN_ANOMALY",
        "MEAN_MOTION",
        "BSTAR",
    )

    for row_num, row in enumerate(reader, start=1):
        # --- Required fields ------------------------------------------------
        object_name = (row.get("OBJECT_NAME") or "").strip()
        norad_id = _safe_int(row.get("NORAD_CAT_ID"))

        if not object_name or norad_id is None or norad_id <= 0:
            warnings.append(
                f"Row {row_num} in '{source_category}' skipped: "
                f"missing OBJECT_NAME or invalid NORAD_CAT_ID."
            )
            continue

        for field_name in numeric_fields:
            raw_val = row.get(field_name)
            if raw_val is not None and raw_val.strip() != "" and _safe_float(raw_val) is None:
                warnings.append(
                    f"Row {row_num} ({object_name}, NORAD {norad_id}) in '{source_category}' "
                    f"has invalid or non-finite {field_name}: {raw_val!r}."
                )

        # --- Build the record & check Skyfield OMM compatibility -----------
        raw_omm = dict(row)
        sf_valid, sf_err = validate_skyfield_omm(raw_omm)
        if not sf_valid:
            warnings.append(
                f"Row {row_num} ({object_name}, NORAD {norad_id}) in '{source_category}' "
                f"failed Skyfield OMM validation: {sf_err}"
            )

        try:
            record = SatelliteRecord(
                object_name=object_name,
                norad_cat_id=norad_id,
                object_id=(row.get("OBJECT_ID") or "").strip() or None,
                category=category,
                epoch=(row.get("EPOCH") or "").strip() or None,
                inclination=_safe_float(row.get("INCLINATION")),
                eccentricity=_safe_float(row.get("ECCENTRICITY")),
                ra_of_asc_node=_safe_float(row.get("RA_OF_ASC_NODE")),
                arg_of_pericenter=_safe_float(row.get("ARG_OF_PERICENTER")),
                mean_anomaly=_safe_float(row.get("MEAN_ANOMALY")),
                mean_motion=_safe_float(row.get("MEAN_MOTION")),
                bstar=_safe_float(row.get("BSTAR")),
                retrieved_at=now_utc,
                source_provider="celestrak",
                source_category=source_category,
                freshness=DataFreshness.FRESH,
                skyfield_valid=sf_valid,
                raw_omm=raw_omm,  # preserve the full OMM row for Skyfield
            )
            if norad_id in records_by_id:
                existing = records_by_id[norad_id]
                existing_epoch = _parse_epoch_for_dedup(existing.epoch)
                candidate_epoch = _parse_epoch_for_dedup(record.epoch)
                replace_existing = (
                    existing_epoch is None
                    or (candidate_epoch is not None and candidate_epoch >= existing_epoch)
                )
                if replace_existing:
                    records_by_id[norad_id] = record
                warnings.append(
                    f"Duplicate NORAD_CAT_ID {norad_id} in '{source_category}' resolved deterministically by latest epoch."
                )
            else:
                records_by_id[norad_id] = record
                ordered_ids.append(norad_id)
        except Exception as exc:
            warnings.append(
                f"Row {row_num} in '{source_category}' failed validation: {exc}"
            )

    records = [records_by_id[nid] for nid in ordered_ids]

    if not records:
        warnings.append(f"No valid records parsed from '{source_category}' CSV.")

    return records, warnings


# ---------------------------------------------------------------------------
# Public API — data fetching per category
# ---------------------------------------------------------------------------

def _parse_retry_after(response: httpx.Response) -> Optional[int]:
    header_val = response.headers.get("Retry-After") if hasattr(response, "headers") and response.headers else None
    if not header_val:
        return None
    stripped = header_val.strip()
    if stripped.isdigit():
        return max(0, int(stripped))
    try:
        target_dt = parsedate_to_datetime(stripped)
        if target_dt.tzinfo is None:
            target_dt = target_dt.replace(tzinfo=timezone.utc)
        delta = (target_dt.astimezone(timezone.utc) - datetime.now(timezone.utc)).total_seconds()
        return max(0, int(math.ceil(delta)))
    except Exception:
        return None


def _effective_starlink_sample_size() -> int:
    if config.STARLINK_SAMPLE_SIZE != _INITIAL_STARLINK_SAMPLE_SIZE:
        return config.STARLINK_SAMPLE_SIZE
    return STARLINK_SAMPLE_SIZE


_INITIAL_STARLINK_SAMPLE_SIZE = STARLINK_SAMPLE_SIZE


def _deduplicate_records_deterministic(
    records: List[SatelliteRecord],
    source_label: str,
) -> Tuple[List[SatelliteRecord], List[str]]:
    """Deduplicate records by NORAD ID, preferring skyfield_valid=True and newest epoch."""
    by_id: Dict[int, SatelliteRecord] = {}
    ordered_ids: List[int] = []
    dup_count = 0
    for rec in records:
        nid = rec.norad_cat_id
        if nid not in by_id:
            by_id[nid] = rec
            ordered_ids.append(nid)
            continue
        dup_count += 1
        existing = by_id[nid]
        if not existing.skyfield_valid and rec.skyfield_valid:
            by_id[nid] = rec
        elif existing.skyfield_valid == rec.skyfield_valid:
            ex_ep = _parse_epoch_for_dedup(existing.epoch)
            ca_ep = _parse_epoch_for_dedup(rec.epoch)
            if ex_ep is None or (ca_ep is not None and ca_ep > ex_ep):
                by_id[nid] = rec
    warns = (
        [f"Resolved {dup_count} duplicate NORAD_CAT_ID entries across '{source_label}' deterministically."]
        if dup_count > 0
        else []
    )
    return [by_id[nid] for nid in ordered_ids], warns


def _fetch_and_parse_with_meta(
    url: str,
    category: SatelliteCategory,
    source_category: str,
) -> Tuple[List[SatelliteRecord], List[str], bool, Optional[int], bool]:
    warnings: List[str] = []
    max_retries = max(0, int(getattr(config, "CELESTRAK_MAX_RETRIES", 0)))
    csv_text: Optional[str] = None
    last_exc: Optional[Exception] = None

    for attempt in range(max_retries + 1):
        try:
            csv_text = _fetch_csv(url)
            last_exc = None
            break
        except httpx.HTTPStatusError as exc:
            code = exc.response.status_code
            retry_after = _parse_retry_after(exc.response)
            if code >= 500 and attempt < max_retries:
                last_exc = exc
                time.sleep(min(2.0, 0.25 * (2 ** attempt)))
                continue
            allow_fallback = False
            if code == 404:
                warnings.append(f"CelesTrak returned 404 for '{source_category}' — resource not found.")
                allow_fallback = True
            elif code == 403:
                body_text = (exc.response.text or "").strip() if hasattr(exc, "response") and exc.response is not None else ""
                body_lower = body_text.lower()
                snippet = " ".join(body_text.split())[:180]
                if "not updated" in body_lower or "already up to date" in body_lower or "once every 2 hours" in body_lower:
                    # Extract CelesTrak's stated last-download timestamp if present:
                    # e.g. "download of GROUP=starlink at 2026-12-11 16:10:48 UTC."
                    policy_cooldown = CACHE_DURATION_SECONDS
                    m = re.search(r"(\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2})\s*UTC", body_text, re.IGNORECASE)
                    if m:
                        try:
                            last_dl = datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
                            rem = int(math.ceil((last_dl.timestamp() + CACHE_DURATION_SECONDS) - datetime.now(timezone.utc).timestamp()))
                            policy_cooldown = max(CELESTRAK_FAILURE_COOLDOWN_SECONDS, min(CACHE_DURATION_SECONDS, rem))
                        except ValueError:
                            policy_cooldown = CACHE_DURATION_SECONDS
                    eff_retry = max(retry_after or 0, policy_cooldown)
                    warnings.append(
                        f"CelesTrak returned 403 for '{source_category}' (2-hour policy block): {snippet}"
                    )
                    return [], warnings, False, eff_retry, True
                warnings.append(
                    f"CelesTrak returned 403 for '{source_category}' — access forbidden"
                    + (f": {snippet}" if snippet else ".")
                )
            elif code == 429:
                msg = f"CelesTrak returned 429 for '{source_category}' — too many requests."
                if retry_after is not None:
                    msg += f" Retry-After: {retry_after}s."
                warnings.append(msg)
            elif code >= 500:
                msg = f"CelesTrak server error ({code}) for '{source_category}'."
                if retry_after is not None:
                    msg += f" Retry-After: {retry_after}s."
                warnings.append(msg)
            else:
                warnings.append(f"HTTP {code} from CelesTrak for '{source_category}'.")
            return [], warnings, allow_fallback, retry_after, False
        except httpx.TimeoutException as exc:
            last_exc = exc
            if attempt < max_retries:
                time.sleep(min(2.0, 0.25 * (2 ** attempt)))
                continue
            warnings.append(f"Request timed out for '{source_category}'.")
            return [], warnings, False, None, False
        except httpx.RequestError as exc:
            last_exc = exc
            if attempt < max_retries:
                time.sleep(min(2.0, 0.25 * (2 ** attempt)))
                continue
            warnings.append(f"Network error fetching '{source_category}': {exc}")
            return [], warnings, False, None, False

    if csv_text is None:
        warnings.append(f"Failed fetching '{source_category}': {last_exc}")
        return [], warnings, False, None, False

    lowered = csv_text.strip().lower()
    if (
        csv_text == "__CELESTRAK_NOT_UPDATED__"
        or "not updated" in lowered
        or "already up to date" in lowered
    ):
        warnings.append(
            f"CelesTrak reported data for '{source_category}' has not updated; retaining cached records."
        )
        return [], warnings, False, None, True

    records, parse_warnings = _parse_csv(csv_text, category, source_category)
    return records, parse_warnings, len(records) == 0, None, False


def _fetch_iss_with_meta() -> Tuple[List[SatelliteRecord], List[str], Optional[int], bool]:
    url = _build_url({"CATNR": str(ISS_NORAD_ID), "FORMAT": "CSV"})
    records, warnings, _, retry_after, not_updated = _fetch_and_parse_with_meta(
        url, SatelliteCategory.ISS, f"CATNR_{ISS_NORAD_ID}"
    )
    return records, warnings, retry_after, not_updated


def fetch_iss() -> Tuple[List[SatelliteRecord], List[str]]:
    """Fetch the ISS record from CelesTrak by catalog number."""
    records, warnings, _, _ = _fetch_iss_with_meta()
    return records, warnings


def _fetch_starlink_with_meta() -> Tuple[List[SatelliteRecord], List[str], Optional[int], bool]:
    url = _build_url({"GROUP": "starlink", "FORMAT": "CSV"})
    records, warnings, _, retry_after, not_updated = _fetch_and_parse_with_meta(
        url, SatelliteCategory.STARLINK, "GROUP_starlink"
    )
    sample_limit = _effective_starlink_sample_size()
    if config.CATALOG_SELECTION_STRATEGY == "deterministic_nested":
        records = [r for r in records if r.skyfield_valid]
        records.sort(key=lambda r: r.norad_cat_id)
    if len(records) > sample_limit:
        records = records[:sample_limit]
        warnings.append(
            f"Starlink dataset trimmed to {sample_limit} representative records."
        )
    return records, warnings, retry_after, not_updated


def fetch_starlink() -> Tuple[List[SatelliteRecord], List[str]]:
    """
    Fetch the Starlink group and return a small representative sample.

    CelesTrak does not support a server-side limit for group queries,
    so we download the full group once and select a local sample.
    """
    records, warnings, _, _ = _fetch_starlink_with_meta()
    return records, warnings


def _fetch_debris_with_meta() -> Tuple[List[SatelliteRecord], List[str], Optional[int], bool]:
    groups = tuple(getattr(config, "CELESTRAK_DEBRIS_GROUPS", ("cosmos-2251-debris",)))
    if len(groups) == 1 and groups[0] == "cosmos-2251-debris" and config.DEBRIS_SAMPLE_SIZE == 0 and config.CATALOG_SELECTION_STRATEGY != "deterministic_nested":
        group_url = _build_url({"GROUP": "cosmos-2251-debris", "FORMAT": "CSV"})
        records, warnings, allow_fallback, retry_after, not_updated = _fetch_and_parse_with_meta(
            group_url, SatelliteCategory.DEBRIS, "GROUP_cosmos-2251-debris"
        )
        if records or not allow_fallback:
            return records, warnings, retry_after, not_updated

        name_url = _build_url({"NAME": "COSMOS 2251 DEB", "FORMAT": "CSV"})
        fallback_records, fallback_warnings, _, fallback_retry, fb_not_updated = _fetch_and_parse_with_meta(
            name_url, SatelliteCategory.DEBRIS, "NAME_COSMOS_2251_DEB"
        )
        return fallback_records, warnings + fallback_warnings, fallback_retry, fb_not_updated

    combined: List[SatelliteRecord] = []
    all_warnings: List[str] = []
    max_retry: Optional[int] = None
    any_not_updated = False
    for grp in groups:
        group_url = _build_url({"GROUP": grp, "FORMAT": "CSV"})
        recs, warns, allow_fallback, retry_after, not_updated = _fetch_and_parse_with_meta(
            group_url, SatelliteCategory.DEBRIS, f"GROUP_{grp}"
        )
        all_warnings.extend(warns)
        if not recs and allow_fallback and grp == "cosmos-2251-debris":
            name_url = _build_url({"NAME": "COSMOS 2251 DEB", "FORMAT": "CSV"})
            fb_recs, fb_warns, _, fb_retry, fb_not_upd = _fetch_and_parse_with_meta(
                name_url, SatelliteCategory.DEBRIS, "NAME_COSMOS_2251_DEB"
            )
            recs = fb_recs
            all_warnings.extend(fb_warns)
            retry_after = fb_retry if fb_retry is not None else retry_after
            not_updated = not_updated or fb_not_upd
        if retry_after is not None:
            max_retry = max(max_retry or 0, retry_after)
        any_not_updated = any_not_updated or not_updated
        combined.extend(recs)

    deduped, dup_warns = _deduplicate_records_deterministic(combined, "debris_groups")
    all_warnings.extend(dup_warns)
    if config.CATALOG_SELECTION_STRATEGY == "deterministic_nested":
        deduped = [r for r in deduped if r.skyfield_valid]
        deduped.sort(key=lambda r: r.norad_cat_id)
    debris_cap = int(getattr(config, "DEBRIS_SAMPLE_SIZE", 0))
    if debris_cap > 0 and len(deduped) > debris_cap:
        deduped = deduped[:debris_cap]
        all_warnings.append(f"Debris dataset trimmed to {debris_cap} deterministic records.")
    return deduped, all_warnings, (max_retry if not deduped else None), (any_not_updated and not deduped)


def fetch_debris() -> Tuple[List[SatelliteRecord], List[str]]:
    """
    Fetch Cosmos 2251 debris fragments from CelesTrak.

    Tries the official ``GROUP=cosmos-2251-debris`` query first, and falls
    back to ``NAME=COSMOS 2251 DEB`` if the group query returns no records.
    Each fragment is a real catalogued object — we never invent NORAD IDs.
    """
    records, warnings, _, _ = _fetch_debris_with_meta()
    return records, warnings


# ---------------------------------------------------------------------------
# Cache-aware public functions
# ---------------------------------------------------------------------------

def _execute_fetch_and_persist(
    category: SatelliteCategory,
    fetcher,
    entry: _CacheEntry,
) -> Tuple[List[SatelliteRecord], List[str]]:
    # Perform network I/O outside entry.lock so concurrent readers/UI endpoints never block
    warnings: List[str] = []
    result = fetcher()
    if len(result) == 4:
        records, fetch_warnings, retry_after, not_updated = result
    elif len(result) == 3:
        records, fetch_warnings, retry_after = result
        not_updated = False
    else:
        records, fetch_warnings = result
        retry_after = None
        not_updated = False
    warnings.extend(fetch_warnings)

    with entry.lock:
        if records:
            entry.records = list(records)
            entry.last_retrieved_at = datetime.now(timezone.utc)
            entry.freshness = DataFreshness.FRESH
            entry.data_origin = DataSourceStatus.LIVE
            entry.last_failed_at = None
            entry.cooldown_seconds = CELESTRAK_FAILURE_COOLDOWN_SECONDS
            entry.last_error_warnings = []
            entry.last_success_warnings = list(fetch_warnings)
            entry.generation += 1
            db_warn = _save_category_success_to_db(category, entry)
            if db_warn:
                warnings.append(db_warn)
        elif entry.records:
            stale_records = [
                rec.model_copy(update={"freshness": DataFreshness.STALE})
                for rec in entry.records
            ]
            entry.records = stale_records
            entry.freshness = DataFreshness.STALE
            if entry.data_origin != DataSourceStatus.DEMONSTRATION:
                entry.data_origin = DataSourceStatus.STALE
            entry.generation += 1
            if not not_updated:
                warnings.append(
                    f"Could not refresh '{category.value}' data. "
                    f"Returning stale cached data from {entry.last_retrieved_at}."
                )
            entry.last_failed_at = datetime.now(timezone.utc)
            entry.cooldown_seconds = max(
                CELESTRAK_FAILURE_COOLDOWN_SECONDS,
                retry_after or 0,
            )
            entry.last_error_warnings = list(warnings)
            db_warn = _save_category_failure_to_db(category, entry)
            if db_warn:
                warnings.append(db_warn)
        else:
            entry.data_origin = DataSourceStatus.UNAVAILABLE
            entry.last_failed_at = datetime.now(timezone.utc)
            entry.cooldown_seconds = max(
                CELESTRAK_FAILURE_COOLDOWN_SECONDS,
                retry_after or 0,
            )
            entry.last_error_warnings = list(warnings)
            db_warn = _save_category_failure_to_db(category, entry)
            if db_warn:
                warnings.append(db_warn)

        return list(entry.records), warnings


def _trigger_background_refresh(category: SatelliteCategory, fetcher) -> None:
    entry = _cache[category]
    if _shutdown_event.is_set() or _is_offline_mode():
        return
    with entry.lock:
        if entry.refresh_in_progress:
            return
        entry.refresh_in_progress = True

    def _worker() -> None:
        try:
            if _shutdown_event.is_set() or _is_offline_mode():
                return
            with entry.lock:
                if not entry.is_expired or entry.in_failure_cooldown:
                    return
            _execute_fetch_and_persist(category, fetcher, entry)
        finally:
            with entry.lock:
                entry.refresh_in_progress = False

    thread = threading.Thread(
        target=_worker,
        name=f"kessler-refresh-{category.value}",
        daemon=True,
    )
    _refresh_threads[category] = thread
    thread.start()


def shutdown_background_tasks(timeout_seconds: float = 5.0) -> None:
    _shutdown_event.set()
    for cat, thread in list(_refresh_threads.items()):
        if thread.is_alive():
            thread.join(timeout=timeout_seconds)
        _refresh_threads.pop(cat, None)


def _refresh_category(
    category: SatelliteCategory,
    fetcher,
    force: bool = False,
) -> Tuple[List[SatelliteRecord], List[str]]:
    """
    Return cached records if still fresh, or fetch new data.

    Parameters
    ----------
    category : SatelliteCategory
    fetcher  : callable returning (records, warnings) or (records, warnings, retry_after)
    force    : if True, bypass the cache — but still respect the 2-hour floor.
    """
    _ensure_persisted_loaded()
    entry = _cache[category]
    with entry.lock:
        if _is_offline_mode():
            if entry.records:
                origin_label = (
                    "demonstration"
                    if entry.data_origin == DataSourceStatus.DEMONSTRATION
                    else "offline cached"
                )
                return list(entry.records), [
                    f"Offline mode active: serving {origin_label} '{category.value}' data without external requests."
                ] + list(entry.last_success_warnings)
            return [], [
                f"Offline mode active and no persisted '{category.value}' records are available."
            ]

        if force and entry.last_retrieved_at is not None:
            if entry.age_seconds < CACHE_DURATION_SECONDS:
                return list(entry.records), [
                    f"Manual refresh blocked: minimum {CACHE_DURATION_SECONDS}s interval "
                    f"not elapsed ({int(entry.age_seconds)}s since last fetch). "
                    f"Returning cached data."
                ] + list(entry.last_success_warnings)

        if not force and not entry.is_expired and entry.records:
            return list(entry.records), list(entry.last_success_warnings)

        if entry.in_failure_cooldown:
            cooldown_warnings = list(entry.last_error_warnings)
            cooldown_warnings.append(
                f"Skipping immediate CelesTrak retry for '{category.value}' "
                f"(failure cooldown active for {entry.cooldown_seconds}s)."
            )
            return list(entry.records), cooldown_warnings

        if not force and entry.records:
            stale_records = [
                rec.model_copy(update={"freshness": DataFreshness.STALE})
                for rec in entry.records
            ]
            entry.records = stale_records
            entry.freshness = DataFreshness.STALE
            if entry.data_origin != DataSourceStatus.DEMONSTRATION:
                entry.data_origin = DataSourceStatus.STALE
            entry.generation += 1
            _trigger_background_refresh(category, fetcher)
            return list(entry.records), [
                f"Returning stale cached '{category.value}' data from {entry.last_retrieved_at} while refreshing in background."
            ] + list(entry.last_success_warnings)

    return _execute_fetch_and_persist(category, fetcher, entry)


def get_iss(force: bool = False) -> Tuple[List[SatelliteRecord], List[str]]:
    """Return ISS records (from cache or freshly fetched)."""
    return _refresh_category(SatelliteCategory.ISS, _fetch_iss_with_meta, force)


def get_starlink(force: bool = False) -> Tuple[List[SatelliteRecord], List[str]]:
    """Return Starlink sample records."""
    return _refresh_category(SatelliteCategory.STARLINK, _fetch_starlink_with_meta, force)


def get_debris(force: bool = False) -> Tuple[List[SatelliteRecord], List[str]]:
    """Return Cosmos 2251 debris records."""
    return _refresh_category(SatelliteCategory.DEBRIS, _fetch_debris_with_meta, force)


def _catalog_selection_token_suffix() -> Tuple[Any, ...]:
    return (
        config.CATALOG_SELECTION_STRATEGY,
        int(config.CATALOG_MAX_OBJECTS),
        int(_effective_starlink_sample_size()),
        int(config.DEBRIS_SAMPLE_SIZE),
    )


def select_deterministic_catalog(
    records_by_cat: Dict[SatelliteCategory, List[SatelliteRecord]],
) -> Tuple[Dict[SatelliteCategory, List[SatelliteRecord]], List[str]]:
    """
    Apply deterministic, nested, priority-preserving catalog selection.

    Guarantees that for a fixed valid master pool sorted by norad_cat_id:
      selected(1000) is a subset of selected(1500), which is a subset of selected(2000).
    """
    max_objects = int(config.CATALOG_MAX_OBJECTS)
    strategy = config.CATALOG_SELECTION_STRATEGY
    if strategy != "deterministic_nested" and max_objects <= 0:
        return records_by_cat, []

    warnings: List[str] = []
    seen_ids: set[int] = set()
    invalid_count = 0
    dup_count = 0
    pools: Dict[SatelliteCategory, List[SatelliteRecord]] = {
        cat: [] for cat in (SatelliteCategory.ISS, SatelliteCategory.STARLINK, SatelliteCategory.DEBRIS)
    }

    for cat in (SatelliteCategory.ISS, SatelliteCategory.STARLINK, SatelliteCategory.DEBRIS):
        for rec in records_by_cat.get(cat, []):
            if not rec.skyfield_valid:
                invalid_count += 1
                continue
            if rec.norad_cat_id in seen_ids:
                dup_count += 1
                continue
            seen_ids.add(rec.norad_cat_id)
            pools[cat].append(rec)
        pools[cat].sort(key=lambda r: r.norad_cat_id)

    if invalid_count > 0:
        warnings.append(f"Excluded {invalid_count} records failing orbital validity/Skyfield OMM checks.")
    if dup_count > 0:
        warnings.append(f"Resolved {dup_count} cross-category duplicate NORAD_CAT_IDs by priority (iss > starlink > debris).")

    sl_cap = _effective_starlink_sample_size()
    deb_cap = int(config.DEBRIS_SAMPLE_SIZE)
    iss_sel = pools[SatelliteCategory.ISS]
    sl_pool = pools[SatelliteCategory.STARLINK][:sl_cap]
    deb_pool = pools[SatelliteCategory.DEBRIS][:deb_cap] if deb_cap > 0 else pools[SatelliteCategory.DEBRIS]

    if max_objects > 0:
        iss_sel = iss_sel[:max_objects]
        remaining = max(0, max_objects - len(iss_sel))
        # Nested allocation: Starlink up to min(sl_cap, remaining), Debris takes remaining,
        # redistributing any unused Starlink quota to Debris (and vice versa if Debris is short).
        sl_take = min(len(sl_pool), remaining)
        deb_take = min(len(deb_pool), remaining - sl_take)
        leftover = remaining - sl_take - deb_take
        if leftover > 0 and sl_take < len(sl_pool):
            extra_sl = min(leftover, len(sl_pool) - sl_take)
            sl_take += extra_sl
            leftover -= extra_sl
        if leftover > 0 and deb_take < len(deb_pool):
            extra_deb = min(leftover, len(deb_pool) - deb_take)
            deb_take += extra_deb
        sl_sel = sl_pool[:sl_take]
        deb_sel = deb_pool[:deb_take]
        actual_total = len(iss_sel) + len(sl_sel) + len(deb_sel)
        if actual_total < max_objects:
            warnings.append(
                f"Requested catalog size {max_objects}, but only {actual_total} valid unique objects were available."
            )
    else:
        sl_sel = sl_pool
        deb_sel = deb_pool

    return {
        SatelliteCategory.ISS: iss_sel,
        SatelliteCategory.STARLINK: sl_sel,
        SatelliteCategory.DEBRIS: deb_sel,
    }, warnings


def cached_selection():
    """Read just the current base selection without triggering provider requests."""
    _ensure_persisted_loaded()
    pools = {}
    for cat, entry in _cache.items():
        with entry.lock:
            pools[cat] = list(entry.records)
    selected, _ = select_deterministic_catalog(pools)
    return [rec for group in selected.values() for rec in group]


def get_all_satellites(
    category: Optional[str] = None,
    limit: Optional[int] = None,
    force: bool = False,
) -> Tuple[List[SatelliteRecord], List[str], DataFreshness]:
    """
    Return satellite records across all (or one) category, with optional limit.

    Returns (records, warnings, overall_freshness).
    """
    all_records: List[SatelliteRecord] = []
    all_warnings: List[str] = []

    from app.services import import_service
    imports = import_service.records()
    if category and category.lower() == "payload":
        all_records = [r for r in imports if r.category == SatelliteCategory.PAYLOAD]
    elif category:
        cat_lower = category.lower()
        fetchers = {
            "iss": get_iss,
            "starlink": get_starlink,
            "debris": get_debris,
        }
        if cat_lower not in fetchers:
            all_warnings.append(
                f"Unknown category '{category}'. Valid: iss, starlink, debris."
            )
            return [], all_warnings, DataFreshness.UNKNOWN
        recs, warns = fetchers[cat_lower](force=force)
        all_records.extend(recs)
        ids = {r.norad_cat_id for r in recs}
        all_records.extend(r for r in imports if r.category.value == cat_lower and r.norad_cat_id not in ids)
        all_warnings.extend(warns)
    else:
        raw_by_cat: Dict[SatelliteCategory, List[SatelliteRecord]] = {}
        for cat, getter in (
            (SatelliteCategory.ISS, get_iss),
            (SatelliteCategory.STARLINK, get_starlink),
            (SatelliteCategory.DEBRIS, get_debris),
        ):
            recs, warns = getter(force=force)
            raw_by_cat[cat] = recs
            all_warnings.extend(warns)
        selected_by_cat, sel_warns = select_deterministic_catalog(raw_by_cat)
        all_warnings.extend(sel_warns)
        import_service.overlay(selected_by_cat, imports)
        for group in selected_by_cat.values():
            all_records.extend(group)

    # Apply limit
    if limit is not None and limit > 0:
        all_records = all_records[:limit]

    # Determine overall freshness
    freshness_values = {r.freshness for r in all_records}
    if DataFreshness.STALE in freshness_values:
        overall = DataFreshness.STALE
    elif DataFreshness.FRESH in freshness_values:
        overall = DataFreshness.FRESH
    else:
        overall = DataFreshness.UNKNOWN

    return all_records, all_warnings, overall


def get_satellite_by_norad_id(norad_id: int) -> Optional[SatelliteRecord]:
    """
    Look up a single satellite by NORAD catalog ID across all cached data.

    Returns None if not found (caller should trigger a 404).
    """
    for cat in (SatelliteCategory.ISS, SatelliteCategory.STARLINK, SatelliteCategory.DEBRIS):
        entry = _cache[cat]
        with entry.lock:
            for rec in entry.records:
                if rec.norad_cat_id == norad_id:
                    return rec
    from app.services import import_service
    return next((r for r in import_service.records() if r.norad_cat_id == norad_id), None)


def find_satellite_by_norad_id_targeted(
    norad_id: int,
) -> Tuple[Optional[SatelliteRecord], List[str], bool]:
    getters = {
        SatelliteCategory.ISS: get_iss,
        SatelliteCategory.STARLINK: get_starlink,
        SatelliteCategory.DEBRIS: get_debris,
    }

    from app.services import import_service
    for rec in import_service.records():
        if rec.norad_cat_id == norad_id:
            return rec, [], True

    if norad_id == ISS_NORAD_ID:
        recs, warns = get_iss()
        for rec in recs:
            if rec.norad_cat_id == norad_id:
                return rec, warns, True
        return None, warns, bool(recs)

    for cat in (SatelliteCategory.ISS, SatelliteCategory.STARLINK, SatelliteCategory.DEBRIS):
        entry = _cache[cat]
        with entry.lock:
            cached_hit = any(r.norad_cat_id == norad_id for r in entry.records)
        if cached_hit:
            recs, warns = getters[cat]()
            for rec in recs:
                if rec.norad_cat_id == norad_id:
                    return rec, warns, True

    all_warnings: List[str] = []
    all_categories_populated = True
    for cat in (SatelliteCategory.ISS, SatelliteCategory.STARLINK, SatelliteCategory.DEBRIS):
        recs, warns = getters[cat]()
        if not recs:
            all_categories_populated = False
            all_warnings.extend(warns)
            continue
        for rec in recs:
            if rec.norad_cat_id == norad_id:
                return rec, warns, True

    return None, all_warnings, all_categories_populated


def get_summary() -> dict:
    """Return a summary dict of all cached data."""
    counts: Dict[SatelliteCategory, int] = {}
    timestamps: List[datetime] = []
    for cat in (SatelliteCategory.ISS, SatelliteCategory.STARLINK, SatelliteCategory.DEBRIS):
        entry = _cache[cat]
        with entry.lock:
            counts[cat] = len(entry.records)
            if entry.last_retrieved_at is not None:
                timestamps.append(entry.last_retrieved_at)

    last_retrieved = max(timestamps) if timestamps else None
    iss_count = counts[SatelliteCategory.ISS]
    starlink_count = counts[SatelliteCategory.STARLINK]
    debris_count = counts[SatelliteCategory.DEBRIS]

    from app.services import import_service
    imports = import_service.records()
    if imports:
        catalog = cached_selection()
        ids = {r.norad_cat_id for r in catalog}
        catalog.extend(r for r in imports if r.norad_cat_id not in ids)
        iss_count = sum(r.category == SatelliteCategory.ISS for r in catalog)
        starlink_count = sum(r.category == SatelliteCategory.STARLINK for r in catalog)
        debris_count = sum(r.category == SatelliteCategory.DEBRIS for r in catalog)
    payload_count = sum(r.category == SatelliteCategory.PAYLOAD for r in imports)
    return {
        "total_tracked": iss_count + starlink_count + debris_count + payload_count,
        "payload_count": payload_count,
        "iss_count": iss_count,
        "starlink_count": starlink_count,
        "debris_count": debris_count,
        "last_retrieved_at": last_retrieved,
    }


def get_last_retrieved_at() -> Optional[datetime]:
    """Return the most recent retrieval timestamp across all categories."""
    timestamps: List[datetime] = []
    for cat in (SatelliteCategory.ISS, SatelliteCategory.STARLINK, SatelliteCategory.DEBRIS):
        entry = _cache[cat]
        with entry.lock:
            if entry.last_retrieved_at is not None:
                timestamps.append(entry.last_retrieved_at)
    return max(timestamps) if timestamps else None


def get_shared_timescale():
    """Return the shared Skyfield builtin timescale."""
    return _get_timescale()


def _build_entry_token(entry: _CacheEntry) -> Tuple[Any, ...]:
    recs = entry.records
    edge = (
        (recs[0].norad_cat_id, recs[0].epoch, recs[-1].norad_cat_id, recs[-1].epoch)
        if recs
        else ()
    )
    return (
        entry.generation,
        len(recs),
        edge,
        entry.data_origin.value,
        entry.freshness.value,
        entry.last_retrieved_at,
        tuple(entry.last_error_warnings),
        tuple(entry.last_success_warnings),
    )


def capture_dataset_snapshot() -> Tuple[
    Dict[SatelliteCategory, List[SatelliteRecord]],
    Dict[SatelliteCategory, List[str]],
    Dict[SatelliteCategory, DataSourceStatus],
    bool,
]:
    recs, warns, origins, offline, _ = capture_dataset_snapshot_with_token()
    return recs, warns, origins, offline


def capture_dataset_snapshot_with_token() -> Tuple[
    Dict[SatelliteCategory, List[SatelliteRecord]],
    Dict[SatelliteCategory, List[str]],
    Dict[SatelliteCategory, DataSourceStatus],
    bool,
    Optional[Tuple[Any, ...]],
]:
    _ensure_persisted_loaded()
    getters = {
        SatelliteCategory.ISS: get_iss,
        SatelliteCategory.STARLINK: get_starlink,
        SatelliteCategory.DEBRIS: get_debris,
    }
    records_by_cat: Dict[SatelliteCategory, List[SatelliteRecord]] = {}
    warnings_by_cat: Dict[SatelliteCategory, List[str]] = {}
    origins_by_cat: Dict[SatelliteCategory, DataSourceStatus] = {}
    offline = _is_offline_mode()
    token_parts: List[Any] = [offline]
    token_valid = True

    for cat in (SatelliteCategory.ISS, SatelliteCategory.STARLINK, SatelliteCategory.DEBRIS):
        recs, warns = getters[cat]()
        entry = _cache[cat]
        with entry.lock:
            src_recs = entry.records if entry.records else recs
            records_changed = len(src_recs) != len(recs) or (bool(src_recs) and bool(recs) and src_recs[0] != recs[0])
            records_by_cat[cat] = [r.model_copy(deep=True) for r in src_recs]
            if entry.data_origin == DataSourceStatus.LIVE and entry.freshness == DataFreshness.FRESH:
                warnings_by_cat[cat] = list(entry.last_success_warnings)
            elif records_changed:
                warnings_by_cat[cat] = list(entry.last_error_warnings) + list(entry.last_success_warnings)
            else:
                warnings_by_cat[cat] = list(warns)
            origins_by_cat[cat] = entry.data_origin
            if not entry.records or (not offline and entry.is_expired):
                token_valid = False
            elif token_valid:
                token_parts.append(_build_entry_token(entry))

    selected_by_cat, sel_warns = select_deterministic_catalog(records_by_cat)
    if sel_warns:
        warnings_by_cat[SatelliteCategory.DEBRIS] = list(warnings_by_cat.get(SatelliteCategory.DEBRIS, [])) + sel_warns
    from app.services import import_service
    imports = import_service.records()
    import_service.overlay(selected_by_cat, imports)
    for rec in imports:
        origins_by_cat.setdefault(rec.category, DataSourceStatus.LIVE)
        warnings_by_cat.setdefault(rec.category, [])
        if rec.freshness == DataFreshness.STALE:
            origins_by_cat[rec.category] = DataSourceStatus.STALE
            warnings_by_cat[rec.category].append(f"Stale imported elements for NORAD {rec.norad_cat_id}.")
    token_parts.append(_catalog_selection_token_suffix())
    token_parts.append(import_service.signature(imports))

    return (
        selected_by_cat,
        warnings_by_cat,
        origins_by_cat,
        offline,
        tuple(token_parts) if token_valid else None,
    )


def get_dataset_cache_token() -> Optional[Tuple[Any, ...]]:
    _ensure_persisted_loaded()
    offline = _is_offline_mode()
    parts: List[Any] = [offline]
    for cat in (SatelliteCategory.ISS, SatelliteCategory.STARLINK, SatelliteCategory.DEBRIS):
        entry = _cache[cat]
        with entry.lock:
            if not entry.records or (not offline and entry.is_expired):
                return None
            parts.append(_build_entry_token(entry))
    from app.services import import_service
    parts.append(_catalog_selection_token_suffix())
    parts.append(import_service.signature(import_service.records()))
    return tuple(parts)


def get_data_source_status(category: Optional[str] = None) -> str:
    if category == "payload":
        from app.services import import_service
        group = [r for r in import_service.records() if r.category.value == category]
        if not group:
            return DataSourceStatus.UNAVAILABLE.value
        return "stale" if any(r.freshness == DataFreshness.STALE for r in group) else "live"
    if category:
        cat_map = {
            "iss": SatelliteCategory.ISS,
            "starlink": SatelliteCategory.STARLINK,
            "debris": SatelliteCategory.DEBRIS,
        }
        cat = cat_map.get(category.lower())
        if cat is None:
            return DataSourceStatus.UNAVAILABLE.value
        with _cache[cat].lock:
            return _cache[cat].data_origin.value

    origins = []
    for cat in (SatelliteCategory.ISS, SatelliteCategory.STARLINK, SatelliteCategory.DEBRIS):
        with _cache[cat].lock:
            if _cache[cat].records:
                origins.append(_cache[cat].data_origin)
    if not origins:
        return DataSourceStatus.UNAVAILABLE.value
    for priority in (
        DataSourceStatus.DEMONSTRATION,
        DataSourceStatus.STALE,
        DataSourceStatus.PERSISTED,
        DataSourceStatus.LIVE,
    ):
        if priority in origins:
            return priority.value
    return DataSourceStatus.UNAVAILABLE.value


def export_dataset(export_path: str | Path) -> Dict[str, Any]:
    _ensure_persisted_loaded()
    out_path = Path(export_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    categories_payload: Dict[str, Any] = {}
    total_records = 0
    for cat in (SatelliteCategory.ISS, SatelliteCategory.STARLINK, SatelliteCategory.DEBRIS):
        entry = _cache[cat]
        with entry.lock:
            serialized_recs = [rec.model_dump(mode="json") for rec in entry.records]
            total_records += len(serialized_recs)
            categories_payload[cat.value] = {
                "last_retrieved_at": entry.last_retrieved_at.astimezone(timezone.utc).isoformat()
                if entry.last_retrieved_at
                else None,
                "freshness": entry.freshness.value,
                "data_origin": entry.data_origin.value,
                "records": serialized_recs,
            }
    payload = {
        "schema_version": "1.0",
        "exported_at_utc": datetime.now(timezone.utc).isoformat(),
        "total_records": total_records,
        "categories": categories_payload,
    }
    out_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return {"path": str(out_path), "total_records": total_records}


def import_dataset(
    import_path: str | Path,
    mark_as_demonstration: bool = True,
) -> Tuple[int, List[str]]:
    in_path = Path(import_path)
    raw = json.loads(in_path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict) or "categories" not in raw:
        raise ValueError("Invalid dataset export format: missing 'categories'.")

    categories_data = raw["categories"]
    total_imported = 0
    warnings: List[str] = []

    for cat in (SatelliteCategory.ISS, SatelliteCategory.STARLINK, SatelliteCategory.DEBRIS):
        cat_block = categories_data.get(cat.value)
        if not cat_block:
            continue
        raw_records = cat_block.get("records", [])
        validated_records: List[SatelliteRecord] = []
        for idx, item in enumerate(raw_records, start=1):
            rec = SatelliteRecord.model_validate(item)
            if rec.category != cat:
                raise ValueError(f"Record {idx} category mismatch in '{cat.value}'.")
            sf_valid, sf_err = validate_skyfield_omm(rec.raw_omm)
            if not sf_valid:
                warnings.append(
                    f"Imported record NORAD {rec.norad_cat_id} failed Skyfield validation: {sf_err}"
                )
            rec = rec.model_copy(update={"skyfield_valid": sf_valid})
            validated_records.append(rec)

        entry = _cache[cat]
        with entry.lock:
            entry.records = validated_records
            entry.last_retrieved_at = _parse_iso_utc(cat_block.get("last_retrieved_at"))
            if entry.last_retrieved_at is None and validated_records:
                entry.last_retrieved_at = max(r.retrieved_at for r in validated_records)
            entry.freshness = (
                DataFreshness.STALE if entry.is_expired else DataFreshness.FRESH
            )
            entry.data_origin = (
                DataSourceStatus.DEMONSTRATION
                if mark_as_demonstration
                else DataSourceStatus.PERSISTED
            )
            entry.last_failed_at = None
            entry.cooldown_seconds = CELESTRAK_FAILURE_COOLDOWN_SECONDS
            entry.last_error_warnings = []
            entry.last_success_warnings = []
            entry.generation += 1
            db_warn = _save_category_success_to_db(cat, entry)
            if db_warn:
                warnings.append(db_warn)
        total_imported += len(validated_records)

    global _persisted_loaded
    _persisted_loaded = True
    return total_imported, warnings


def reset_cache(clear_persistent: bool = False) -> None:
    """Clear all cached data.  Useful for testing."""
    global _persisted_loaded
    _shutdown_event.clear()
    for cat in (SatelliteCategory.ISS, SatelliteCategory.STARLINK, SatelliteCategory.DEBRIS):
        entry = _cache[cat]
        with entry.lock:
            entry.records = []
            entry.last_retrieved_at = None
            entry.freshness = DataFreshness.UNKNOWN
            entry.data_origin = DataSourceStatus.UNAVAILABLE
            entry.last_failed_at = None
            entry.cooldown_seconds = CELESTRAK_FAILURE_COOLDOWN_SECONDS
            entry.last_error_warnings = []
            entry.last_success_warnings = []
            entry.refresh_in_progress = False
            entry.generation += 1
    if clear_persistent:
        with _db_lock:
            db_path = _get_db_path()
            if db_path.exists():
                db_path.unlink(missing_ok=True)
    _persisted_loaded = True
