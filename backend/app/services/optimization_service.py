import hashlib
import math
import threading
import time
import uuid
from collections import OrderedDict
from datetime import datetime, timedelta, timezone
from typing import Callable, Dict, List, Optional, Sequence, Set, Tuple

import numpy as np

from app import config
from app.models.collision import ConjunctionEvent, ScreeningCompleteness
from app.models.maneuver import (
    ContinuousDomainStatus,
    DynamicsModelType,
    ImmutableCartesianPosition,
    ImmutableCartesianVelocity,
    ImmutableSimulationContext,
    IntegrationStatus,
    ManeuverCapabilityStatus,
    ManeuverDeltaVInput,
    ManeuverDeltaVSummary,
    SimulationSuitabilityStatus,
)
from app.models.optimization import (
    BurnTimeConsistencyRecord,
    CandidateResult,
    CandidateStatus,
    ClosestApproachResult,
    ClosestApproachStatus,
    FinalistReconstructionRecord,
    NominalEncounterReference,
    OptimizationRequest,
    OptimizationResult,
    OptimizationSearchProfile,
    OptimizationStatus,
    ParetoFrontierEntry,
    ReconstructedFinalistResult,
)
from app.models.satellite import SatelliteRecord
from app.services import collision_service, maneuver_service, orbit_service
from app.services.closest_approach import find_closest_approach
from app.services.maneuver_dynamics import (
    compute_solution_diagnostics,
    integrate_orbit_dop853,
    resolve_delta_v,
    validate_orbital_state,
)
from app.services.orbit_service import InvalidParametersError, normalize_utc_timestamp

OPTIMIZATION_ALGORITHM_VERSION = "1.2.0"

_OPTIMIZATION_LIMITATIONS: Tuple[str, ...] = (
    "Hypothetical impulsive maneuver optimization; spacecraft propulsion, fuel, and attitude authority are unverified.",
    "Every candidate is marked not_yet_secondary_screened; post-maneuver screening against the full catalog is deferred to Phase 4D.",
    "Closest-approach optimization uses fixed-axis J2 primary propagation against SGP4 secondary propagation without covariance.",
    "Pareto trade-offs optimize deterministic miss distance versus delta-v magnitude only.",
    "no_maneuver_needed indicates only that the modeled nominal separation satisfies the requested target, not physical safety.",
)

_DIRECTION_MAP: Dict[str, Tuple[float, float, float]] = {
    "+T": (0.0, 1.0, 0.0),
    "-T": (0.0, -1.0, 0.0),
    "+R": (1.0, 0.0, 0.0),
    "-R": (-1.0, 0.0, 0.0),
    "+N": (0.0, 0.0, 1.0),
    "-N": (0.0, 0.0, -1.0),
    "+T+R": (1.0 / math.sqrt(2.0), 1.0 / math.sqrt(2.0), 0.0),
    "-T+R": (1.0 / math.sqrt(2.0), -1.0 / math.sqrt(2.0), 0.0),
    "+T-R": (-1.0 / math.sqrt(2.0), 1.0 / math.sqrt(2.0), 0.0),
    "+T+N": (0.0, 1.0 / math.sqrt(2.0), 1.0 / math.sqrt(2.0)),
    "-T+N": (0.0, -1.0 / math.sqrt(2.0), 1.0 / math.sqrt(2.0)),
}

_PURE_DIR_KEYS: Tuple[str, ...] = ("+T", "-T", "+R", "-R", "+N", "-N")
_COMBINED_DIR_KEYS: Tuple[str, ...] = ("+T+R", "-T+R", "+T-R", "+T+N", "-T+N")

_reconstruction_lock = threading.RLock()
_reconstruction_registry: "OrderedDict[str, Tuple[FinalistReconstructionRecord, str, str, int]]" = OrderedDict()
_released_reconstructions: "OrderedDict[str, bool]" = OrderedDict()
_expired_reconstructions: "OrderedDict[str, bool]" = OrderedDict()


def _is_suitable_candidate(c: CandidateResult) -> bool:
    return (
        c.candidate_status in {CandidateStatus.SUITABLE_TARGET_MET, CandidateStatus.SUITABLE_BELOW_TARGET}
        and c.suitability_status == SimulationSuitabilityStatus.SUITABLE_FOR_FURTHER_ASSESSMENT
        and c.integration_status == IntegrationStatus.COMPLETED
        and c.continuous_domain_status == ContinuousDomainStatus.VALID
        and c.nominal_consistency_passed
        and c.post_maneuver_closest_approach.minimum_separation_km is not None
        and c.post_maneuver_closest_approach.status
        in {
            ClosestApproachStatus.CONVERGED,
            ClosestApproachStatus.BOUNDARY_MINIMUM,
            ClosestApproachStatus.MULTIPLE_MINIMA,
        }
        and not c.post_maneuver_closest_approach.has_unresolved_coverage
        and not c.post_maneuver_closest_approach.has_invalid_coverage
    )


def _is_target_met_suitable(c: CandidateResult) -> bool:
    return _is_suitable_candidate(c) and c.candidate_status == CandidateStatus.SUITABLE_TARGET_MET


def _purge_expired_reconstructions_locked(now_utc: datetime) -> List[Tuple[str, str]]:
    released_leases: List[Tuple[str, str]] = []
    for rid, (rec, ev_l, snap_l, pins) in list(_reconstruction_registry.items()):
        if pins <= 0 and now_utc > normalize_utc_timestamp(rec.expires_at_utc):
            _reconstruction_registry.pop(rid, None)
            _expired_reconstructions[rid] = True
            while len(_expired_reconstructions) > 4096:
                _expired_reconstructions.popitem(last=False)
            released_leases.append((ev_l, snap_l))
    return released_leases


def _register_finalist_reconstruction(record: FinalistReconstructionRecord) -> None:
    now_utc = datetime.now(timezone.utc)
    if now_utc > normalize_utc_timestamp(record.expires_at_utc):
        raise InvalidParametersError("Cannot register an already-expired finalist reconstruction record.")
    ev_lease_id: Optional[str] = None
    snap_lease_id: Optional[str] = None
    try:
        ev_lease_id = collision_service.acquire_trusted_evidence_lease_by_id(record.conjunction_evidence_id)
        snap_lease_id = collision_service.acquire_catalog_snapshot_lease(record.dataset_id, record.dataset_metadata_digest)
    except Exception as exc:
        if ev_lease_id is not None:
            collision_service.release_trusted_evidence_lease(ev_lease_id)
        if snap_lease_id is not None:
            collision_service.release_catalog_snapshot_lease(snap_lease_id)
        if isinstance(exc, collision_service.TrustedEvidenceCapacityError):
            raise maneuver_service.ManeuverOverloadError(str(exc)) from exc
        raise InvalidParametersError(f"Failed to acquire required finalist ownership: {exc}") from exc

    to_release: List[Tuple[str, str]] = []
    with _reconstruction_lock:
        to_release.extend(_purge_expired_reconstructions_locked(now_utc))
        _reconstruction_registry[record.reconstruction_id] = (record, ev_lease_id, snap_lease_id, 0)
        _reconstruction_registry.move_to_end(record.reconstruction_id)
        while len(_reconstruction_registry) > config.OPTIMIZATION_MAX_RETAINED_RECONSTRUCTIONS:
            evicted = False
            for old_id, (_, old_ev, old_snap, pins) in list(_reconstruction_registry.items()):
                if pins <= 0 and old_id != record.reconstruction_id:
                    _reconstruction_registry.pop(old_id, None)
                    _released_reconstructions[old_id] = True
                    to_release.append((old_ev, old_snap))
                    evicted = True
                    break
            if not evicted:
                break
        while len(_released_reconstructions) > 4096:
            _released_reconstructions.popitem(last=False)
    for ev_l, snap_l in to_release:
        collision_service.release_trusted_evidence_lease(ev_l)
        collision_service.release_catalog_snapshot_lease(snap_l)


def get_finalist_reconstruction(reconstruction_id: str, pin: bool = False) -> FinalistReconstructionRecord:
    now_utc = datetime.now(timezone.utc)
    to_release: List[Tuple[str, str]] = []
    with _reconstruction_lock:
        to_release.extend(_purge_expired_reconstructions_locked(now_utc))
        if reconstruction_id in _expired_reconstructions and reconstruction_id not in _reconstruction_registry:
            for ev_l, snap_l in to_release:
                collision_service.release_trusted_evidence_lease(ev_l)
                collision_service.release_catalog_snapshot_lease(snap_l)
            raise InvalidParametersError("Finalist reconstruction reference has expired.")
        if reconstruction_id in _released_reconstructions and reconstruction_id not in _reconstruction_registry:
            for ev_l, snap_l in to_release:
                collision_service.release_trusted_evidence_lease(ev_l)
                collision_service.release_catalog_snapshot_lease(snap_l)
            raise InvalidParametersError("Finalist reconstruction reference has been released.")
        entry = _reconstruction_registry.get(reconstruction_id)
        if entry is None:
            for ev_l, snap_l in to_release:
                collision_service.release_trusted_evidence_lease(ev_l)
                collision_service.release_catalog_snapshot_lease(snap_l)
            raise orbit_service.SatelliteNotFoundError(
                f"Finalist reconstruction reference '{reconstruction_id}' was not found."
            )
        rec, ev_l, snap_l, pins = entry
        if now_utc > normalize_utc_timestamp(rec.expires_at_utc):
            if pins <= 0:
                _reconstruction_registry.pop(reconstruction_id, None)
                _expired_reconstructions[reconstruction_id] = True
                to_release.append((ev_l, snap_l))
            for r_ev, r_snap in to_release:
                collision_service.release_trusted_evidence_lease(r_ev)
                collision_service.release_catalog_snapshot_lease(r_snap)
            raise InvalidParametersError("Finalist reconstruction reference has expired.")
        if pin:
            _reconstruction_registry[reconstruction_id] = (rec, ev_l, snap_l, pins + 1)
    for r_ev, r_snap in to_release:
        collision_service.release_trusted_evidence_lease(r_ev)
        collision_service.release_catalog_snapshot_lease(r_snap)
    return rec


def unpin_finalist_reconstruction(reconstruction_id: str) -> None:
    to_release: List[Tuple[str, str]] = []
    with _reconstruction_lock:
        entry = _reconstruction_registry.get(reconstruction_id)
        if entry is not None:
            rec, ev_l, snap_l, pins = entry
            new_pins = max(0, pins - 1)
            _reconstruction_registry[reconstruction_id] = (rec, ev_l, snap_l, new_pins)
            if new_pins == 0 and datetime.now(timezone.utc) > normalize_utc_timestamp(rec.expires_at_utc):
                _reconstruction_registry.pop(reconstruction_id, None)
                _expired_reconstructions[reconstruction_id] = True
                to_release.append((ev_l, snap_l))
    for r_ev, r_snap in to_release:
        collision_service.release_trusted_evidence_lease(r_ev)
        collision_service.release_catalog_snapshot_lease(r_snap)


def release_finalist_reconstruction(record: FinalistReconstructionRecord) -> None:
    rid = record.reconstruction_id
    with _reconstruction_lock:
        if rid in _released_reconstructions and rid not in _reconstruction_registry:
            return
        entry = _reconstruction_registry.get(rid)
        if entry is None:
            return
        rec, ev_l, snap_l, pins = entry
        if pins > 0:
            _reconstruction_registry[rid] = (
                rec.model_copy(update={"expires_at_utc": datetime.now(timezone.utc) - timedelta(seconds=1)}),
                ev_l,
                snap_l,
                pins,
            )
            return
        _reconstruction_registry.pop(rid, None)
        _released_reconstructions[rid] = True
        while len(_released_reconstructions) > 4096:
            _released_reconstructions.popitem(last=False)
    collision_service.release_trusted_evidence_lease(ev_l)
    collision_service.release_catalog_snapshot_lease(snap_l)


def release_all_reconstructions() -> None:
    ev_leases: List[str] = []
    snap_leases: List[str] = []
    with _reconstruction_lock:
        for rid, (_, ev_lid, snap_lid, pins) in list(_reconstruction_registry.items()):
            if pins <= 0:
                _reconstruction_registry.pop(rid, None)
                _released_reconstructions[rid] = True
                ev_leases.append(ev_lid)
                snap_leases.append(snap_lid)
        while len(_released_reconstructions) > 4096:
            _released_reconstructions.popitem(last=False)
    for lid in ev_leases:
        collision_service.release_trusted_evidence_lease(lid)
    for lid in snap_leases:
        collision_service.release_catalog_snapshot_lease(lid)


def get_reconstruction_stats() -> Dict[str, int]:
    with _reconstruction_lock:
        return {
            "retained_reconstructions": len(_reconstruction_registry),
            "released_reconstructions": len(_released_reconstructions),
        }


def _cached_secondary_evaluator(
    secondary_record: SatelliteRecord,
    fresh_counter_ref: List[int],
    cached_counter_ref: List[int],
):
    batch_cache: "OrderedDict[Tuple[datetime, ...], Tuple[np.ndarray, np.ndarray, np.ndarray]]" = OrderedDict()
    point_cache: "OrderedDict[datetime, Tuple[np.ndarray, np.ndarray, np.ndarray]]" = OrderedDict()

    def _eval(timestamps_utc: Sequence[datetime]) -> Tuple[np.ndarray, np.ndarray, np.ndarray]:
        n_t = len(timestamps_utc)
        if n_t == 1:
            t0 = timestamps_utc[0]
            hit_p = point_cache.get(t0)
            if hit_p is not None:
                point_cache.move_to_end(t0)
                cached_counter_ref[0] += 1
                return hit_p
            batch = orbit_service.propagate_batch([secondary_record], timestamps_utc)
            res = (batch.positions_km[0], batch.velocities_km_s[0], batch.validity_mask[0])
            fresh_counter_ref[0] += 1
            point_cache[t0] = res
            while len(point_cache) > 4096:
                point_cache.popitem(last=False)
            return res

        if n_t >= 50:
            key = tuple(timestamps_utc)
            hit = batch_cache.get(key)
            if hit is not None:
                batch_cache.move_to_end(key)
                cached_counter_ref[0] += n_t
                return hit
            batch = orbit_service.propagate_batch([secondary_record], timestamps_utc)
            res = (
                batch.positions_km[0],
                batch.velocities_km_s[0],
                batch.validity_mask[0],
            )
            fresh_counter_ref[0] += n_t
            batch_cache[key] = res
            while len(batch_cache) > 64:
                batch_cache.popitem(last=False)
            return res

        batch = orbit_service.propagate_batch([secondary_record], timestamps_utc)
        fresh_counter_ref[0] += n_t
        return batch.positions_km[0], batch.velocities_km_s[0], batch.validity_mask[0]

    return _eval


def _build_composite_primary_eval(
    canonical_handle: maneuver_service.ManeuverTrajectoryHandle,
    maneuver_handle: Optional[maneuver_service.ManeuverTrajectoryHandle],
    burn_time_utc: datetime,
    use_baseline_post_burn: bool = False,
) -> Callable[[Sequence[datetime]], Tuple[np.ndarray, np.ndarray]]:
    def _eval(timestamps_utc: Sequence[datetime]) -> Tuple[np.ndarray, np.ndarray]:
        if maneuver_handle is None or burn_time_utc <= canonical_handle.context.simulation_start_utc:
            if maneuver_handle is not None:
                if use_baseline_post_burn:
                    return maneuver_handle.evaluate_baseline_batch(timestamps_utc)
                return maneuver_handle.evaluate_maneuvered_batch(timestamps_utc)
            return canonical_handle.evaluate_baseline_batch(timestamps_utc)

        n = len(timestamps_utc)
        pre_idx = [i for i, dt in enumerate(timestamps_utc) if dt < burn_time_utc]
        post_idx = [i for i, dt in enumerate(timestamps_utc) if dt >= burn_time_utc]
        pos_out = np.empty((n, 3), dtype=np.float64)
        vel_out = np.empty((n, 3), dtype=np.float64)
        if pre_idx:
            p_pre, v_pre = canonical_handle.evaluate_baseline_batch([timestamps_utc[i] for i in pre_idx])
            for k, orig_i in enumerate(pre_idx):
                pos_out[orig_i] = p_pre[k]
                vel_out[orig_i] = v_pre[k]
        if post_idx:
            post_ts = [timestamps_utc[i] for i in post_idx]
            if use_baseline_post_burn:
                p_post, v_post = maneuver_handle.evaluate_baseline_batch(post_ts)
            else:
                p_post, v_post = maneuver_handle.evaluate_maneuvered_batch(post_ts)
            for k, orig_i in enumerate(post_idx):
                pos_out[orig_i] = p_post[k]
                vel_out[orig_i] = v_post[k]
        return pos_out, vel_out

    return _eval


def _generate_stratified_candidates(
    burn_start_utc: datetime,
    burn_end_utc: datetime,
    min_dv_m_s: float,
    max_dv_m_s: float,
    profile: OptimizationSearchProfile,
    max_candidates: int,
    permitted_directions: Optional[Tuple[str, ...]],
) -> Tuple[List[Tuple[datetime, ManeuverDeltaVInput, str, float]], Tuple[str, ...]]:
    span_sec = (burn_end_utc - burn_start_utc).total_seconds()
    if span_sec <= 1e-6:
        time_fracs = [0.0]
    elif profile == OptimizationSearchProfile.EXTENDED:
        time_fracs = [0.0, 0.5, 1.0, 0.25, 0.75]
    else:
        time_fracs = [0.0, 0.5, 1.0]
    burn_times = [burn_start_utc + timedelta(seconds=span_sec * f) for f in time_fracs]

    if abs(max_dv_m_s - min_dv_m_s) <= 1e-9:
        mags = [min_dv_m_s]
    elif profile == OptimizationSearchProfile.EXTENDED:
        mags = [
            min_dv_m_s,
            0.5 * (min_dv_m_s + max_dv_m_s),
            max_dv_m_s,
            min_dv_m_s + 0.25 * (max_dv_m_s - min_dv_m_s),
            min_dv_m_s + 0.75 * (max_dv_m_s - min_dv_m_s),
        ]
    else:
        mags = [
            min_dv_m_s,
            0.5 * (min_dv_m_s + max_dv_m_s),
            max_dv_m_s,
        ]

    if permitted_directions is not None:
        dir_keys = [d for d in permitted_directions if d in _DIRECTION_MAP]
        if not dir_keys:
            raise InvalidParametersError("permitted_directions contained no recognized RTN direction keys.")
    else:
        dir_keys = list(_PURE_DIR_KEYS) + list(_COMBINED_DIR_KEYS)

    specs: List[Tuple[datetime, ManeuverDeltaVInput, str, float]] = []
    seen: Set[Tuple[str, float, float, float]] = set()

    def _add_spec(bt: datetime, dkey: str, mag: float) -> bool:
        dr, dt, dn = _DIRECTION_MAP[dkey]
        vr = dr * mag
        vt = dt * mag
        vn = dn * mag
        vec_mag = math.sqrt(vr * vr + vt * vt + vn * vn)
        if not math.isfinite(vec_mag) or vec_mag < min_dv_m_s - 1e-9 or vec_mag > max_dv_m_s + 1e-9:
            return False
        key = (bt.isoformat(), round(vr, 6), round(vt, 6), round(vn, 6))
        if key in seen:
            return False
        seen.add(key)
        specs.append(
            (
                bt,
                ManeuverDeltaVInput(radial_m_s=vr, along_track_m_s=vt, cross_track_m_s=vn),
                dkey,
                mag,
            )
        )
        return len(specs) >= max_candidates

    n_t = len(burn_times)
    n_m = len(mags)
    n_d = len(dir_keys)

    for k in range(max(n_t, n_d)):
        dkey = dir_keys[k % n_d]
        bt = burn_times[k % n_t]
        mag = mags[k % n_m]
        if _add_spec(bt, dkey, mag):
            break

    if len(specs) < max_candidates:
        for mag in mags:
            for dkey in dir_keys:
                for bt in burn_times:
                    if _add_spec(bt, dkey, mag):
                        break
                if len(specs) >= max_candidates:
                    break
            if len(specs) >= max_candidates:
                break

    omitted: List[str] = []
    covered_times = {s[0] for s in specs}
    covered_dirs = {s[2] for s in specs}
    covered_mags = {round(s[3], 6) for s in specs}
    if len(covered_times) < len(burn_times):
        omitted.append("partial_burn_timestamps")
    if any(pk not in covered_dirs for pk in _PURE_DIR_KEYS if pk in dir_keys):
        omitted.append("partial_pure_rtn_axes")
    if any(ck in dir_keys for ck in _COMBINED_DIR_KEYS) and not any(ck in covered_dirs for ck in _COMBINED_DIR_KEYS):
        omitted.append("combined_rtn_directions")
    if len(covered_mags) < len(mags):
        omitted.append("partial_delta_v_magnitudes")

    return specs, tuple(omitted)


def _classify_candidate_status(
    lw: maneuver_service.LightweightManeuverResult,
    post_ca: ClosestApproachResult,
    target_separation_km: float,
    nominal_consistent: bool,
) -> CandidateStatus:
    if (
        lw.integration_status != IntegrationStatus.COMPLETED
        or lw.numerical_diagnostics.continuous_domain_status != ContinuousDomainStatus.VALID
        or not lw.numerical_validation_passed
        or lw.suitability_status
        in {
            SimulationSuitabilityStatus.UNSUITABLE_FAILED_OR_TERMINATED,
            SimulationSuitabilityStatus.UNSUITABLE_INSUFFICIENT_VALIDATION,
        }
    ):
        return CandidateStatus.INVALID

    if (
        lw.suitability_status == SimulationSuitabilityStatus.UNSUITABLE_EXCESSIVE_DISAGREEMENT
        or post_ca.status == ClosestApproachStatus.PROPAGATION_FAILED
        or post_ca.minimum_separation_km is None
    ):
        return CandidateStatus.UNSUITABLE

    if (
        post_ca.status == ClosestApproachStatus.UNRESOLVED
        or post_ca.has_unresolved_coverage
        or post_ca.has_invalid_coverage
    ):
        return CandidateStatus.INCOMPLETE

    if lw.suitability_status == SimulationSuitabilityStatus.REQUIRES_ADDITIONAL_VALIDATION or not nominal_consistent:
        return CandidateStatus.REQUIRES_ADDITIONAL_VALIDATION

    if post_ca.minimum_separation_km >= target_separation_km:
        return CandidateStatus.SUITABLE_TARGET_MET

    return CandidateStatus.SUITABLE_BELOW_TARGET


def _compute_pareto_frontier(
    candidates: Sequence[CandidateResult],
) -> Tuple[Set[str], Tuple[ParetoFrontierEntry, ...]]:
    eligible = [c for c in candidates if _is_suitable_candidate(c)]
    pareto_ids: Set[str] = set()
    entries: List[ParetoFrontierEntry] = []
    for c in eligible:
        dv_c = c.delta_v.magnitude_m_s
        sep_c = c.post_maneuver_closest_approach.minimum_separation_km
        assert sep_c is not None
        dominated = False
        for other in eligible:
            if other.candidate_id == c.candidate_id:
                continue
            dv_o = other.delta_v.magnitude_m_s
            sep_o = other.post_maneuver_closest_approach.minimum_separation_km
            assert sep_o is not None
            if dv_o <= dv_c + 1e-12 and sep_o >= sep_c - 1e-12 and (dv_o < dv_c - 1e-12 or sep_o > sep_c + 1e-12):
                dominated = True
                break
        if not dominated:
            pareto_ids.add(c.candidate_id)
            entries.append(
                ParetoFrontierEntry(
                    candidate_id=c.candidate_id,
                    delta_v_magnitude_m_s=dv_c,
                    post_maneuver_separation_km=sep_c,
                )
            )
    entries.sort(key=lambda e: (e.delta_v_magnitude_m_s, -e.post_maneuver_separation_km, e.candidate_id))
    return pareto_ids, tuple(entries)


def optimize_avoidance_maneuver(
    request: OptimizationRequest,
    conjunction: ConjunctionEvent,
    conjunction_screening_completeness: Optional[ScreeningCompleteness] = None,
    evaluation_reference_time_utc: Optional[datetime] = None,
    dynamics_model: DynamicsModelType = DynamicsModelType.CENTRAL_PLUS_J2,
) -> OptimizationResult:
    t_wall0 = time.monotonic()

    if request.target_norad_id == request.secondary_norad_id:
        raise InvalidParametersError("target_norad_id and secondary_norad_id must differ.")
    if request.conjunction_event_id != conjunction.event_id:
        raise InvalidParametersError("request.conjunction_event_id does not match conjunction.event_id.")
    if {request.target_norad_id, request.secondary_norad_id} != {
        conjunction.object_a.norad_cat_id,
        conjunction.object_b.norad_cat_id,
    }:
        raise InvalidParametersError("Request NORAD IDs do not match conjunction objects.")
    if not (math.isfinite(request.min_delta_v_m_s) and math.isfinite(request.max_delta_v_m_s)):
        raise InvalidParametersError("Delta-v bounds must be finite.")
    if request.min_delta_v_m_s > request.max_delta_v_m_s:
        raise InvalidParametersError("min_delta_v_m_s cannot exceed max_delta_v_m_s.")
    if request.max_delta_v_m_s > config.MANEUVER_MAX_DELTA_V_M_S:
        raise InvalidParametersError(
            f"max_delta_v_m_s ({request.max_delta_v_m_s}) exceeds MANEUVER_MAX_DELTA_V_M_S ({config.MANEUVER_MAX_DELTA_V_M_S})."
        )
    if not math.isfinite(request.target_separation_km) or request.target_separation_km <= 0.0:
        raise InvalidParametersError("target_separation_km must be finite and > 0.")
    if request.evaluation_horizon_hours > config.MANEUVER_MAX_HORIZON_HOURS:
        raise InvalidParametersError("evaluation_horizon_hours exceeds MANEUVER_MAX_HORIZON_HOURS.")

    burn_start = normalize_utc_timestamp(request.burn_window_start_utc)
    burn_end = normalize_utc_timestamp(request.burn_window_end_utc)
    conj_tca = normalize_utc_timestamp(conjunction.tca_utc)
    if burn_end < burn_start:
        raise InvalidParametersError("burn_window_end_utc cannot precede burn_window_start_utc.")
    if burn_end >= conj_tca:
        raise InvalidParametersError("burn_window_end_utc must be strictly earlier than conjunction TCA.")

    if evaluation_reference_time_utc is not None:
        eval_ref = normalize_utc_timestamp(evaluation_reference_time_utc)
    elif orbit_service.KESSLER_DEMO_REFERENCE_TIME is not None:
        eval_ref = normalize_utc_timestamp(orbit_service.KESSLER_DEMO_REFERENCE_TIME)
    else:
        eval_ref = datetime.now(timezone.utc)

    if burn_start < eval_ref:
        raise InvalidParametersError("burn_window_start_utc cannot precede evaluation_reference_time_utc.")
    if (burn_start - eval_ref).total_seconds() < request.lead_time_seconds - 1e-6:
        raise InvalidParametersError("burn_window_start_utc violates requested minimum lead_time_seconds.")

    post_tca_hours = config.MANEUVER_DEFAULT_POST_TCA_HOURS
    min_end_for_tca = conj_tca + timedelta(hours=post_tca_hours)
    req_end_from_burn = burn_end + timedelta(hours=request.evaluation_horizon_hours)
    obs_start = burn_start
    obs_end = max(req_end_from_burn, min_end_for_tca)
    canonical_horizon_hours = (obs_end - obs_start).total_seconds() / 3600.0
    if canonical_horizon_hours > config.MANEUVER_MAX_HORIZON_HOURS:
        raise InvalidParametersError(
            f"Required evaluation horizon ({canonical_horizon_hours:.2f}h) exceeds MANEUVER_MAX_HORIZON_HOURS."
        )

    eff_max_candidates = min(
        request.max_candidates,
        config.OPTIMIZATION_EXTENDED_MAX_CANDIDATES
        if request.search_profile == OptimizationSearchProfile.EXTENDED
        else config.OPTIMIZATION_DEFAULT_MAX_CANDIDATES,
    )
    eff_wall_limit = request.max_wall_clock_seconds
    eff_num_budget = (
        request.max_total_numerical_evaluations
        if request.max_total_numerical_evaluations is not None
        else config.OPTIMIZATION_MAX_TOTAL_NUMERICAL_EVALS
    )

    opt_id = uuid.uuid4().hex[:16]
    created_contexts: List[ImmutableSimulationContext] = []
    open_handles: List[maneuver_service.ManeuverTrajectoryHandle] = []
    warnings: List[str] = []

    num_dyn_evals = [0]
    ca_evals = [0]
    ca_subdivs = [0]
    base_assess_evals = [0]
    fresh_sec_evals = [0]
    cached_sec_evals = [0]
    peak_mem_bytes = [maneuver_service.get_resource_stats()["total_engine_owned_bytes"]]

    def _track_mem() -> None:
        cur = maneuver_service.get_resource_stats()["total_engine_owned_bytes"]
        if cur > peak_mem_bytes[0]:
            peak_mem_bytes[0] = cur

    def _total_work_used() -> int:
        return num_dyn_evals[0] + ca_evals[0] + base_assess_evals[0]

    canonical_handle: Optional[maneuver_service.ManeuverTrajectoryHandle] = None
    opt_snap_lease: Optional[str] = None
    try:
        canonical_ctx, _ = maneuver_service.build_simulation_context(
            target_norad_id=request.target_norad_id,
            maneuver_time_utc=obs_start,
            horizon_hours=canonical_horizon_hours,
            evaluation_reference_time_utc=eval_ref,
            dynamics_model=dynamics_model,
            conjunction=conjunction,
            conjunction_screening_completeness=conjunction_screening_completeness,
            post_tca_observation_hours=post_tca_hours,
        )
        created_contexts.append(canonical_ctx)
        if collision_service.get_catalog_snapshot(canonical_ctx.dataset_id, canonical_ctx.dataset_metadata_digest) is None:
            from app.services import satellite_service
            from app.models.satellite import SatelliteCategory

            rec_by_cat, w_by_cat, o_by_cat, off_m, _ = satellite_service.capture_dataset_snapshot_with_token()
            all_d: Dict[int, SatelliteRecord] = {}
            for c_cat in SatelliteCategory:
                for r in rec_by_cat.get(c_cat, []):
                    if r.norad_cat_id not in all_d:
                        all_d[r.norad_cat_id] = r
            sel_all = sorted(all_d.values(), key=lambda x: (x.norad_cat_id, x.category.value))
            if collision_service.compute_dataset_id(sel_all) != canonical_ctx.dataset_id:
                raise InvalidParametersError("Dataset changed while capturing bound catalog snapshot.")
            snap_w = []
            for c_cat in SatelliteCategory:
                for w in w_by_cat.get(c_cat, []):
                    if w not in snap_w:
                        snap_w.append(w)
            used_o = [o_by_cat.get(c_cat, satellite_service.DataSourceStatus.UNAVAILABLE) for c_cat in SatelliteCategory if rec_by_cat.get(c_cat)]
            d_stat = satellite_service.DataSourceStatus.UNAVAILABLE
            for p_stat in (
                satellite_service.DataSourceStatus.DEMONSTRATION,
                satellite_service.DataSourceStatus.STALE,
                satellite_service.DataSourceStatus.PERSISTED,
                satellite_service.DataSourceStatus.LIVE,
            ):
                if p_stat in used_o:
                    d_stat = p_stat
                    break
            miss_c = any(not rec_by_cat.get(c_cat) for c_cat in satellite_service._cache)
            _, _, opt_snap_lease = collision_service.register_catalog_snapshot(
                canonical_ctx.dataset_id,
                canonical_ctx.dataset_metadata_digest,
                sel_all,
                d_stat,
                miss_c,
                off_m,
                snap_w,
            )
        else:
            opt_snap_lease = collision_service.acquire_catalog_snapshot_lease(
                canonical_ctx.dataset_id, canonical_ctx.dataset_metadata_digest
            )
        assert canonical_ctx.secondary_record_snapshot is not None
        secondary_record = maneuver_service._frozen_snapshot_to_record(canonical_ctx.secondary_record_snapshot)
        sec_eval = _cached_secondary_evaluator(secondary_record, fresh_sec_evals, cached_sec_evals)

        base_lw = maneuver_service.simulate_impulsive_maneuver_lightweight(
            canonical_ctx, ManeuverDeltaVInput(), ManeuverCapabilityStatus.UNVERIFIED_HYPOTHETICAL
        )
        base_assess_evals[0] += base_lw.baseline_solver_evaluations
        _track_mem()
        canonical_handle = base_lw.trajectory_handle
        if canonical_handle is not None:
            open_handles.append(canonical_handle)

        if base_lw.integration_status != IntegrationStatus.COMPLETED or canonical_handle is None:
            return OptimizationResult(
                optimization_id=opt_id,
                status=OptimizationStatus.FAILED,
                baseline_and_assessment_evaluations=base_assess_evals[0],
                total_computation_time_seconds=time.monotonic() - t_wall0,
                peak_engine_owned_bytes=peak_mem_bytes[0],
                search_profile_used=request.search_profile,
                maneuver_algorithm_version=maneuver_service.MANEUVER_ALGORITHM_VERSION,
                algorithm_version=OPTIMIZATION_ALGORITHM_VERSION,
                warnings=("Nominal baseline integration failed.",),
                scientific_limitations=_OPTIMIZATION_LIMITATIONS,
            )

        base_ca = find_closest_approach(
            primary_eval=canonical_handle.evaluate_baseline_batch,
            secondary_eval_with_mask=sec_eval,
            window_start_utc=obs_start,
            window_end_utc=obs_end,
            initial_scan_points=config.OPTIMIZATION_CA_INITIAL_SCAN_POINTS,
            max_refinement_iterations=config.OPTIMIZATION_CA_MAX_REFINEMENT_ITERS,
            time_tolerance_seconds=config.OPTIMIZATION_CA_TIME_TOLERANCE_SECONDS,
            max_function_evaluations=config.OPTIMIZATION_CA_MAX_FUNCTION_EVALS,
            required_boundary_times_utc=[conj_tca],
            heuristic_accel_bound_km_s2=config.SECONDARY_HEURISTIC_ACCEL_BOUND_KM_S2,
            target_separation_km=request.target_separation_km,
        )
        ca_evals[0] += base_ca.function_evaluations
        ca_subdivs[0] += base_ca.subdivisions_performed

        specs_phase1, omitted_dims = _generate_stratified_candidates(
            burn_start,
            burn_end,
            request.min_delta_v_m_s,
            request.max_delta_v_m_s,
            request.search_profile,
            eff_max_candidates,
            request.permitted_directions,
        )

        distinct_burns = sorted({bt for bt, _, _, _ in specs_phase1})
        if not distinct_burns:
            distinct_burns = [burn_start]

        ctx_by_burn: Dict[datetime, ImmutableSimulationContext] = {}
        consistency_by_burn: Dict[datetime, BurnTimeConsistencyRecord] = {}
        cross_sep_dis_max = 0.0
        cross_tca_dis_max = 0.0
        cross_pos_dis_max = 0.0

        for bt in distinct_burns:
            if bt == obs_start:
                ctx_by_burn[bt] = canonical_ctx
                consistency_by_burn[bt] = BurnTimeConsistencyRecord(
                    burn_time_utc=bt,
                    position_diff_at_burn_km=0.0,
                    velocity_diff_at_burn_km_s=0.0,
                    max_shared_position_diff_km=0.0,
                    local_nominal_separation_km=base_ca.minimum_separation_km,
                    local_nominal_tca_utc=base_ca.tca_utc,
                    separation_disagreement_km=0.0,
                    tca_disagreement_seconds=0.0,
                    consistent=True,
                )
                continue

            b_hor_h = (obs_end - bt).total_seconds() / 3600.0
            b_ctx, _ = maneuver_service.build_simulation_context(
                target_norad_id=request.target_norad_id,
                maneuver_time_utc=bt,
                horizon_hours=b_hor_h,
                evaluation_reference_time_utc=eval_ref,
                dynamics_model=dynamics_model,
                conjunction=conjunction,
                conjunction_screening_completeness=conjunction_screening_completeness,
                post_tca_observation_hours=post_tca_hours,
            )
            ctx_by_burn[bt] = b_ctx
            created_contexts.append(b_ctx)

            b_lw = maneuver_service.simulate_impulsive_maneuver_lightweight(
                b_ctx, ManeuverDeltaVInput(), ManeuverCapabilityStatus.UNVERIFIED_HYPOTHETICAL
            )
            base_assess_evals[0] += b_lw.baseline_solver_evaluations
            _track_mem()
            try:
                if b_lw.trajectory_handle is None or b_lw.integration_status != IntegrationStatus.COMPLETED:
                    consistency_by_burn[bt] = BurnTimeConsistencyRecord(
                        burn_time_utc=bt,
                        position_diff_at_burn_km=float("inf"),
                        velocity_diff_at_burn_km_s=float("inf"),
                        max_shared_position_diff_km=float("inf"),
                        consistent=False,
                    )
                    warnings.append(f"Local nominal baseline failed at burn timestamp {bt.isoformat()}.")
                    continue

                shared_ts = [
                    bt + timedelta(seconds=((obs_end - bt).total_seconds() * k) / 24.0) for k in range(25)
                ]
                p_can, v_can = canonical_handle.evaluate_baseline_batch(shared_ts)
                p_loc, v_loc = b_lw.trajectory_handle.evaluate_baseline_batch(shared_ts)
                pos_diffs = np.linalg.norm(p_can - p_loc, axis=1)
                pos_at_burn = float(pos_diffs[0])
                vel_at_burn = float(np.linalg.norm(v_can[0] - v_loc[0]))
                max_shared_pos = float(np.max(pos_diffs))

                comp_eval = _build_composite_primary_eval(
                    canonical_handle, b_lw.trajectory_handle, bt, use_baseline_post_burn=True
                )
                loc_ca = find_closest_approach(
                    primary_eval=comp_eval,
                    secondary_eval_with_mask=sec_eval,
                    window_start_utc=obs_start,
                    window_end_utc=obs_end,
                    initial_scan_points=config.OPTIMIZATION_CA_INITIAL_SCAN_POINTS,
                    max_refinement_iterations=config.OPTIMIZATION_CA_MAX_REFINEMENT_ITERS,
                    time_tolerance_seconds=config.OPTIMIZATION_CA_TIME_TOLERANCE_SECONDS,
                    max_function_evaluations=config.OPTIMIZATION_CA_MAX_FUNCTION_EVALS,
                    required_boundary_times_utc=[bt, conj_tca],
                    heuristic_accel_bound_km_s2=config.SECONDARY_HEURISTIC_ACCEL_BOUND_KM_S2,
                )
                ca_evals[0] += loc_ca.function_evaluations
                ca_subdivs[0] += loc_ca.subdivisions_performed

                sep_dis = (
                    abs(base_ca.minimum_separation_km - loc_ca.minimum_separation_km)
                    if (base_ca.minimum_separation_km is not None and loc_ca.minimum_separation_km is not None)
                    else None
                )
                tca_dis = (
                    abs((base_ca.tca_utc - loc_ca.tca_utc).total_seconds())
                    if (base_ca.tca_utc is not None and loc_ca.tca_utc is not None)
                    else None
                )
                is_cons = (
                    max_shared_pos <= config.OPTIMIZATION_CROSS_BURN_POS_TOL_KM
                    and (sep_dis is not None and sep_dis <= config.OPTIMIZATION_CROSS_BURN_SEP_TOL_KM)
                    and (tca_dis is not None and tca_dis <= config.OPTIMIZATION_CROSS_BURN_TCA_TOL_SECONDS)
                )
                cross_pos_dis_max = max(cross_pos_dis_max, max_shared_pos)
                if sep_dis is not None:
                    cross_sep_dis_max = max(cross_sep_dis_max, sep_dis)
                if tca_dis is not None:
                    cross_tca_dis_max = max(cross_tca_dis_max, tca_dis)

                if not is_cons:
                    warnings.append(
                        f"Cross-burn baseline inconsistency at {bt.isoformat()} "
                        f"(max_pos={max_shared_pos:.4f} km, sep_diff={sep_dis}, tca_diff={tca_dis})."
                    )

                consistency_by_burn[bt] = BurnTimeConsistencyRecord(
                    burn_time_utc=bt,
                    position_diff_at_burn_km=pos_at_burn,
                    velocity_diff_at_burn_km_s=vel_at_burn,
                    max_shared_position_diff_km=max_shared_pos,
                    local_nominal_separation_km=loc_ca.minimum_separation_km,
                    local_nominal_tca_utc=loc_ca.tca_utc,
                    separation_disagreement_km=sep_dis,
                    tca_disagreement_seconds=tca_dis,
                    consistent=is_cons,
                )
            finally:
                if b_lw.trajectory_handle is not None:
                    b_lw.trajectory_handle.release()

        nominal_ref = NominalEncounterReference(
            baseline_closest_approach=base_ca,
            evaluation_window_start_utc=obs_start,
            evaluation_window_end_utc=obs_end,
            baseline_integration_status=base_lw.integration_status,
            baseline_suitability_status=base_lw.suitability_status,
            secondary_norad_id=request.secondary_norad_id,
            original_sgp4_tca_utc=conj_tca,
            original_sgp4_separation_km=conjunction.minimum_separation_km,
            baseline_function_evaluations=base_ca.function_evaluations,
            cross_burn_max_separation_disagreement_km=cross_sep_dis_max,
            cross_burn_max_tca_disagreement_seconds=cross_tca_dis_max,
            cross_burn_max_position_disagreement_km=cross_pos_dis_max,
            burn_time_consistency=tuple(consistency_by_burn[bt] for bt in distinct_burns),
        )

        if base_ca.minimum_separation_km is None or base_ca.status == ClosestApproachStatus.PROPAGATION_FAILED:
            return OptimizationResult(
                optimization_id=opt_id,
                status=OptimizationStatus.FAILED,
                nominal_reference=nominal_ref,
                baseline_and_assessment_evaluations=base_assess_evals[0],
                closest_approach_evaluations=ca_evals[0],
                closest_approach_subdivisions=ca_subdivs[0],
                cached_secondary_evaluations=cached_sec_evals[0],
                fresh_secondary_evaluations=fresh_sec_evals[0],
                total_function_evaluations=_total_work_used(),
                total_computation_time_seconds=time.monotonic() - t_wall0,
                peak_engine_owned_bytes=peak_mem_bytes[0],
                search_profile_used=request.search_profile,
                maneuver_algorithm_version=maneuver_service.MANEUVER_ALGORITHM_VERSION,
                algorithm_version=OPTIMIZATION_ALGORITHM_VERSION,
                warnings=tuple(warnings) + ("Nominal baseline closest-approach calculation failed.",),
                scientific_limitations=_OPTIMIZATION_LIMITATIONS,
            )

        nom_sep_km = base_ca.minimum_separation_km
        nominal_valid_for_noneed = (
            base_lw.suitability_status == SimulationSuitabilityStatus.SUITABLE_FOR_FURTHER_ASSESSMENT
            and base_ca.status
            in {
                ClosestApproachStatus.CONVERGED,
                ClosestApproachStatus.BOUNDARY_MINIMUM,
                ClosestApproachStatus.MULTIPLE_MINIMA,
            }
            and not base_ca.has_unresolved_coverage
            and not base_ca.has_invalid_coverage
        )
        if nominal_valid_for_noneed and nom_sep_km >= request.target_separation_km:
            return OptimizationResult(
                optimization_id=opt_id,
                status=OptimizationStatus.NO_MANEUVER_NEEDED,
                nominal_reference=nominal_ref,
                baseline_and_assessment_evaluations=base_assess_evals[0],
                closest_approach_evaluations=ca_evals[0],
                closest_approach_subdivisions=ca_subdivs[0],
                cached_secondary_evaluations=cached_sec_evals[0],
                fresh_secondary_evaluations=fresh_sec_evals[0],
                total_function_evaluations=_total_work_used(),
                total_computation_time_seconds=time.monotonic() - t_wall0,
                peak_engine_owned_bytes=peak_mem_bytes[0],
                search_profile_used=request.search_profile,
                maneuver_algorithm_version=maneuver_service.MANEUVER_ALGORITHM_VERSION,
                algorithm_version=OPTIMIZATION_ALGORITHM_VERSION,
                warnings=tuple(warnings),
                scientific_limitations=_OPTIMIZATION_LIMITATIONS,
            )

        raw_candidates: List[CandidateResult] = []
        reconstructions_by_id: Dict[str, FinalistReconstructionRecord] = {}
        budget_exhausted = False
        completed_count = 0
        failed_or_incomplete_count = 0

        def _evaluate_spec(bt: datetime, dv_in: ManeuverDeltaVInput) -> Optional[CandidateResult]:
            nonlocal budget_exhausted, completed_count, failed_or_incomplete_count
            if (time.monotonic() - t_wall0) >= eff_wall_limit:
                budget_exhausted = True
                warnings.append("Global optimization wall-clock budget reached.")
                return None
            if _total_work_used() >= eff_num_budget:
                budget_exhausted = True
                warnings.append("Global optimization numerical evaluation budget reached.")
                return None

            t_c0 = time.monotonic()
            b_ctx = ctx_by_burn[bt]
            lw = maneuver_service.simulate_impulsive_maneuver_lightweight(
                b_ctx, dv_in, ManeuverCapabilityStatus.UNVERIFIED_HYPOTHETICAL
            )
            num_dyn_evals[0] += lw.maneuvered_solver_evaluations
            _track_mem()
            try:
                if lw.is_valid_for_candidate_assessment() and lw.trajectory_handle is not None:
                    comp_eval = _build_composite_primary_eval(canonical_handle, lw.trajectory_handle, bt)
                    post_ca = find_closest_approach(
                        primary_eval=comp_eval,
                        secondary_eval_with_mask=sec_eval,
                        window_start_utc=obs_start,
                        window_end_utc=obs_end,
                        initial_scan_points=config.OPTIMIZATION_CA_INITIAL_SCAN_POINTS,
                        max_refinement_iterations=config.OPTIMIZATION_CA_MAX_REFINEMENT_ITERS,
                        time_tolerance_seconds=config.OPTIMIZATION_CA_TIME_TOLERANCE_SECONDS,
                        max_function_evaluations=config.OPTIMIZATION_CA_MAX_FUNCTION_EVALS,
                        required_boundary_times_utc=[bt, conj_tca],
                        heuristic_accel_bound_km_s2=config.SECONDARY_HEURISTIC_ACCEL_BOUND_KM_S2,
                        target_separation_km=request.target_separation_km,
                    )
                    ca_evals[0] += post_ca.function_evaluations
                    ca_subdivs[0] += post_ca.subdivisions_performed
                else:
                    post_ca = ClosestApproachResult(
                        status=ClosestApproachStatus.PROPAGATION_FAILED,
                        refinement_iterations=0,
                        function_evaluations=0,
                        has_invalid_coverage=True,
                        coverage_note="Candidate maneuver simulation failed or was unsuitable for assessment.",
                        warnings=("Maneuver simulation failed or was unsuitable for assessment.",),
                    )

                cons_rec = consistency_by_burn[bt]
                cand_status = _classify_candidate_status(
                    lw, post_ca, request.target_separation_km, cons_rec.consistent
                )
                if cand_status in {
                    CandidateStatus.SUITABLE_TARGET_MET,
                    CandidateStatus.SUITABLE_BELOW_TARGET,
                    CandidateStatus.REQUIRES_ADDITIONAL_VALIDATION,
                }:
                    completed_count += 1
                else:
                    failed_or_incomplete_count += 1

                cand_id = hashlib.sha256(
                    f"{OPTIMIZATION_ALGORITHM_VERSION}|{b_ctx.context_id}|{lw.simulation_id}".encode("utf-8")
                ).hexdigest()[:12]

                post_sep = post_ca.minimum_separation_km
                if post_sep is not None:
                    imp_km: Optional[float] = post_sep - nom_sep_km
                    imp_frac: Optional[float] = (imp_km / nom_sep_km) if nom_sep_km > 1e-9 else None
                else:
                    imp_km = None
                    imp_frac = None

                cand = CandidateResult(
                    candidate_id=cand_id,
                    burn_time_utc=bt,
                    delta_v=lw.delta_v,
                    post_maneuver_closest_approach=post_ca,
                    nominal_reference_separation_km=nom_sep_km,
                    separation_improvement_km=imp_km,
                    separation_improvement_fraction=imp_frac,
                    integration_status=lw.integration_status,
                    continuous_domain_status=lw.numerical_diagnostics.continuous_domain_status,
                    suitability_status=lw.suitability_status,
                    candidate_status=cand_status,
                    nominal_consistency_passed=cons_rec.consistent,
                    nominal_pos_diff_at_burn_km=cons_rec.position_diff_at_burn_km,
                    nominal_separation_disagreement_km=cons_rec.separation_disagreement_km,
                    is_pareto_optimal=False,
                    not_yet_secondary_screened=True,
                    function_evaluations=post_ca.function_evaluations,
                    computation_time_seconds=time.monotonic() - t_c0,
                    warnings=lw.warnings + post_ca.warnings,
                )
                raw_candidates.append(cand)

                assert b_ctx.secondary_record_snapshot is not None
                assert b_ctx.conjunction_event_id is not None
                assert b_ctx.conjunction_evidence_id is not None
                assert b_ctx.conjunction_original_tca_utc is not None
                assert b_ctx.conjunction_original_separation_km is not None
                assert b_ctx.conjunction_post_tca_observation_hours is not None

                rec_id = uuid.uuid4().hex[:16]
                reconstructions_by_id[cand_id] = FinalistReconstructionRecord(
                    reconstruction_id=rec_id,
                    candidate_id=cand_id,
                    dataset_id=b_ctx.dataset_id,
                    dataset_metadata_digest=b_ctx.dataset_metadata_digest,
                    dataset_token_digest=b_ctx.dataset_token_digest,
                    target_record_snapshot=b_ctx.target_record_snapshot,
                    secondary_record_snapshot=b_ctx.secondary_record_snapshot,
                    conjunction_event_id=b_ctx.conjunction_event_id,
                    conjunction_evidence_id=b_ctx.conjunction_evidence_id,
                    conjunction_original_tca_utc=b_ctx.conjunction_original_tca_utc,
                    conjunction_original_separation_km=b_ctx.conjunction_original_separation_km,
                    conjunction_post_tca_observation_hours=b_ctx.conjunction_post_tca_observation_hours,
                    conjunction_refinement_status=b_ctx.conjunction_refinement_status,
                    conjunction_screening_completeness=b_ctx.conjunction_screening_completeness,
                    evaluation_reference_time_utc=b_ctx.evaluation_reference_time_utc,
                    burn_time_utc=bt,
                    observation_start_utc=b_ctx.simulation_start_utc,
                    observation_end_utc=b_ctx.simulation_end_utc,
                    canonical_observation_start_utc=obs_start,
                    canonical_observation_end_utc=obs_end,
                    canonical_initial_state=canonical_ctx.initial_pre_maneuver_state,
                    canonical_dynamics=canonical_ctx.dynamics,
                    canonical_solver_settings=canonical_ctx.solver_settings,
                    bound_target_separation_km=request.target_separation_km,
                    initial_pre_maneuver_state=b_ctx.initial_pre_maneuver_state,
                    delta_v=lw.delta_v,
                    dynamics=b_ctx.dynamics,
                    solver_settings=b_ctx.solver_settings,
                    reliability_config=b_ctx.reliability_config,
                    simulation_id=lw.simulation_id,
                    maneuver_algorithm_version=maneuver_service.MANEUVER_ALGORITHM_VERSION,
                    optimization_algorithm_version=OPTIMIZATION_ALGORITHM_VERSION,
                    post_maneuver_closest_approach=post_ca,
                    model_disagreement=lw.model_disagreement,
                    numerical_diagnostics=lw.numerical_diagnostics,
                    suitability_status=lw.suitability_status,
                    candidate_status=cand_status,
                    not_yet_secondary_screened=True,
                    expires_at_utc=datetime.now(timezone.utc)
                    + timedelta(seconds=config.OPTIMIZATION_RECONSTRUCTION_TTL_SECONDS),
                )
                return cand
            finally:
                if lw.trajectory_handle is not None:
                    lw.trajectory_handle.release()

        evaluated_specs = 0
        for bt, dv_in, _, _ in specs_phase1:
            if _evaluate_spec(bt, dv_in) is None:
                break
            evaluated_specs += 1

        unprocessed_count = max(0, len(specs_phase1) - evaluated_specs)

        if not budget_exhausted and len(raw_candidates) < eff_max_candidates and raw_candidates:
            promising = sorted(
                [c for c in raw_candidates if c.separation_improvement_km is not None],
                key=lambda c: (-c.separation_improvement_km, c.delta_v.magnitude_m_s),
            )[:2]
            seen_ref = {
                (
                    c.burn_time_utc.isoformat(),
                    round(c.delta_v.radial_m_s, 6),
                    round(c.delta_v.along_track_m_s, 6),
                    round(c.delta_v.cross_track_m_s, 6),
                )
                for c in raw_candidates
            }
            for p_cand in promising:
                if len(raw_candidates) >= eff_max_candidates or budget_exhausted:
                    break
                for scale in (0.75, 1.25):
                    if len(raw_candidates) >= eff_max_candidates or budget_exhausted:
                        break
                    vr = p_cand.delta_v.radial_m_s * scale
                    vt = p_cand.delta_v.along_track_m_s * scale
                    vn = p_cand.delta_v.cross_track_m_s * scale
                    vmag = math.sqrt(vr * vr + vt * vt + vn * vn)
                    if vmag < request.min_delta_v_m_s or vmag > request.max_delta_v_m_s:
                        continue
                    r_key = (p_cand.burn_time_utc.isoformat(), round(vr, 6), round(vt, 6), round(vn, 6))
                    if r_key in seen_ref:
                        continue
                    seen_ref.add(r_key)
                    if _evaluate_spec(
                        p_cand.burn_time_utc,
                        ManeuverDeltaVInput(radial_m_s=vr, along_track_m_s=vt, cross_track_m_s=vn),
                    ) is None:
                        unprocessed_count += 1
                        break

        pareto_ids, pareto_frontier = _compute_pareto_frontier(raw_candidates)
        final_candidates = tuple(
            c.model_copy(update={"is_pareto_optimal": c.candidate_id in pareto_ids})
            for c in raw_candidates
        )

        suitable_all = [c for c in final_candidates if _is_suitable_candidate(c)]
        target_met = [c for c in final_candidates if _is_target_met_suitable(c)]

        selected_min_dv: Optional[CandidateResult] = None
        if target_met:
            selected_min_dv = min(
                target_met,
                key=lambda c: (
                    c.delta_v.magnitude_m_s,
                    -(c.post_maneuver_closest_approach.minimum_separation_km or 0.0),
                    c.burn_time_utc,
                    c.candidate_id,
                ),
            )

        selected_max_sep: Optional[CandidateResult] = None
        if suitable_all:
            selected_max_sep = max(
                suitable_all,
                key=lambda c: (
                    c.post_maneuver_closest_approach.minimum_separation_km or 0.0,
                    -c.delta_v.magnitude_m_s,
                    c.candidate_id,
                ),
            )

        selected_balanced: Optional[CandidateResult] = None
        pareto_pool = [c for c in (target_met if target_met else suitable_all) if c.is_pareto_optimal]
        if pareto_pool:
            min_dv_p = min(c.delta_v.magnitude_m_s for c in pareto_pool)
            max_dv_p = max(c.delta_v.magnitude_m_s for c in pareto_pool)
            min_sep_p = min(c.post_maneuver_closest_approach.minimum_separation_km or 0.0 for c in pareto_pool)
            max_sep_p = max(c.post_maneuver_closest_approach.minimum_separation_km or 0.0 for c in pareto_pool)
            dv_span = max(1e-9, max_dv_p - min_dv_p)
            sep_span = max(1e-9, max_sep_p - min_sep_p)
            selected_balanced = max(
                pareto_pool,
                key=lambda c: (
                    ((c.post_maneuver_closest_approach.minimum_separation_km or 0.0) - min_sep_p) / sep_span
                    - (c.delta_v.magnitude_m_s - min_dv_p) / dv_span,
                    -c.delta_v.magnitude_m_s,
                    c.candidate_id,
                ),
            )

        selected_below: Optional[CandidateResult] = None
        if selected_min_dv is None:
            below_pool = [c for c in suitable_all if c.candidate_status == CandidateStatus.SUITABLE_BELOW_TARGET]
            if below_pool:
                selected_below = max(
                    below_pool,
                    key=lambda c: (
                        c.post_maneuver_closest_approach.minimum_separation_km or 0.0,
                        -c.delta_v.magnitude_m_s,
                        c.candidate_id,
                    ),
                )

        finalist_ids: List[str] = []
        for sel in (selected_min_dv, selected_balanced, selected_max_sep):
            if sel is not None and sel.candidate_id not in finalist_ids:
                finalist_ids.append(sel.candidate_id)
        for p_entry in pareto_frontier:
            if len(finalist_ids) >= config.OPTIMIZATION_FINALIST_COUNT:
                break
            if p_entry.candidate_id not in finalist_ids:
                finalist_ids.append(p_entry.candidate_id)

        finalists = tuple(reconstructions_by_id[cid] for cid in finalist_ids if cid in reconstructions_by_id)
        for f_rec in finalists:
            _register_finalist_reconstruction(f_rec)

        if budget_exhausted or unprocessed_count > 0:
            opt_status = OptimizationStatus.PARTIAL_SEARCH
        elif selected_min_dv is not None:
            opt_status = OptimizationStatus.SUITABLE_CANDIDATES_FOUND
        elif final_candidates:
            opt_status = OptimizationStatus.NO_SUITABLE_CANDIDATE
        else:
            opt_status = OptimizationStatus.FAILED

        t_clean0 = time.monotonic()
        for h in open_handles:
            h.release()
        open_handles.clear()
        for ctx in created_contexts:
            maneuver_service.release_simulation_context(ctx)
        created_contexts.clear()
        cleanup_sec = time.monotonic() - t_clean0

        return OptimizationResult(
            optimization_id=opt_id,
            status=opt_status,
            nominal_reference=nominal_ref,
            candidates_generated=len(specs_phase1),
            candidates_evaluated=len(final_candidates),
            candidates_completed=completed_count,
            candidates_failed_or_incomplete=failed_or_incomplete_count,
            candidates_unprocessed=unprocessed_count,
            candidates_suitable=len(target_met),
            candidates_pareto_optimal=len(pareto_ids),
            pareto_frontier=pareto_frontier,
            selected_min_dv=selected_min_dv,
            selected_max_separation=selected_max_sep,
            selected_balanced=selected_balanced,
            selected_below_target=selected_below,
            all_candidates=final_candidates,
            finalist_reconstructions=finalists,
            numerical_dynamics_evaluations=num_dyn_evals[0],
            closest_approach_evaluations=ca_evals[0],
            closest_approach_subdivisions=ca_subdivs[0],
            baseline_and_assessment_evaluations=base_assess_evals[0],
            cached_secondary_evaluations=cached_sec_evals[0],
            fresh_secondary_evaluations=fresh_sec_evals[0],
            total_function_evaluations=_total_work_used(),
            total_computation_time_seconds=time.monotonic() - t_wall0,
            cleanup_time_seconds=cleanup_sec,
            peak_engine_owned_bytes=peak_mem_bytes[0],
            search_profile_used=request.search_profile,
            global_budget_exhausted=budget_exhausted,
            omitted_dimensions=omitted_dims,
            maneuver_algorithm_version=maneuver_service.MANEUVER_ALGORITHM_VERSION,
            algorithm_version=OPTIMIZATION_ALGORITHM_VERSION,
            warnings=tuple(warnings),
            scientific_limitations=_OPTIMIZATION_LIMITATIONS,
        )
    finally:
        if opt_snap_lease is not None:
            collision_service.release_catalog_snapshot_lease(opt_snap_lease)
        for h in open_handles:
            h.release()
        for ctx in created_contexts:
            maneuver_service.release_simulation_context(ctx)


def reconstruct_finalist_trajectory(
    record: FinalistReconstructionRecord,
    evaluation_timestamps_utc: Optional[Sequence[datetime]] = None,
) -> ReconstructedFinalistResult:
    if record.maneuver_algorithm_version != maneuver_service.MANEUVER_ALGORITHM_VERSION:
        raise InvalidParametersError("Finalist reconstruction maneuver_algorithm_version mismatch.")
    if record.optimization_algorithm_version != OPTIMIZATION_ALGORITHM_VERSION:
        raise InvalidParametersError("Finalist reconstruction optimization_algorithm_version mismatch.")

    now_utc = datetime.now(timezone.utc)
    if now_utc > normalize_utc_timestamp(record.expires_at_utc):
        raise InvalidParametersError("Finalist reconstruction record has expired.")

    with _reconstruction_lock:
        if record.reconstruction_id in _released_reconstructions and record.reconstruction_id not in _reconstruction_registry:
            raise InvalidParametersError("Finalist reconstruction record has been released.")
        entry = _reconstruction_registry.get(record.reconstruction_id)
        if entry is None:
            raise InvalidParametersError("Finalist reconstruction record is not active in controlled registry.")
        stored_rec, lease_id, _, _ = entry
        if stored_rec != record:
            raise InvalidParametersError("Finalist reconstruction record integrity mismatch.")

    if not lease_id:
        raise InvalidParametersError("Finalist reconstruction record lacks an active trusted evidence lease.")

    evidence = collision_service.verify_trusted_conjunction_evidence(
        record.conjunction_evidence_id,
        record.dataset_id,
        record.dataset_metadata_digest,
        record.conjunction_event_id,
        record.conjunction_original_tca_utc,
        record.conjunction_original_separation_km,
        record.target_record_snapshot.norad_cat_id,
        record.secondary_record_snapshot.norad_cat_id,
    )
    ev_a, ev_b = evidence.materialize_records()
    ev_t = ev_a if ev_a.norad_cat_id == record.target_record_snapshot.norad_cat_id else ev_b
    ev_s = ev_b if ev_a.norad_cat_id == record.target_record_snapshot.norad_cat_id else ev_a
    if tuple(sorted((str(k), str(v)) for k, v in ev_t.raw_omm.items())) != record.target_record_snapshot.raw_omm_items:
        raise InvalidParametersError("Target snapshot does not match trusted evidence.")
    if tuple(sorted((str(k), str(v)) for k, v in ev_s.raw_omm.items())) != record.secondary_record_snapshot.raw_omm_items:
        raise InvalidParametersError("Secondary snapshot does not match trusted evidence.")

    c_s0 = record.canonical_initial_state
    c_r0 = np.array([c_s0.position_gcrs_km.x_km, c_s0.position_gcrs_km.y_km, c_s0.position_gcrs_km.z_km], dtype=np.float64)
    c_v0 = np.array(
        [c_s0.velocity_gcrs_km_s.vx_km_s, c_s0.velocity_gcrs_km_s.vy_km_s, c_s0.velocity_gcrs_km_s.vz_km_s],
        dtype=np.float64,
    )
    c_k = np.array(record.canonical_dynamics.earth_symmetry_axis_gcrs, dtype=np.float64)
    c_dur = (record.canonical_observation_end_utc - record.canonical_observation_start_utc).total_seconds()
    canon_sol = integrate_orbit_dop853(
        start_utc=record.canonical_observation_start_utc,
        initial_r_km=c_r0,
        initial_v_km_s=c_v0,
        duration_seconds=c_dur,
        dynamics_model=record.canonical_dynamics.dynamics_model,
        k_gcrs=c_k,
        rtol=record.canonical_solver_settings.rtol,
        atol_pos_km=record.canonical_solver_settings.atol_position_km,
        atol_vel_km_s=record.canonical_solver_settings.atol_velocity_km_s,
        max_step_seconds=record.canonical_solver_settings.max_step_seconds,
        max_evaluations=record.canonical_solver_settings.max_evaluations,
        min_radius_km=record.reliability_config.min_supported_radius_km,
        max_radius_km=record.reliability_config.max_supported_radius_km,
        max_steps=record.canonical_solver_settings.max_integration_steps,
        domain_max_depth=record.reliability_config.domain_max_subdivisions,
        domain_max_intervals=record.reliability_config.domain_max_intervals,
        domain_timeout_seconds=record.reliability_config.domain_timeout_seconds,
        max_batch_samples=record.reliability_config.max_batch_eval_samples,
    )
    c_diag = compute_solution_diagnostics(canon_sol, record.canonical_dynamics.dynamics_model, c_k)
    if canon_sol.status != IntegrationStatus.COMPLETED or not c_diag[0]:
        raise InvalidParametersError("Reconstructed canonical nominal trajectory failed numerical integration or diagnostics.")

    s0 = record.initial_pre_maneuver_state
    r0 = np.array([s0.position_gcrs_km.x_km, s0.position_gcrs_km.y_km, s0.position_gcrs_km.z_km], dtype=np.float64)
    v0 = np.array(
        [s0.velocity_gcrs_km_s.vx_km_s, s0.velocity_gcrs_km_s.vy_km_s, s0.velocity_gcrs_km_s.vz_km_s],
        dtype=np.float64,
    )
    dv_in = ManeuverDeltaVInput(
        radial_m_s=record.delta_v.radial_m_s,
        along_track_m_s=record.delta_v.along_track_m_s,
        cross_track_m_s=record.delta_v.cross_track_m_s,
    )
    dv_sum = resolve_delta_v(r0, v0, dv_in, max_delta_v_m_s=record.reliability_config.max_delta_v_m_s)
    v_post = v0 + np.array([dv_sum.gcrs_vx_km_s, dv_sum.gcrs_vy_km_s, dv_sum.gcrs_vz_km_s], dtype=np.float64)
    k_gcrs = np.array(record.dynamics.earth_symmetry_axis_gcrs, dtype=np.float64)
    validate_orbital_state(
        r0,
        v_post,
        k_gcrs,
        min_radius_km=record.reliability_config.min_supported_radius_km,
        max_radius_km=record.reliability_config.max_supported_radius_km,
    )

    dur_sec = (record.canonical_observation_end_utc - record.burn_time_utc).total_seconds()
    man_sol = integrate_orbit_dop853(
        start_utc=record.burn_time_utc,
        initial_r_km=r0,
        initial_v_km_s=v_post,
        duration_seconds=dur_sec,
        dynamics_model=record.dynamics.dynamics_model,
        k_gcrs=k_gcrs,
        rtol=record.solver_settings.rtol,
        atol_pos_km=record.solver_settings.atol_position_km,
        atol_vel_km_s=record.solver_settings.atol_velocity_km_s,
        max_step_seconds=record.solver_settings.max_step_seconds,
        max_evaluations=record.solver_settings.max_evaluations,
        min_radius_km=record.reliability_config.min_supported_radius_km,
        max_radius_km=record.reliability_config.max_supported_radius_km,
        max_steps=record.solver_settings.max_integration_steps,
        domain_max_depth=record.reliability_config.domain_max_subdivisions,
        domain_max_intervals=record.reliability_config.domain_max_intervals,
        domain_timeout_seconds=record.reliability_config.domain_timeout_seconds,
        max_batch_samples=record.reliability_config.max_batch_eval_samples,
    )
    diag = compute_solution_diagnostics(man_sol, record.dynamics.dynamics_model, k_gcrs)
    if man_sol.status != IntegrationStatus.COMPLETED or not diag[0]:
        raise InvalidParametersError("Reconstructed maneuvered trajectory failed numerical integration or diagnostics.")

    def _composite_eval(ts: Sequence[datetime]) -> Tuple[np.ndarray, np.ndarray]:
        n_t = len(ts)
        pre_i = [i for i, dt in enumerate(ts) if dt < record.burn_time_utc]
        post_i = [i for i, dt in enumerate(ts) if dt >= record.burn_time_utc]
        p_out = np.empty((n_t, 3), dtype=np.float64)
        v_out = np.empty((n_t, 3), dtype=np.float64)
        if pre_i:
            pp, vp = canon_sol.evaluate_timestamps([ts[i] for i in pre_i])
            for k, oi in enumerate(pre_i):
                p_out[oi] = pp[k]
                v_out[oi] = vp[k]
        if post_i:
            pp, vp = man_sol.evaluate_timestamps([ts[i] for i in post_i])
            for k, oi in enumerate(post_i):
                p_out[oi] = pp[k]
                v_out[oi] = vp[k]
        return p_out, v_out

    secondary_rec = maneuver_service._frozen_snapshot_to_record(record.secondary_record_snapshot)

    def _sec_eval(ts: Sequence[datetime]) -> Tuple[np.ndarray, np.ndarray, np.ndarray]:
        b = orbit_service.propagate_batch([secondary_rec], ts)
        return b.positions_km[0], b.velocities_km_s[0], b.validity_mask[0]

    reconstructed_ca = find_closest_approach(
        primary_eval=_composite_eval,
        secondary_eval_with_mask=_sec_eval,
        window_start_utc=record.canonical_observation_start_utc,
        window_end_utc=record.canonical_observation_end_utc,
        initial_scan_points=config.OPTIMIZATION_CA_INITIAL_SCAN_POINTS,
        max_refinement_iterations=config.OPTIMIZATION_CA_MAX_REFINEMENT_ITERS,
        time_tolerance_seconds=config.OPTIMIZATION_CA_TIME_TOLERANCE_SECONDS,
        max_function_evaluations=config.OPTIMIZATION_CA_MAX_FUNCTION_EVALS,
        required_boundary_times_utc=[record.burn_time_utc, record.conjunction_original_tca_utc],
        heuristic_accel_bound_km_s2=config.SECONDARY_HEURISTIC_ACCEL_BOUND_KM_S2,
    )

    sample_pos: Tuple[ImmutableCartesianPosition, ...] = ()
    sample_vel: Tuple[ImmutableCartesianVelocity, ...] = ()
    sample_ts: Tuple[datetime, ...] = ()
    if evaluation_timestamps_utc:
        sample_ts = tuple(normalize_utc_timestamp(t) for t in evaluation_timestamps_utc)
        p_s, v_s = _composite_eval(sample_ts)
        sample_pos = tuple(
            ImmutableCartesianPosition(x_km=float(p_s[i, 0]), y_km=float(p_s[i, 1]), z_km=float(p_s[i, 2]))
            for i in range(len(sample_ts))
        )
        sample_vel = tuple(
            ImmutableCartesianVelocity(
                vx_km_s=float(v_s[i, 0]),
                vy_km_s=float(v_s[i, 1]),
                vz_km_s=float(v_s[i, 2]),
                speed_km_s=float(np.linalg.norm(v_s[i])),
            )
            for i in range(len(sample_ts))
        )

    orig_ca = record.post_maneuver_closest_approach
    sep_diff = (
        abs(reconstructed_ca.minimum_separation_km - orig_ca.minimum_separation_km)
        if (reconstructed_ca.minimum_separation_km is not None and orig_ca.minimum_separation_km is not None)
        else None
    )
    tca_diff = (
        abs((reconstructed_ca.tca_utc - orig_ca.tca_utc).total_seconds())
        if (reconstructed_ca.tca_utc is not None and orig_ca.tca_utc is not None)
        else None
    )
    pos_diff: Optional[float] = None
    if (
        reconstructed_ca.primary_position_gcrs_km is not None
        and orig_ca.primary_position_gcrs_km is not None
    ):
        p_r = np.array([
            reconstructed_ca.primary_position_gcrs_km.x_km,
            reconstructed_ca.primary_position_gcrs_km.y_km,
            reconstructed_ca.primary_position_gcrs_km.z_km,
        ])
        p_o = np.array([
            orig_ca.primary_position_gcrs_km.x_km,
            orig_ca.primary_position_gcrs_km.y_km,
            orig_ca.primary_position_gcrs_km.z_km,
        ])
        pos_diff = float(np.linalg.norm(p_r - p_o))

    return ReconstructedFinalistResult(
        reconstruction_id=record.reconstruction_id,
        candidate_id=record.candidate_id,
        reconstructed_closest_approach=reconstructed_ca,
        sample_timestamps_utc=sample_ts,
        sample_positions_gcrs_km=sample_pos,
        sample_velocities_gcrs_km_s=sample_vel,
        max_position_diff_vs_original_km=pos_diff,
        separation_diff_vs_original_km=sep_diff,
        tca_diff_vs_original_seconds=tca_diff,
        not_yet_secondary_screened=True,
    )
