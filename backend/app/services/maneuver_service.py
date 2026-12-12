import hashlib
import math
import threading
import time
import uuid
from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Sequence, Tuple

import numpy as np

from app import config
from app.models.collision import ConjunctionEvent, ScreeningCompleteness, ScreeningSummary
from app.models.maneuver import (
    ContinuousDomainStatus,
    DeviationMetrics,
    DynamicsConstantsSummary,
    DynamicsModelType,
    FrozenOrbitalRecordSnapshot,
    ImmutableCartesianPosition,
    ImmutableCartesianVelocity,
    ImmutableSimulationContext,
    IntegrationStatus,
    ManeuverCapabilityStatus,
    ManeuverDeltaVInput,
    ManeuverDeltaVSummary,
    ManeuverSimulationResult,
    ModelDisagreementReport,
    ModelDisagreementStatus,
    NumericalDiagnosticsReport,
    OrbitalStateVector,
    ReliabilityConfigSnapshot,
    SimulationSuitabilityStatus,
    SolverSettingsSummary,
    TrajectorySamples,
)
from app.models.satellite import DataFreshness, SatelliteCategory, SatelliteRecord
from app.services import collision_service, orbit_service, satellite_service
from app.services.maneuver_dynamics import (
    J2_EARTH,
    MU_EARTH_KM3_S2,
    RB_EARTH_KM,
    RE_EARTH_KM,
    IntegratedOrbitSolution,
    _MemoryBudgetExceeded,
    compute_earth_symmetry_axis_gcrs,
    compute_solution_diagnostics,
    integrate_orbit_dop853,
    resolve_delta_v,
    validate_earth_axis,
    validate_orbital_state,
    validate_utc_elapsed_consistency,
    wgs84_surface_margin,
)
from app.services.orbit_service import (
    InvalidParametersError,
    PropagationFailedError,
    ProviderUnavailableError,
    SatelliteNotFoundError,
    normalize_utc_timestamp,
)

MANEUVER_ALGORITHM_VERSION = "4.5.0"

_OMITTED_PERTURBATIONS: Tuple[str, ...] = (
    "Atmospheric drag",
    "Higher-order Earth gravity harmonics (beyond J2)",
    "Third-body lunar and solar gravitational perturbations",
    "Solar radiation pressure",
    "Spacecraft attitude, mass, and finite-duration thrust",
    "Maneuver execution dispersion and orbital covariance uncertainty",
)

_SCIENTIFIC_LIMITATIONS: Tuple[str, ...] = (
    "Hypothetical impulsive delta-v simulation; spacecraft maneuverability, fuel, and authority are unverified.",
    "Numerical convergence does not eliminate physical orbital prediction uncertainty or omitted perturbations.",
    "Separation at original TCA is not the true post-maneuver minimum separation; continuous search is deferred to Phase 4C.",
    "Model disagreement between DOP853 and SGP4 is not a statistically calibrated covariance bound.",
    "Fixed-axis J2 approximation uses maneuver-epoch Earth symmetry axis; measured 72h drift and differences are documented separately.",
)


class ManeuverOverloadError(RuntimeError):
    pass


class _BaselineSlot:
    def __init__(self) -> None:
        self.done = threading.Event()
        self.value: Optional[Tuple[Any, ...]] = None
        self.error: Optional[BaseException] = None
        self.waiters: int = 0


_baseline_lock = threading.RLock()
_baseline_cache_gen: int = 0
_baseline_cache: "OrderedDict[Tuple[Any, ...], Tuple[Any, ...]]" = OrderedDict()
_baseline_inflight: Dict[Tuple[Any, ...], _BaselineSlot] = {}
_retained_solutions: Dict[int, Tuple[IntegratedOrbitSolution, int, int]] = {}
_temporary_reserved_bytes: int = 0
_context_evidence_leases: Dict[str, Optional[str]] = {}
_released_context_instances: "OrderedDict[str, bool]" = OrderedDict()

_concurrency_lock = threading.Lock()
_concurrency_cv = threading.Condition(_concurrency_lock)
_active_integrations: int = 0
_queued_integrations: int = 0
_peak_active_integrations: int = 0
_peak_queued_integrations: int = 0
_peak_single_flight_waiters: int = 0
_rejected_requests: int = 0


def reset_concurrency_stats() -> None:
    global _peak_active_integrations, _peak_queued_integrations, _peak_single_flight_waiters, _rejected_requests
    with _concurrency_lock:
        _peak_active_integrations = _active_integrations
        _peak_queued_integrations = _queued_integrations
        _peak_single_flight_waiters = 0
        _rejected_requests = 0


def get_concurrency_stats() -> Dict[str, int]:
    with _concurrency_lock:
        return {
            "active_integrations": _active_integrations,
            "queued_integrations": _queued_integrations,
            "peak_active_integrations": _peak_active_integrations,
            "peak_queued_integrations": _peak_queued_integrations,
            "peak_single_flight_waiters": _peak_single_flight_waiters,
            "rejected_requests": _rejected_requests,
        }


def _acquire_integration_permit() -> None:
    global _active_integrations, _queued_integrations, _peak_active_integrations, _peak_queued_integrations, _rejected_requests
    max_active = config.MANEUVER_MAX_CONCURRENT_INTEGRATIONS
    max_queued = config.MANEUVER_MAX_QUEUED_INTEGRATIONS
    timeout = config.MANEUVER_QUEUE_TIMEOUT_SECONDS
    deadline = time.monotonic() + timeout
    with _concurrency_cv:
        if _active_integrations < max_active:
            _active_integrations += 1
            if _active_integrations > _peak_active_integrations:
                _peak_active_integrations = _active_integrations
            return
        if _queued_integrations >= max_queued:
            _rejected_requests += 1
            raise ManeuverOverloadError("Maneuver integration admission queue is full; retry shortly.")
        _queued_integrations += 1
        if _queued_integrations > _peak_queued_integrations:
            _peak_queued_integrations = _queued_integrations
        try:
            while _active_integrations >= max_active:
                remaining = deadline - time.monotonic()
                if remaining <= 0.0:
                    _rejected_requests += 1
                    raise ManeuverOverloadError("Timed out waiting in maneuver integration queue.")
                _concurrency_cv.wait(timeout=remaining)
            _active_integrations += 1
            if _active_integrations > _peak_active_integrations:
                _peak_active_integrations = _active_integrations
        finally:
            _queued_integrations -= 1


def _release_integration_permit() -> None:
    global _active_integrations
    with _concurrency_cv:
        _active_integrations = max(0, _active_integrations - 1)
        _concurrency_cv.notify()


def _estimate_initial_steps_and_bytes(
    duration_seconds: float,
    max_step_seconds: float,
    max_steps: int,
    max_evaluations: int,
    max_assessment_samples: int,
) -> Tuple[int, int]:
    max_eval_steps = max(1, max_evaluations // 11)
    est_steps = min(
        max_steps,
        max_eval_steps,
        max(64, int(math.ceil(abs(duration_seconds) / max(0.1, max_step_seconds))) * 2 + 128),
    )
    est_bytes = 65536 + est_steps * 640 + max_assessment_samples * 256
    return est_steps, est_bytes


def _baseline_cache_total_bytes() -> int:
    return sum(int(v[-1]) for v in _baseline_cache.values())


def _active_untracked_solution_bytes() -> int:
    cached_sol_ids = {id(v[0]) for v in _baseline_cache.values()}
    total = 0
    for sid, (_sol, ref_cnt, s_bytes) in _retained_solutions.items():
        if ref_cnt > 0 and sid not in cached_sol_ids:
            total += s_bytes
    return total


def _total_engine_owned_bytes() -> int:
    ev_stats = collision_service.get_trusted_evidence_stats()
    return (
        _baseline_cache_total_bytes()
        + _active_untracked_solution_bytes()
        + _temporary_reserved_bytes
        + ev_stats["total_bytes"]
    )


def get_resource_stats() -> Dict[str, int]:
    with _baseline_lock:
        ev_stats = collision_service.get_trusted_evidence_stats()
        cached_bytes = _baseline_cache_total_bytes()
        retained_only_bytes = _active_untracked_solution_bytes()
        retained_refs = sum(ref for _, ref, _ in _retained_solutions.values())
        return {
            "baseline_cache_entries": len(_baseline_cache),
            "cached_baseline_bytes": cached_bytes,
            "retained_only_solution_bytes": retained_only_bytes,
            "retained_solution_refs": retained_refs,
            "temporary_reserved_bytes": _temporary_reserved_bytes,
            "evidence_entries": ev_stats["total_entries"],
            "evidence_bytes": ev_stats["total_bytes"],
            "total_engine_owned_bytes": cached_bytes + retained_only_bytes + _temporary_reserved_bytes + ev_stats["total_bytes"],
        }


def _reserve_temporary_memory(est_bytes: int) -> None:
    global _temporary_reserved_bytes
    max_budget = int(config.MANEUVER_ENGINE_MEMORY_BUDGET_MB * 1024 * 1024)
    with _baseline_lock:
        while _total_engine_owned_bytes() + est_bytes > max_budget and _baseline_cache:
            evicted = False
            for k in list(_baseline_cache.keys()):
                sol = _baseline_cache[k][0]
                ref_cnt = _retained_solutions.get(id(sol), (sol, 0, 0))[1]
                if ref_cnt <= 0:
                    _baseline_cache.pop(k, None)
                    evicted = True
                    break
            if not evicted:
                break
        if _total_engine_owned_bytes() + est_bytes > max_budget:
            raise ManeuverOverloadError(
                f"Engine-owned memory budget ({max_budget} bytes) would be exceeded by reservation ({est_bytes} bytes)."
            )
        _temporary_reserved_bytes += est_bytes


def _release_temporary_memory(est_bytes: int) -> None:
    global _temporary_reserved_bytes
    with _baseline_lock:
        _temporary_reserved_bytes = max(0, _temporary_reserved_bytes - est_bytes)


def _retain_solution_ref(sol: IntegratedOrbitSolution) -> None:
    sid = id(sol)
    with _baseline_lock:
        if sid in _retained_solutions:
            s_obj, cnt, s_bytes = _retained_solutions[sid]
            _retained_solutions[sid] = (s_obj, cnt + 1, s_bytes)
        else:
            _retained_solutions[sid] = (sol, 1, sol.estimated_memory_bytes())


def _release_solution_ref(sol: IntegratedOrbitSolution) -> None:
    sid = id(sol)
    with _baseline_lock:
        entry = _retained_solutions.get(sid)
        if entry is None:
            return
        s_obj, cnt, s_bytes = entry
        if cnt > 1:
            _retained_solutions[sid] = (s_obj, cnt - 1, s_bytes)
        else:
            _retained_solutions.pop(sid, None)


def _atomic_transfer_to_retained(
    sol: IntegratedOrbitSolution,
    reserved_tracker: List[int],
    cache_key: Optional[Tuple[Any, ...]] = None,
    cache_val: Optional[Tuple[Any, ...]] = None,
    start_gen: int = 0,
    should_cache: bool = False,
) -> None:
    global _temporary_reserved_bytes
    with _baseline_lock:
        _retain_solution_ref(sol)
        if reserved_tracker[0] > 0:
            _temporary_reserved_bytes = max(0, _temporary_reserved_bytes - reserved_tracker[0])
            reserved_tracker[0] = 0
        if should_cache and cache_key is not None and cache_val is not None and _baseline_cache_gen == start_gen:
            max_bytes = int(config.MANEUVER_BASELINE_CACHE_MAX_MEMORY_MB * 1024 * 1024)
            _baseline_cache[cache_key] = cache_val
            _baseline_cache.move_to_end(cache_key)
            while (
                len(_baseline_cache) > config.MANEUVER_BASELINE_CACHE_MAX_SIZE
                or _baseline_cache_total_bytes() > max_bytes
            ) and len(_baseline_cache) > 1:
                _baseline_cache.popitem(last=False)


def clear_maneuver_cache() -> None:
    global _baseline_cache_gen
    with _baseline_lock:
        _baseline_cache_gen += 1
        _baseline_cache.clear()


def _frozen_snapshot_to_record(snap: FrozenOrbitalRecordSnapshot) -> SatelliteRecord:
    return SatelliteRecord(
        object_name=snap.object_name,
        norad_cat_id=snap.norad_cat_id,
        category=snap.category,
        source_category=snap.category.value,
        epoch=snap.orbital_epoch_utc,
        retrieved_at=snap.retrieved_at_utc,
        freshness=snap.freshness,
        raw_omm={k: v for k, v in snap.raw_omm_items},
    )


def _record_to_frozen_snapshot(rec: SatelliteRecord, origin_str: str) -> FrozenOrbitalRecordSnapshot:
    return FrozenOrbitalRecordSnapshot(
        object_name=rec.object_name,
        norad_cat_id=rec.norad_cat_id,
        category=rec.category,
        orbital_epoch_utc=orbit_service.format_orbital_epoch_utc(rec.epoch),
        retrieved_at_utc=rec.retrieved_at,
        data_source_status=origin_str,
        freshness=rec.freshness,
        raw_omm_items=tuple(sorted((str(k), str(v)) for k, v in rec.raw_omm.items())),
    )


class ManeuverTrajectoryHandle:
    def __init__(
        self,
        context: ImmutableSimulationContext,
        baseline_sol: IntegratedOrbitSolution,
        maneuvered_sol: IntegratedOrbitSolution,
        bound_secondary_record: Optional[SatelliteRecord] = None,
    ) -> None:
        object.__setattr__(self, "_frozen", False)
        self._eval_lock = threading.RLock()
        self._released = False
        self._evidence_lease_id: Optional[str] = None
        self._context = context
        self._target_record: Optional[SatelliteRecord] = _frozen_snapshot_to_record(context.target_record_snapshot)
        self._secondary_record: Optional[SatelliteRecord] = (
            bound_secondary_record.model_copy(deep=True)
            if bound_secondary_record is not None
            else (
                _frozen_snapshot_to_record(context.secondary_record_snapshot)
                if context.secondary_record_snapshot is not None
                else None
            )
        )
        self._baseline_sol: Optional[IntegratedOrbitSolution] = baseline_sol
        self._maneuvered_sol: Optional[IntegratedOrbitSolution] = maneuvered_sol
        _retain_solution_ref(baseline_sol)
        _retain_solution_ref(maneuvered_sol)
        if context.conjunction_evidence_id is not None:
            try:
                self._evidence_lease_id = collision_service.acquire_trusted_evidence_lease_by_id(
                    context.conjunction_evidence_id
                )
            except ValueError as exc:
                _release_solution_ref(baseline_sol)
                _release_solution_ref(maneuvered_sol)
                raise InvalidParametersError(str(exc)) from exc
        object.__setattr__(self, "_frozen", True)

    def __setattr__(self, name: str, value: Any) -> None:
        if getattr(self, "_frozen", False):
            raise AttributeError(f"ManeuverTrajectoryHandle is immutable; cannot modify '{name}'.")
        object.__setattr__(self, name, value)

    @property
    def context(self) -> ImmutableSimulationContext:
        return self._context

    @property
    def is_released(self) -> bool:
        with self._eval_lock:
            return self._released

    def release(self) -> None:
        with self._eval_lock:
            if self._released:
                return
            object.__setattr__(self, "_released", True)
            base_sol = self._baseline_sol
            man_sol = self._maneuvered_sol
            ev_lease = self._evidence_lease_id
            object.__setattr__(self, "_baseline_sol", None)
            object.__setattr__(self, "_maneuvered_sol", None)
            object.__setattr__(self, "_target_record", None)
            object.__setattr__(self, "_secondary_record", None)
            object.__setattr__(self, "_evidence_lease_id", None)
            if base_sol is not None:
                _release_solution_ref(base_sol)
            if man_sol is not None:
                _release_solution_ref(man_sol)
            if ev_lease is not None:
                collision_service.release_trusted_evidence_lease(ev_lease)

    def __enter__(self) -> "ManeuverTrajectoryHandle":
        with self._eval_lock:
            if self._released:
                raise InvalidParametersError("Trajectory handle has already been released.")
            return self

    def __exit__(self, _exc_type: Any, _exc_val: Any, _exc_tb: Any) -> None:
        self.release()

    def __del__(self) -> None:
        try:
            self.release()
        except Exception:
            pass

    def _ensure_active(self) -> None:
        if self._released or self._baseline_sol is None or self._maneuvered_sol is None or self._target_record is None:
            raise InvalidParametersError("Trajectory handle has been released.")

    def _validate_times(self, timestamps_utc: Sequence[datetime]) -> List[datetime]:
        self._ensure_active()
        if not timestamps_utc:
            raise InvalidParametersError("timestamps_utc must not be empty.")
        batch_lim = self._context.reliability_config.max_batch_eval_samples
        if len(timestamps_utc) > batch_lim:
            raise InvalidParametersError(
                f"Batch timestamp count ({len(timestamps_utc)}) exceeds MANEUVER_MAX_BATCH_EVAL_SAMPLES ({batch_lim})."
            )
        t_start = normalize_utc_timestamp(self._context.simulation_start_utc)
        t_end = normalize_utc_timestamp(self._context.simulation_end_utc)
        norm: List[datetime] = []
        for dt in timestamps_utc:
            dt_utc = normalize_utc_timestamp(dt)
            if dt_utc < t_start - timedelta(microseconds=1) or dt_utc > t_end + timedelta(microseconds=1):
                raise InvalidParametersError(
                    f"Requested timestamp {dt_utc.isoformat()} is outside simulation window "
                    f"[{t_start.isoformat()}, {t_end.isoformat()}]."
                )
            norm.append(dt_utc)
        return norm

    def evaluate_baseline_at(self, timestamp_utc: datetime) -> Tuple[np.ndarray, np.ndarray]:
        with self._eval_lock:
            dt_utc = self._validate_times([timestamp_utc])[0]
            p, v = self._baseline_sol.evaluate_timestamps([dt_utc])
            return p[0].copy(), v[0].copy()

    def evaluate_baseline_batch(self, timestamps_utc: Sequence[datetime]) -> Tuple[np.ndarray, np.ndarray]:
        with self._eval_lock:
            norm = self._validate_times(timestamps_utc)
            p, v = self._baseline_sol.evaluate_timestamps(norm)
            return p.copy(), v.copy()

    def evaluate_maneuvered_at(self, timestamp_utc: datetime) -> Tuple[np.ndarray, np.ndarray]:
        with self._eval_lock:
            dt_utc = self._validate_times([timestamp_utc])[0]
            p, v = self._maneuvered_sol.evaluate_timestamps([dt_utc])
            return p[0].copy(), v[0].copy()

    def evaluate_maneuvered_batch(self, timestamps_utc: Sequence[datetime]) -> Tuple[np.ndarray, np.ndarray]:
        with self._eval_lock:
            norm = self._validate_times(timestamps_utc)
            p, v = self._maneuvered_sol.evaluate_timestamps(norm)
            return p.copy(), v.copy()

    def evaluate_sgp4_batch(self, timestamps_utc: Sequence[datetime]) -> Tuple[np.ndarray, np.ndarray, np.ndarray]:
        with self._eval_lock:
            norm = self._validate_times(timestamps_utc)
            batch = orbit_service.propagate_batch([self._target_record], norm)
            return batch.positions_km[0].copy(), batch.velocities_km_s[0].copy(), batch.validity_mask[0].copy()

    def evaluate_sgp4_at(self, timestamp_utc: datetime) -> Tuple[np.ndarray, np.ndarray, bool]:
        p, v, m = self.evaluate_sgp4_batch([timestamp_utc])
        return p[0].copy(), v[0].copy(), bool(m[0])

    def evaluate_differential_batch(self, timestamps_utc: Sequence[datetime]) -> Tuple[np.ndarray, np.ndarray]:
        with self._eval_lock:
            norm = self._validate_times(timestamps_utc)
            pb, vb = self._baseline_sol.evaluate_timestamps(norm)
            pm, vm = self._maneuvered_sol.evaluate_timestamps(norm)
            return (pm - pb).copy(), (vm - vb).copy()

    def evaluate_differential_at(self, timestamp_utc: datetime) -> Tuple[np.ndarray, np.ndarray]:
        dr, dv = self.evaluate_differential_batch([timestamp_utc])
        return dr[0].copy(), dv[0].copy()

    def evaluate_anchored_sgp4_batch(
        self, timestamps_utc: Sequence[datetime]
    ) -> Tuple[np.ndarray, np.ndarray, np.ndarray]:
        with self._eval_lock:
            norm = self._validate_times(timestamps_utc)
            if (
                self._baseline_sol.status != IntegrationStatus.COMPLETED
                or self._maneuvered_sol.status != IntegrationStatus.COMPLETED
            ):
                n = len(norm)
                nan_arr = np.full((n, 3), np.nan, dtype=np.float64)
                return nan_arr.copy(), nan_arr.copy(), np.zeros(n, dtype=bool)

            batch = orbit_service.propagate_batch([self._target_record], norm)
            ps = batch.positions_km[0]
            vs = batch.velocities_km_s[0]
            mask = batch.validity_mask[0]
            pb, vb = self._baseline_sol.evaluate_timestamps(norm)
            pm, vm = self._maneuvered_sol.evaluate_timestamps(norm)
            source_ok = (
                mask
                & np.isfinite(pb).all(axis=1)
                & np.isfinite(vb).all(axis=1)
                & np.isfinite(pm).all(axis=1)
                & np.isfinite(vm).all(axis=1)
            )
            p_anc = ps + (pm - pb)
            v_anc = vs + (vm - vb)
            finite_ok = source_ok & np.isfinite(p_anc).all(axis=1) & np.isfinite(v_anc).all(axis=1)

            k_gcrs = np.array(self._context.dynamics.earth_symmetry_axis_gcrs, dtype=np.float64)
            r_min = self._context.reliability_config.min_supported_radius_km
            r_max = self._context.reliability_config.max_supported_radius_km
            valid_out = finite_ok.copy()
            for idx in range(len(norm)):
                if not valid_out[idx]:
                    continue
                r_i = p_anc[idx]
                v_i = v_anc[idx]
                rho = float(np.linalg.norm(r_i))
                speed = float(np.linalg.norm(v_i))
                h_norm = float(np.linalg.norm(np.cross(r_i, v_i)))
                if (
                    rho < r_min
                    or rho > r_max
                    or speed <= 1e-6
                    or h_norm <= 1e-6
                    or wgs84_surface_margin(r_i, k_gcrs) <= 0.0
                ):
                    valid_out[idx] = False

            p_anc[~valid_out] = np.nan
            v_anc[~valid_out] = np.nan
            return p_anc.copy(), v_anc.copy(), valid_out.copy()

    def evaluate_anchored_sgp4_at(self, timestamp_utc: datetime) -> Tuple[np.ndarray, np.ndarray, bool]:
        p, v, m = self.evaluate_anchored_sgp4_batch([timestamp_utc])
        return p[0].copy(), v[0].copy(), bool(m[0])

    def validate_anchored_interval(
        self, timestamps_utc: Sequence[datetime]
    ) -> Tuple[ContinuousDomainStatus, bool]:
        _, _, mask = self.evaluate_anchored_sgp4_batch(timestamps_utc)
        pointwise_all_valid = bool(mask.all())
        return ContinuousDomainStatus.UNRESOLVED, pointwise_all_valid

    def _resolve_secondary(self, secondary_record: Optional[SatelliteRecord]) -> SatelliteRecord:
        if self._secondary_record is not None:
            if secondary_record is not None and secondary_record.norad_cat_id != self._secondary_record.norad_cat_id:
                raise InvalidParametersError(
                    "Supplied secondary_record does not match bound conjunction secondary object."
                )
            return self._secondary_record
        if secondary_record is None:
            raise InvalidParametersError("No secondary object is bound to this simulation handle.")
        if secondary_record.norad_cat_id == self._context.target_norad_id:
            raise InvalidParametersError("Secondary object cannot be the same as the maneuver target.")
        return secondary_record

    def relative_distance_at(
        self,
        timestamp_utc: datetime,
        secondary_record: Optional[SatelliteRecord] = None,
        use_anchored: bool = False,
    ) -> float:
        with self._eval_lock:
            norm = self._validate_times([timestamp_utc])
            sec = self._resolve_secondary(secondary_record)
            if use_anchored:
                p1, _, ok1 = self.evaluate_anchored_sgp4_at(norm[0])
                if not ok1:
                    raise PropagationFailedError("Primary anchored trajectory state is invalid at requested timestamp.")
            else:
                p1, _ = self.evaluate_maneuvered_at(norm[0])
            sec_batch = orbit_service.propagate_batch([sec], norm)
            if not sec_batch.validity_mask[0, 0]:
                raise PropagationFailedError(f"Secondary object NORAD {sec.norad_cat_id} failed SGP4 evaluation.")
            dist = float(np.linalg.norm(sec_batch.positions_km[0, 0] - p1))
            if not math.isfinite(dist):
                raise PropagationFailedError("Relative distance evaluation produced a non-finite result.")
            return dist

    def squared_relative_distance_and_derivative(
        self,
        timestamp_utc: datetime,
        secondary_record: Optional[SatelliteRecord] = None,
        use_anchored: bool = False,
    ) -> Tuple[float, float]:
        with self._eval_lock:
            norm = self._validate_times([timestamp_utc])
            sec = self._resolve_secondary(secondary_record)
            if use_anchored:
                p1, v1, ok1 = self.evaluate_anchored_sgp4_at(norm[0])
                if not ok1:
                    raise PropagationFailedError("Primary anchored trajectory state is invalid at requested timestamp.")
            else:
                p1, v1 = self.evaluate_maneuvered_at(norm[0])
            sec_batch = orbit_service.propagate_batch([sec], norm)
            if not sec_batch.validity_mask[0, 0]:
                raise PropagationFailedError(f"Secondary object NORAD {sec.norad_cat_id} failed SGP4 evaluation.")
            p2 = sec_batch.positions_km[0, 0]
            v2 = sec_batch.velocities_km_s[0, 0]
            dr = p2 - p1
            dv = v2 - v1
            d2 = float(np.dot(dr, dr))
            dd2 = 2.0 * float(np.dot(dr, dv))
            if not (math.isfinite(d2) and math.isfinite(dd2)):
                raise PropagationFailedError("Squared relative distance evaluation produced non-finite values.")
            return d2, dd2


@dataclass(frozen=True)
class LightweightManeuverResult:
    simulation_id: str
    context: ImmutableSimulationContext
    delta_v: ManeuverDeltaVSummary
    initial_post_maneuver_state: OrbitalStateVector
    integration_status: IntegrationStatus
    actual_completed_duration_seconds: float
    validated_interval_end_seconds: float
    termination_timestamp_utc: Optional[datetime]
    termination_time_uncertainty_seconds: Optional[float]
    termination_reason: Optional[str]
    baseline_solver_evaluations: int
    maneuvered_solver_evaluations: int
    baseline_reused_from_cache: bool
    maneuver_induced_deviations: Optional[DeviationMetrics]
    model_disagreement: ModelDisagreementReport
    numerical_diagnostics: NumericalDiagnosticsReport
    numerical_validation_passed: bool
    suitability_status: SimulationSuitabilityStatus
    capability_status: ManeuverCapabilityStatus
    warnings: Tuple[str, ...]
    trajectory_handle: Optional[ManeuverTrajectoryHandle]

    def is_valid_for_candidate_assessment(self) -> bool:
        return (
            self.integration_status == IntegrationStatus.COMPLETED
            and self.numerical_validation_passed
            and self.numerical_diagnostics.continuous_domain_status == ContinuousDomainStatus.VALID
            and self.suitability_status
            in {
                SimulationSuitabilityStatus.SUITABLE_FOR_FURTHER_ASSESSMENT,
                SimulationSuitabilityStatus.REQUIRES_ADDITIONAL_VALIDATION,
            }
            and self.trajectory_handle is not None
            and not self.trajectory_handle.is_released
        )


def _to_state_vector(dt: datetime, r_km: np.ndarray, v_km_s: np.ndarray) -> OrbitalStateVector:
    speed = float(np.linalg.norm(v_km_s))
    return OrbitalStateVector(
        timestamp_utc=normalize_utc_timestamp(dt),
        position_gcrs_km=ImmutableCartesianPosition(x_km=float(r_km[0]), y_km=float(r_km[1]), z_km=float(r_km[2])),
        velocity_gcrs_km_s=ImmutableCartesianVelocity(
            vx_km_s=float(v_km_s[0]),
            vy_km_s=float(v_km_s[1]),
            vz_km_s=float(v_km_s[2]),
            speed_km_s=speed,
        ),
    )


def _to_trajectory_samples(
    timestamps_utc: Sequence[datetime],
    pos_km: np.ndarray,
    vel_km_s: np.ndarray,
) -> TrajectorySamples:
    pos_list: List[ImmutableCartesianPosition] = []
    vel_list: List[ImmutableCartesianVelocity] = []
    for k in range(len(timestamps_utc)):
        pk = pos_km[k]
        vk = vel_km_s[k]
        sp = float(np.linalg.norm(vk))
        pos_list.append(ImmutableCartesianPosition(x_km=float(pk[0]), y_km=float(pk[1]), z_km=float(pk[2])))
        vel_list.append(
            ImmutableCartesianVelocity(vx_km_s=float(vk[0]), vy_km_s=float(vk[1]), vz_km_s=float(vk[2]), speed_km_s=sp)
        )
    return TrajectorySamples(
        timestamps_utc=tuple(normalize_utc_timestamp(dt) for dt in timestamps_utc),
        positions_gcrs_km=tuple(pos_list),
        velocities_gcrs_km_s=tuple(vel_list),
    )


def _compute_context_id(
    dataset_id: str,
    metadata_digest: str,
    token_digest: str,
    target_snap: FrozenOrbitalRecordSnapshot,
    secondary_snap: Optional[FrozenOrbitalRecordSnapshot],
    s0: OrbitalStateVector,
    eval_ref_utc: datetime,
    maneuver_utc: datetime,
    sim_start_utc: datetime,
    sim_end_utc: datetime,
    dynamics: DynamicsConstantsSummary,
    solver: SolverSettingsSummary,
    rel_cfg: ReliabilityConfigSnapshot,
    conj_event_id: Optional[str],
    conj_evidence_id: Optional[str],
    conj_tca_utc: Optional[datetime],
    conj_sep_km: Optional[float],
    conj_post_tca: Optional[float],
    conj_ref_status: Optional[str],
    conj_completeness: Optional[ScreeningCompleteness],
    offline_mode: bool,
) -> str:
    payload = (
        MANEUVER_ALGORITHM_VERSION,
        dataset_id,
        metadata_digest,
        token_digest,
        target_snap.model_dump(mode="json"),
        secondary_snap.model_dump(mode="json") if secondary_snap is not None else None,
        s0.model_dump(mode="json"),
        eval_ref_utc.isoformat(),
        maneuver_utc.isoformat(),
        sim_start_utc.isoformat(),
        sim_end_utc.isoformat(),
        dynamics.model_dump(mode="json"),
        solver.model_dump(mode="json"),
        rel_cfg.model_dump(mode="json"),
        conj_event_id,
        conj_evidence_id,
        conj_tca_utc.isoformat() if conj_tca_utc is not None else None,
        conj_sep_km,
        conj_post_tca,
        conj_ref_status,
        conj_completeness.value if conj_completeness is not None else None,
        offline_mode,
    )
    return hashlib.sha256(repr(payload).encode("utf-8")).hexdigest()[:16]


def release_simulation_context(context: ImmutableSimulationContext) -> None:
    cid = context.context_instance_id
    with _baseline_lock:
        if cid in _released_context_instances:
            return
        lease_id = _context_evidence_leases.pop(cid, None)
        _released_context_instances[cid] = True
        while len(_released_context_instances) > 4096:
            _released_context_instances.popitem(last=False)
    if lease_id is not None:
        collision_service.release_trusted_evidence_lease(lease_id)


def is_context_released(context: ImmutableSimulationContext) -> bool:
    with _baseline_lock:
        return context.context_instance_id in _released_context_instances


def build_simulation_context(
    target_norad_id: int,
    maneuver_time_utc: datetime,
    horizon_hours: float = 24.0,
    evaluation_reference_time_utc: Optional[datetime] = None,
    dynamics_model: DynamicsModelType = DynamicsModelType.CENTRAL_PLUS_J2,
    conjunction: Optional[ConjunctionEvent] = None,
    conjunction_screening_completeness: Optional[ScreeningCompleteness] = None,
    post_tca_observation_hours: Optional[float] = None,
    rtol: Optional[float] = None,
    atol_pos_km: Optional[float] = None,
    atol_vel_km_s: Optional[float] = None,
    max_step_seconds: Optional[float] = None,
    max_evaluations: Optional[int] = None,
) -> Tuple[ImmutableSimulationContext, SatelliteRecord]:
    if target_norad_id <= 0:
        raise InvalidParametersError("target_norad_id must be a positive integer.")
    if not math.isfinite(horizon_hours) or horizon_hours <= 0.0 or horizon_hours > config.MANEUVER_MAX_HORIZON_HOURS:
        raise InvalidParametersError(
            f"horizon_hours must be finite, > 0, and <= {config.MANEUVER_MAX_HORIZON_HOURS}."
        )

    maneuver_utc = normalize_utc_timestamp(maneuver_time_utc)
    if evaluation_reference_time_utc is not None:
        eval_ref_utc = normalize_utc_timestamp(evaluation_reference_time_utc)
    elif orbit_service.KESSLER_DEMO_REFERENCE_TIME is not None:
        eval_ref_utc = normalize_utc_timestamp(orbit_service.KESSLER_DEMO_REFERENCE_TIME)
    elif conjunction is not None:
        eval_ref_utc = datetime.now(timezone.utc)
    else:
        eval_ref_utc = maneuver_utc

    records_by_cat, warnings_by_cat, origins_by_cat, offline_mode, snap_token = (
        satellite_service.capture_dataset_snapshot_with_token()
    )

    all_by_id: Dict[int, SatelliteRecord] = {}
    for cat in SatelliteCategory:
        for r in records_by_cat.get(cat, []):
            if r.norad_cat_id not in all_by_id:
                all_by_id[r.norad_cat_id] = r

    selected_all = sorted(all_by_id.values(), key=lambda r: (r.norad_cat_id, r.category.value))
    dataset_id = collision_service.compute_dataset_id(selected_all)
    snap_warnings: List[str] = []
    for cat in SatelliteCategory:
        for w in warnings_by_cat.get(cat, []):
            if w not in snap_warnings:
                snap_warnings.append(w)
    used_origins = [
        origins_by_cat.get(c, satellite_service.DataSourceStatus.UNAVAILABLE)
        for c in SatelliteCategory
        if records_by_cat.get(c)
    ]
    data_status = satellite_service.DataSourceStatus.UNAVAILABLE
    for prio in (
        satellite_service.DataSourceStatus.DEMONSTRATION,
        satellite_service.DataSourceStatus.STALE,
        satellite_service.DataSourceStatus.PERSISTED,
        satellite_service.DataSourceStatus.LIVE,
    ):
        if prio in used_origins:
            data_status = prio
            break
    missing_cat = any(not records_by_cat.get(c) for c in satellite_service._cache)
    metadata_digest = collision_service._build_metadata_digest(
        origins_by_cat, snap_warnings, data_status, missing_cat, selected_all
    )
    token_digest = hashlib.sha256(repr(snap_token).encode("utf-8")).hexdigest()[:16] if snap_token is not None else dataset_id

    target_rec = all_by_id.get(target_norad_id)
    if target_rec is None:
        if missing_cat:
            raise ProviderUnavailableError(
                f"Cannot verify NORAD {target_norad_id} because orbital dataset is incomplete."
            )
        raise SatelliteNotFoundError(f"No tracked object found with NORAD ID {target_norad_id}.")

    if target_rec.category == SatelliteCategory.DEBRIS:
        raise InvalidParametersError(
            f"NORAD {target_norad_id} is classified as debris and cannot be simulated as a maneuver target."
        )

    sim_start_utc = maneuver_utc
    try:
        sim_end_utc = sim_start_utc + timedelta(hours=horizon_hours)
    except OverflowError as exc:
        raise InvalidParametersError("Simulation end timestamp overflowed supported datetime range.") from exc
    validate_utc_elapsed_consistency(sim_start_utc, sim_end_utc)

    conj_event_id: Optional[str] = None
    conj_evidence_id: Optional[str] = None
    ev_lease_id: Optional[str] = None
    conj_tca_utc: Optional[datetime] = None
    conj_sep_km: Optional[float] = None
    eff_post_tca: Optional[float] = None
    conj_ref_status: Optional[str] = None
    secondary_snap: Optional[FrozenOrbitalRecordSnapshot] = None

    if conjunction is not None:
        try:
            evidence, ev_lease_id = collision_service.acquire_trusted_conjunction_evidence(conjunction)
        except collision_service.TrustedEvidenceCapacityError as exc:
            raise ManeuverOverloadError(str(exc)) from exc
        except ValueError as exc:
            raise InvalidParametersError(str(exc)) from exc
        conj_evidence_id = evidence.evidence_id
        try:
            if conjunction.dataset_id != dataset_id:
                raise InvalidParametersError(
                    f"Conjunction dataset_id '{conjunction.dataset_id}' does not match immutable snapshot dataset_id '{dataset_id}'."
                )
            if target_norad_id not in {conjunction.object_a.norad_cat_id, conjunction.object_b.norad_cat_id}:
                raise InvalidParametersError(
                    f"Target NORAD {target_norad_id} does not belong to conjunction '{conjunction.event_id}'."
                )
            sec_id = (
                conjunction.object_b.norad_cat_id
                if conjunction.object_a.norad_cat_id == target_norad_id
                else conjunction.object_a.norad_cat_id
            )
            if sec_id == target_norad_id:
                raise InvalidParametersError("Conjunction cannot reference the same object twice.")
            ev_rec_a, ev_rec_b = evidence.materialize_records()
            sec_rec = ev_rec_b if ev_rec_a.norad_cat_id == target_norad_id else ev_rec_a
            ev_target_rec = ev_rec_a if ev_rec_a.norad_cat_id == target_norad_id else ev_rec_b
            if ev_target_rec.norad_cat_id != target_norad_id or sec_rec.norad_cat_id != sec_id:
                raise InvalidParametersError("Trusted screening evidence records do not match conjunction objects.")
            target_rec = ev_target_rec
            sec_origin = origins_by_cat.get(sec_rec.category, satellite_service.DataSourceStatus.UNAVAILABLE).value
            secondary_snap = _record_to_frozen_snapshot(sec_rec, sec_origin)

            conj_tca_utc = normalize_utc_timestamp(conjunction.tca_utc)
            if conjunction.has_passed or (conj_tca_utc - eval_ref_utc).total_seconds() <= 0.0:
                raise InvalidParametersError(
                    f"Conjunction '{conjunction.event_id}' is historical or expired relative to {eval_ref_utc.isoformat()}."
                )
            if maneuver_utc < eval_ref_utc:
                raise InvalidParametersError(
                    "maneuver_time_utc cannot be earlier than evaluation_reference_time_utc."
                )
            if maneuver_utc >= conj_tca_utc:
                raise InvalidParametersError(
                    "maneuver_time_utc must be strictly earlier than original conjunction TCA."
                )
            eff_post_tca = (
                config.MANEUVER_DEFAULT_POST_TCA_HOURS
                if post_tca_observation_hours is None
                else float(post_tca_observation_hours)
            )
            if not math.isfinite(eff_post_tca) or eff_post_tca < 0.0:
                raise InvalidParametersError("post_tca_observation_hours must be finite and >= 0.")
            required_end_utc = conj_tca_utc + timedelta(hours=eff_post_tca)
            if sim_end_utc < required_end_utc:
                raise InvalidParametersError(
                    f"Simulation horizon ({horizon_hours:.2f}h) ends at {sim_end_utc.isoformat()}, "
                    f"before required post-TCA observation end {required_end_utc.isoformat()}."
                )
            conj_event_id = conjunction.event_id
            conj_sep_km = conjunction.minimum_separation_km
            conj_ref_status = conjunction.refinement_status
        except BaseException:
            collision_service.release_trusted_evidence_lease(ev_lease_id)
            raise

    try:
        k_gcrs = compute_earth_symmetry_axis_gcrs(maneuver_utc)
        sgp4_init = orbit_service.propagate_batch([target_rec], [maneuver_utc])
        if not sgp4_init.validity_mask[0, 0]:
            raise PropagationFailedError(
                f"Failed to obtain valid initial SGP4 state for NORAD {target_norad_id} at {maneuver_utc.isoformat()}."
            )
        r0 = sgp4_init.positions_km[0, 0]
        v0 = sgp4_init.velocities_km_s[0, 0]
        validate_orbital_state(r0, v0, k_gcrs)

        eff_rtol = config.MANEUVER_SOLVER_RTOL if rtol is None else float(rtol)
        eff_atol_pos = config.MANEUVER_SOLVER_ATOL_POS_KM if atol_pos_km is None else float(atol_pos_km)
        eff_atol_vel = config.MANEUVER_SOLVER_ATOL_VEL_KM_S if atol_vel_km_s is None else float(atol_vel_km_s)
        eff_max_step = config.MANEUVER_SOLVER_MAX_STEP_SECONDS if max_step_seconds is None else float(max_step_seconds)
        eff_max_evals = config.MANEUVER_MAX_SOLVER_EVALS if max_evaluations is None else int(max_evaluations)
        eff_max_steps = config.MANEUVER_MAX_INTEGRATION_STEPS

        dynamics_summary = DynamicsConstantsSummary(
            dynamics_model=dynamics_model,
            coordinate_frame="GCRS",
            mu_earth_km3_s2=MU_EARTH_KM3_S2,
            re_earth_km=RE_EARTH_KM,
            rb_earth_km=RB_EARTH_KM,
            j2_coefficient=J2_EARTH if dynamics_model == DynamicsModelType.CENTRAL_PLUS_J2 else 0.0,
            earth_symmetry_axis_gcrs=(float(k_gcrs[0]), float(k_gcrs[1]), float(k_gcrs[2])),
            earth_axis_methodology="ITRS +Z axis transformed to GCRS at maneuver epoch via Skyfield ITRS rotation matrix (fixed-axis approximation; validated against time-varying axis).",
            omitted_perturbations=_OMITTED_PERTURBATIONS,
        )
        solver_summary = SolverSettingsSummary(
            integrator="DOP853",
            rtol=eff_rtol,
            atol_position_km=eff_atol_pos,
            atol_velocity_km_s=eff_atol_vel,
            max_step_seconds=eff_max_step,
            max_evaluations=eff_max_evals,
            max_integration_steps=eff_max_steps,
        )
        rel_cfg = ReliabilityConfigSnapshot(
            min_supported_radius_km=config.MANEUVER_MIN_SUPPORTED_RADIUS_KM,
            max_supported_radius_km=config.MANEUVER_MAX_SUPPORTED_RADIUS_KM,
            max_delta_v_m_s=config.MANEUVER_MAX_DELTA_V_M_S,
            max_horizon_hours=config.MANEUVER_MAX_HORIZON_HOURS,
            acceptable_pos_km=config.MANEUVER_DISAGREEMENT_ACCEPTABLE_POS_KM,
            excessive_pos_km=config.MANEUVER_DISAGREEMENT_EXCESSIVE_POS_KM,
            acceptable_vel_km_s=config.MANEUVER_DISAGREEMENT_ACCEPTABLE_VEL_KM_S,
            excessive_vel_km_s=config.MANEUVER_DISAGREEMENT_EXCESSIVE_VEL_KM_S,
            rel_sep_max=config.MANEUVER_DISAGREEMENT_REL_SEP_MAX,
            rel_disp_max=config.MANEUVER_DISAGREEMENT_REL_DISP_MAX,
            domain_max_subdivisions=config.MANEUVER_DOMAIN_MAX_SUBDIVISIONS,
            domain_max_intervals=config.MANEUVER_DOMAIN_MAX_INTERVALS,
            domain_timeout_seconds=config.MANEUVER_DOMAIN_TIMEOUT_SECONDS,
            max_internal_assessment_samples=config.MANEUVER_MAX_INTERNAL_ASSESSMENT_SAMPLES,
            max_batch_eval_samples=config.MANEUVER_MAX_BATCH_EVAL_SAMPLES,
        )

        origin_str = origins_by_cat.get(target_rec.category, satellite_service.DataSourceStatus.UNAVAILABLE).value
        target_snap = _record_to_frozen_snapshot(target_rec, origin_str)
        s0 = _to_state_vector(maneuver_utc, r0, v0)

        ctx_id = _compute_context_id(
            dataset_id,
            metadata_digest,
            token_digest,
            target_snap,
            secondary_snap,
            s0,
            eval_ref_utc,
            maneuver_utc,
            sim_start_utc,
            sim_end_utc,
            dynamics_summary,
            solver_summary,
            rel_cfg,
            conj_event_id,
            conj_evidence_id,
            conj_tca_utc,
            conj_sep_km,
            eff_post_tca,
            conj_ref_status,
            conjunction_screening_completeness,
            offline_mode,
        )
        ctx_inst_id = uuid.uuid4().hex
        ctx = ImmutableSimulationContext(
            context_id=ctx_id,
            context_instance_id=ctx_inst_id,
            dataset_id=dataset_id,
            dataset_metadata_digest=metadata_digest,
            dataset_token_digest=token_digest,
            target_norad_id=target_norad_id,
            target_object_name=target_rec.object_name,
            target_category=target_rec.category,
            orbital_epoch_utc=orbit_service.format_orbital_epoch_utc(target_rec.epoch),
            retrieved_at_utc=target_rec.retrieved_at,
            data_source_status=origin_str,
            freshness=target_rec.freshness,
            raw_omm_items=target_snap.raw_omm_items,
            target_record_snapshot=target_snap,
            secondary_record_snapshot=secondary_snap,
            maneuver_time_utc=maneuver_utc,
            evaluation_reference_time_utc=eval_ref_utc,
            simulation_start_utc=sim_start_utc,
            simulation_end_utc=sim_end_utc,
            initial_pre_maneuver_state=s0,
            dynamics=dynamics_summary,
            solver_settings=solver_summary,
            reliability_config=rel_cfg,
            conjunction_event_id=conj_event_id,
            conjunction_evidence_id=conj_evidence_id,
            conjunction_original_tca_utc=conj_tca_utc,
            conjunction_original_separation_km=conj_sep_km,
            conjunction_post_tca_observation_hours=eff_post_tca,
            conjunction_refinement_status=conj_ref_status,
            conjunction_screening_completeness=conjunction_screening_completeness,
            algorithm_version=MANEUVER_ALGORITHM_VERSION,
            offline_mode=offline_mode,
        )
        with _baseline_lock:
            _context_evidence_leases[ctx_inst_id] = ev_lease_id
        return ctx, target_rec
    except BaseException:
        if ev_lease_id is not None:
            collision_service.release_trusted_evidence_lease(ev_lease_id)
        raise


def _validate_context_at_boundary(context: ImmutableSimulationContext) -> SatelliteRecord:
    if is_context_released(context):
        raise InvalidParametersError("Simulation context has been released.")
    if context.algorithm_version != MANEUVER_ALGORITHM_VERSION:
        raise InvalidParametersError("Simulation context algorithm_version mismatch.")
    expected_id = _compute_context_id(
        context.dataset_id,
        context.dataset_metadata_digest,
        context.dataset_token_digest,
        context.target_record_snapshot,
        context.secondary_record_snapshot,
        context.initial_pre_maneuver_state,
        context.evaluation_reference_time_utc,
        context.maneuver_time_utc,
        context.simulation_start_utc,
        context.simulation_end_utc,
        context.dynamics,
        context.solver_settings,
        context.reliability_config,
        context.conjunction_event_id,
        context.conjunction_evidence_id,
        context.conjunction_original_tca_utc,
        context.conjunction_original_separation_km,
        context.conjunction_post_tca_observation_hours,
        context.conjunction_refinement_status,
        context.conjunction_screening_completeness,
        context.offline_mode,
    )
    if context.target_category == SatelliteCategory.DEBRIS or context.target_record_snapshot.category == SatelliteCategory.DEBRIS:
        raise InvalidParametersError("Debris cannot be used as a maneuver target.")
    if context.context_id != expected_id:
        raise InvalidParametersError("Simulation context integrity check failed (context_id mismatch).")
    if context.target_norad_id != context.target_record_snapshot.norad_cat_id:
        raise InvalidParametersError("Context target_norad_id does not match target_record_snapshot.")
    if context.target_record_snapshot.raw_omm_items != context.raw_omm_items:
        raise InvalidParametersError("Context raw_omm_items mismatch.")

    dur_sec = validate_utc_elapsed_consistency(context.simulation_start_utc, context.simulation_end_utc)
    if dur_sec <= 0.0 or (dur_sec / 3600.0) > context.reliability_config.max_horizon_hours:
        raise InvalidParametersError("Simulation duration violates configured horizon limits.")

    if context.conjunction_event_id is not None:
        if (
            context.conjunction_evidence_id is None
            or context.secondary_record_snapshot is None
            or context.conjunction_original_tca_utc is None
            or context.conjunction_original_separation_km is None
            or context.conjunction_post_tca_observation_hours is None
        ):
            raise InvalidParametersError("Conjunction-linked context is missing required trusted evidence fields.")
        if context.secondary_record_snapshot.norad_cat_id == context.target_norad_id:
            raise InvalidParametersError("Secondary object cannot equal target object.")
        try:
            evidence = collision_service.verify_trusted_conjunction_evidence(
                context.conjunction_evidence_id,
                context.dataset_id,
                context.dataset_metadata_digest,
                context.conjunction_event_id,
                context.conjunction_original_tca_utc,
                context.conjunction_original_separation_km,
                context.target_norad_id,
                context.secondary_record_snapshot.norad_cat_id,
            )
        except ValueError as exc:
            raise InvalidParametersError(str(exc)) from exc
        ev_rec_a, ev_rec_b = evidence.materialize_records()
        ev_t = ev_rec_a if ev_rec_a.norad_cat_id == context.target_norad_id else ev_rec_b
        ev_s = ev_rec_b if ev_rec_a.norad_cat_id == context.target_norad_id else ev_rec_a
        if tuple(sorted((str(k), str(v)) for k, v in ev_t.raw_omm.items())) != context.target_record_snapshot.raw_omm_items:
            raise InvalidParametersError("Target orbital record does not match trusted screening evidence.")
        if tuple(sorted((str(k), str(v)) for k, v in ev_s.raw_omm.items())) != context.secondary_record_snapshot.raw_omm_items:
            raise InvalidParametersError("Secondary orbital record does not match trusted screening evidence.")
        if context.maneuver_time_utc < context.evaluation_reference_time_utc:
            raise InvalidParametersError("maneuver_time_utc cannot precede evaluation_reference_time_utc.")
        if context.maneuver_time_utc >= context.conjunction_original_tca_utc:
            raise InvalidParametersError("maneuver_time_utc must precede original conjunction TCA.")
        req_end = context.conjunction_original_tca_utc + timedelta(
            hours=context.conjunction_post_tca_observation_hours
        )
        if context.simulation_end_utc < req_end:
            raise InvalidParametersError("Simulation end precedes required post-TCA observation interval.")

    k_gcrs = validate_earth_axis(np.array(context.dynamics.earth_symmetry_axis_gcrs, dtype=np.float64))
    target_rec = _frozen_snapshot_to_record(context.target_record_snapshot)
    sgp4_init = orbit_service.propagate_batch([target_rec], [context.maneuver_time_utc])
    if not sgp4_init.validity_mask[0, 0]:
        raise PropagationFailedError("Bound target record failed initial SGP4 validation.")
    s0 = context.initial_pre_maneuver_state
    r0 = np.array([s0.position_gcrs_km.x_km, s0.position_gcrs_km.y_km, s0.position_gcrs_km.z_km], dtype=np.float64)
    v0 = np.array(
        [s0.velocity_gcrs_km_s.vx_km_s, s0.velocity_gcrs_km_s.vy_km_s, s0.velocity_gcrs_km_s.vz_km_s],
        dtype=np.float64,
    )
    if (
        float(np.linalg.norm(r0 - sgp4_init.positions_km[0, 0])) > 1e-8
        or float(np.linalg.norm(v0 - sgp4_init.velocities_km_s[0, 0])) > 1e-11
    ):
        raise InvalidParametersError("Initial pre-maneuver state does not match bound orbital record.")
    validate_orbital_state(
        r0,
        v0,
        k_gcrs,
        min_radius_km=context.reliability_config.min_supported_radius_km,
        max_radius_km=context.reliability_config.max_supported_radius_km,
    )
    return target_rec


def _build_internal_assessment_grid(context: ImmutableSimulationContext) -> Tuple[datetime, ...]:
    t_start = normalize_utc_timestamp(context.simulation_start_utc)
    t_end = normalize_utc_timestamp(context.simulation_end_utc)
    dur_sec = (t_end - t_start).total_seconds()
    max_pts = context.reliability_config.max_internal_assessment_samples
    step = max(60.0, dur_sec / max(1, max_pts - 2))
    n_steps = max(2, int(math.floor(dur_sec / step)))
    times_set = {t_start + timedelta(seconds=k * step) for k in range(n_steps + 1)}
    times_set.add(t_start)
    times_set.add(t_end)
    if context.conjunction_original_tca_utc is not None:
        tca = normalize_utc_timestamp(context.conjunction_original_tca_utc)
        if t_start <= tca <= t_end:
            times_set.add(tca)
    return tuple(sorted(times_set))


def _build_baseline_cache_key(context: ImmutableSimulationContext) -> Tuple[Any, ...]:
    s0 = context.initial_pre_maneuver_state
    snap = context.target_record_snapshot
    return (
        MANEUVER_ALGORITHM_VERSION,
        context.dataset_id,
        context.dataset_metadata_digest,
        context.dataset_token_digest,
        (snap.norad_cat_id, snap.category.value, snap.orbital_epoch_utc, snap.raw_omm_items),
        (
            s0.position_gcrs_km.x_km,
            s0.position_gcrs_km.y_km,
            s0.position_gcrs_km.z_km,
            s0.velocity_gcrs_km_s.vx_km_s,
            s0.velocity_gcrs_km_s.vy_km_s,
            s0.velocity_gcrs_km_s.vz_km_s,
        ),
        context.simulation_start_utc,
        context.simulation_end_utc,
        context.conjunction_original_tca_utc,
        context.dynamics.dynamics_model.value,
        context.dynamics.mu_earth_km3_s2,
        context.dynamics.re_earth_km,
        context.dynamics.rb_earth_km,
        context.dynamics.j2_coefficient,
        context.dynamics.earth_symmetry_axis_gcrs,
        context.solver_settings.rtol,
        context.solver_settings.atol_position_km,
        context.solver_settings.atol_velocity_km_s,
        context.solver_settings.max_step_seconds,
        context.solver_settings.max_evaluations,
        context.solver_settings.max_integration_steps,
        context.reliability_config.min_supported_radius_km,
        context.reliability_config.max_supported_radius_km,
        context.reliability_config.domain_max_subdivisions,
        context.reliability_config.domain_max_intervals,
        context.reliability_config.domain_timeout_seconds,
        context.reliability_config.max_internal_assessment_samples,
        context.reliability_config.max_batch_eval_samples,
    )


def _get_or_compute_baseline(
    context: ImmutableSimulationContext,
    target_record: SatelliteRecord,
    assessment_times: Tuple[datetime, ...],
) -> Tuple[IntegratedOrbitSolution, np.ndarray, np.ndarray, np.ndarray, Tuple[bool, float, float, float], bool]:
    global _peak_single_flight_waiters, _rejected_requests
    key = _build_baseline_cache_key(context)
    owned_slot: Optional[_BaselineSlot] = None
    existing_slot: Optional[_BaselineSlot] = None
    start_gen = 0

    with _baseline_lock:
        cached = _baseline_cache.get(key)
        if cached is not None:
            _baseline_cache.move_to_end(key)
            sol, sp, sv, sm, diag, _ = cached
            _retain_solution_ref(sol)
            return sol, sp, sv, sm, diag, True
        existing_slot = _baseline_inflight.get(key)
        if existing_slot is not None:
            if existing_slot.waiters >= config.MANEUVER_MAX_SINGLE_FLIGHT_WAITERS:
                with _concurrency_lock:
                    _rejected_requests += 1
                raise ManeuverOverloadError("Single-flight waiter limit exceeded for equivalent baseline integration.")
            existing_slot.waiters += 1
            with _concurrency_lock:
                if existing_slot.waiters > _peak_single_flight_waiters:
                    _peak_single_flight_waiters = existing_slot.waiters
        else:
            owned_slot = _BaselineSlot()
            _baseline_inflight[key] = owned_slot
            start_gen = _baseline_cache_gen

    if existing_slot is not None:
        try:
            if not existing_slot.done.wait(timeout=max(60.0, config.MANEUVER_QUEUE_TIMEOUT_SECONDS * 2.0)):
                raise ManeuverOverloadError("Timed out waiting for equivalent baseline integration.")
            if existing_slot.error is not None:
                raise existing_slot.error
            if existing_slot.value is None:
                raise ManeuverOverloadError("Equivalent baseline integration failed without result.")
            sol, sp, sv, sm, diag, _ = existing_slot.value
            _retain_solution_ref(sol)
            return sol, sp, sv, sm, diag, True
        finally:
            with _baseline_lock:
                existing_slot.waiters = max(0, existing_slot.waiters - 1)

    if owned_slot is None:
        raise ManeuverOverloadError("Failed to allocate single-flight baseline slot.")

    dur_sec = (context.simulation_end_utc - context.simulation_start_utc).total_seconds()
    init_steps, init_bytes = _estimate_initial_steps_and_bytes(
        dur_sec,
        context.solver_settings.max_step_seconds,
        context.solver_settings.max_integration_steps,
        context.solver_settings.max_evaluations,
        context.reliability_config.max_internal_assessment_samples,
    )
    reserved_tracker = [0]
    acquired = False

    def _reserve_chunk(chunk_steps: int) -> None:
        extra = chunk_steps * 640
        _reserve_temporary_memory(extra)
        reserved_tracker[0] += extra

    def _reserve_domain(n_segs: int) -> None:
        extra = n_segs * 1536
        _reserve_temporary_memory(extra)
        reserved_tracker[0] += extra

    try:
        _reserve_temporary_memory(init_bytes)
        reserved_tracker[0] += init_bytes
        _acquire_integration_permit()
        acquired = True

        s0 = context.initial_pre_maneuver_state
        r0 = np.array([s0.position_gcrs_km.x_km, s0.position_gcrs_km.y_km, s0.position_gcrs_km.z_km], dtype=np.float64)
        v0 = np.array(
            [s0.velocity_gcrs_km_s.vx_km_s, s0.velocity_gcrs_km_s.vy_km_s, s0.velocity_gcrs_km_s.vz_km_s],
            dtype=np.float64,
        )
        k_gcrs = np.array(context.dynamics.earth_symmetry_axis_gcrs, dtype=np.float64)
        sol = integrate_orbit_dop853(
            start_utc=context.simulation_start_utc,
            initial_r_km=r0,
            initial_v_km_s=v0,
            duration_seconds=dur_sec,
            dynamics_model=context.dynamics.dynamics_model,
            k_gcrs=k_gcrs,
            rtol=context.solver_settings.rtol,
            atol_pos_km=context.solver_settings.atol_position_km,
            atol_vel_km_s=context.solver_settings.atol_velocity_km_s,
            max_step_seconds=context.solver_settings.max_step_seconds,
            max_evaluations=context.solver_settings.max_evaluations,
            min_radius_km=context.reliability_config.min_supported_radius_km,
            max_radius_km=context.reliability_config.max_supported_radius_km,
            max_steps=context.solver_settings.max_integration_steps,
            domain_max_depth=context.reliability_config.domain_max_subdivisions,
            domain_max_intervals=context.reliability_config.domain_max_intervals,
            domain_timeout_seconds=context.reliability_config.domain_timeout_seconds,
            max_batch_samples=context.reliability_config.max_batch_eval_samples,
            initial_reserved_steps=init_steps,
            reserve_step_chunk_fn=_reserve_chunk,
            reserve_domain_work_fn=_reserve_domain,
        )
        diag = compute_solution_diagnostics(sol, context.dynamics.dynamics_model, k_gcrs)
        sgp4_batch = orbit_service.propagate_batch([target_record], assessment_times)
        sp = sgp4_batch.positions_km[0].copy()
        sv = sgp4_batch.velocities_km_s[0].copy()
        sm = sgp4_batch.validity_mask[0].copy()
        sp.setflags(write=False)
        sv.setflags(write=False)
        sm.setflags(write=False)

        est_bytes = sol.estimated_memory_bytes() + sp.nbytes + sv.nbytes + sm.nbytes
        val = (sol, sp, sv, sm, diag, est_bytes)
        should_cache = (sol.status == IntegrationStatus.COMPLETED) and bool(diag[0])

        _atomic_transfer_to_retained(
            sol,
            reserved_tracker,
            cache_key=key,
            cache_val=val,
            start_gen=start_gen,
            should_cache=should_cache,
        )
        owned_slot.value = val
        return sol, sp, sv, sm, diag, False
    except _MemoryBudgetExceeded as exc:
        err = ManeuverOverloadError(str(exc))
        owned_slot.error = err
        raise err from exc
    except BaseException as exc:
        owned_slot.error = exc
        raise
    finally:
        if acquired:
            _release_integration_permit()
        if reserved_tracker[0] > 0:
            _release_temporary_memory(reserved_tracker[0])
        with _baseline_lock:
            if _baseline_inflight.get(key) is owned_slot:
                _baseline_inflight.pop(key, None)
        owned_slot.done.set()


def _compute_deviation_metrics(
    pos_a: np.ndarray,
    vel_a: np.ndarray,
    pos_b: np.ndarray,
    vel_b: np.ndarray,
    valid_mask: Optional[np.ndarray] = None,
    tca_idx: Optional[int] = None,
) -> Optional[DeviationMetrics]:
    n = len(pos_a)
    if valid_mask is not None:
        if not valid_mask.any():
            return None
        dr = pos_a[valid_mask] - pos_b[valid_mask]
        dv = vel_a[valid_mask] - vel_b[valid_mask]
        final_p: Optional[float] = float(np.linalg.norm(pos_a[-1] - pos_b[-1])) if bool(valid_mask[-1]) else None
        final_v: Optional[float] = float(np.linalg.norm(vel_a[-1] - vel_b[-1])) if bool(valid_mask[-1]) else None
    else:
        dr = pos_a - pos_b
        dv = vel_a - vel_b
        final_p = float(np.linalg.norm(dr[-1])) if n > 0 else None
        final_v = float(np.linalg.norm(dv[-1])) if n > 0 else None

    pos_norms = np.linalg.norm(dr, axis=1)
    vel_norms = np.linalg.norm(dv, axis=1)

    tca_p: Optional[float] = None
    tca_v: Optional[float] = None
    if tca_idx is not None and 0 <= tca_idx < n:
        if valid_mask is None or bool(valid_mask[tca_idx]):
            tca_p = float(np.linalg.norm(pos_a[tca_idx] - pos_b[tca_idx]))
            tca_v = float(np.linalg.norm(vel_a[tca_idx] - vel_b[tca_idx]))

    return DeviationMetrics(
        max_position_diff_km=float(np.max(pos_norms)),
        final_position_diff_km=final_p,
        tca_position_diff_km=tca_p,
        max_velocity_diff_km_s=float(np.max(vel_norms)),
        final_velocity_diff_km_s=final_v,
        tca_velocity_diff_km_s=tca_v,
    )


def _assess_model_disagreement(
    disagreement_metrics: Optional[DeviationMetrics],
    maneuver_metrics: DeviationMetrics,
    rel_cfg: ReliabilityConfigSnapshot,
    orig_sep_km: Optional[float],
    duration_hours: float,
    total_samples: int,
    valid_samples: int,
    extrema_refined: bool = False,
) -> ModelDisagreementReport:
    cov = (valid_samples / total_samples) if total_samples > 0 else 0.0
    if disagreement_metrics is None or valid_samples == 0:
        return ModelDisagreementReport(
            status=ModelDisagreementStatus.UNAVAILABLE,
            metrics=None,
            relative_to_original_separation=None,
            relative_to_maneuver_displacement=None,
            propagation_duration_hours=duration_hours,
            assessment_samples_total=total_samples,
            assessment_samples_valid=valid_samples,
            assessment_coverage_fraction=cov,
            extrema_refined=extrema_refined,
            threshold_boundary_unresolved=False,
            warnings=("SGP4 reference propagation failed across all internal assessment timestamps.",),
            note="Model disagreement unavailable because SGP4 reference states could not be evaluated.",
        )

    if cov < 1.0:
        return ModelDisagreementReport(
            status=ModelDisagreementStatus.INSUFFICIENT_COVERAGE,
            metrics=disagreement_metrics,
            relative_to_original_separation=None,
            relative_to_maneuver_displacement=None,
            propagation_duration_hours=duration_hours,
            assessment_samples_total=total_samples,
            assessment_samples_valid=valid_samples,
            assessment_coverage_fraction=cov,
            extrema_refined=extrema_refined,
            threshold_boundary_unresolved=False,
            warnings=(f"Partial SGP4 reference coverage ({valid_samples}/{total_samples} assessment samples).",),
            note="Insufficient SGP4 comparison coverage; cannot certify model agreement.",
        )

    max_p = disagreement_metrics.max_position_diff_km
    max_v = disagreement_metrics.max_velocity_diff_km_s
    rel_sep = (max_p / orig_sep_km) if (orig_sep_km is not None and orig_sep_km > 1e-9) else None
    rel_disp = (
        max_p / maneuver_metrics.max_position_diff_km
        if maneuver_metrics.max_position_diff_km > 1e-9
        else None
    )

    near_boundary = (
        abs(max_p - rel_cfg.acceptable_pos_km) <= 0.005 * rel_cfg.acceptable_pos_km
        or abs(max_p - rel_cfg.excessive_pos_km) <= 0.005 * rel_cfg.excessive_pos_km
        or abs(max_v - rel_cfg.acceptable_vel_km_s) <= 0.005 * rel_cfg.acceptable_vel_km_s
        or abs(max_v - rel_cfg.excessive_vel_km_s) <= 0.005 * rel_cfg.excessive_vel_km_s
    )

    warnings: List[str] = []
    if (
        max_p > rel_cfg.excessive_pos_km
        or max_v > rel_cfg.excessive_vel_km_s
        or (rel_sep is not None and rel_sep > rel_cfg.rel_sep_max and max_p > 1.0)
    ):
        status = ModelDisagreementStatus.EXCESSIVE
        warnings.append(
            f"Numerical-vs-SGP4 disagreement ({max_p:.3f} km, {max_v:.5f} km/s) exceeds excessive threshold."
        )
        note = "Excessive disagreement between DOP853 (central+J2) and SGP4; simulation is unsuitable for direct avoidance conclusions."
    elif (
        max_p > rel_cfg.acceptable_pos_km
        or max_v > rel_cfg.acceptable_vel_km_s
        or (rel_disp is not None and rel_disp > rel_cfg.rel_disp_max)
    ):
        status = ModelDisagreementStatus.ELEVATED
        warnings.append(
            f"Elevated numerical-vs-SGP4 disagreement ({max_p:.3f} km, {max_v:.5f} km/s) relative to thresholds or maneuver displacement."
        )
        note = "Elevated model disagreement; additional validation required."
    else:
        status = ModelDisagreementStatus.ACCEPTABLE
        note = "Numerical-vs-SGP4 disagreement is within configured heuristic screening tolerances (not a calibrated covariance bound)."

    if near_boundary:
        warnings.append("Model disagreement extremum lies near a classification threshold boundary.")

    return ModelDisagreementReport(
        status=status,
        metrics=disagreement_metrics,
        relative_to_original_separation=rel_sep,
        relative_to_maneuver_displacement=rel_disp,
        propagation_duration_hours=duration_hours,
        assessment_samples_total=total_samples,
        assessment_samples_valid=valid_samples,
        assessment_coverage_fraction=cov,
        extrema_refined=extrema_refined,
        threshold_boundary_unresolved=near_boundary,
        warnings=tuple(warnings),
        note=note,
    )


def _compute_suitability_status(
    context: ImmutableSimulationContext,
    integration_status: IntegrationStatus,
    diagnostics: NumericalDiagnosticsReport,
    disagreement: ModelDisagreementReport,
) -> SimulationSuitabilityStatus:
    if integration_status != IntegrationStatus.COMPLETED:
        return SimulationSuitabilityStatus.UNSUITABLE_FAILED_OR_TERMINATED
    if (
        not diagnostics.finite_state_valid
        or diagnostics.continuous_domain_status != ContinuousDomainStatus.VALID
        or not diagnostics.diagnostics_passed
        or diagnostics.zero_dv_equivalence_verified is False
        or disagreement.status in {ModelDisagreementStatus.UNAVAILABLE, ModelDisagreementStatus.INSUFFICIENT_COVERAGE}
    ):
        return SimulationSuitabilityStatus.UNSUITABLE_INSUFFICIENT_VALIDATION
    if disagreement.status == ModelDisagreementStatus.EXCESSIVE:
        return SimulationSuitabilityStatus.UNSUITABLE_EXCESSIVE_DISAGREEMENT
    if (
        disagreement.status == ModelDisagreementStatus.ELEVATED
        or disagreement.threshold_boundary_unresolved
        or diagnostics.small_maneuver_near_resolution
        or context.orbital_epoch_utc is None
        or context.freshness != DataFreshness.FRESH
        or context.data_source_status in {"unavailable", "unknown"}
        or (
            context.conjunction_screening_completeness is not None
            and context.conjunction_screening_completeness != ScreeningCompleteness.COMPLETE
        )
        or (
            context.conjunction_refinement_status is not None
            and context.conjunction_refinement_status != "converged"
        )
    ):
        return SimulationSuitabilityStatus.REQUIRES_ADDITIONAL_VALIDATION
    return SimulationSuitabilityStatus.SUITABLE_FOR_FURTHER_ASSESSMENT


def simulate_impulsive_maneuver_lightweight(
    context: ImmutableSimulationContext,
    delta_v_input: ManeuverDeltaVInput,
    capability_status: ManeuverCapabilityStatus = ManeuverCapabilityStatus.UNVERIFIED_HYPOTHETICAL,
) -> LightweightManeuverResult:
    if capability_status != ManeuverCapabilityStatus.UNVERIFIED_HYPOTHETICAL:
        raise InvalidParametersError("Only UNVERIFIED_HYPOTHETICAL capability status is supported.")

    target_record = _validate_context_at_boundary(context)
    s0 = context.initial_pre_maneuver_state
    r0 = np.array([s0.position_gcrs_km.x_km, s0.position_gcrs_km.y_km, s0.position_gcrs_km.z_km], dtype=np.float64)
    v0 = np.array(
        [s0.velocity_gcrs_km_s.vx_km_s, s0.velocity_gcrs_km_s.vy_km_s, s0.velocity_gcrs_km_s.vz_km_s],
        dtype=np.float64,
    )
    dv_summary = resolve_delta_v(
        r0, v0, delta_v_input, max_delta_v_m_s=context.reliability_config.max_delta_v_m_s
    )
    dv_vec_km_s = np.array(
        [dv_summary.gcrs_vx_km_s, dv_summary.gcrs_vy_km_s, dv_summary.gcrs_vz_km_s],
        dtype=np.float64,
    )
    v_post = v0 + dv_vec_km_s
    k_gcrs = np.array(context.dynamics.earth_symmetry_axis_gcrs, dtype=np.float64)
    validate_orbital_state(
        r0,
        v_post,
        k_gcrs,
        min_radius_km=context.reliability_config.min_supported_radius_km,
        max_radius_km=context.reliability_config.max_supported_radius_km,
    )

    assessment_times = _build_internal_assessment_grid(context)
    base_sol, sgp4_pos, sgp4_vel, sgp4_mask, base_diag, base_reused = _get_or_compute_baseline(
        context, target_record, assessment_times
    )
    base_pinned = True
    man_sol: Optional[IntegratedOrbitSolution] = None
    man_pinned = False
    dur_sec = (context.simulation_end_utc - context.simulation_start_utc).total_seconds()
    dur_hours = dur_sec / 3600.0

    try:
        if dv_summary.magnitude_m_s == 0.0:
            man_sol = base_sol
            _retain_solution_ref(man_sol)
            man_pinned = True
            man_diag = base_diag
        else:
            init_steps, init_bytes = _estimate_initial_steps_and_bytes(
                dur_sec,
                context.solver_settings.max_step_seconds,
                context.solver_settings.max_integration_steps,
                context.solver_settings.max_evaluations,
                context.reliability_config.max_internal_assessment_samples,
            )
            reserved_tracker = [0]
            acquired = False

            def _reserve_chunk(chunk_steps: int) -> None:
                extra = chunk_steps * 640
                _reserve_temporary_memory(extra)
                reserved_tracker[0] += extra

            def _reserve_domain(n_segs: int) -> None:
                extra = n_segs * 1536
                _reserve_temporary_memory(extra)
                reserved_tracker[0] += extra

            try:
                _reserve_temporary_memory(init_bytes)
                reserved_tracker[0] += init_bytes
                _acquire_integration_permit()
                acquired = True
                man_sol = integrate_orbit_dop853(
                    start_utc=context.simulation_start_utc,
                    initial_r_km=r0,
                    initial_v_km_s=v_post,
                    duration_seconds=dur_sec,
                    dynamics_model=context.dynamics.dynamics_model,
                    k_gcrs=k_gcrs,
                    rtol=context.solver_settings.rtol,
                    atol_pos_km=context.solver_settings.atol_position_km,
                    atol_vel_km_s=context.solver_settings.atol_velocity_km_s,
                    max_step_seconds=context.solver_settings.max_step_seconds,
                    max_evaluations=context.solver_settings.max_evaluations,
                    min_radius_km=context.reliability_config.min_supported_radius_km,
                    max_radius_km=context.reliability_config.max_supported_radius_km,
                    max_steps=context.solver_settings.max_integration_steps,
                    domain_max_depth=context.reliability_config.domain_max_subdivisions,
                    domain_max_intervals=context.reliability_config.domain_max_intervals,
                    domain_timeout_seconds=context.reliability_config.domain_timeout_seconds,
                    max_batch_samples=context.reliability_config.max_batch_eval_samples,
                    initial_reserved_steps=init_steps,
                    reserve_step_chunk_fn=_reserve_chunk,
                    reserve_domain_work_fn=_reserve_domain,
                )
                man_diag = compute_solution_diagnostics(man_sol, context.dynamics.dynamics_model, k_gcrs)
                _atomic_transfer_to_retained(man_sol, reserved_tracker)
                man_pinned = True
            except _MemoryBudgetExceeded as exc:
                raise ManeuverOverloadError(str(exc)) from exc
            finally:
                if acquired:
                    _release_integration_permit()
                if reserved_tracker[0] > 0:
                    _release_temporary_memory(reserved_tracker[0])

        warnings: List[str] = [
            "Maneuver capability is unverified; simulation uses hypothetical impulse inputs only."
        ]
        term_time: Optional[datetime] = None
        term_unc: Optional[float] = None
        term_reason: Optional[str] = None
        if man_sol.status != IntegrationStatus.COMPLETED:
            overall_status = man_sol.status
            term_time = man_sol.termination_time_utc
            term_unc = man_sol.termination_time_uncertainty_sec
            term_reason = man_sol.termination_reason
        elif base_sol.status != IntegrationStatus.COMPLETED:
            overall_status = base_sol.status
            term_time = base_sol.termination_time_utc
            term_unc = base_sol.termination_time_uncertainty_sec
            term_reason = base_sol.termination_reason
        else:
            overall_status = IntegrationStatus.COMPLETED

        completed_sec = min(base_sol.final_t_sec, man_sol.final_t_sec) if overall_status == IntegrationStatus.COMPLETED else max(0.0, man_sol.final_t_sec)
        validated_end_sec = (
            min(base_sol.validated_interval_end_seconds, man_sol.validated_interval_end_seconds)
            if overall_status == IntegrationStatus.COMPLETED
            else max(0.0, min(base_sol.validated_interval_end_seconds, man_sol.validated_interval_end_seconds))
        )

        if overall_status == IntegrationStatus.COMPLETED:
            base_p, base_v = base_sol.evaluate_timestamps(assessment_times)
            man_p, man_v = man_sol.evaluate_timestamps(assessment_times)

            tca_idx: Optional[int] = None
            if context.conjunction_original_tca_utc is not None:
                tca_norm = normalize_utc_timestamp(context.conjunction_original_tca_utc)
                if tca_norm in assessment_times:
                    tca_idx = assessment_times.index(tca_norm)

            man_dev = _compute_deviation_metrics(man_p, man_v, base_p, base_v, tca_idx=tca_idx)
            assert man_dev is not None

            zero_ok: Optional[bool] = None
            if dv_summary.magnitude_m_s == 0.0:
                zero_ok = (man_dev.max_position_diff_km <= 1e-12) and (man_dev.max_velocity_diff_km_s <= 1e-15)
                if not zero_ok:
                    warnings.append("Zero-delta-v equivalence diagnostic failed.")

            small_near_res = (0.0 < dv_summary.magnitude_m_s <= 1e-3) and (man_dev.max_position_diff_km < 1e-4)
            finite_ok = bool(np.isfinite(base_p).all() and np.isfinite(base_v).all() and np.isfinite(man_p).all() and np.isfinite(man_v).all())
            diag_passed = bool(finite_ok and base_diag[0] and man_diag[0] and (zero_ok is not False))

            diag_warnings: List[str] = []
            if not diag_passed:
                diag_warnings.append("Numerical conservation or derivative consistency diagnostic failed.")
            if small_near_res:
                diag_warnings.append("Small impulse displacement approaches numerical resolution scale.")

            diagnostics = NumericalDiagnosticsReport(
                finite_state_valid=finite_ok,
                continuous_domain_status=man_sol.domain_status,
                diagnostics_passed=diag_passed,
                convergence_verified=False,
                baseline_max_rel_energy_drift=base_diag[1],
                baseline_max_rel_angmom_drift=base_diag[2],
                maneuvered_max_rel_energy_drift=man_diag[1],
                maneuvered_max_rel_angmom_drift=man_diag[2],
                zero_dv_equivalence_verified=zero_ok,
                derivative_consistency_error_km_s=max(base_diag[3], man_diag[3]),
                small_maneuver_near_resolution=small_near_res,
                warnings=tuple(diag_warnings),
            )

            mod_dev = _compute_deviation_metrics(
                base_p, base_v, sgp4_pos, sgp4_vel, valid_mask=sgp4_mask, tca_idx=tca_idx
            )
            extrema_refined = False
            if mod_dev is not None and bool(sgp4_mask.all()) and len(assessment_times) >= 3:
                p_diffs = np.linalg.norm(base_p - sgp4_pos, axis=1)
                v_diffs = np.linalg.norm(base_v - sgp4_vel, axis=1)
                p_idx = int(np.argmax(p_diffs))
                v_idx = int(np.argmax(v_diffs))
                ref_times: List[datetime] = []
                for peak_idx in {p_idx, v_idx}:
                    t_lo = assessment_times[max(0, peak_idx - 1)]
                    t_hi = assessment_times[min(len(assessment_times) - 1, peak_idx + 1)]
                    span_s = (t_hi - t_lo).total_seconds()
                    if span_s > 0.0:
                        for k_sub in range(1, 16):
                            ref_times.append(t_lo + timedelta(seconds=(span_s * k_sub) / 16.0))
                if ref_times:
                    ref_bp, ref_bv = base_sol.evaluate_timestamps(ref_times)
                    ref_sgp4 = orbit_service.propagate_batch([target_record], ref_times)
                    if bool(ref_sgp4.validity_mask[0].all()):
                        ref_p_max = float(np.max(np.linalg.norm(ref_bp - ref_sgp4.positions_km[0], axis=1)))
                        ref_v_max = float(np.max(np.linalg.norm(ref_bv - ref_sgp4.velocities_km_s[0], axis=1)))
                        mod_dev = DeviationMetrics(
                            max_position_diff_km=max(mod_dev.max_position_diff_km, ref_p_max),
                            final_position_diff_km=mod_dev.final_position_diff_km,
                            tca_position_diff_km=mod_dev.tca_position_diff_km,
                            max_velocity_diff_km_s=max(mod_dev.max_velocity_diff_km_s, ref_v_max),
                            final_velocity_diff_km_s=mod_dev.final_velocity_diff_km_s,
                            tca_velocity_diff_km_s=mod_dev.tca_velocity_diff_km_s,
                        )
                        extrema_refined = True
            disagreement = _assess_model_disagreement(
                mod_dev,
                man_dev,
                context.reliability_config,
                context.conjunction_original_separation_km,
                dur_hours,
                len(assessment_times),
                int(np.sum(sgp4_mask)),
                extrema_refined=extrema_refined,
            )
            warnings.extend(disagreement.warnings)
            warnings.extend(diag_warnings)
            handle: Optional[ManeuverTrajectoryHandle] = ManeuverTrajectoryHandle(context, base_sol, man_sol)
        else:
            if term_reason:
                warnings.append(term_reason)
            man_dev = None
            diagnostics = NumericalDiagnosticsReport(
                finite_state_valid=False,
                continuous_domain_status=man_sol.domain_status if man_sol.status != IntegrationStatus.COMPLETED else base_sol.domain_status,
                diagnostics_passed=False,
                convergence_verified=False,
                warnings=("Integration failed or terminated early.",),
            )
            disagreement = ModelDisagreementReport(
                status=ModelDisagreementStatus.UNAVAILABLE,
                metrics=None,
                relative_to_original_separation=None,
                relative_to_maneuver_displacement=None,
                propagation_duration_hours=dur_hours,
                assessment_samples_total=len(assessment_times),
                assessment_samples_valid=0,
                assessment_coverage_fraction=0.0,
                warnings=("Integration did not complete normally.",),
                note="Model disagreement unavailable because numerical integration terminated early or failed.",
            )
            handle = None

        suitability = _compute_suitability_status(context, overall_status, diagnostics, disagreement)
        sim_id = hashlib.sha256(
            f"{MANEUVER_ALGORITHM_VERSION}|{context.context_id}|{dv_summary.gcrs_vx_km_s}|{dv_summary.gcrs_vy_km_s}|"
            f"{dv_summary.gcrs_vz_km_s}|{capability_status.value}".encode("utf-8")
        ).hexdigest()[:16]

        return LightweightManeuverResult(
            simulation_id=sim_id,
            context=context,
            delta_v=dv_summary,
            initial_post_maneuver_state=_to_state_vector(context.maneuver_time_utc, r0, v_post),
            integration_status=overall_status,
            actual_completed_duration_seconds=completed_sec,
            validated_interval_end_seconds=validated_end_sec,
            termination_timestamp_utc=term_time,
            termination_time_uncertainty_seconds=term_unc,
            termination_reason=term_reason,
            baseline_solver_evaluations=base_sol.solver_evals,
            maneuvered_solver_evaluations=man_sol.solver_evals,
            baseline_reused_from_cache=base_reused,
            maneuver_induced_deviations=man_dev,
            model_disagreement=disagreement,
            numerical_diagnostics=diagnostics,
            numerical_validation_passed=diagnostics.diagnostics_passed,
            suitability_status=suitability,
            capability_status=capability_status,
            warnings=tuple(warnings),
            trajectory_handle=handle,
        )
    finally:
        if man_pinned and man_sol is not None:
            _release_solution_ref(man_sol)
        if base_pinned:
            _release_solution_ref(base_sol)


def to_full_simulation_result(
    lw: LightweightManeuverResult,
    output_step_seconds: int = 60,
    include_sgp4_reference: bool = True,
) -> ManeuverSimulationResult:
    if output_step_seconds < 1:
        raise InvalidParametersError("output_step_seconds must be >= 1.")
    if lw.trajectory_handle is not None and lw.trajectory_handle.is_released:
        raise InvalidParametersError("Cannot build full simulation result from a released trajectory handle.")
    ctx = lw.context
    dur_hours = (ctx.simulation_end_utc - ctx.simulation_start_utc).total_seconds() / 3600.0
    sample_times = orbit_service.generate_trajectory_timestamps(
        start_time=ctx.simulation_start_utc,
        duration_hours=dur_hours,
        step_seconds=output_step_seconds,
    )
    if len(sample_times) > config.MANEUVER_MAX_OUTPUT_SAMPLES:
        raise InvalidParametersError(
            f"Requested output samples ({len(sample_times)}) exceeds MANEUVER_MAX_OUTPUT_SAMPLES ({config.MANEUVER_MAX_OUTPUT_SAMPLES})."
        )

    if lw.integration_status == IntegrationStatus.COMPLETED and lw.trajectory_handle is not None:
        base_p, base_v = lw.trajectory_handle.evaluate_baseline_batch(sample_times)
        man_p, man_v = lw.trajectory_handle.evaluate_maneuvered_batch(sample_times)
        base_traj = _to_trajectory_samples(sample_times, base_p, base_v)
        man_traj = _to_trajectory_samples(sample_times, man_p, man_v)
        if include_sgp4_reference:
            sp, sv, sm = lw.trajectory_handle.evaluate_sgp4_batch(sample_times)
            sgp4_traj = _to_trajectory_samples(sample_times, sp, sv) if bool(sm.all()) else None
        else:
            sgp4_traj = None
    else:
        base_traj = TrajectorySamples(timestamps_utc=[], positions_gcrs_km=[], velocities_gcrs_km_s=[])
        man_traj = TrajectorySamples(timestamps_utc=[], positions_gcrs_km=[], velocities_gcrs_km_s=[])
        sgp4_traj = None

    return ManeuverSimulationResult(
        simulation_id=lw.simulation_id,
        context_id=ctx.context_id,
        dataset_id=ctx.dataset_id,
        target_norad_id=ctx.target_norad_id,
        target_object_name=ctx.target_object_name,
        target_category=ctx.target_category,
        conjunction_event_id=ctx.conjunction_event_id,
        capability_status=lw.capability_status,
        maneuver_time_utc=ctx.maneuver_time_utc,
        evaluation_reference_time_utc=ctx.evaluation_reference_time_utc,
        simulation_start_utc=ctx.simulation_start_utc,
        simulation_end_utc=ctx.simulation_end_utc,
        actual_completed_duration_seconds=lw.actual_completed_duration_seconds,
        validated_interval_end_seconds=lw.validated_interval_end_seconds,
        initial_pre_maneuver_state=ctx.initial_pre_maneuver_state,
        initial_post_maneuver_state=lw.initial_post_maneuver_state,
        delta_v=lw.delta_v,
        baseline_numerical_trajectory=base_traj,
        maneuvered_numerical_trajectory=man_traj,
        sgp4_reference_trajectory=sgp4_traj,
        maneuver_induced_deviations=lw.maneuver_induced_deviations,
        model_disagreement=lw.model_disagreement,
        numerical_diagnostics=lw.numerical_diagnostics,
        integration_status=lw.integration_status,
        termination_timestamp_utc=lw.termination_timestamp_utc,
        termination_time_uncertainty_seconds=lw.termination_time_uncertainty_seconds,
        termination_reason=lw.termination_reason,
        baseline_solver_evaluations=lw.baseline_solver_evaluations,
        maneuvered_solver_evaluations=lw.maneuvered_solver_evaluations,
        baseline_reused_from_cache=lw.baseline_reused_from_cache,
        numerical_validation_passed=lw.numerical_validation_passed,
        suitability_status=lw.suitability_status,
        dynamics=ctx.dynamics,
        solver_settings=ctx.solver_settings,
        orbital_epoch_utc=ctx.orbital_epoch_utc,
        retrieved_at_utc=ctx.retrieved_at_utc,
        data_source_status=ctx.data_source_status,
        freshness=ctx.freshness,
        algorithm_version=MANEUVER_ALGORITHM_VERSION,
        warnings=tuple(lw.warnings),
        scientific_limitations=_SCIENTIFIC_LIMITATIONS,
    )


def simulate_impulsive_maneuver(
    context: ImmutableSimulationContext,
    delta_v_input: ManeuverDeltaVInput,
    target_record: Optional[SatelliteRecord] = None,
    output_step_seconds: int = 60,
    include_sgp4_reference: bool = True,
    capability_status: ManeuverCapabilityStatus = ManeuverCapabilityStatus.UNVERIFIED_HYPOTHETICAL,
) -> Tuple[ManeuverSimulationResult, Optional[ManeuverTrajectoryHandle]]:
    if target_record is not None:
        if (
            target_record.norad_cat_id != context.target_norad_id
            or target_record.category != context.target_category
            or tuple(sorted((str(k), str(v)) for k, v in target_record.raw_omm.items())) != context.raw_omm_items
        ):
            raise InvalidParametersError(
                "Supplied target_record conflicts with bound ImmutableSimulationContext."
            )
    lw = simulate_impulsive_maneuver_lightweight(
        context, delta_v_input, capability_status=capability_status
    )
    res = to_full_simulation_result(
        lw, output_step_seconds=output_step_seconds, include_sgp4_reference=include_sgp4_reference
    )
    return res, lw.trajectory_handle
