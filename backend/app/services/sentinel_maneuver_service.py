"""Interactive manual maneuver testing for Kessler Sentinel (Step 6).

Reuses validated DOP853 Central + J2 orbital dynamics (maneuver_dynamics),
SGP4 secondary trajectory evaluation (orbit_service), and golden-section TCA
refinement without duplicating physics or mutating the live satellite catalog.
"""

from __future__ import annotations

import math
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional, Tuple

import numpy as np

from app import config
from app.models.collision import ConjunctionEvent
from app.models.maneuver import DynamicsModelType, ManeuverDeltaVInput
from app.models.satellite import SatelliteCategory, SatelliteRecord
from app.models.sentinel import SentinelManualManeuverRequest, SentinelManualManeuverResponse
from app.services import collision_service, maneuver_dynamics, orbit_service, satellite_service

_DIRECTION_UNIT_RTN: Dict[str, Tuple[float, float, float]] = {
    "along_track": (0.0, 1.0, 0.0),
    "prograde": (0.0, 1.0, 0.0),
    "retrograde": (0.0, -1.0, 0.0),
    "radial_out": (1.0, 0.0, 0.0),
    "radial_in": (-1.0, 0.0, 0.0),
    "normal": (0.0, 0.0, 1.0),
    "anti_normal": (0.0, 0.0, -1.0),
}


class SentinelManeuverValidationError(ValueError):
    def __init__(self, message: str, status_code: int = 422) -> None:
        super().__init__(message)
        self.status_code = status_code


def _resolve_rtn_components(req: SentinelManualManeuverRequest) -> Tuple[float, float, float]:
    vals = (
        req.lead_time_seconds,
        req.radial_m_s,
        req.along_track_m_s,
        req.cross_track_m_s,
        req.delta_v_magnitude_m_s if req.delta_v_magnitude_m_s is not None else 0.0,
    )
    if any(not math.isfinite(float(v)) for v in vals):
        raise SentinelManeuverValidationError("Maneuver parameters must be finite numbers.")
    if req.lead_time_seconds <= 0.0:
        raise SentinelManeuverValidationError("lead_time_seconds must be positive (burn must precede TCA).")

    direction = (req.direction or "along_track").strip().lower()
    if direction == "custom_rtn":
        r_ms, t_ms, n_ms = float(req.radial_m_s), float(req.along_track_m_s), float(req.cross_track_m_s)
    elif direction in _DIRECTION_UNIT_RTN:
        if req.delta_v_magnitude_m_s is not None:
            ur, ut, un = _DIRECTION_UNIT_RTN[direction]
            mag = float(req.delta_v_magnitude_m_s)
            r_ms, t_ms, n_ms = ur * mag, ut * mag, un * mag
        else:
            r_ms, t_ms, n_ms = float(req.radial_m_s), float(req.along_track_m_s), float(req.cross_track_m_s)
    else:
        raise SentinelManeuverValidationError(
            f"Unsupported maneuver direction '{req.direction}'. "
            f"Supported: {', '.join(sorted(_DIRECTION_UNIT_RTN))} or custom_rtn."
        )

    mag = math.sqrt(r_ms * r_ms + t_ms * t_ms + n_ms * n_ms)
    if mag <= 1e-6:
        raise SentinelManeuverValidationError("Delta-v magnitude must be greater than zero.")
    if mag > 50.0:
        raise SentinelManeuverValidationError("Delta-v magnitude cannot exceed 50.0 m/s.")
    return r_ms, t_ms, n_ms


def _golden_section_min_sep(fn, lo: float, hi: float, iters: int = 36) -> Tuple[float, float]:
    phi = (math.sqrt(5.0) - 1.0) / 2.0
    c = hi - phi * (hi - lo)
    d = lo + phi * (hi - lo)
    fc = fn(c)
    fd = fn(d)
    for _ in range(iters):
        if fc < fd:
            hi = d
            d = c
            fd = fc
            c = hi - phi * (hi - lo)
            fc = fn(c)
        else:
            lo = c
            c = d
            fc = fd
            d = lo + phi * (hi - lo)
            fd = fn(d)
    best_t = 0.5 * (lo + hi)
    return best_t, fn(best_t)


def test_manual_maneuver(
    req: SentinelManualManeuverRequest,
    *,
    conjunction: Optional[ConjunctionEvent] = None,
    catalog_records: Optional[List[SatelliteRecord]] = None,
) -> SentinelManualManeuverResponse:
    r_ms, t_ms, n_ms = _resolve_rtn_components(req)
    mag_ms = math.sqrt(r_ms * r_ms + t_ms * t_ms + n_ms * n_ms)

    if conjunction is None:
        try:
            conjunction, _ = collision_service.resolve_trusted_conjunction_by_id(
                req.event_id, dataset_id=req.dataset_id
            )
        except Exception as exc:
            raise SentinelManeuverValidationError(
                f"Conjunction evidence unavailable or stale: {exc}", status_code=404
            ) from exc

    if req.target_norad_id == conjunction.object_a.norad_cat_id:
        target_id = conjunction.object_a.norad_cat_id
        other_id = conjunction.object_b.norad_cat_id
        target_cat = conjunction.object_a.category
    elif req.target_norad_id == conjunction.object_b.norad_cat_id:
        target_id = conjunction.object_b.norad_cat_id
        other_id = conjunction.object_a.norad_cat_id
        target_cat = conjunction.object_b.category
    else:
        raise SentinelManeuverValidationError(
            f"Target NORAD ID {req.target_norad_id} does not belong to conjunction '{req.event_id}'."
        )

    if target_cat == SatelliteCategory.DEBRIS:
        raise SentinelManeuverValidationError(
            f"Debris object NORAD {target_id} cannot execute propulsive maneuvers."
        )

    satellite_service.load_persisted_cache()
    if catalog_records is None:
        all_recs, _, _ = satellite_service.get_all_satellites()
    else:
        all_recs = catalog_records
    rec_map = {r.norad_cat_id: r for r in all_recs}
    target_rec = rec_map.get(target_id)
    other_rec = rec_map.get(other_id)
    if target_rec is None or other_rec is None:
        raise SentinelManeuverValidationError(
            "Orbital catalog records for conjunction pair are missing.", status_code=404
        )

    sat_target, err_t = orbit_service.get_or_build_earth_satellite(target_rec)
    sat_other, err_o = orbit_service.get_or_build_earth_satellite(other_rec)
    if sat_target is None or sat_other is None:
        raise SentinelManeuverValidationError(
            f"SGP4 propagation initialization failed: {err_t or err_o}", status_code=422
        )

    tca_utc = conjunction.tca_utc.astimezone(timezone.utc)
    burn_utc = tca_utc - timedelta(seconds=float(req.lead_time_seconds))
    now_utc = datetime.now(timezone.utc)
    if burn_utc >= tca_utc:
        raise SentinelManeuverValidationError("Maneuver burn time must strictly precede TCA.")

    ts = satellite_service.get_shared_timescale()
    geo_burn = sat_target.at(ts.from_datetime(burn_utc))
    r0_km = np.asarray(geo_burn.position.km, dtype=np.float64)
    v0_km_s = np.asarray(geo_burn.velocity.km_per_s, dtype=np.float64)
    if not (np.isfinite(r0_km).all() and np.isfinite(v0_km_s).all()):
        raise SentinelManeuverValidationError("Non-finite orbital state at maneuver burn epoch.")

    dv_summary = maneuver_dynamics.resolve_delta_v(
        r0_km,
        v0_km_s,
        ManeuverDeltaVInput(radial_m_s=r_ms, along_track_m_s=t_ms, cross_track_m_s=n_ms),
    )
    dv_km_s = np.array(
        [dv_summary.gcrs_vx_km_s, dv_summary.gcrs_vy_km_s, dv_summary.gcrs_vz_km_s],
        dtype=np.float64,
    )

    k_gcrs = maneuver_dynamics.compute_earth_symmetry_axis_gcrs(burn_utc)
    window_half_s = 120.0
    duration_sec = float(req.lead_time_seconds) + window_half_s + 10.0

    sol_base = maneuver_dynamics.integrate_orbit_dop853(
        start_utc=burn_utc,
        initial_r_km=r0_km,
        initial_v_km_s=v0_km_s,
        duration_seconds=duration_sec,
        dynamics_model=DynamicsModelType.CENTRAL_PLUS_J2,
        k_gcrs=k_gcrs,
    )
    sol_man = maneuver_dynamics.integrate_orbit_dop853(
        start_utc=burn_utc,
        initial_r_km=r0_km,
        initial_v_km_s=v0_km_s + dv_km_s,
        duration_seconds=duration_sec,
        dynamics_model=DynamicsModelType.CENTRAL_PLUS_J2,
        k_gcrs=k_gcrs,
    )

    def _sep_km_at_offset(dt_from_tca_s: float) -> float:
        t_eval = tca_utc + timedelta(seconds=dt_from_tca_s)
        if t_eval <= burn_utc:
            delta_r = np.zeros(3, dtype=np.float64)
        else:
            pos_b, _ = sol_base.evaluate_timestamps([t_eval])
            pos_m, _ = sol_man.evaluate_timestamps([t_eval])
            delta_r = pos_m[0] - pos_b[0]
        # Apply DOP853 relative deflection to SGP4 nominal position so nominal TCA matches SGP4 baseline
        r_t_sgp4 = np.asarray(sat_target.at(ts.from_datetime(t_eval)).position.km, dtype=np.float64)
        r_o_sgp4 = np.asarray(sat_other.at(ts.from_datetime(t_eval)).position.km, dtype=np.float64)
        return float(np.linalg.norm((r_t_sgp4 + delta_r) - r_o_sgp4))

    # Coarse scan over [tca - 120s, tca + 120s] every 4s, then refine around minimum
    grid_offsets = np.linspace(-window_half_s, window_half_s, 61)
    seps = [_sep_km_at_offset(float(off)) for off in grid_offsets]
    best_idx = int(np.argmin(seps))
    lo_off = float(grid_offsets[max(0, best_idx - 2)])
    hi_off = float(grid_offsets[min(len(grid_offsets) - 1, best_idx + 2)])
    best_off_s, mod_miss_km = _golden_section_min_sep(_sep_km_at_offset, lo_off, hi_off)
    mod_tca_utc = tca_utc + timedelta(seconds=best_off_s)

    orig_miss_km = float(conjunction.minimum_separation_km)
    miss_delta_km = mod_miss_km - orig_miss_km

    # Bounded secondary screening over [tca - 60s, tca + 60s] against other catalog objects
    sec_performed = False
    sec_count: Optional[int] = None
    sec_status = "not_requested"
    if req.run_secondary_screening:
        try:
            check_offsets = (-60.0, -30.0, 0.0, 30.0, 60.0)
            sample_times = [mod_tca_utc + timedelta(seconds=o) for o in check_offsets]
            sf_times = ts.from_datetimes(sample_times)
            post_burn = [st_dt for st_dt in sample_times if st_dt > burn_utc]
            post_delta: Dict[datetime, np.ndarray] = {}
            if post_burn:
                pos_b_sec, _ = sol_base.evaluate_timestamps(post_burn)
                pos_m_sec, _ = sol_man.evaluate_timestamps(post_burn)
                for idx, dt_item in enumerate(post_burn):
                    post_delta[dt_item] = pos_m_sec[idx] - pos_b_sec[idx]
            man_positions = []
            for st_dt in sample_times:
                rt = np.asarray(sat_target.at(ts.from_datetime(st_dt)).position.km, dtype=np.float64)
                man_positions.append(rt + post_delta.get(st_dt, np.zeros(3, dtype=np.float64)))
            man_arr = np.asarray(man_positions, dtype=np.float64)

            hits = 0
            thresh = float(config.COLLISION_DEFAULT_THRESHOLD_KM)
            for cand in all_recs:
                if cand.norad_cat_id in (target_id, other_id):
                    continue
                sat_c, _ = orbit_service.get_or_build_earth_satellite(cand)
                if sat_c is None:
                    continue
                pos_c = np.asarray(sat_c.at(sf_times).position.km, dtype=np.float64).T
                if pos_c.shape != man_arr.shape or not np.isfinite(pos_c).all():
                    continue
                dists = np.linalg.norm(man_arr - pos_c, axis=1)
                if float(np.min(dists)) <= thresh:
                    hits += 1
            sec_performed = True
            sec_count = hits
            sec_status = f"bounded_window_checked_{len(all_recs)}_objects"
        except Exception as exc:
            sec_performed = False
            sec_count = None
            sec_status = f"unavailable ({type(exc).__name__})"

    if miss_delta_km > 0.05:
        rec_note = f"Miss distance increased by {miss_delta_km:.3f} km ({orig_miss_km:.3f} -> {mod_miss_km:.3f} km)."
    elif miss_delta_km < -0.05:
        rec_note = f"Warning: maneuver worsens predicted miss distance by {abs(miss_delta_km):.3f} km."
    else:
        rec_note = "Minimal separation change (< 50 m) under tested parameters."

    return SentinelManualManeuverResponse(
        event_id=req.event_id,
        dataset_id=req.dataset_id,
        target_norad_id=target_id,
        original_miss_distance_km=orig_miss_km,
        modified_miss_distance_km=mod_miss_km,
        miss_distance_delta_km=miss_delta_km,
        original_tca_utc=tca_utc,
        modified_tca_utc=mod_tca_utc,
        tca_shift_seconds=best_off_s,
        delta_v_magnitude_m_s=mag_ms,
        delta_v_rtn_m_s=[r_ms, t_ms, n_ms],
        lead_time_seconds=float(req.lead_time_seconds),
        secondary_screening_performed=sec_performed,
        secondary_conjunctions_count=sec_count,
        secondary_screening_status=sec_status,
        recommendation_note=rec_note,
        scientific_disclaimer=(
            "Hypothetical impulsive delta-v simulation using DOP853 Central+J2 relative deflection; "
            "not operationally validated and does not mutate the live catalog."
        ),
    )
