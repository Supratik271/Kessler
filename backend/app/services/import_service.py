"""Bounded local overlay for CelesTrak GP objects and SATCAT classifications."""
from datetime import datetime, timedelta, timezone
import json
import math
import threading
import time

import httpx

from app import config
from app.models.satellite import DataFreshness, SatelliteCategory, SatelliteRecord
from app.services import satellite_service as satellites
from app.services.sentinel_store import sentinel_transaction

CAPACITY = 10
ACTIVE_STATUSES = {"+", "P", "B", "S", "X"}
SATCAT = "https://celestrak.org/satcat/records.php"
_provider_lock = threading.Lock()
_registry_lock = threading.RLock()


class ImportFailure(ValueError):
    def __init__(self, message, status=422):
        super().__init__(message)
        self.status = status


def _one(data, norad):
    if not isinstance(data, list) or len(data) != 1 or not isinstance(data[0], dict):
        raise ImportFailure("CelesTrak did not return a single object.")
    if str(data[0].get("NORAD_CAT_ID")) != str(norad):
        raise ImportFailure("Returned NORAD ID does not match the requested object.")
    return data[0]


def _cache(key, ttl, data=None, *, retrieved=None):
    now = time.time() if retrieved is None else retrieved
    with sentinel_transaction() as db:
        db.execute("DELETE FROM sentinel_import_cache WHERE expires<=?", (now,))
        db.execute("INSERT OR REPLACE INTO sentinel_import_cache VALUES(?,?,?,?)",
                   (key, now+ttl, now, json.dumps(data) if data else None))


def _read(norad, source):
    key = f"{source}:{norad}"
    with sentinel_transaction() as db:
        rows = db.execute("SELECT * FROM sentinel_import_cache WHERE resource IN (?, '*') AND expires>?",
                          (key, time.time())).fetchall()
    for row in rows:
        if row["data"]:
            return json.loads(row["data"]), datetime.fromtimestamp(row["retrieved"], timezone.utc)
    if rows:
        raise ImportFailure("Provider cooldown active. Retry after " +
                            datetime.fromtimestamp(max(r["expires"] for r in rows), timezone.utc).strftime("%H:%M UTC"), 429)
    if config.KESSLER_OFFLINE_MODE:
        raise ImportFailure("Live import unavailable in offline mode.", 503)
    if any(entry.in_failure_cooldown for entry in satellites._cache.values()):
        raise ImportFailure("CelesTrak catalog cooldown active.", 429)
    url = SATCAT if source == "satcat" else config.CELESTRAK_BASE_URL
    try:
        response = satellites._provider_get(url, "application/json", {"CATNR": norad, "FORMAT": "JSON"})
        data = _one(response.json(), norad)
    except httpx.HTTPStatusError as exc:
        code = exc.response.status_code
        delay = max(900, config.CELESTRAK_FAILURE_COOLDOWN_SECONDS, satellites._parse_retry_after(exc.response) or 0)
        _cache("*" if code in (403, 429) or code >= 500 else key, delay)
        raise ImportFailure(f"CelesTrak HTTP {code}. Retry after cooldown.", 429 if code == 429 else 503) from None
    except httpx.RequestError:
        _cache("*", max(900, config.CELESTRAK_FAILURE_COOLDOWN_SECONDS))
        raise ImportFailure("CelesTrak timed out or is unavailable.", 503) from None
    except ValueError:
        _cache(key, config.CACHE_DURATION_SECONDS)
        raise ImportFailure("Missing, malformed or mismatched CelesTrak data.") from None
    retrieved = datetime.now(timezone.utc)
    _cache(key, 86400 if source == "satcat" else config.CACHE_DURATION_SECONDS,
           data, retrieved=retrieved.timestamp())
    return data, retrieved


def validate(norad, gp, metadata, retrieved):
    from app.services.orbit_service import get_or_build_earth_satellite

    try:
        for item in (gp, metadata):
            _one([item], norad)
        if (not gp["OBJECT_NAME"].strip() or not gp["OBJECT_ID"] or gp["OBJECT_ID"] != metadata["OBJECT_ID"]
                or metadata.get("DECAY_DATE") or metadata["ORBIT_CENTER"] != "EA" or metadata["ORBIT_TYPE"] != "ORB"):
            raise ImportFailure("Identity mismatch or object no longer in Earth orbit.")
        kind = {"PAY": "payload", "R/B": "rocket body", "DEB": "debris"}[metadata["OBJECT_TYPE"]]
        category = SatelliteCategory.DEBRIS
        if kind == "payload":
            category = SatelliteCategory.STARLINK if gp["OBJECT_NAME"].startswith("STARLINK-") else SatelliteCategory.PAYLOAD
        epoch = satellites._parse_iso_utc(gp["EPOCH"])
        now = datetime.now(timezone.utc)
        if not epoch or not -timedelta(days=1) <= now-epoch <= timedelta(days=config.ORBIT_EPOCH_AGE_WARNING_DAYS):
            raise ImportFailure("Orbital epoch is stale or invalid.")
        fields = ("INCLINATION", "ECCENTRICITY", "RA_OF_ASC_NODE", "ARG_OF_PERICENTER",
                  "MEAN_ANOMALY", "MEAN_MOTION", "BSTAR", "MEAN_MOTION_DOT", "MEAN_MOTION_DDOT")
        values = {k.lower(): float(gp[k]) for k in fields if not isinstance(gp[k], bool)}
        if (len(values) != len(fields) or not all(map(math.isfinite, values.values()))
                or not 0 <= values["inclination"] <= 180 or not 0 <= values["eccentricity"] < 1
                or not 0 < values["mean_motion"] < 20
                or any(not 0 <= values[k] < 360 for k in ("ra_of_asc_node", "arg_of_pericenter", "mean_anomaly"))):
            raise ImportFailure("Invalid orbital elements.")
        rec = SatelliteRecord(norad_cat_id=norad, object_name=gp["OBJECT_NAME"], object_id=gp["OBJECT_ID"],
                              category=category, object_type=kind, operational_status=metadata["OPS_STATUS_CODE"],
                              epoch=gp["EPOCH"], retrieved_at=retrieved, source_provider="celestrak",
                              source_category=f"CATNR={norad}", imported=True, skyfield_valid=True,
                              raw_omm={k: str(v) for k, v in gp.items()}, **values)
        sat, _ = get_or_build_earth_satellite(rec)
        if sat is None:
            raise ImportFailure("Incompatible GP elements.")
        jd = now.timestamp()/86400 + 2440587.5
        error, pos, vel = sat.model.sgp4(math.floor(jd), jd % 1)
        if error or not all(map(math.isfinite, (*pos, *vel))) or math.hypot(*pos) < 6371:
            raise ImportFailure("Invalid SGP4 propagation.")
        return rec
    except ImportFailure:
        raise
    except (KeyError, TypeError, ValueError, OverflowError, AttributeError):
        raise ImportFailure("Incomplete or invalid GP or SATCAT record.") from None


def fetch(norad):
    if type(norad) is not int or not 1 <= norad <= 999999999:
        raise ImportFailure("Enter a positive NORAD ID of up to nine digits.")
    with _provider_lock:
        meta, _ = _read(norad, "satcat")
        gp, retrieved = _read(norad, "gp")
    return validate(norad, gp, meta, retrieved)


def records():
    with sentinel_transaction() as db:
        result = [SatelliteRecord.model_validate_json(row[0]) for row in
                  db.execute("SELECT record FROM sentinel_imports ORDER BY norad")]
    now = datetime.now(timezone.utc)
    for rec in result:
        if ((now-rec.retrieved_at).total_seconds() >= config.CACHE_DURATION_SECONDS
                or now-satellites._parse_iso_utc(rec.epoch) > timedelta(days=config.ORBIT_EPOCH_AGE_WARNING_DAYS)):
            rec.freshness = DataFreshness.STALE
    return result


def eligible(rec):
    return (rec.category != SatelliteCategory.DEBRIS and
            (not rec.imported or (rec.operational_status in ACTIVE_STATUSES
                                  and rec.freshness == DataFreshness.FRESH)))


def signature(items):
    return tuple((r.norad_cat_id, r.epoch, r.retrieved_at, r.freshness, r.operational_status) for r in items)


def overlay(base, items):
    seen = {r.norad_cat_id for group in base.values() for r in group}
    # A later global refresh may add a pinned ID. Keep it removable, without a duplicate.
    pinned = {r.norad_cat_id: r for r in items if r.norad_cat_id in seen}
    if pinned:
        for group in base.values():
            for i, rec in enumerate(group):
                pin = pinned.get(rec.norad_cat_id)
                if pin:
                    if satellites._parse_iso_utc(pin.epoch) >= (satellites._parse_iso_utc(rec.epoch) or datetime.min.replace(tzinfo=timezone.utc)):
                        group[i] = pin
                    else:
                        group[i] = rec.model_copy(update={"imported": True, "object_type": pin.object_type,
                                                         "operational_status": pin.operational_status})
    for rec in items:
        if rec.norad_cat_id not in seen:
            base.setdefault(rec.category, []).append(rec)
            seen.add(rec.norad_cat_id)
    return base


def _invalidate():
    from app.services import collision_service
    collision_service.clear_collision_cache()


def publish(items, *, refresh=False):
    """Commit a verified batch as one snapshot, never holding SQLite during HTTP."""
    with _registry_lock, sentinel_transaction() as db:
        db.execute("BEGIN IMMEDIATE")
        for item in items:
            if not item.imported or not item.skyfield_valid:
                raise ImportFailure("Only verified GP records can be published.")
            if refresh:
                db.execute("UPDATE sentinel_imports SET record=? WHERE norad=?",
                           (item.model_dump_json(), item.norad_cat_id))
            else:
                db.execute("INSERT OR IGNORE INTO sentinel_imports VALUES(?,?)",
                           (item.norad_cat_id, item.model_dump_json()))
        if db.execute("SELECT count(*) FROM sentinel_imports").fetchone()[0] > CAPACITY:
            raise ImportFailure("Import capacity reached. Remove an unmonitored import first.", 409)
    _invalidate()


def add(norad):
    if config.KESSLER_OFFLINE_MODE:
        raise ImportFailure("Live import unavailable in offline mode.", 503)
    with _registry_lock:
        current = records()
        if any(r.norad_cat_id == norad for r in current):
            raise ImportFailure("Already imported.", 409)
        if len(current) >= CAPACITY:
            raise ImportFailure("Import capacity reached (10 objects).", 409)
        if any(r.norad_cat_id == norad for r in satellites.cached_selection()):
            raise ImportFailure("Object already in local catalog.", 409)
        rec = fetch(norad)
        publish([rec])
        return rec


def remove(norad):
    from app.services.watchlist_service import _watchlist_lock
    with _watchlist_lock, _registry_lock, sentinel_transaction() as db:
        db.execute("BEGIN IMMEDIATE")
        if db.execute("SELECT 1 FROM sentinel_watchlist WHERE norad_cat_id=?", (norad,)).fetchone():
            raise ImportFailure("Remove the satellite from the watchlist first.", 409)
        if not db.execute("DELETE FROM sentinel_imports WHERE norad=?", (norad,)).rowcount:
            raise ImportFailure("Import not found.", 404)
    _invalidate()


def refresh_due():
    updates = []
    started = time.monotonic()
    for old in records():
        if time.monotonic() - started >= config.REQUEST_TIMEOUT_SECONDS:
            break
        if old.freshness == DataFreshness.STALE:
            try:
                new = fetch(old.norad_cat_id)
                if satellites._parse_iso_utc(new.epoch) >= satellites._parse_iso_utc(old.epoch):
                    updates.append(new)
            except ImportFailure as exc:
                if exc.status == 503:
                    break
    if updates:
        publish(updates, refresh=True)
