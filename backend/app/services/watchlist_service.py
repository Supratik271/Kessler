"""Persistent satellite watchlist service for Kessler Sentinel (Step 3)."""

from __future__ import annotations

import logging
import threading
from datetime import datetime, timezone
from typing import Callable, Dict, List, Optional, Tuple

from app import config
from app.models.satellite import DataFreshness, SatelliteRecord
from app.models.sentinel import WatchlistItemResponse, WatchlistResponse
from app.services import catalog_refresh_service, import_service, satellite_service
from app.services.sentinel_store import sentinel_transaction

logger = logging.getLogger("kessler.sentinel.watchlist")

_watchlist_lock = threading.RLock()
_on_watchlist_changed_callback: Optional[Callable[[], None]] = None


class WatchlistError(ValueError):
    def __init__(self, message: str, status_code: int = 400) -> None:
        super().__init__(message)
        self.status_code = status_code


def set_on_watchlist_changed_callback(cb: Optional[Callable[[], None]]) -> None:
    global _on_watchlist_changed_callback
    with _watchlist_lock:
        _on_watchlist_changed_callback = cb


def _notify_changed() -> None:
    cb = _on_watchlist_changed_callback
    if cb is not None:
        try:
            cb()
        except Exception as exc:
            logger.warning("Watchlist-changed callback failed: %s", exc)


def _catalog_lookup_map() -> Dict[int, SatelliteRecord]:
    records, _, _ = satellite_service.get_all_satellites()
    return {rec.norad_cat_id: rec for rec in records}


def _build_item(row, catalog_map: Dict[int, SatelliteRecord]) -> WatchlistItemResponse:
    norad_id = int(row["norad_cat_id"])
    rec = catalog_map.get(norad_id)
    if rec is None:
        return WatchlistItemResponse(
            norad_cat_id=norad_id,
            object_name=row["object_name"],
            category=row["category"],
            added_at=datetime.fromisoformat(row["added_at"]),
            in_catalog=False,
            orbital_epoch=None,
            data_freshness=DataFreshness.UNKNOWN.value,
            monitoring_status="missing_from_catalog",
            status_detail="Satellite is not present in the active orbital catalog.",
        )

    valid = catalog_refresh_service.is_valid_orbital_record(rec)
    if not valid:
        status = "invalid_orbital_record"
        detail = "Orbital elements failed SGP4/Skyfield validation."
    elif rec.imported and rec.operational_status not in import_service.ACTIVE_STATUSES:
        status = "inactive"
        detail = "SATCAT no longer identifies this as an active payload."
    elif rec.freshness in (DataFreshness.STALE, DataFreshness.UNKNOWN):
        status = "stale_orbital_data"
        detail = f"Orbital data is {rec.freshness.value}."
    else:
        status = "ready"
        detail = None

    return WatchlistItemResponse(
        norad_cat_id=norad_id,
        object_name=rec.object_name,
        category=rec.category.value,
        added_at=datetime.fromisoformat(row["added_at"]),
        in_catalog=True,
        orbital_epoch=rec.epoch,
        data_freshness=rec.freshness.value,
        monitoring_status=status,
        status_detail=detail,
    )


def get_watchlist() -> WatchlistResponse:
    with _watchlist_lock:
        catalog_map = _catalog_lookup_map()
        with sentinel_transaction() as conn:
            rows = conn.execute(
                "SELECT norad_cat_id, object_name, category, added_at FROM sentinel_watchlist ORDER BY added_at ASC"
            ).fetchall()
        items = [_build_item(row, catalog_map) for row in rows]
        return WatchlistResponse(
            items=items,
            count=len(items),
            max_satellites=config.SENTINEL_WATCHLIST_MAX_SATELLITES,
        )


def get_watchlist_snapshot() -> Tuple[int, ...]:
    """Return an immutable tuple of watchlisted NORAD IDs for safe scan execution."""
    with _watchlist_lock:
        with sentinel_transaction() as conn:
            rows = conn.execute(
                "SELECT norad_cat_id FROM sentinel_watchlist ORDER BY added_at ASC"
            ).fetchall()
        return tuple(int(r["norad_cat_id"]) for r in rows)


def add_to_watchlist(norad_cat_id: int) -> WatchlistResponse:
    if not isinstance(norad_cat_id, int) or norad_cat_id <= 0:
        raise WatchlistError("NORAD catalog ID must be a positive integer.", status_code=422)

    with _watchlist_lock:
        catalog_map = _catalog_lookup_map()
        rec = catalog_map.get(norad_cat_id)
        if rec is None:
            raise WatchlistError(
                f"NORAD ID {norad_cat_id} was not found in the active orbital catalog.",
                status_code=404,
            )

        if not import_service.eligible(rec):
            raise WatchlistError("Monitoring requires an active spacecraft with current data.", status_code=422)

        now_iso = datetime.now(timezone.utc).isoformat()
        with sentinel_transaction() as conn:
            existing = conn.execute(
                "SELECT norad_cat_id FROM sentinel_watchlist WHERE norad_cat_id = ?",
                (norad_cat_id,),
            ).fetchone()
            if existing is not None:
                raise WatchlistError(
                    f"NORAD ID {norad_cat_id} is already in the Sentinel watchlist.",
                    status_code=409,
                )

            cur_count = conn.execute("SELECT COUNT(*) FROM sentinel_watchlist").fetchone()[0]
            if cur_count >= config.SENTINEL_WATCHLIST_MAX_SATELLITES:
                raise WatchlistError(
                    f"Watchlist limit reached ({config.SENTINEL_WATCHLIST_MAX_SATELLITES} satellites max).",
                    status_code=409,
                )

            conn.execute(
                """
                INSERT INTO sentinel_watchlist (norad_cat_id, object_name, category, added_at)
                VALUES (?, ?, ?, ?)
                """,
                (norad_cat_id, rec.object_name, rec.category.value, now_iso),
            )

    _notify_changed()
    return get_watchlist()


def remove_from_watchlist(norad_cat_id: int) -> WatchlistResponse:
    if not isinstance(norad_cat_id, int) or norad_cat_id <= 0:
        raise WatchlistError("NORAD catalog ID must be a positive integer.", status_code=422)

    with _watchlist_lock:
        with sentinel_transaction() as conn:
            cur = conn.execute(
                "DELETE FROM sentinel_watchlist WHERE norad_cat_id = ?",
                (norad_cat_id,),
            )
            if cur.rowcount == 0:
                raise WatchlistError(
                    f"NORAD ID {norad_cat_id} is not in the Sentinel watchlist.",
                    status_code=404,
                )

    _notify_changed()
    return get_watchlist()
