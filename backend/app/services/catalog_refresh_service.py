"""Automatic CelesTrak catalog refresh service for Kessler Sentinel (Step 2).

Separates 2-hour CelesTrak polling from high-frequency collision scanning:
- Enforces >= SENTINEL_REFRESH_INTERVAL_SECONDS (7200s floor) between normal fetches.
- Validates incoming OMM/Skyfield records and compares per-NORAD orbital EPOCH.
- Never replaces a newer valid orbital record with an older record.
- Never deletes valid records missing from partial or failed downloads.
- Persists last-known-good catalog atomically via satellite_service SQLite WAL.
- Invalidates collision cache and triggers a consolidated rescan when records change.
"""

from __future__ import annotations

import hashlib
import logging
import math
import threading
from datetime import datetime, timedelta, timezone
from typing import Callable, Dict, Iterable, List, Optional, Sequence, Tuple

from app import config
from app.models.satellite import DataFreshness, DataSourceStatus, SatelliteCategory, SatelliteRecord
from app.models.sentinel import CatalogRefreshStatusResponse
from app.services import collision_service, orbit_service, satellite_service
from app.services.sentinel_store import sentinel_transaction

logger = logging.getLogger("kessler.sentinel.refresh")

_refresh_lock = threading.RLock()
_on_catalog_changed_callback: Optional[Callable[[str, int], None]] = None


def set_on_catalog_changed_callback(cb: Optional[Callable[[str, int], None]]) -> None:
    """Register callback invoked when orbital catalog records actually change."""
    global _on_catalog_changed_callback
    with _refresh_lock:
        _on_catalog_changed_callback = cb


def parse_orbital_epoch(epoch_str: Optional[str]) -> Optional[datetime]:
    """Parse an OMM EPOCH ISO string as UTC datetime, returning None if invalid."""
    if not epoch_str or not isinstance(epoch_str, str):
        return None
    raw = epoch_str.strip()
    if not raw:
        return None
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    return dt


def is_valid_orbital_record(rec: SatelliteRecord) -> bool:
    """Validate that a SatelliteRecord has sane, finite orbital elements and Skyfield validity."""
    if rec.norad_cat_id <= 0 or not rec.skyfield_valid or parse_orbital_epoch(rec.epoch) is None:
        return False
    numeric_fields = (
        rec.inclination,
        rec.eccentricity,
        rec.ra_of_asc_node,
        rec.arg_of_pericenter,
        rec.mean_anomaly,
        rec.mean_motion,
    )
    if any(v is None or not math.isfinite(float(v)) for v in numeric_fields):
        return False
    if rec.eccentricity is not None and (rec.eccentricity < 0.0 or rec.eccentricity >= 1.0):
        return False
    if rec.mean_motion is not None and rec.mean_motion <= 0.0:
        return False
    return True


def _record_fingerprint(rec: SatelliteRecord) -> Tuple[Any, ...]:
    return (
        rec.norad_cat_id,
        rec.epoch or "",
        round(float(rec.mean_motion or 0.0), 10),
        round(float(rec.eccentricity or 0.0), 10),
        round(float(rec.inclination or 0.0), 8),
        round(float(rec.ra_of_asc_node or 0.0), 8),
        round(float(rec.arg_of_pericenter or 0.0), 8),
        round(float(rec.mean_anomaly or 0.0), 8),
    )


def compute_catalog_version(records: Sequence[SatelliteRecord]) -> str:
    """Compute stable SHA-256 prefix over sorted orbital element fingerprints."""
    hasher = hashlib.sha256()
    for rec in sorted(records, key=lambda r: (r.norad_cat_id, r.category.value)):
        hasher.update(repr(_record_fingerprint(rec)).encode("utf-8"))
        hasher.update(b"\n")
    return hasher.hexdigest()[:16]


def merge_category_records_by_epoch(
    existing: Sequence[SatelliteRecord],
    incoming: Sequence[SatelliteRecord],
) -> Tuple[List[SatelliteRecord], int, int]:
    """Merge incoming records into existing valid records using per-NORAD epoch comparison.

    Rules:
    - Invalid incoming records are rejected.
    - Existing valid records missing from incoming are preserved.
    - Incoming record replaces existing only if existing has no epoch, incoming has a
      strictly newer epoch, or epochs are equal and orbital elements changed.
    Returns (merged_records, changed_count, rejected_count).
    """
    existing_by_id: Dict[int, SatelliteRecord] = {
        rec.norad_cat_id: rec for rec in existing if is_valid_orbital_record(rec)
    }
    merged: Dict[int, SatelliteRecord] = dict(existing_by_id)
    changed_count = 0
    rejected_count = 0

    for cand in incoming:
        if not is_valid_orbital_record(cand):
            rejected_count += 1
            continue
        cur = existing_by_id.get(cand.norad_cat_id)
        if cur is None:
            merged[cand.norad_cat_id] = cand
            changed_count += 1
            continue

        cur_ep = parse_orbital_epoch(cur.epoch)
        cand_ep = parse_orbital_epoch(cand.epoch)
        if cur_ep is not None and cand_ep is not None:
            if cand_ep < cur_ep:
                # Never replace a newer valid orbital record with an older one.
                continue
            if cand_ep > cur_ep or _record_fingerprint(cand) != _record_fingerprint(cur):
                merged[cand.norad_cat_id] = cand
                changed_count += 1
        elif cur_ep is not None and cand_ep is None:
            continue
        else:
            if _record_fingerprint(cand) != _record_fingerprint(cur):
                merged[cand.norad_cat_id] = cand
                changed_count += 1

    ordered = sorted(merged.values(), key=lambda r: r.norad_cat_id)
    return ordered, changed_count, rejected_count


def _latest_epoch_iso(records: Iterable[SatelliteRecord]) -> Optional[str]:
    latest: Optional[datetime] = None
    for rec in records:
        dt = parse_orbital_epoch(rec.epoch)
        if dt is not None and (latest is None or dt > latest):
            latest = dt
    return latest.isoformat() if latest is not None else None


def _all_cached_records() -> List[SatelliteRecord]:
    out: List[SatelliteRecord] = []
    for cat in (SatelliteCategory.ISS, SatelliteCategory.STARLINK, SatelliteCategory.DEBRIS):
        entry = satellite_service._cache[cat]
        with entry.lock:
            out.extend(entry.records)
    return out


def _active_category_cooldown_info() -> Tuple[Optional[datetime], Optional[str], int]:
    """Inspect unified satellite_service cache cooldowns across all categories."""
    now = datetime.now(timezone.utc)
    max_until: Optional[datetime] = None
    max_rem_s = 0
    latest_err: Optional[str] = None
    for cat in (SatelliteCategory.ISS, SatelliteCategory.STARLINK, SatelliteCategory.DEBRIS):
        entry = satellite_service._cache[cat]
        with entry.lock:
            if entry.in_failure_cooldown and entry.last_failed_at is not None:
                until = entry.last_failed_at + timedelta(seconds=int(entry.cooldown_seconds))
                rem = max(0, int((until - now).total_seconds()))
                if max_until is None or until > max_until:
                    max_until = until
                    max_rem_s = rem
                if entry.last_error_warnings and not latest_err:
                    latest_err = "; ".join(entry.last_error_warnings)[:500]
    return max_until, latest_err, max_rem_s


def sync_meta_from_loaded_cache(
    last_scan_at: Optional[datetime] = None,
    *,
    skip_db_load: bool = False,
) -> CatalogRefreshStatusResponse:
    """Ensure sentinel_catalog_meta reflects currently loaded satellite_service cache."""
    if not skip_db_load:
        satellite_service.load_persisted_cache()
    records = _all_cached_records()
    version = compute_catalog_version(records)
    latest_ep = _latest_epoch_iso(records)
    source_status = satellite_service.get_data_source_status()
    last_ret = satellite_service.get_last_retrieved_at()
    freshness = DataFreshness.FRESH.value if records else DataFreshness.UNKNOWN.value
    if last_ret is not None:
        age = (datetime.now(timezone.utc) - last_ret).total_seconds()
        if age >= config.CACHE_DURATION_SECONDS or any(r.freshness == DataFreshness.STALE for r in records):
            freshness = DataFreshness.STALE.value

    cooldown_until, cooldown_err, _ = _active_category_cooldown_info()
    degraded_flag = 1 if cooldown_until is not None else 0

    with sentinel_transaction() as conn:
        row = conn.execute("SELECT * FROM sentinel_catalog_meta WHERE id = 1").fetchone()
        existing_success = row["last_successful_refresh_at"] if row else None
        existing_next = row["next_eligible_refresh_at"] if row else None
        last_ret_iso = last_ret.astimezone(timezone.utc).isoformat() if last_ret else existing_success
        if cooldown_until is not None:
            existing_next = cooldown_until.isoformat()
        elif not existing_next and last_ret is not None:
            existing_next = (
                last_ret.astimezone(timezone.utc)
                + timedelta(seconds=config.SENTINEL_REFRESH_INTERVAL_SECONDS)
            ).isoformat()
        conn.execute(
            """
            UPDATE sentinel_catalog_meta
            SET catalog_version = ?,
                data_source = ?,
                data_freshness = ?,
                degraded = CASE WHEN ? = 1 THEN 1 ELSE degraded END,
                last_error = COALESCE(?, last_error),
                latest_orbital_epoch = COALESCE(?, latest_orbital_epoch),
                last_successful_refresh_at = COALESCE(last_successful_refresh_at, ?),
                next_eligible_refresh_at = COALESCE(?, next_eligible_refresh_at),
                record_count = ?
            WHERE id = 1
            """,
            (
                version,
                source_status,
                freshness,
                degraded_flag,
                cooldown_err,
                latest_ep,
                last_ret_iso,
                existing_next,
                len(records),
            ),
        )
    return get_refresh_status(last_successful_scan_at=last_scan_at)


def get_refresh_status(last_successful_scan_at: Optional[datetime] = None) -> CatalogRefreshStatusResponse:
    with sentinel_transaction() as conn:
        row = conn.execute("SELECT * FROM sentinel_catalog_meta WHERE id = 1").fetchone()

    def _parse_dt(val: Optional[str]) -> Optional[datetime]:
        return parse_orbital_epoch(val)

    return CatalogRefreshStatusResponse(
        catalog_version=row["catalog_version"] or "",
        data_source=row["data_source"] or "unavailable",
        refresh_status=row["refresh_status"] or "idle",
        data_freshness=row["data_freshness"] or "unknown",
        degraded=bool(row["degraded"]),
        last_refresh_attempt_at=_parse_dt(row["last_refresh_attempt_at"]),
        last_successful_refresh_at=_parse_dt(row["last_successful_refresh_at"]),
        next_eligible_refresh_at=_parse_dt(row["next_eligible_refresh_at"]),
        latest_orbital_epoch=_parse_dt(row["latest_orbital_epoch"]),
        last_successful_scan_at=last_successful_scan_at,
        consecutive_failures=int(row["consecutive_failures"] or 0),
        last_error=row["last_error"],
        last_changed_count=int(row["last_changed_count"] or 0),
        record_count=int(row["record_count"] or 0),
        refresh_interval_seconds=config.SENTINEL_REFRESH_INTERVAL_SECONDS,
    )


def apply_provider_records(
    records_by_cat: Dict[SatelliteCategory, List[SatelliteRecord]],
    *,
    data_source: str = "live",
    warnings: Optional[Sequence[str]] = None,
    now_utc: Optional[datetime] = None,
) -> Tuple[CatalogRefreshStatusResponse, int]:
    """Validate and atomically merge provider records using per-NORAD epoch comparison."""
    now = now_utc or datetime.now(timezone.utc)
    total_changed = 0
    total_rejected = 0

    with _refresh_lock:
        for cat in (SatelliteCategory.ISS, SatelliteCategory.STARLINK, SatelliteCategory.DEBRIS):
            incoming = records_by_cat.get(cat, [])
            entry = satellite_service._cache[cat]
            with entry.lock:
                merged, changed, rejected = merge_category_records_by_epoch(entry.records, incoming)
                total_changed += changed
                total_rejected += rejected
                if merged and incoming and rejected < len(incoming):
                    entry.records = merged
                    entry.last_retrieved_at = now
                    entry.freshness = DataFreshness.FRESH
                    entry.data_origin = (
                        DataSourceStatus.LIVE if data_source == "live" else DataSourceStatus.PERSISTED
                    )
                    entry.last_failed_at = None
                    entry.last_error_warnings = []
                    if changed > 0:
                        entry.generation += 1
                    satellite_service._save_category_success_to_db(cat, entry)

        all_recs = _all_cached_records()
        new_version = compute_catalog_version(all_recs)
        latest_ep = _latest_epoch_iso(all_recs)
        next_eligible = (now + timedelta(seconds=config.SENTINEL_REFRESH_INTERVAL_SECONDS)).isoformat()
        warn_note = "; ".join(warnings) if warnings else None
        status_str = "updated" if total_changed > 0 else "unchanged"
        if total_rejected > 0 and not warn_note:
            warn_note = f"Rejected {total_rejected} invalid incoming orbital record(s)."

        with sentinel_transaction() as conn:
            conn.execute(
                """
                UPDATE sentinel_catalog_meta
                SET catalog_version = ?,
                    data_source = ?,
                    refresh_status = ?,
                    data_freshness = ?,
                    degraded = 0,
                    last_refresh_attempt_at = ?,
                    last_successful_refresh_at = ?,
                    next_eligible_refresh_at = ?,
                    latest_orbital_epoch = COALESCE(?, latest_orbital_epoch),
                    consecutive_failures = 0,
                    last_error = ?,
                    last_changed_count = ?,
                    record_count = ?
                WHERE id = 1
                """,
                (
                    new_version,
                    data_source,
                    status_str,
                    DataFreshness.FRESH.value if all_recs else DataFreshness.UNKNOWN.value,
                    now.isoformat(),
                    now.isoformat(),
                    next_eligible,
                    latest_ep,
                    warn_note,
                    total_changed,
                    len(all_recs),
                ),
            )

        if total_changed > 0:
            collision_service.clear_collision_cache()
            orbit_service.clear_orbit_caches() if hasattr(orbit_service, "clear_orbit_caches") else None
            cb = _on_catalog_changed_callback
            if cb is not None:
                try:
                    cb(new_version, total_changed)
                except Exception as exc:
                    logger.warning("Catalog-changed callback failed: %s", exc)

    return get_refresh_status(), total_changed


def _record_refresh_failure(
    error_message: str,
    *,
    retry_after_seconds: Optional[float] = None,
    now_utc: Optional[datetime] = None,
) -> CatalogRefreshStatusResponse:
    now = now_utc or datetime.now(timezone.utc)
    all_recs = _all_cached_records()
    with sentinel_transaction() as conn:
        row = conn.execute("SELECT * FROM sentinel_catalog_meta WHERE id = 1").fetchone()
        failures = int(row["consecutive_failures"] or 0) + 1
        backoff = retry_after_seconds
        if backoff is None:
            exp = min(failures - 1, config.SENTINEL_REFRESH_MAX_RETRIES)
            backoff = min(config.SENTINEL_REFRESH_RETRY_BASE_SECONDS * (2**exp), 3600.0)
        next_eligible = (now + timedelta(seconds=max(1.0, float(backoff)))).isoformat()
        freshness = DataFreshness.STALE.value if all_recs else DataFreshness.UNKNOWN.value
        conn.execute(
            """
            UPDATE sentinel_catalog_meta
            SET refresh_status = 'failed',
                data_freshness = ?,
                degraded = 1,
                last_refresh_attempt_at = ?,
                next_eligible_refresh_at = ?,
                consecutive_failures = ?,
                last_error = ?,
                record_count = ?
            WHERE id = 1
            """,
            (
                freshness,
                now.isoformat(),
                next_eligible,
                failures,
                error_message[:500],
                len(all_recs),
            ),
        )
    return get_refresh_status()


def refresh_catalog_if_due(
    *,
    force: bool = False,
    fetcher: Optional[Callable[[], Tuple[Dict[SatelliteCategory, List[SatelliteRecord]], List[str]]]] = None,
    now_utc: Optional[datetime] = None,
) -> CatalogRefreshStatusResponse:
    """Check if a CelesTrak catalog refresh is due and execute safely."""
    now = now_utc or datetime.now(timezone.utc)
    with _refresh_lock:
        satellite_service._ensure_persisted_loaded()
        status = get_refresh_status()

        if config.KESSLER_OFFLINE_MODE and fetcher is None:
            return sync_meta_from_loaded_cache(skip_db_load=True)

        if fetcher is None:
            from app.services import import_service
            import_service.refresh_due()

        if not force and status.next_eligible_refresh_at is not None and now < status.next_eligible_refresh_at:
            return status

        if force and fetcher is None:
            if status.next_eligible_refresh_at is not None and now < status.next_eligible_refresh_at:
                rem_s = max(1.0, (status.next_eligible_refresh_at - now).total_seconds())
                return _record_refresh_failure(
                    f"Manual refresh blocked: provider cooldown / 2-hour policy floor ({int(rem_s)}s remaining).",
                    retry_after_seconds=rem_s,
                    now_utc=now,
                )
            if status.last_successful_refresh_at is not None:
                elapsed = (now - status.last_successful_refresh_at).total_seconds()
                if elapsed < config.SENTINEL_REFRESH_INTERVAL_SECONDS:
                    rem_s = max(1.0, config.SENTINEL_REFRESH_INTERVAL_SECONDS - elapsed)
                    return _record_refresh_failure(
                        f"Manual refresh deferred: CelesTrak 2-hour policy floor ({int(rem_s)}s remaining).",
                        retry_after_seconds=rem_s,
                        now_utc=now,
                    )

        try:
            if fetcher is not None:
                records_by_cat, warnings = fetcher()
            else:
                iss_recs, iss_w = satellite_service.get_iss(force=force)
                sl_recs, sl_w = satellite_service.get_starlink(force=force)
                deb_recs, deb_w = satellite_service.get_debris(force=force)
                records_by_cat = {
                    SatelliteCategory.ISS: iss_recs,
                    SatelliteCategory.STARLINK: sl_recs,
                    SatelliteCategory.DEBRIS: deb_recs,
                }
                warnings = [*iss_w, *sl_w, *deb_w]
                # Cache-aware getters may serve stale data while refreshing.
                # Do not stamp those records fresh or overwrite the background update.
                if any(not group for group in records_by_cat.values()) or any(
                    rec.freshness != DataFreshness.FRESH for group in records_by_cat.values() for rec in group
                ):
                    return _record_refresh_failure("Catalog incomplete or awaiting fresh provider data.", now_utc=now)
                _, _, cat_cooldown_rem = _active_category_cooldown_info()
                has_provider_err = any(
                    "429" in w or "403" in w or "cooldown active" in w.lower() or "could not refresh" in w.lower()
                    for w in warnings
                )
                if has_provider_err or cat_cooldown_rem > 0:
                    eff_retry = max(
                        float(config.CELESTRAK_FAILURE_COOLDOWN_SECONDS),
                        float(cat_cooldown_rem),
                    )
                    return _record_refresh_failure(
                        "; ".join(warnings),
                        retry_after_seconds=eff_retry,
                        now_utc=now,
                    )

            updated_status, _ = apply_provider_records(
                records_by_cat,
                data_source="live",
                warnings=warnings,
                now_utc=now,
            )
            return updated_status
        except Exception as exc:
            reason = f"Catalog refresh failed ({type(exc).__name__}). Last known data retained."
            logger.warning(reason)
            return _record_refresh_failure(reason, now_utc=now)
