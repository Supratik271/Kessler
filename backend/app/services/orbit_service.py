"""
Orbital position calculation and SGP4 trajectory propagation service (Step 2).

Uses Skyfield's ``EarthSatellite.from_omm()`` and SGP4 propagator with a shared
built-in timescale. Reuses the cached OMM records from ``satellite_service``
without contacting CelesTrak for individual position or trajectory requests.

Coordinate frames and units
---------------------------
* Cartesian positions: GCRS (Geocentric Celestial Reference System), km.
* Cartesian velocities: GCRS, km/s (speed = ``np.linalg.norm(v)`` in km/s).
* Geographic coordinates: WGS84 reference ellipsoid (degrees, altitude in km).
"""

import logging
import math
import threading
from collections import OrderedDict
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional, Sequence, Tuple

import numpy as np
from skyfield.api import EarthSatellite, wgs84

from app.config import (
    KESSLER_DEMO_REFERENCE_TIME,
    ORBIT_BATCH_MAX_OBJECT_TIME_SAMPLES,
    ORBIT_BATCH_OBJECT_CHUNK_SIZE,
    ORBIT_DEFAULT_DURATION_HOURS,
    ORBIT_DEFAULT_STEP_SECONDS,
    ORBIT_EPOCH_AGE_WARNING_DAYS,
    ORBIT_MAX_DURATION_HOURS,
    ORBIT_MAX_SAMPLES_PER_OBJECT,
    ORBIT_MAX_STEP_SECONDS,
    ORBIT_MIN_STEP_SECONDS,
)
from app.models.orbit import (
    BatchPropagationResult,
    CartesianPosition,
    CartesianVelocity,
    FailedTrajectorySample,
    GeographicPosition,
    OrbitalPosition,
    OrbitPredictionResponse,
    OrbitPositionsResponse,
    PropagationWarning,
    SingleOrbitPositionResponse,
    TrajectorySample,
)
from app.models.satellite import DataFreshness, SatelliteCategory, SatelliteRecord
from app.services import satellite_service

logger = logging.getLogger("kessler.orbit_service")


# ---------------------------------------------------------------------------
# Domain exceptions (mapped to HTTP status codes in orbit_router.py)
# ---------------------------------------------------------------------------

class InvalidParametersError(ValueError):
    """Raised when timestamps, durations, steps, or budgets are invalid."""


class SatelliteNotFoundError(LookupError):
    """Raised when a requested NORAD catalog ID is not in the dataset."""


class ProviderUnavailableError(RuntimeError):
    """Raised when required provider data is empty/unavailable (e.g. HTTP 503)."""


class PropagationFailedError(RuntimeError):
    """Raised when a known object fails SGP4 propagation or validation."""


# ---------------------------------------------------------------------------
# Derived EarthSatellite cache (invalidated when OMM record changes)
# ---------------------------------------------------------------------------

MAX_DERIVED_SATELLITE_CACHE_SIZE = 2048
MAX_BATCH_WARNINGS = 100

_satellite_cache: "OrderedDict[int, Tuple[Tuple[Optional[str], datetime, str], Optional[EarthSatellite], Optional[str]]]" = OrderedDict()
_satellite_cache_lock = threading.RLock()


def _record_cache_key(record: SatelliteRecord) -> Tuple[Optional[str], datetime, str]:
    """Build a key that changes whenever a record's OMM elements are refreshed."""
    omm_sig = repr(sorted(record.raw_omm.items())) if record.raw_omm else ""
    return (record.epoch, record.retrieved_at, omm_sig)


def get_or_build_earth_satellite(
    record: SatelliteRecord,
) -> Tuple[Optional[EarthSatellite], Optional[str]]:
    """
    Return a cached ``EarthSatellite`` for *record*, rebuilding if OMM changed.

    Returns ``(satellite, error_reason)``.
    """
    if not record.raw_omm:
        return None, "Missing raw OMM record."

    key = _record_cache_key(record)
    with _satellite_cache_lock:
        cached = _satellite_cache.get(record.norad_cat_id)
        if cached is not None and cached[0] == key:
            _satellite_cache.move_to_end(record.norad_cat_id)
            return cached[1], cached[2]

        ts = satellite_service.get_shared_timescale()
        try:
            sat = EarthSatellite.from_omm(ts, record.raw_omm)
            _satellite_cache[record.norad_cat_id] = (key, sat, None)
            _satellite_cache.move_to_end(record.norad_cat_id)
            while len(_satellite_cache) > MAX_DERIVED_SATELLITE_CACHE_SIZE:
                _satellite_cache.popitem(last=False)
            return sat, None
        except Exception as exc:
            reason = f"EarthSatellite.from_omm failed: {type(exc).__name__}: {exc}"
            _satellite_cache[record.norad_cat_id] = (key, None, reason)
            _satellite_cache.move_to_end(record.norad_cat_id)
            while len(_satellite_cache) > MAX_DERIVED_SATELLITE_CACHE_SIZE:
                _satellite_cache.popitem(last=False)
            return None, reason


def clear_satellite_cache() -> None:
    """Clear derived ``EarthSatellite`` objects (useful for testing)."""
    with _satellite_cache_lock:
        _satellite_cache.clear()


# ---------------------------------------------------------------------------
# Timestamp and epoch helpers
# ---------------------------------------------------------------------------

def _reference_time_mode(explicit_dt: Optional[datetime]) -> str:
    if explicit_dt is None and KESSLER_DEMO_REFERENCE_TIME is not None:
        return "fixed_demo"
    return "realtime"


def normalize_utc_timestamp(dt: Optional[datetime]) -> datetime:
    """
    Normalize a datetime to UTC, requiring timezone awareness when provided.

    Defaults to ``datetime.now(timezone.utc)`` when ``dt`` is ``None``.
    """
    if dt is None:
        if KESSLER_DEMO_REFERENCE_TIME is not None:
            return KESSLER_DEMO_REFERENCE_TIME
        return datetime.now(timezone.utc)
    if dt.tzinfo is None or dt.utcoffset() is None:
        raise InvalidParametersError(
            "Timestamp must be timezone-aware (e.g. include 'Z' or '+00:00')."
        )
    return dt.astimezone(timezone.utc)


def parse_orbital_epoch(epoch_str: Optional[str]) -> Optional[datetime]:
    """Parse an OMM ISO-8601 epoch string into a UTC-aware datetime."""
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


def format_orbital_epoch_utc(epoch_str: Optional[str]) -> Optional[str]:
    epoch_dt = parse_orbital_epoch(epoch_str)
    if epoch_dt is None:
        return None
    return epoch_dt.isoformat().replace("+00:00", "Z")


def compute_epoch_age_and_warning(
    record: SatelliteRecord,
    calc_time_utc: datetime,
    end_time_utc: Optional[datetime] = None,
) -> Tuple[Optional[float], Optional[str]]:
    """
    Compute signed ``(calc_time_utc - orbital_epoch)`` in seconds and emit a
    warning if ``|age|`` exceeds ``ORBIT_EPOCH_AGE_WARNING_DAYS``.
    """
    epoch_dt = parse_orbital_epoch(record.epoch)
    if epoch_dt is None:
        return None, (
            f"Orbital epoch missing or unparseable for {record.object_name} "
            f"(NORAD {record.norad_cat_id})."
        )

    age_seconds = (calc_time_utc - epoch_dt).total_seconds()
    max_abs_age = abs(age_seconds)
    if end_time_utc is not None:
        end_age_seconds = (end_time_utc - epoch_dt).total_seconds()
        max_abs_age = max(max_abs_age, abs(end_age_seconds))

    threshold_seconds = ORBIT_EPOCH_AGE_WARNING_DAYS * 86400.0
    if max_abs_age > threshold_seconds:
        age_days = max_abs_age / 86400.0
        return age_seconds, (
            f"Orbital elements for {record.object_name} (NORAD {record.norad_cat_id}) "
            f"are {age_days:.1f} days from calculation timestamp "
            f"(exceeds {ORBIT_EPOCH_AGE_WARNING_DAYS:.0f}-day warning threshold); "
            f"SGP4 prediction accuracy may be degraded."
        )
    return age_seconds, None


# ---------------------------------------------------------------------------
# Physical / numerical validation helpers
# ---------------------------------------------------------------------------

def _validate_cartesian(
    pos_km: np.ndarray,
    vel_km_s: np.ndarray,
) -> Tuple[bool, Optional[float], Optional[str]]:
    """Validate finite GCRS position/velocity and compute non-negative speed."""
    if pos_km.shape != (3,) or vel_km_s.shape != (3,):
        return False, None, "Unexpected vector shape from SGP4 propagation."
    if not np.isfinite(pos_km).all():
        return False, None, "Non-finite Cartesian position values."
    if not np.isfinite(vel_km_s).all():
        return False, None, "Non-finite Cartesian velocity values."

    speed_km_s = float(np.linalg.norm(vel_km_s))
    if not np.isfinite(speed_km_s) or speed_km_s < 0.0:
        return False, None, "Non-finite or negative speed magnitude."
    return True, speed_km_s, None


def _validate_geographic(
    lat_deg: float,
    lon_deg: float,
    alt_km: float,
) -> Tuple[bool, Optional[str]]:
    """Validate WGS84 geographic coordinates."""
    if not (np.isfinite(lat_deg) and -90.0 <= lat_deg <= 90.0):
        return False, f"Invalid latitude: {lat_deg}"
    if not (np.isfinite(lon_deg) and -180.0 <= lon_deg <= 180.0):
        return False, f"Invalid longitude: {lon_deg}"
    if not np.isfinite(alt_km):
        return False, f"Non-finite altitude: {alt_km}"
    return True, None


def _build_cartesian_and_geo(
    pos_km: np.ndarray,
    vel_km_s: np.ndarray,
    speed_km_s: float,
    lat_deg: float,
    lon_deg: float,
    alt_km: float,
) -> Tuple[CartesianPosition, CartesianVelocity, GeographicPosition]:
    """Convert validated NumPy floats into JSON-safe Pydantic models."""
    return (
        CartesianPosition(
            x_km=float(pos_km[0]),
            y_km=float(pos_km[1]),
            z_km=float(pos_km[2]),
        ),
        CartesianVelocity(
            vx_km_s=float(vel_km_s[0]),
            vy_km_s=float(vel_km_s[1]),
            vz_km_s=float(vel_km_s[2]),
            speed_km_s=float(speed_km_s),
        ),
        GeographicPosition(
            latitude_deg=float(lat_deg),
            longitude_deg=float(lon_deg),
            altitude_km=float(alt_km),
        ),
    )


# ---------------------------------------------------------------------------
# Trajectory timestamp generation
# ---------------------------------------------------------------------------

def generate_trajectory_timestamps(
    start_time: Optional[datetime] = None,
    duration_hours: float = ORBIT_DEFAULT_DURATION_HOURS,
    step_seconds: int = ORBIT_DEFAULT_STEP_SECONDS,
    max_duration_hours: Optional[float] = None,
    max_samples: Optional[int] = None,
) -> List[datetime]:
    """
    Generate chronological UTC timestamps from ``start_time`` to
    ``start_time + duration_hours``, always including both endpoints without
    duplicates.
    """
    start_utc = normalize_utc_timestamp(start_time)
    effective_max_hours = float(ORBIT_MAX_DURATION_HOURS if max_duration_hours is None else max_duration_hours)
    effective_max_samples = int(ORBIT_MAX_SAMPLES_PER_OBJECT if max_samples is None else max_samples)

    if not math.isfinite(duration_hours) or duration_hours <= 0 or duration_hours > effective_max_hours:
        raise InvalidParametersError(
            f"duration_hours must be finite, > 0, and <= {effective_max_hours}."
        )
    if step_seconds < ORBIT_MIN_STEP_SECONDS or step_seconds > ORBIT_MAX_STEP_SECONDS:
        raise InvalidParametersError(
            f"step_seconds must be between {ORBIT_MIN_STEP_SECONDS} and "
            f"{ORBIT_MAX_STEP_SECONDS}."
        )

    total_seconds = duration_hours * 3600.0
    try:
        end_utc = start_utc + timedelta(seconds=total_seconds)
    except OverflowError as exc:
        raise InvalidParametersError("Trajectory end timestamp overflows supported datetime range.") from exc

    if end_utc <= start_utc:
        raise InvalidParametersError(
            "duration_hours is too small to produce a distinct end timestamp."
        )

    num_regular_steps = int(total_seconds // step_seconds) + 1
    has_trailing_endpoint = (num_regular_steps - 1) * step_seconds < total_seconds
    expected_count = num_regular_steps + (1 if has_trailing_endpoint else 0)

    if expected_count > effective_max_samples:
        raise InvalidParametersError(
            f"Requested {expected_count} samples exceeds maximum allowed "
            f"({effective_max_samples} per object)."
        )

    try:
        timestamps = [
            start_utc + timedelta(seconds=k * step_seconds)
            for k in range(num_regular_steps)
        ]
    except OverflowError as exc:
        raise InvalidParametersError("Trajectory timestamp overflows supported datetime range.") from exc

    if timestamps[-1] < end_utc:
        timestamps.append(end_utc)

    return timestamps


# ---------------------------------------------------------------------------
# Single-timestamp position estimation
# ---------------------------------------------------------------------------

def _propagate_single_record(
    record: SatelliteRecord,
    calc_time_utc: datetime,
) -> Tuple[Optional[OrbitalPosition], Optional[str], Optional[str]]:
    """
    Propagate one ``SatelliteRecord`` to ``calc_time_utc``.

    Returns ``(orbital_position, failure_reason, age_warning)``.
    """
    sat, build_err = get_or_build_earth_satellite(record)
    if sat is None:
        return None, build_err or "Failed to construct EarthSatellite.", None

    ts = satellite_service.get_shared_timescale()
    t = ts.from_datetime(calc_time_utc)

    try:
        geocentric = sat.at(t)
    except Exception as exc:
        return None, f"SGP4 propagation raised {type(exc).__name__}: {exc}", None

    if geocentric.message:
        return None, f"SGP4 error: {geocentric.message}", None

    pos_km = np.asarray(geocentric.position.km, dtype=np.float64)
    vel_km_s = np.asarray(geocentric.velocity.km_per_s, dtype=np.float64)

    ok_cart, speed_km_s, cart_err = _validate_cartesian(pos_km, vel_km_s)
    if not ok_cart or speed_km_s is None:
        return None, cart_err, None

    try:
        subpoint = wgs84.subpoint(geocentric)
        lat_deg = float(subpoint.latitude.degrees)
        lon_deg = float(subpoint.longitude.degrees)
        alt_km = float(subpoint.elevation.km)
    except Exception as exc:
        return None, f"WGS84 conversion failed: {type(exc).__name__}: {exc}", None

    ok_geo, geo_err = _validate_geographic(lat_deg, lon_deg, alt_km)
    if not ok_geo:
        return None, geo_err, None

    age_seconds, age_warning = compute_epoch_age_and_warning(record, calc_time_utc)
    cart_pos, cart_vel, geo_pos = _build_cartesian_and_geo(
        pos_km, vel_km_s, speed_km_s, lat_deg, lon_deg, alt_km
    )

    orbital_pos = OrbitalPosition(
        object_name=record.object_name,
        norad_cat_id=record.norad_cat_id,
        category=record.category,
        source_category=record.source_category,
        calculation_timestamp_utc=calc_time_utc,
        orbital_epoch=format_orbital_epoch_utc(record.epoch),
        retrieved_at=record.retrieved_at,
        orbital_element_age_seconds=age_seconds,
        freshness=record.freshness,
        position=cart_pos,
        velocity=cart_vel,
        geographic=geo_pos,
    )
    return orbital_pos, None, age_warning


def _ensure_records_loaded(
    category: Optional[str] = None,
) -> Tuple[List[SatelliteRecord], List[str], DataFreshness]:
    """Load cached or fresh records from ``satellite_service``."""
    records, warnings, freshness = satellite_service.get_all_satellites(category=category)
    if not records:
        if category and category.lower() not in {"iss", "starlink", "debris", "payload"}:
            raise InvalidParametersError(
                f"Unknown category '{category}'. Valid values: iss, starlink, debris."
            )
        detail = "; ".join(warnings) if warnings else "No satellite records available."
        raise ProviderUnavailableError(
            f"Required orbital data is currently unavailable: {detail}"
        )
    return records, warnings, freshness


def _find_record_by_norad_id(norad_id: int) -> Tuple[SatelliteRecord, List[str]]:
    """Ensure dataset is loaded and look up a single satellite by NORAD ID."""
    record, warnings, is_conclusive = satellite_service.find_satellite_by_norad_id_targeted(norad_id)
    if record is not None:
        return record, warnings
    if not is_conclusive:
        detail = "; ".join(warnings) if warnings else "Incomplete satellite dataset."
        raise ProviderUnavailableError(
            f"Required orbital data is currently unavailable: {detail}"
        )
    raise SatelliteNotFoundError(
        f"No satellite found with NORAD catalog ID {norad_id}."
    )


def calculate_positions(
    category: Optional[str] = None,
    limit: int = 100,
    at: Optional[datetime] = None,
) -> OrbitPositionsResponse:
    """Estimate current (or specified UTC) positions for tracked satellites."""
    calc_time_utc = normalize_utc_timestamp(at)
    records, provider_warnings, cache_status = _ensure_records_loaded(category=category)

    total_available = len(records)
    # Keep bounded imports visible even when the visualization samples the base catalog.
    selected = sorted(records, key=lambda rec: not rec.imported)[:limit]

    positions: List[OrbitalPosition] = []
    failures: List[PropagationWarning] = []
    warnings: List[str] = list(provider_warnings)
    age_warning_count = 0

    for rec in selected:
        orbital_pos, fail_reason, age_warn = _propagate_single_record(rec, calc_time_utc)
        if orbital_pos is not None:
            positions.append(orbital_pos)
            if age_warn:
                age_warning_count += 1
                if age_warning_count <= 5:
                    warnings.append(age_warn)
        else:
            failures.append(
                PropagationWarning(
                    norad_cat_id=rec.norad_cat_id,
                    object_name=rec.object_name,
                    timestamp_utc=calc_time_utc,
                    reason=fail_reason or "Unknown propagation error.",
                )
            )

    if age_warning_count > 5:
        warnings.append(
            f"{age_warning_count - 5} additional objects also have orbital elements "
            f"older than {ORBIT_EPOCH_AGE_WARNING_DAYS:.0f} days."
        )

    if failures:
        warnings.append(
            f"{len(failures)} of {len(selected)} selected objects failed SGP4 propagation."
        )

    return OrbitPositionsResponse(
        calculation_timestamp_utc=calc_time_utc,
        total_available=total_available,
        selected_count=len(selected),
        successful_count=len(positions),
        failed_count=len(failures),
        positions=positions,
        cache_status=cache_status,
        data_source_status=satellite_service.get_data_source_status(category=category),
        offline_mode=satellite_service._is_offline_mode(),
        reference_time_mode=_reference_time_mode(at),
        warnings=warnings,
        propagation_failures=failures,
    )


def calculate_single_position(
    norad_id: int,
    at: Optional[datetime] = None,
) -> SingleOrbitPositionResponse:
    """Estimate position and velocity for a single NORAD ID."""
    calc_time_utc = normalize_utc_timestamp(at)
    record, provider_warnings = _find_record_by_norad_id(norad_id)

    orbital_pos, fail_reason, age_warn = _propagate_single_record(record, calc_time_utc)
    if orbital_pos is None:
        raise PropagationFailedError(
            f"Propagation failed for {record.object_name} (NORAD {norad_id}): {fail_reason}"
        )

    warnings = list(provider_warnings)
    if age_warn:
        warnings.append(age_warn)

    return SingleOrbitPositionResponse(
        object_name=orbital_pos.object_name,
        norad_cat_id=orbital_pos.norad_cat_id,
        category=orbital_pos.category,
        source_category=orbital_pos.source_category,
        calculation_timestamp_utc=orbital_pos.calculation_timestamp_utc,
        orbital_epoch=orbital_pos.orbital_epoch,
        retrieved_at=orbital_pos.retrieved_at,
        orbital_element_age_seconds=orbital_pos.orbital_element_age_seconds,
        freshness=orbital_pos.freshness,
        position=orbital_pos.position,
        velocity=orbital_pos.velocity,
        geographic=orbital_pos.geographic,
        data_source_status=satellite_service.get_data_source_status(category=orbital_pos.category.value),
        offline_mode=satellite_service._is_offline_mode(),
        reference_time_mode=_reference_time_mode(at),
        warnings=warnings,
    )


# ---------------------------------------------------------------------------
# Future trajectory prediction (vectorized Skyfield)
# ---------------------------------------------------------------------------

def _normalize_propagation_messages(raw_message, expected_count: int) -> List[Optional[str]]:
    if raw_message is None:
        return [None] * expected_count
    if isinstance(raw_message, str):
        return [raw_message] * expected_count
    if isinstance(raw_message, list):
        if len(raw_message) != expected_count:
            raise PropagationFailedError(
                f"Propagation message count mismatch: expected {expected_count}, got {len(raw_message)}."
            )
        return raw_message
    raise PropagationFailedError(
        f"Unexpected propagation message type: {type(raw_message).__name__}."
    )


def predict_trajectory(
    norad_id: int,
    start_time: Optional[datetime] = None,
    duration_hours: float = ORBIT_DEFAULT_DURATION_HOURS,
    step_seconds: int = ORBIT_DEFAULT_STEP_SECONDS,
) -> OrbitPredictionResponse:
    """
    Propagate a single satellite over a chronological UTC grid using
    vectorized Skyfield SGP4 evaluation.
    """
    timestamps = generate_trajectory_timestamps(
        start_time=start_time,
        duration_hours=duration_hours,
        step_seconds=step_seconds,
    )
    record, provider_warnings = _find_record_by_norad_id(norad_id)

    sat, build_err = get_or_build_earth_satellite(record)
    if sat is None:
        raise PropagationFailedError(
            f"Cannot build Skyfield satellite for {record.object_name} "
            f"(NORAD {norad_id}): {build_err}"
        )

    ts = satellite_service.get_shared_timescale()
    t_vec = ts.from_datetimes(timestamps)

    try:
        geocentric = sat.at(t_vec)
    except Exception as exc:
        raise PropagationFailedError(
            f"Vectorized SGP4 propagation failed for NORAD {norad_id}: "
            f"{type(exc).__name__}: {exc}"
        ) from exc

    num_times = len(timestamps)
    pos_all = np.asarray(geocentric.position.km, dtype=np.float64)
    vel_all = np.asarray(geocentric.velocity.km_per_s, dtype=np.float64)
    if pos_all.shape != (3, num_times) or vel_all.shape != (3, num_times):
        raise PropagationFailedError(
            f"Unexpected propagation array shape for NORAD {norad_id}: "
            f"pos={pos_all.shape}, vel={vel_all.shape}."
        )

    messages = _normalize_propagation_messages(geocentric.message, num_times)

    geo_vectorized_ok = True
    lat_all = np.full(num_times, np.nan, dtype=np.float64)
    lon_all = np.full(num_times, np.nan, dtype=np.float64)
    alt_all = np.full(num_times, np.nan, dtype=np.float64)
    try:
        subpoint = wgs84.subpoint(geocentric)
        lat_all = np.asarray(subpoint.latitude.degrees, dtype=np.float64)
        lon_all = np.asarray(subpoint.longitude.degrees, dtype=np.float64)
        alt_all = np.asarray(subpoint.elevation.km, dtype=np.float64)
    except Exception:
        geo_vectorized_ok = False

    trajectory: List[TrajectorySample] = []
    failed_detail: List[FailedTrajectorySample] = []

    for idx, dt_utc in enumerate(timestamps):
        msg = messages[idx]
        if msg:
            failed_detail.append(FailedTrajectorySample(timestamp_utc=dt_utc, reason=f"SGP4 error: {msg}"))
            continue

        pos_km = pos_all[:, idx]
        vel_km_s = vel_all[:, idx]
        ok_cart, speed_km_s, cart_err = _validate_cartesian(pos_km, vel_km_s)
        if not ok_cart or speed_km_s is None:
            failed_detail.append(FailedTrajectorySample(timestamp_utc=dt_utc, reason=cart_err or "Invalid Cartesian state."))
            continue

        if geo_vectorized_ok:
            lat_deg = float(lat_all[idx])
            lon_deg = float(lon_all[idx])
            alt_km = float(alt_all[idx])
        else:
            try:
                sp = wgs84.subpoint(sat.at(ts.from_datetime(dt_utc)))
                lat_deg = float(sp.latitude.degrees)
                lon_deg = float(sp.longitude.degrees)
                alt_km = float(sp.elevation.km)
            except Exception as exc:
                failed_detail.append(
                    FailedTrajectorySample(
                        timestamp_utc=dt_utc,
                        reason=f"WGS84 conversion failed: {type(exc).__name__}: {exc}",
                    )
                )
                continue

        ok_geo, geo_err = _validate_geographic(lat_deg, lon_deg, alt_km)
        if not ok_geo:
            failed_detail.append(FailedTrajectorySample(timestamp_utc=dt_utc, reason=geo_err or "Invalid geographic state."))
            continue

        cart_pos, cart_vel, geo_pos = _build_cartesian_and_geo(
            pos_km, vel_km_s, speed_km_s, lat_deg, lon_deg, alt_km
        )
        trajectory.append(
            TrajectorySample(
                timestamp_utc=dt_utc,
                position=cart_pos,
                velocity=cart_vel,
                geographic=geo_pos,
            )
        )

    if not trajectory:
        first_reason = failed_detail[0].reason if failed_detail else "All trajectory samples failed."
        raise PropagationFailedError(
            f"All {num_times} trajectory samples failed for {record.object_name} "
            f"(NORAD {norad_id}); first error: {first_reason}"
        )

    age_seconds, age_warn = compute_epoch_age_and_warning(
        record, timestamps[0], end_time_utc=timestamps[-1]
    )
    warnings = list(provider_warnings)
    if age_warn:
        warnings.append(age_warn)
    if failed_detail:
        warnings.append(
            f"{len(failed_detail)} of {num_times} trajectory samples failed propagation."
        )

    return OrbitPredictionResponse(
        object_name=record.object_name,
        norad_cat_id=record.norad_cat_id,
        category=record.category,
        source_category=record.source_category,
        start_time_utc=timestamps[0],
        end_time_utc=timestamps[-1],
        duration_hours=duration_hours,
        step_seconds=step_seconds,
        requested_samples=num_times,
        successful_samples=len(trajectory),
        failed_samples=len(failed_detail),
        orbital_epoch=format_orbital_epoch_utc(record.epoch),
        retrieved_at=record.retrieved_at,
        orbital_element_age_seconds=age_seconds,
        freshness=record.freshness,
        trajectory=trajectory,
        failed_samples_detail=failed_detail,
        data_source_status=satellite_service.get_data_source_status(category=record.category.value),
        offline_mode=satellite_service._is_offline_mode(),
        reference_time_mode=_reference_time_mode(start_time),
        warnings=warnings,
    )


# ---------------------------------------------------------------------------
# Internal batch propagation for Step 3 collision screening
# ---------------------------------------------------------------------------

def propagate_batch(
    records: Sequence[SatelliteRecord],
    timestamps: Sequence[datetime],
) -> BatchPropagationResult:
    """
    Propagate multiple satellites over a shared UTC timestamp grid in GCRS.

    Returns a ``BatchPropagationResult`` with NumPy arrays of shape:
    * ``positions_km``:    ``(num_objects, num_timestamps, 3)``
    * ``velocities_km_s``: ``(num_objects, num_timestamps, 3)``
    * ``validity_mask``:   ``(num_objects, num_timestamps)``

    Does NOT compute WGS84 geographic coordinates so Step 3 screening stays fast.
    """
    if not timestamps:
        raise InvalidParametersError("timestamps must contain at least one UTC datetime.")

    normalized_times = [normalize_utc_timestamp(dt) for dt in timestamps]
    num_objects = len(records)
    num_times = len(normalized_times)

    total_samples = num_objects * num_times
    if total_samples > ORBIT_BATCH_MAX_OBJECT_TIME_SAMPLES:
        raise InvalidParametersError(
            f"Batch sample budget exceeded: {num_objects} objects x {num_times} timestamps "
            f"= {total_samples} > max {ORBIT_BATCH_MAX_OBJECT_TIME_SAMPLES}."
        )

    positions_km = np.full((num_objects, num_times, 3), np.nan, dtype=np.float64)
    velocities_km_s = np.full((num_objects, num_times, 3), np.nan, dtype=np.float64)
    validity_mask = np.zeros((num_objects, num_times), dtype=bool)

    norad_ids = [r.norad_cat_id for r in records]
    if len(set(norad_ids)) != len(norad_ids):
        raise InvalidParametersError(
            "Duplicate NORAD catalog IDs are not permitted in a batch propagation call."
        )

    object_names = [r.object_name for r in records]
    categories = [r.category for r in records]
    orbital_epochs_utc = [format_orbital_epoch_utc(r.epoch) for r in records]
    retrieved_at_utc = [r.retrieved_at for r in records]
    cache_freshness = [r.freshness for r in records]
    age_start_list: List[Optional[float]] = []
    age_end_list: List[Optional[float]] = []
    max_abs_age_list: List[Optional[float]] = []
    reliability_warnings: List[List[str]] = []

    start_dt = normalized_times[0]
    end_dt = normalized_times[-1]
    for r in records:
        epoch_dt = parse_orbital_epoch(r.epoch)
        obj_warns: List[str] = []
        if epoch_dt is None:
            age_start_list.append(None)
            age_end_list.append(None)
            max_abs_age_list.append(None)
            obj_warns.append(
                f"Orbital epoch missing or unparseable for {r.object_name} (NORAD {r.norad_cat_id})."
            )
        else:
            s_age = (start_dt - epoch_dt).total_seconds()
            e_age = (end_dt - epoch_dt).total_seconds()
            m_age = max(abs(s_age), abs(e_age))
            age_start_list.append(s_age)
            age_end_list.append(e_age)
            max_abs_age_list.append(m_age)
            if m_age > ORBIT_EPOCH_AGE_WARNING_DAYS * 86400.0:
                obj_warns.append(
                    f"Orbital elements for {r.object_name} (NORAD {r.norad_cat_id}) "
                    f"reach {m_age / 86400.0:.1f} days from prediction window "
                    f"(exceeds {ORBIT_EPOCH_AGE_WARNING_DAYS:.0f}-day warning threshold)."
                )
        if r.freshness == DataFreshness.STALE:
            obj_warns.append(f"Cached orbital data for NORAD {r.norad_cat_id} is stale.")
        reliability_warnings.append(obj_warns)

    warnings: List[PropagationWarning] = []
    total_failed_objects = 0
    total_failed_samples = 0

    def _append_warning(w: PropagationWarning) -> None:
        if len(warnings) < MAX_BATCH_WARNINGS:
            warnings.append(w)

    if num_objects == 0:
        return BatchPropagationResult(
            positions_km=positions_km,
            velocities_km_s=velocities_km_s,
            validity_mask=validity_mask,
            norad_ids=norad_ids,
            object_names=object_names,
            categories=categories,
            timestamps_utc=normalized_times,
            orbital_epochs_utc=orbital_epochs_utc,
            retrieved_at_utc=retrieved_at_utc,
            cache_freshness=cache_freshness,
            orbital_element_age_start_seconds=age_start_list,
            orbital_element_age_end_seconds=age_end_list,
            max_abs_orbital_element_age_seconds=max_abs_age_list,
            reliability_warnings=reliability_warnings,
            warnings=warnings,
            total_failed_objects=0,
            total_failed_samples=0,
        )

    ts = satellite_service.get_shared_timescale()
    t_vec = ts.from_datetimes(normalized_times)

    chunk_size = max(1, ORBIT_BATCH_OBJECT_CHUNK_SIZE)
    for start_idx in range(0, num_objects, chunk_size):
        end_idx = min(start_idx + chunk_size, num_objects)
        for obj_idx in range(start_idx, end_idx):
            rec = records[obj_idx]
            sat, build_err = get_or_build_earth_satellite(rec)
            if sat is None:
                total_failed_objects += 1
                total_failed_samples += num_times
                _append_warning(
                    PropagationWarning(
                        norad_cat_id=rec.norad_cat_id,
                        object_name=rec.object_name,
                        reason=build_err or "Failed to construct EarthSatellite.",
                    )
                )
                continue

            try:
                geocentric = sat.at(t_vec)
                pos_raw = np.asarray(geocentric.position.km, dtype=np.float64)
                vel_raw = np.asarray(geocentric.velocity.km_per_s, dtype=np.float64)
                if pos_raw.shape != (3, num_times) or vel_raw.shape != (3, num_times):
                    raise PropagationFailedError(
                        f"Unexpected array shape pos={pos_raw.shape}, vel={vel_raw.shape}."
                    )
                messages = _normalize_propagation_messages(geocentric.message, num_times)
            except Exception as exc:
                total_failed_objects += 1
                total_failed_samples += num_times
                _append_warning(
                    PropagationWarning(
                        norad_cat_id=rec.norad_cat_id,
                        object_name=rec.object_name,
                        reason=f"SGP4 propagation failed: {type(exc).__name__}: {exc}",
                    )
                )
                continue

            pos_t = pos_raw.T
            vel_t = vel_raw.T
            finite_pos = np.isfinite(pos_t).all(axis=1)
            finite_vel = np.isfinite(vel_t).all(axis=1)
            no_msg = np.array([m is None for m in messages], dtype=bool)
            valid_row = finite_pos & finite_vel & no_msg

            positions_km[obj_idx, valid_row, :] = pos_t[valid_row, :]
            velocities_km_s[obj_idx, valid_row, :] = vel_t[valid_row, :]
            validity_mask[obj_idx, :] = valid_row

            if not valid_row.all():
                failed_indices = np.where(~valid_row)[0]
                if not valid_row.any():
                    total_failed_objects += 1
                total_failed_samples += len(failed_indices)
                first_idx = int(failed_indices[0])
                first_msg = messages[first_idx] or "Non-finite position or velocity"
                _append_warning(
                    PropagationWarning(
                        norad_cat_id=rec.norad_cat_id,
                        object_name=rec.object_name,
                        timestamp_utc=normalized_times[first_idx],
                        reason=(
                            f"{len(failed_indices)}/{num_times} timestamps failed "
                            f"(first: {first_msg})."
                        ),
                    )
                )

    if total_failed_objects > MAX_BATCH_WARNINGS or (
        len(warnings) == MAX_BATCH_WARNINGS and total_failed_samples > 0
    ):
        warnings.append(
            PropagationWarning(
                reason=(
                    f"Warning list capped at {MAX_BATCH_WARNINGS}; total failed objects={total_failed_objects}, "
                    f"total failed samples={total_failed_samples}."
                )
            )
        )

    return BatchPropagationResult(
        positions_km=positions_km,
        velocities_km_s=velocities_km_s,
        validity_mask=validity_mask,
        norad_ids=norad_ids,
        object_names=object_names,
        categories=categories,
        timestamps_utc=normalized_times,
        orbital_epochs_utc=orbital_epochs_utc,
        retrieved_at_utc=retrieved_at_utc,
        cache_freshness=cache_freshness,
        orbital_element_age_start_seconds=age_start_list,
        orbital_element_age_end_seconds=age_end_list,
        max_abs_orbital_element_age_seconds=max_abs_age_list,
        reliability_warnings=reliability_warnings,
        warnings=warnings,
        total_failed_objects=total_failed_objects,
        total_failed_samples=total_failed_samples,
    )
