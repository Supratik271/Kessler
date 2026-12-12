import hashlib
import math
import os
import threading
import time
import uuid
from collections import OrderedDict
from concurrent.futures import Future, ThreadPoolExecutor, TimeoutError as FuturesTimeoutError
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple

import numpy as np
from scipy.spatial import cKDTree

from app import config

from app.config import (
    COLLISION_DEFAULT_HORIZON_HOURS,
    COLLISION_DEFAULT_LIMIT,
    COLLISION_DEFAULT_STEP_SECONDS,
    COLLISION_DEFAULT_THRESHOLD_KM,
    COLLISION_BG_MAX_HORIZON_HOURS,
    COLLISION_MAX_CANDIDATE_INTERVALS,
    COLLISION_MAX_COARSE_PAIR_INTERVALS,
    COLLISION_MAX_CONCURRENT_SCREENINGS,
    COLLISION_MAX_HORIZON_HOURS,
    COLLISION_MAX_LIMIT,
    COLLISION_MAX_OBJECTS,
    COLLISION_MAX_PAIRS,
    COLLISION_MAX_QUEUED_SCREENINGS,
    COLLISION_MAX_REFINEMENT_EVALS_PER_SCREENING,
    COLLISION_MAX_STEP_SECONDS,
    COLLISION_MAX_STORED_EVENTS,
    COLLISION_MAX_SUBDIVISION_DEPTH,
    COLLISION_MAX_TEMP_MEMORY_MB,
    COLLISION_MAX_THRESHOLD_KM,
    COLLISION_MIN_STEP_SECONDS,
    COLLISION_MIN_SUBDIVISION_INTERVAL_SECONDS,
    COLLISION_MIN_THRESHOLD_KM,
    COLLISION_PAIR_BATCH_SIZE,
    COLLISION_QUEUE_TIMEOUT_SECONDS,
    COLLISION_REFINE_TOLERANCE_SECONDS,
    COLLISION_RESULT_CACHE_MAX_SIZE,
    COLLISION_RESULT_CACHE_TTL_SECONDS,
    COLLISION_SCREENING_TIMEOUT_SECONDS,
    COLLISION_TIME_BUCKET_SECONDS,
    ORBIT_BATCH_MAX_OBJECT_TIME_SAMPLES,
    ORBIT_MAX_SAMPLES_PER_OBJECT,
)
from app.models.collision import (
    CollisionScreenResponse,
    ConjunctionEvent,
    ConjunctionObjectState,
    LatestCollisionSummaryResponse,
    ScreeningCompleteness,
    ScreeningMode,
    ScreeningSummary,
)
from app.models.orbit import CartesianPosition, CartesianVelocity
from app.models.satellite import DataFreshness, DataSourceStatus, SatelliteCategory, SatelliteRecord
from app.services import orbit_service, satellite_service
from app.services.orbit_service import (
    InvalidParametersError,
    ProviderUnavailableError,
    SatelliteNotFoundError,
)


class ScreeningOverloadError(RuntimeError):
    pass


class _InflightSlot:
    def __init__(self) -> None:
        self.done = threading.Event()
        self.result: Optional[Tuple[ScreeningSummary, List[ConjunctionEvent], bool]] = None
        self.error: Optional[BaseException] = None


ALGORITHM_VERSION = "3.2.0"
GOLDEN_RATIO = (math.sqrt(5.0) - 1.0) / 2.0
THRESHOLD_BOUNDARY_EPSILON_KM = 1e-9
MU_EARTH_KM3_S2 = 398600.4418
R_EARTH_MIN_KM = 6371.0
ORBITAL_PERTURBATION_ALLOWANCE_KM_S2 = 0.002
MAX_STATE_CACHE_ENTRIES = 200000

StateEvaluator = Callable[
    [int, Sequence[datetime]],
    Tuple[np.ndarray, np.ndarray, np.ndarray],
]

_executor_lock = threading.Lock()
_executor: Optional[ThreadPoolExecutor] = ThreadPoolExecutor(
    max_workers=COLLISION_MAX_CONCURRENT_SCREENINGS,
    thread_name_prefix="kessler-collision",
)
_capacity_semaphore = threading.BoundedSemaphore(
    COLLISION_MAX_CONCURRENT_SCREENINGS + COLLISION_MAX_QUEUED_SCREENINGS
)
_execution_semaphore = threading.BoundedSemaphore(COLLISION_MAX_CONCURRENT_SCREENINGS)
_slot_release_listeners: List[Callable[[], None]] = []
_slot_listener_lock = threading.Lock()


def register_execution_slot_listener(cb: Callable[[], None]) -> None:
    with _slot_listener_lock:
        if cb not in _slot_release_listeners:
            _slot_release_listeners.append(cb)


def acquire_execution_slot(blocking: bool = True, timeout: Optional[float] = None) -> bool:
    if not blocking:
        return _execution_semaphore.acquire(blocking=False)
    return _execution_semaphore.acquire(timeout=timeout)


def release_execution_slot() -> None:
    _execution_semaphore.release()
    with _slot_listener_lock:
        listeners = list(_slot_release_listeners)
    for cb in listeners:
        try:
            cb()
        except Exception:
            pass


class _CompositeCancelEvent:
    """Thread-safe composite cancel event triggered by either per-run cancellation or shutdown."""

    def __init__(self, primary: Optional[threading.Event], secondary: Optional[threading.Event]) -> None:
        self._primary = primary
        self._secondary = secondary

    def is_set(self) -> bool:
        return (self._primary is not None and self._primary.is_set()) or (
            self._secondary is not None and self._secondary.is_set()
        )
_cache_lock = threading.RLock()
_cache_generation: int = 0
_result_cache: "OrderedDict[str, Tuple[float, ScreeningSummary, List[ConjunctionEvent], bool]]" = OrderedDict()
_result_cache_evidence_meta: Dict[str, Tuple[Tuple[SatelliteRecord, ...], str, str]] = {}
_fast_cache_key_map: "OrderedDict[Tuple[Any, ...], str]" = OrderedDict()
_inflight_futures: Dict[str, _InflightSlot] = {}
_latest_completed_summary: Optional[ScreeningSummary] = None
_latest_completed_dataset_id: Optional[str] = None
_latest_completed_scope: Optional[Tuple[ScreeningMode, Optional[int], Optional[str]]] = None
_shutdown_flag = threading.Event()


class TrustedEvidenceCapacityError(RuntimeError):
    pass


@dataclass(frozen=True)
class TrustedScreeningEvidence:
    evidence_id: str
    dataset_id: str
    metadata_digest: str
    screening_completeness: ScreeningCompleteness
    evaluation_reference_time_utc: datetime
    event_digest: str
    event_id: str
    tca_utc: datetime
    minimum_separation_km: float
    norad_a: int
    norad_b: int
    event_json: str
    object_a_json: str
    object_b_json: str
    estimated_bytes: int

    def materialize_event(self) -> ConjunctionEvent:
        return ConjunctionEvent.model_validate_json(self.event_json)

    def materialize_records(self) -> Tuple[SatelliteRecord, SatelliteRecord]:
        return (
            SatelliteRecord.model_validate_json(self.object_a_json),
            SatelliteRecord.model_validate_json(self.object_b_json),
        )


_evidence_lock = threading.RLock()
_trusted_evidence_store: "OrderedDict[str, TrustedScreeningEvidence]" = OrderedDict()
_trusted_evidence_owners: Dict[str, Set[str]] = {}
_lease_to_evidence: Dict[str, str] = {}
_trusted_evidence_by_event: Dict[Tuple[str, str], str] = {}


@dataclass(frozen=True)
class ImmutableCatalogSnapshot:
    dataset_id: str
    metadata_digest: str
    records_json: Tuple[str, ...]
    data_status: DataSourceStatus
    missing_required_cat: bool
    offline_mode: bool
    snapshot_warnings: Tuple[str, ...]
    estimated_bytes: int
    created_at_utc: datetime

    def materialize_records(self) -> Tuple[SatelliteRecord, ...]:
        return tuple(SatelliteRecord.model_validate_json(rj) for rj in self.records_json)


_catalog_snapshots: "OrderedDict[Tuple[str, str], ImmutableCatalogSnapshot]" = OrderedDict()
_catalog_snapshot_owners: Dict[Tuple[str, str], Set[str]] = {}
_lease_to_snapshot: Dict[str, Tuple[str, str]] = {}


@dataclass(frozen=True)
class ScreeningDiagnostics:
    algorithm_mode: str
    requested_algorithm: str
    actual_algorithm_used: str
    cache_hit: bool
    interrupted: bool
    failed: bool
    fallback_reason: Optional[str]
    valid_objects: int
    unique_pairs: int
    intervals_processed: int
    spatial_candidate_pairs: int
    spatial_candidate_pair_intervals: int
    swept_rejected_candidates: int
    refinement_candidates: int
    distinct_events: int
    invalid_states: int
    peak_candidate_batch: int
    propagation_ms: float
    radial_shell_ms: float
    spatial_index_ms: float
    spatial_query_ms: float
    swept_interval_ms: float
    refinement_ms: float
    dedup_ms: float
    total_ms: float
    invalid_coarse_states: int = 0
    invalid_refinement_states: int = 0
    unique_affected_objects: int = 0
    affected_objects_summary: Tuple[Dict[str, Any], ...] = ()
    first_invalid_timestamp_utc: Optional[str] = None
    last_invalid_timestamp_utc: Optional[str] = None
    refinement_evals_used: Optional[int] = None
    refinement_eval_budget: Optional[int] = None
    candidate_budget_limit: int = 0
    stored_event_limit: int = 0
    completeness_reasons: Tuple[str, ...] = ()
    exhausted_budgets: Tuple[str, ...] = ()


_diag_lock = threading.Lock()
_last_screening_diagnostics: Optional[ScreeningDiagnostics] = None
_tls_diag = threading.local()


def _record_diagnostics(diag: ScreeningDiagnostics) -> None:
    global _last_screening_diagnostics
    _tls_diag.last = diag
    with _diag_lock:
        _last_screening_diagnostics = diag


def get_last_screening_diagnostics(scope: str = "global") -> Optional[Dict[str, Any]]:
    if scope == "thread":
        local = getattr(_tls_diag, "last", None)
        return asdict(local) if local is not None else None
    with _diag_lock:
        return asdict(_last_screening_diagnostics) if _last_screening_diagnostics is not None else None


def _get_broadphase_mode() -> str:
    raw = os.getenv("KESSLER_BROADPHASE_MODE", "auto").strip().lower()
    if raw in {"reference", "ckdtree", "auto"}:
        return raw
    raise InvalidParametersError(
        f"Invalid KESSLER_BROADPHASE_MODE={raw!r}. Expected 'auto', 'ckdtree', or 'reference'."
    )


def ensure_collision_executor() -> ThreadPoolExecutor:
    global _executor, _capacity_semaphore
    with _executor_lock:
        if _executor is None or getattr(_executor, "_shutdown", False):
            new_ex = ThreadPoolExecutor(
                max_workers=COLLISION_MAX_CONCURRENT_SCREENINGS,
                thread_name_prefix="kessler-collision",
            )
            new_sem = threading.BoundedSemaphore(
                COLLISION_MAX_CONCURRENT_SCREENINGS + COLLISION_MAX_QUEUED_SCREENINGS
            )
            _executor = new_ex
            _capacity_semaphore = new_sem
        _shutdown_flag.clear()
        return _executor


def _get_active_executor() -> ThreadPoolExecutor:
    with _executor_lock:
        if _shutdown_flag.is_set() or _executor is None:
            raise ScreeningOverloadError("Collision screening is shutting down.")
        return _executor


def clear_collision_cache() -> None:
    global _cache_generation, _latest_completed_summary, _latest_completed_dataset_id, _latest_completed_scope
    with _cache_lock:
        _cache_generation += 1
        _result_cache.clear()
        _result_cache_evidence_meta.clear()
        _fast_cache_key_map.clear()
        _latest_completed_summary = None
        _latest_completed_dataset_id = None
        _latest_completed_scope = None
    with _evidence_lock:
        unreferenced = [
            eid for eid in _trusted_evidence_store if not _trusted_evidence_owners.get(eid)
        ]
        for eid in unreferenced:
            ev = _trusted_evidence_store.pop(eid, None)
            _trusted_evidence_owners.pop(eid, None)
            if ev is not None:
                if _trusted_evidence_by_event.get((ev.dataset_id, ev.event_id)) == eid:
                    _trusted_evidence_by_event.pop((ev.dataset_id, ev.event_id), None)
        unref_snaps = [
            skey for skey in _catalog_snapshots if not _catalog_snapshot_owners.get(skey)
        ]
        for skey in unref_snaps:
            _catalog_snapshots.pop(skey, None)
            _catalog_snapshot_owners.pop(skey, None)


def shutdown_collision_executor() -> None:
    global _executor
    _shutdown_flag.set()
    with _executor_lock:
        ex = _executor
        _executor = None
        if ex is not None:
            ex.shutdown(wait=True, cancel_futures=False)


def compute_dataset_id(records: Sequence[SatelliteRecord]) -> str:
    hasher = hashlib.sha256()
    for rec in sorted(records, key=lambda r: (r.norad_cat_id, r.category.value)):
        omm_items = tuple(sorted((str(k), str(v)) for k, v in rec.raw_omm.items()))
        line = (
            f"{rec.norad_cat_id}|{rec.category.value}|{rec.epoch or ''}|"
            f"{rec.retrieved_at.astimezone(timezone.utc).isoformat()}|"
            f"{rec.freshness.value}|{omm_items}\n"
        )
        hasher.update(line.encode("utf-8"))
    return hasher.hexdigest()[:16]


_compute_dataset_id = compute_dataset_id


def _resolve_reference_and_start_time(
    start_time: Optional[datetime],
) -> Tuple[datetime, datetime, str, bool]:
    demo_ref = orbit_service.KESSLER_DEMO_REFERENCE_TIME
    if start_time is not None:
        explicit_utc = orbit_service.normalize_utc_timestamp(start_time)
        eval_ref = demo_ref if demo_ref is not None else explicit_utc
        mode = "fixed_demo" if demo_ref is not None else "explicit"
        return explicit_utc, eval_ref, mode, False

    if demo_ref is not None:
        return demo_ref, demo_ref, "fixed_demo", True

    now_utc = datetime.now(timezone.utc)
    bucket_sec = COLLISION_TIME_BUCKET_SECONDS
    epoch_sec = int(now_utc.timestamp())
    bucketed_sec = (epoch_sec // bucket_sec) * bucket_sec
    bucketed_utc = datetime.fromtimestamp(bucketed_sec, tz=timezone.utc)
    return bucketed_utc, now_utc, "realtime", True


def _validate_screening_params(
    mode: ScreeningMode,
    horizon_hours: float,
    step_seconds: int,
    threshold_km: float,
    limit: int,
    target_norad_id: Optional[int],
    category_filter: Optional[str],
    max_horizon_hours: Optional[float] = None,
) -> Optional[str]:
    eff_max_horizon = COLLISION_MAX_HORIZON_HOURS if max_horizon_hours is None else max_horizon_hours
    if not math.isfinite(horizon_hours) or horizon_hours <= 0 or horizon_hours > eff_max_horizon:
        raise InvalidParametersError(
            f"horizon_hours must be finite, > 0, and <= {eff_max_horizon}."
        )
    if step_seconds < COLLISION_MIN_STEP_SECONDS or step_seconds > COLLISION_MAX_STEP_SECONDS:
        raise InvalidParametersError(
            f"step_seconds must be between {COLLISION_MIN_STEP_SECONDS} and {COLLISION_MAX_STEP_SECONDS}."
        )
    if not math.isfinite(threshold_km) or threshold_km < COLLISION_MIN_THRESHOLD_KM or threshold_km > COLLISION_MAX_THRESHOLD_KM:
        raise InvalidParametersError(
            f"threshold_km must be finite and between {COLLISION_MIN_THRESHOLD_KM} and {COLLISION_MAX_THRESHOLD_KM}."
        )
    if limit < 1 or limit > COLLISION_MAX_LIMIT:
        raise InvalidParametersError(
            f"limit must be between 1 and {COLLISION_MAX_LIMIT}."
        )
    if target_norad_id is not None and target_norad_id <= 0:
        raise InvalidParametersError("target_norad_id must be a positive integer.")

    norm_cat: Optional[str] = None
    if category_filter is not None:
        norm_cat = category_filter.strip().lower()
        if norm_cat not in {"iss", "starlink", "payload", "debris"}:
            raise InvalidParametersError(
                f"Unknown category '{category_filter}'. Valid values: iss, starlink, payload, debris."
            )

    if mode == ScreeningMode.SINGLE_VS_ALL and target_norad_id is None:
        raise InvalidParametersError("single_vs_all mode requires target_norad_id.")
    if mode != ScreeningMode.SINGLE_VS_ALL and target_norad_id is not None:
        raise InvalidParametersError(
            f"target_norad_id is only supported with single_vs_all mode, not {mode.value}."
        )
    if mode == ScreeningMode.SATELLITES_VS_DEBRIS and norm_cat == "debris":
        raise InvalidParametersError(
            "category='debris' is incompatible with satellites_vs_debris mode."
        )
    if mode == ScreeningMode.SATELLITES_VS_SATELLITES and norm_cat == "debris":
        raise InvalidParametersError(
            "category='debris' is incompatible with satellites_vs_satellites mode."
        )
    return norm_cat


def _select_objects_and_pairs(
    mode: ScreeningMode,
    records_by_cat: Dict[SatelliteCategory, List[SatelliteRecord]],
    warnings_by_cat: Dict[SatelliteCategory, List[str]],
    origins_by_cat: Dict[SatelliteCategory, DataSourceStatus],
    target_norad_id: Optional[int],
    category_filter: Optional[str],
    include_pairs: bool = True,
) -> Tuple[
    List[SatelliteRecord],
    List[Tuple[int, int]],
    int,
    int,
    List[str],
    DataSourceStatus,
    bool,
]:
    iss_recs = records_by_cat.get(SatelliteCategory.ISS, [])
    starlink_recs = records_by_cat.get(SatelliteCategory.STARLINK, [])
    debris_recs = records_by_cat.get(SatelliteCategory.DEBRIS, [])

    all_available_by_id: Dict[int, SatelliteRecord] = {}
    payloads = records_by_cat.get(SatelliteCategory.PAYLOAD, [])
    for rec in iss_recs + starlink_recs + debris_recs + payloads:
        if rec.norad_cat_id not in all_available_by_id:
            all_available_by_id[rec.norad_cat_id] = rec
    available_count = len(all_available_by_id)

    warnings: List[str] = []
    if mode == ScreeningMode.SATELLITES_VS_DEBRIS:
        if category_filter == "iss":
            required_cats = [SatelliteCategory.ISS, SatelliteCategory.DEBRIS]
        elif category_filter == "starlink":
            required_cats = [SatelliteCategory.STARLINK, SatelliteCategory.DEBRIS]
        else:
            required_cats = [SatelliteCategory.ISS, SatelliteCategory.STARLINK, SatelliteCategory.DEBRIS]
    elif mode == ScreeningMode.SATELLITES_VS_SATELLITES:
        if category_filter == "iss":
            required_cats = [SatelliteCategory.ISS]
        elif category_filter == "starlink":
            required_cats = [SatelliteCategory.STARLINK]
        else:
            required_cats = [SatelliteCategory.ISS, SatelliteCategory.STARLINK]
    else:
        if category_filter == "iss":
            required_cats = [SatelliteCategory.ISS]
        elif category_filter == "starlink":
            required_cats = [SatelliteCategory.STARLINK]
        elif category_filter == "debris":
            required_cats = [SatelliteCategory.DEBRIS]
        else:
            required_cats = [SatelliteCategory.ISS, SatelliteCategory.STARLINK, SatelliteCategory.DEBRIS]

    if category_filter == "payload":
        required_cats = [SatelliteCategory.PAYLOAD]
        if mode == ScreeningMode.SATELLITES_VS_DEBRIS:
            required_cats.append(SatelliteCategory.DEBRIS)
    elif payloads and not category_filter:
        required_cats.append(SatelliteCategory.PAYLOAD)
    missing_required_cat = any(not records_by_cat.get(cat) for cat in required_cats)

    for cat in required_cats:
        for w in warnings_by_cat.get(cat, []):
            if w not in warnings:
                warnings.append(w)

    if mode == ScreeningMode.SINGLE_VS_ALL:
        assert target_norad_id is not None
        target_rec = all_available_by_id.get(target_norad_id)
        if target_rec is None:
            all_populated = all(bool(records_by_cat.get(c)) for c in satellite_service._cache)
            if not all_populated:
                raise ProviderUnavailableError(
                    f"Cannot verify whether NORAD {target_norad_id} is tracked because orbital data is incomplete."
                )
            raise SatelliteNotFoundError(
                f"No satellite found with NORAD catalog ID {target_norad_id}."
            )
        pool_recs: List[SatelliteRecord] = [target_rec]
        for cat in required_cats:
            for rec in records_by_cat.get(cat, []):
                if rec.norad_cat_id != target_norad_id:
                    pool_recs.append(rec)
        deduped: Dict[int, SatelliteRecord] = {}
        for r in pool_recs:
            if r.norad_cat_id not in deduped:
                deduped[r.norad_cat_id] = r
        selected = sorted(deduped.values(), key=lambda r: (r.norad_cat_id, r.category.value))
        idx_by_id = {r.norad_cat_id: i for i, r in enumerate(selected)}
        t_idx = idx_by_id[target_norad_id]
        pairs: List[Tuple[int, int]] = []
        for i in range(len(selected)):
            if i == t_idx:
                continue
            a, b = (t_idx, i) if selected[t_idx].norad_cat_id < selected[i].norad_cat_id else (i, t_idx)
            pairs.append((a, b))
    elif mode == ScreeningMode.SATELLITES_VS_DEBRIS:
        sat_cats = (
            [SatelliteCategory(category_filter)]
            if category_filter in {"iss", "starlink", "payload"}
            else [SatelliteCategory.ISS, SatelliteCategory.STARLINK]
        )
        sat_recs: List[SatelliteRecord] = list(payloads) if not category_filter else []
        for c in sat_cats:
            sat_recs.extend(records_by_cat.get(c, []))
        if not sat_recs or not debris_recs:
            raise ProviderUnavailableError(
                "Required satellite or debris orbital dataset is unavailable for satellites_vs_debris screening."
            )
        deduped = {}
        for r in sat_recs + debris_recs:
            if r.norad_cat_id not in deduped:
                deduped[r.norad_cat_id] = r
        selected = sorted(deduped.values(), key=lambda r: (r.norad_cat_id, r.category.value))
        idx_by_id = {r.norad_cat_id: i for i, r in enumerate(selected)}
        pairs = []
        if include_pairs:
            sat_ids = sorted({r.norad_cat_id for r in sat_recs})
            deb_ids = sorted({r.norad_cat_id for r in debris_recs})
            seen_pairs = set()
            for sid in sat_ids:
                for did in deb_ids:
                    if sid == did:
                        continue
                    a_id, b_id = (sid, did) if sid < did else (did, sid)
                    key = (a_id, b_id)
                    if key not in seen_pairs:
                        seen_pairs.add(key)
                        pairs.append((idx_by_id[a_id], idx_by_id[b_id]))
    elif mode == ScreeningMode.SATELLITES_VS_SATELLITES:
        sat_cats = (
            [SatelliteCategory(category_filter)]
            if category_filter in {"iss", "starlink", "payload"}
            else [SatelliteCategory.ISS, SatelliteCategory.STARLINK]
        )
        sat_recs = list(payloads) if not category_filter else []
        for c in sat_cats:
            sat_recs.extend(records_by_cat.get(c, []))
        if not sat_recs:
            raise ProviderUnavailableError(
                "Required active satellite dataset is unavailable for satellites_vs_satellites screening."
            )
        deduped = {}
        for r in sat_recs:
            if r.norad_cat_id not in deduped:
                deduped[r.norad_cat_id] = r
        selected = sorted(deduped.values(), key=lambda r: (r.norad_cat_id, r.category.value))
        pairs = [(i, j) for i in range(len(selected)) for j in range(i + 1, len(selected))] if include_pairs else []
    else:
        pool = []
        for c in required_cats:
            pool.extend(records_by_cat.get(c, []))
        if not pool:
            raise ProviderUnavailableError(
                "Required orbital dataset is unavailable for all_pairs screening."
            )
        deduped = {}
        for r in pool:
            if r.norad_cat_id not in deduped:
                deduped[r.norad_cat_id] = r
        selected = sorted(deduped.values(), key=lambda r: (r.norad_cat_id, r.category.value))
        pairs = [(i, j) for i in range(len(selected)) for j in range(i + 1, len(selected))] if include_pairs else []

    if len(selected) < 2 or (include_pairs and not pairs):
        if missing_required_cat:
            raise ProviderUnavailableError(
                "Insufficient orbital records available to form eligible pairs."
            )

    if include_pairs and pairs:
        pairs.sort(key=lambda p: (selected[p[0]].norad_cat_id, selected[p[1]].norad_cat_id))
    filtered_out = max(0, available_count - len(selected))

    used_origins = [
        origins_by_cat.get(c, DataSourceStatus.UNAVAILABLE)
        for c in required_cats
        if records_by_cat.get(c)
    ]
    data_status = DataSourceStatus.UNAVAILABLE
    for prio in (
        DataSourceStatus.DEMONSTRATION,
        DataSourceStatus.STALE,
        DataSourceStatus.PERSISTED,
        DataSourceStatus.LIVE,
    ):
        if prio in used_origins:
            data_status = prio
            break

    return selected, pairs, available_count, filtered_out, warnings, data_status, missing_required_cat


def _compute_window_and_memory_budget(
    num_objects: int,
    num_pairs: int,
    num_times: int,
    imported_count: int = 0,
) -> Tuple[int, int]:
    from app.services.import_service import CAPACITY
    if num_objects > COLLISION_MAX_OBJECTS + min(imported_count, CAPACITY):
        raise InvalidParametersError(
            f"Selected object count ({num_objects}) exceeds COLLISION_MAX_OBJECTS ({COLLISION_MAX_OBJECTS}). "
            f"Apply a category filter or target_norad_id."
        )
    if num_pairs > COLLISION_MAX_PAIRS:
        raise InvalidParametersError(
            f"Eligible pair count ({num_pairs}) exceeds COLLISION_MAX_PAIRS ({COLLISION_MAX_PAIRS}). "
            f"Use satellites_vs_debris or single_vs_all mode."
        )
    pair_intervals = num_pairs * max(0, num_times - 1)
    if pair_intervals > COLLISION_MAX_COARSE_PAIR_INTERVALS:
        raise InvalidParametersError(
            f"Coarse pair-interval workload ({pair_intervals}) exceeds limit ({COLLISION_MAX_COARSE_PAIR_INTERVALS}). "
            f"Reduce horizon_hours or increase coarse_step_seconds."
        )

    per_screening_budget_bytes = int(
        (COLLISION_MAX_TEMP_MEMORY_MB * 1024.0 * 1024.0) / max(1, COLLISION_MAX_CONCURRENT_SCREENINGS)
    )
    bp_mode = _get_broadphase_mode()
    use_ckdtree = (bp_mode == "ckdtree") or (bp_mode == "auto" and num_pairs > 25000)
    if use_ckdtree:
        spatial_overhead_bytes = num_pairs * 8 + num_objects * 64
    else:
        spatial_overhead_bytes = (num_objects * num_objects * 6) if (num_pairs > 25000 and num_objects <= 1500) else 0
    usable_budget_bytes = max(1, per_screening_budget_bytes - spatial_overhead_bytes)
    pair_batch = min(max(1, num_pairs), COLLISION_PAIR_BATCH_SIZE)
    bytes_per_timestep = max(1, num_objects * 96 + pair_batch * 48)
    max_t_mem = usable_budget_bytes // bytes_per_timestep
    max_t_samples = ORBIT_BATCH_MAX_OBJECT_TIME_SAMPLES // max(1, num_objects)

    if max_t_mem < 2:
        min_needed_mb = (
            (2 * (num_objects * 96 + min(max(1, num_pairs), 100) * 48) + spatial_overhead_bytes)
            * COLLISION_MAX_CONCURRENT_SCREENINGS
        ) / (1024.0 * 1024.0)
        raise InvalidParametersError(
            f"Workload exceeds temporary memory budget ({COLLISION_MAX_TEMP_MEMORY_MB:.1f} MB total, "
            f"minimum required ~{min_needed_mb:.1f} MB). Reduce object count or increase COLLISION_MAX_TEMP_MEMORY_MB."
        )

    window_t = min(num_times, max_t_mem, max(2, max_t_samples))
    pair_batch_fit = max(100, min(pair_batch, max(100, (usable_budget_bytes // max(2, window_t) - num_objects * 96) // 48)))
    return max(2, window_t), min(pair_batch, pair_batch_fit)


def _propagate_window(
    selected: Sequence[SatelliteRecord],
    window_times: Sequence[datetime],
    evaluator: Optional[StateEvaluator] = None,
) -> Tuple[np.ndarray, np.ndarray, np.ndarray, List[str]]:
    num_objects = len(selected)
    num_times = len(window_times)
    warnings: List[str] = []

    if evaluator is not None:
        pos_km = np.full((num_objects, num_times, 3), np.nan, dtype=np.float64)
        vel_km_s = np.full((num_objects, num_times, 3), np.nan, dtype=np.float64)
        valid_mask = np.zeros((num_objects, num_times), dtype=bool)
        for idx in range(num_objects):
            p, v, m = evaluator(idx, window_times)
            if p.shape != (num_times, 3) or v.shape != (num_times, 3) or m.shape != (num_times,):
                raise InvalidParametersError("Custom state evaluator returned invalid array shapes.")
            finite_mask = np.isfinite(p).all(axis=1) & np.isfinite(v).all(axis=1) & m.astype(bool)
            pos_km[idx, finite_mask, :] = p[finite_mask]
            vel_km_s[idx, finite_mask, :] = v[finite_mask]
            valid_mask[idx, :] = finite_mask
        return pos_km, vel_km_s, valid_mask, warnings

    batch = orbit_service.propagate_batch(selected, window_times)
    for w in batch.warnings:
        msg = f"NORAD {w.norad_cat_id}: {w.reason}" if w.norad_cat_id else w.reason
        if msg not in warnings and len(warnings) < 25:
            warnings.append(msg)
    return batch.positions_km, batch.velocities_km_s, batch.validity_mask, warnings


def _broad_phase_screen_window(
    pairs: Sequence[Tuple[int, int]],
    pos_km: np.ndarray,
    vel_km_s: np.ndarray,
    valid_mask: np.ndarray,
    dt_seconds: np.ndarray,
    global_interval_offset: int,
    threshold_km: float,
    pair_batch: int,
    existing_candidates: List[Tuple[int, int, int, bool]],
    pairs_with_invalid: np.ndarray,
    pairs_ever_valid: np.ndarray,
    pairs_with_evaluated_intervals: np.ndarray,
    evaluated_intervals_ref: List[int],
    fully_evaluated_pairs_in_window: np.ndarray,
    cancel_event: Optional[threading.Event] = None,
    broadphase_mode: Optional[str] = None,
    diag_acc: Optional[Dict[str, float]] = None,
    pair_arr: Optional[np.ndarray] = None,
) -> bool:
    num_pairs = len(pairs)
    num_intervals = len(dt_seconds)
    num_objects = pos_km.shape[0]
    if num_pairs == 0 or num_intervals == 0:
        return False

    if pair_arr is None:
        pair_arr = np.asarray(pairs, dtype=np.int32)
    r_mag_all = np.where(valid_mask, np.sqrt(np.sum(pos_km * pos_km, axis=2)), np.nan)
    speed_all = np.where(valid_mask, np.sqrt(np.sum(vel_km_s * vel_km_s, axis=2)), np.nan)

    all_valid_obj = valid_mask.all(axis=1)
    dt_max_win = float(np.max(dt_seconds))
    r_dot_all = np.where(
        valid_mask & (r_mag_all > 1e-9),
        np.sum(pos_km * vel_km_s, axis=2) / np.maximum(r_mag_all, 1e-9),
        np.nan,
    )
    r_min_sampled = np.where(all_valid_obj, np.min(r_mag_all, axis=1), 0.0)
    r_max_sampled = np.where(all_valid_obj, np.max(r_mag_all, axis=1), np.inf)
    r_dot_max_obj = np.where(all_valid_obj, np.max(np.abs(r_dot_all), axis=1), np.inf)
    speed_max_obj = np.where(all_valid_obj, np.max(speed_all, axis=1), np.inf)

    in_orbital_obj = all_valid_obj & (r_min_sampled >= R_EARTH_MIN_KM)
    r_ddot_max_obj = np.where(
        in_orbital_obj,
        (speed_max_obj ** 2) / np.maximum(r_min_sampled, R_EARTH_MIN_KM)
        + MU_EARTH_KM3_S2 / (np.maximum(r_min_sampled, R_EARTH_MIN_KM) ** 2)
        + ORBITAL_PERTURBATION_ALLOWANCE_KM_S2,
        np.inf,
    )
    radial_margin_obj = np.where(
        in_orbital_obj,
        0.5 * dt_max_win * r_dot_max_obj + 0.125 * r_ddot_max_obj * (dt_max_win ** 2),
        np.inf,
    )
    r_env_min_obj = np.where(in_orbital_obj, np.maximum(0.0, r_min_sampled - radial_margin_obj), 0.0)
    r_env_max_obj = np.where(in_orbital_obj, r_max_sampled + radial_margin_obj, np.inf)

    # Bound per-interval minimum radius using radial speed |r_dot| instead of tangential speed.
    ep_obj_valid = valid_mask[:, :-1] & valid_mask[:, 1:]
    r_min_obj_raw = np.minimum(r_mag_all[:, :-1], r_mag_all[:, 1:])
    r_dot_abs_all = np.where(
        valid_mask & (r_mag_all > 1e-9),
        np.abs(r_dot_all),
        np.inf,
    )
    r_dot_obj_max = np.maximum(r_dot_abs_all[:, :-1], r_dot_abs_all[:, 1:])
    sp_obj_max = np.maximum(speed_all[:, :-1], speed_all[:, 1:])
    a_radial_obj = np.where(
        ep_obj_valid & (r_min_obj_raw >= R_EARTH_MIN_KM),
        (sp_obj_max ** 2) / R_EARTH_MIN_KM
        + MU_EARTH_KM3_S2 / (R_EARTH_MIN_KM ** 2)
        + ORBITAL_PERTURBATION_ALLOWANCE_KM_S2,
        0.025,
    )
    dt_row = dt_seconds[None, :]
    r_min_obj_safe = np.where(
        ep_obj_valid,
        np.maximum(
            0.0,
            r_min_obj_raw - 0.5 * dt_row * r_dot_obj_max - 0.125 * a_radial_obj * (dt_row ** 2),
        ),
        0.0,
    )
    orb_obj_int = ep_obj_valid & (r_min_obj_safe >= R_EARTH_MIN_KM)

    budget_exceeded = False
    eff_mode = broadphase_mode if broadphase_mode in {"reference", "ckdtree", "auto"} else _get_broadphase_mode()
    use_ckdtree = (eff_mode == "ckdtree") or (eff_mode == "auto" and num_pairs > 25000)

    if use_ckdtree:
        if diag_acc is not None:
            diag_acc["actual_algorithm"] = "ckdtree"
        t_rs0 = time.perf_counter()
        all_a = pair_arr[:, 0]
        all_b = pair_arr[:, 1]
        both_valid_win = all_valid_obj[all_a] & all_valid_obj[all_b]
        pairs_ever_valid |= both_valid_win
        both_orbital_win = (
            in_orbital_obj[all_a]
            & in_orbital_obj[all_b]
            & (r_env_min_obj[all_a] >= R_EARTH_MIN_KM)
            & (r_env_min_obj[all_b] >= R_EARTH_MIN_KM)
        )
        shell_disjoint = both_orbital_win & (
            (r_env_min_obj[all_b] > r_env_max_obj[all_a] + threshold_km)
            | (r_env_min_obj[all_a] > r_env_max_obj[all_b] + threshold_km)
        )
        skipped_mask = shell_disjoint
        skipped_count = int(np.sum(skipped_mask))
        evaluated_intervals_ref[0] += skipped_count * num_intervals
        fully_evaluated_pairs_in_window |= skipped_mask
        pairs_with_evaluated_intervals |= skipped_mask
        if diag_acc is not None:
            diag_acc["radial_shell_ms"] += (time.perf_counter() - t_rs0) * 1000.0

        active_mask = ~skipped_mask
        active_count = num_pairs - skipped_count
        if active_count == 0:
            return False

        raw_keys = (all_a.astype(np.int64) << 32) | all_b.astype(np.int64)
        if raw_keys.size > 1 and not bool(np.all(raw_keys[:-1] <= raw_keys[1:])):
            key_order = np.argsort(raw_keys, kind="mergesort")
            pair_keys = raw_keys[key_order]
            orig_pair_indices = key_order.astype(np.int32)
        else:
            pair_keys = raw_keys
            orig_pair_indices = np.arange(num_pairs, dtype=np.int32)

        active_obj_mask = np.zeros(num_objects, dtype=bool)
        active_obj_mask[all_a[active_mask]] = True
        active_obj_mask[all_b[active_mask]] = True
        active_obj_indices = np.where(active_obj_mask)[0]

        a_obj_int = np.where(
            orb_obj_int,
            1.25 * (MU_EARTH_KM3_S2 / np.maximum(r_min_obj_safe, R_EARTH_MIN_KM) ** 2)
            + ORBITAL_PERTURBATION_ALLOWANCE_KM_S2,
            0.0,
        )
        pad_obj = np.where(orb_obj_int, 0.125 * a_obj_int * (dt_row ** 2) + 0.05, 0.0)
        lo_all = (np.minimum(pos_km[:, :-1, :], pos_km[:, 1:, :]) - pad_obj[:, :, None]).astype(np.float32)
        hi_all = (np.maximum(pos_km[:, :-1, :], pos_km[:, 1:, :]) + pad_obj[:, :, None]).astype(np.float32)
        unbounded_obj = ~orb_obj_int
        thresh_f32 = np.float32(threshold_km + 1e-2)

        completed_intervals = 0
        block_size = 4
        for b_start in range(0, num_intervals, block_size):
            if cancel_event is not None and cancel_event.is_set():
                budget_exceeded = True
                break
            b_end = min(b_start + block_size, num_intervals)
            b_len = b_end - b_start
            lo_blk = np.min(lo_all[:, b_start:b_end, :], axis=1)
            hi_blk = np.max(hi_all[:, b_start:b_end, :], axis=1)
            hi_blk_pad = hi_blk + thresh_f32
            ub_blk = np.any(unbounded_obj[:, b_start:b_end], axis=1)

            bounded_ok = (
                active_obj_mask
                & (~ub_blk)
                & np.isfinite(lo_blk).all(axis=1)
                & np.isfinite(hi_blk).all(axis=1)
            )
            centers = 0.5 * (lo_blk.astype(np.float64) + hi_blk.astype(np.float64))
            half_ext = 0.5 * np.maximum(0.0, hi_blk.astype(np.float64) - lo_blk.astype(np.float64))
            radii = np.sqrt(np.sum(half_ext * half_ext, axis=1))

            normal_idx = np.where(bounded_ok & (radii <= 2500.0))[0]
            wide_idx = np.where(active_obj_mask & ((~bounded_ok) | (radii > 2500.0)))[0]

            cand_keys_parts: List[np.ndarray] = []
            if normal_idx.size >= 2:
                t_idx0 = time.perf_counter()
                r_max = float(np.max(radii[normal_idx]))
                query_r = 2.0 * r_max + float(threshold_km) + 0.05
                tree = cKDTree(centers[normal_idx])
                if diag_acc is not None:
                    diag_acc["spatial_index_ms"] += (time.perf_counter() - t_idx0) * 1000.0
                t_q0 = time.perf_counter()
                local_pairs = tree.query_pairs(r=query_r, output_type="ndarray")
                if diag_acc is not None:
                    diag_acc["spatial_query_ms"] += (time.perf_counter() - t_q0) * 1000.0
                if local_pairs.size > 0:
                    ia_n = normal_idx[local_pairs[:, 0]]
                    ib_n = normal_idx[local_pairs[:, 1]]
                    ov_n = (
                        (lo_blk[ia_n, 0] <= hi_blk_pad[ib_n, 0])
                        & (lo_blk[ib_n, 0] <= hi_blk_pad[ia_n, 0])
                        & (lo_blk[ia_n, 1] <= hi_blk_pad[ib_n, 1])
                        & (lo_blk[ib_n, 1] <= hi_blk_pad[ia_n, 1])
                        & (lo_blk[ia_n, 2] <= hi_blk_pad[ib_n, 2])
                        & (lo_blk[ib_n, 2] <= hi_blk_pad[ia_n, 2])
                    )
                    if ov_n.any():
                        ia_ov = ia_n[ov_n].astype(np.int64)
                        ib_ov = ib_n[ov_n].astype(np.int64)
                        cand_keys_parts.append((ia_ov << 32) | ib_ov)

            if wide_idx.size > 0 and active_obj_indices.size > 1:
                w_a_parts: List[np.ndarray] = []
                w_b_parts: List[np.ndarray] = []
                for w_i in wide_idx:
                    if cancel_event is not None and cancel_event.is_set():
                        budget_exceeded = True
                        break
                    others = active_obj_indices[active_obj_indices != w_i]
                    if others.size == 0:
                        continue
                    w_arr = np.full(others.size, w_i, dtype=np.int64)
                    a_w = np.minimum(w_arr, others.astype(np.int64))
                    b_w = np.maximum(w_arr, others.astype(np.int64))
                    ov_w = (
                        ub_blk[a_w]
                        | ub_blk[b_w]
                        | (
                            (lo_blk[a_w, 0] <= hi_blk_pad[b_w, 0])
                            & (lo_blk[b_w, 0] <= hi_blk_pad[a_w, 0])
                            & (lo_blk[a_w, 1] <= hi_blk_pad[b_w, 1])
                            & (lo_blk[b_w, 1] <= hi_blk_pad[a_w, 1])
                            & (lo_blk[a_w, 2] <= hi_blk_pad[b_w, 2])
                            & (lo_blk[b_w, 2] <= hi_blk_pad[a_w, 2])
                        )
                    )
                    if ov_w.any():
                        w_a_parts.append(a_w[ov_w])
                        w_b_parts.append(b_w[ov_w])
                if w_a_parts:
                    cand_keys_parts.append((np.concatenate(w_a_parts) << 32) | np.concatenate(w_b_parts))

            if cand_keys_parts:
                q_keys = cand_keys_parts[0] if len(cand_keys_parts) == 1 else np.unique(np.concatenate(cand_keys_parts))
                pos_s = np.searchsorted(pair_keys, q_keys)
                in_bounds = pos_s < num_pairs
                pos_c = np.where(in_bounds, pos_s, 0)
                matched = in_bounds & (pair_keys[pos_c] == q_keys)
                if matched.any():
                    p_matched = orig_pair_indices[pos_c[matched]]
                    keep_active = active_mask[p_matched]
                    p_ids_b = p_matched[keep_active]
                else:
                    p_ids_b = np.empty(0, dtype=np.int32)
            else:
                p_ids_b = np.empty(0, dtype=np.int32)

            if p_ids_b.size > 0:
                ia_b = all_a[p_ids_b]
                ib_b = all_b[p_ids_b]
                if diag_acc is not None:
                    diag_acc["spatial_candidate_pairs"] += int(p_ids_b.size)
                    diag_acc["spatial_cands"] += int(p_ids_b.size) * b_len
                    if p_ids_b.size > diag_acc["peak_batch"]:
                        diag_acc["peak_batch"] = int(p_ids_b.size)
                t_sw0 = time.perf_counter()
                for k in range(b_start, b_end):
                    if cancel_event is not None and cancel_event.is_set():
                        budget_exceeded = True
                        break
                    lo_k = lo_all[:, k, :]
                    hi_k = hi_all[:, k, :] + thresh_f32
                    ub_k = unbounded_obj[:, k]
                    keep_k = (
                        (
                            (lo_k[ia_b, 0] <= hi_k[ib_b, 0])
                            & (lo_k[ib_b, 0] <= hi_k[ia_b, 0])
                            & (lo_k[ia_b, 1] <= hi_k[ib_b, 1])
                            & (lo_k[ib_b, 1] <= hi_k[ia_b, 1])
                            & (lo_k[ia_b, 2] <= hi_k[ib_b, 2])
                            & (lo_k[ib_b, 2] <= hi_k[ia_b, 2])
                        )
                        | ub_k[ia_b]
                        | ub_k[ib_b]
                    )
                    if not keep_k.any():
                        completed_intervals += 1
                        continue
                    ia_k = ia_b[keep_k]
                    ib_k = ib_b[keep_k]
                    p_ids = p_ids_b[keep_k]
                    dt_k = float(dt_seconds[k])
                    va0 = valid_mask[ia_k, k]
                    va1 = valid_mask[ia_k, k + 1]
                    vb0 = valid_mask[ib_k, k]
                    vb1 = valid_mask[ib_k, k + 1]
                    ep_k = va0 & vb0 & va1 & vb1
                    if not ep_k.all():
                        any_k = (va0 & vb0) | (va1 & vb1)
                        pairs_with_invalid[p_ids[~ep_k]] = True
                        pairs_ever_valid[p_ids[any_k]] = True
                        for m in np.where((~ep_k) & any_k)[0]:
                            if len(existing_candidates) >= COLLISION_MAX_CANDIDATE_INTERVALS:
                                budget_exceeded = True
                                break
                            existing_candidates.append(
                                (int(p_ids[m]), global_interval_offset + k, 1, True)
                            )
                            if len(existing_candidates) >= COLLISION_MAX_CANDIDATE_INTERVALS:
                                budget_exceeded = True
                                break
                        if budget_exceeded:
                            break
                        valid_idx = np.where(ep_k)[0]
                        ia_v = ia_k[valid_idx]
                        ib_v = ib_k[valid_idx]
                        p_v = p_ids[valid_idx]
                    else:
                        ia_v = ia_k
                        ib_v = ib_k
                        p_v = p_ids

                    if ia_v.size > 0:
                        r0_c = pos_km[ib_v, k, :] - pos_km[ia_v, k, :]
                        r1_c = pos_km[ib_v, k + 1, :] - pos_km[ia_v, k + 1, :]
                        v0_c = vel_km_s[ib_v, k, :] - vel_km_s[ia_v, k, :]
                        v1_c = vel_km_s[ib_v, k + 1, :] - vel_km_s[ia_v, k + 1, :]
                        d0_sq = np.sum(r0_c * r0_c, axis=1)
                        d1_sq = np.sum(r1_c * r1_c, axis=1)
                        min_d_sq_c = np.minimum(d0_sq, d1_sq)
                        sp_sum0 = speed_all[ia_v, k] + speed_all[ib_v, k]
                        sp_sum1 = speed_all[ia_v, k + 1] + speed_all[ib_v, k + 1]
                        max_v_ub_c = np.maximum(sp_sum0, sp_sum1)
                        r_min_c = np.minimum(r_min_obj_safe[ia_v, k], r_min_obj_safe[ib_v, k])
                        orb_c = r_min_c >= R_EARTH_MIN_KM
                        dv_c = np.sqrt(np.sum((v1_c - v0_c) ** 2, axis=1))
                        d_approx = np.sqrt(min_d_sq_c)
                        d_max_est = d_approx + 0.5 * max_v_ub_c * dt_k
                        tidal_applicable = orb_c & (d_max_est <= 2000.0) & (
                            r_min_c * r_min_c - 0.25 * d_max_est * d_max_est >= R_EARTH_MIN_KM * R_EARTH_MIN_KM
                        )
                        r_seg_min = np.where(
                            tidal_applicable,
                            np.sqrt(np.maximum(R_EARTH_MIN_KM * R_EARTH_MIN_KM, r_min_c * r_min_c - 0.25 * d_max_est * d_max_est)),
                            R_EARTH_MIN_KM,
                        )
                        a_tidal = (
                            1.5 * (2.0 * MU_EARTH_KM3_S2 / (r_seg_min ** 3)) * d_max_est
                            + ORBITAL_PERTURBATION_ALLOWANCE_KM_S2
                        )
                        a_two_body = (
                            1.25 * (2.0 * MU_EARTH_KM3_S2 / np.maximum(r_min_c, R_EARTH_MIN_KM) ** 2)
                            + ORBITAL_PERTURBATION_ALLOWANCE_KM_S2
                        )
                        a_orb_c = np.where(
                            tidal_applicable,
                            np.minimum(a_tidal, a_two_body),
                            np.where(orb_c, a_two_body, 0.05),
                        )
                        a_bound = np.where(
                            orb_c,
                            np.maximum(a_orb_c, 2.0 * dv_c / max(dt_k, 1e-6)),
                            np.maximum(0.05, 4.0 * dv_c / max(dt_k, 1e-6)),
                        )
                        err_c = 0.125 * a_bound * (dt_k ** 2)
                        dr_c = r1_c - r0_c
                        dr_sq = np.sum(dr_c * dr_c, axis=1)
                        dot_r0_dr = np.sum(r0_c * dr_c, axis=1)
                        s = np.where(dr_sq > 1e-18, np.clip(-dot_r0_dr / np.maximum(dr_sq, 1e-18), 0.0, 1.0), 0.0)
                        closest_lin = r0_c + s[:, None] * dr_c
                        d_seg_sq = np.sum(closest_lin * closest_lin, axis=1)
                        keep = (~orb_c) | (d_seg_sq <= (threshold_km + err_c) ** 2)
                        if diag_acc is not None:
                            diag_acc["swept_rejected"] += int(np.sum(~keep))
                        for m in np.where(keep)[0]:
                            if len(existing_candidates) >= COLLISION_MAX_CANDIDATE_INTERVALS:
                                budget_exceeded = True
                                break
                            existing_candidates.append(
                                (int(p_v[m]), global_interval_offset + k, 0, False)
                            )
                            if len(existing_candidates) >= COLLISION_MAX_CANDIDATE_INTERVALS:
                                budget_exceeded = True
                                break
                        if budget_exceeded:
                            break
                    completed_intervals += 1
                if diag_acc is not None:
                    diag_acc["swept_interval_ms"] += (time.perf_counter() - t_sw0) * 1000.0
                if budget_exceeded:
                    break
            else:
                completed_intervals += b_len

        evaluated_intervals_ref[0] += active_count * completed_intervals
        if completed_intervals > 0:
            pairs_with_evaluated_intervals |= active_mask
        if not budget_exceeded:
            fully_evaluated_pairs_in_window |= active_mask
        return budget_exceeded

    if num_pairs > 25000 and num_objects <= 1500:
        if diag_acc is not None:
            diag_acc["actual_algorithm"] = "reference_aabb"
        all_a = pair_arr[:, 0]
        all_b = pair_arr[:, 1]
        both_valid_win = all_valid_obj[all_a] & all_valid_obj[all_b]
        pairs_ever_valid |= both_valid_win
        both_orbital_win = (
            in_orbital_obj[all_a]
            & in_orbital_obj[all_b]
            & (r_env_min_obj[all_a] >= R_EARTH_MIN_KM)
            & (r_env_min_obj[all_b] >= R_EARTH_MIN_KM)
        )
        shell_disjoint = both_orbital_win & (
            (r_env_min_obj[all_b] > r_env_max_obj[all_a] + threshold_km)
            | (r_env_min_obj[all_a] > r_env_max_obj[all_b] + threshold_km)
        )
        skipped_mask = shell_disjoint
        skipped_count = int(np.sum(skipped_mask))
        evaluated_intervals_ref[0] += skipped_count * num_intervals
        fully_evaluated_pairs_in_window |= skipped_mask
        pairs_with_evaluated_intervals |= skipped_mask

        active_mask = ~skipped_mask
        active_count = num_pairs - skipped_count
        if active_count == 0:
            return False

        pair_id_mat = np.full((num_objects, num_objects), -1, dtype=np.int32)
        act_indices = np.where(active_mask)[0]
        pair_id_mat[all_a[act_indices], all_b[act_indices]] = act_indices.astype(np.int32)
        eligible_mat = pair_id_mat >= 0

        a_obj_int = np.where(
            orb_obj_int,
            1.25 * (MU_EARTH_KM3_S2 / np.maximum(r_min_obj_safe, R_EARTH_MIN_KM) ** 2)
            + ORBITAL_PERTURBATION_ALLOWANCE_KM_S2,
            0.0,
        )
        pad_obj = np.where(orb_obj_int, 0.125 * a_obj_int * (dt_row ** 2) + 0.05, 0.0)
        lo_all = (np.minimum(pos_km[:, :-1, :], pos_km[:, 1:, :]) - pad_obj[:, :, None]).astype(np.float32)
        hi_all = (np.maximum(pos_km[:, :-1, :], pos_km[:, 1:, :]) + pad_obj[:, :, None]).astype(np.float32)
        unbounded_obj = ~orb_obj_int
        thresh_f32 = np.float32(threshold_km + 1e-2)

        completed_intervals = 0
        block_size = 4
        for b_start in range(0, num_intervals, block_size):
            if cancel_event is not None and cancel_event.is_set():
                budget_exceeded = True
                break
            b_end = min(b_start + block_size, num_intervals)
            b_len = b_end - b_start
            lo_blk = np.min(lo_all[:, b_start:b_end, :], axis=1)
            hi_blk = np.max(hi_all[:, b_start:b_end, :], axis=1) + thresh_f32
            ub_blk = np.any(unbounded_obj[:, b_start:b_end], axis=1)
            ov_x = (lo_blk[:, 0:1] <= hi_blk[:, 0][None, :]) & (lo_blk[:, 0][None, :] <= hi_blk[:, 0:1])
            ov_y = (lo_blk[:, 1:2] <= hi_blk[:, 1][None, :]) & (lo_blk[:, 1][None, :] <= hi_blk[:, 1:2])
            ov_z = (lo_blk[:, 2:3] <= hi_blk[:, 2][None, :]) & (lo_blk[:, 2][None, :] <= hi_blk[:, 2:3])
            cand_mat = eligible_mat & ((ov_x & ov_y & ov_z) | ub_blk[:, None] | ub_blk[None, :])
            ia_b, ib_b = np.where(cand_mat)
            if ia_b.size > 0:
                p_ids_b = pair_id_mat[ia_b, ib_b]
                for k in range(b_start, b_end):
                    if cancel_event is not None and cancel_event.is_set():
                        budget_exceeded = True
                        break
                    lo_k = lo_all[:, k, :]
                    hi_k = hi_all[:, k, :] + thresh_f32
                    ub_k = unbounded_obj[:, k]
                    keep_k = (
                        (
                            (lo_k[ia_b, 0] <= hi_k[ib_b, 0])
                            & (lo_k[ib_b, 0] <= hi_k[ia_b, 0])
                            & (lo_k[ia_b, 1] <= hi_k[ib_b, 1])
                            & (lo_k[ib_b, 1] <= hi_k[ia_b, 1])
                            & (lo_k[ia_b, 2] <= hi_k[ib_b, 2])
                            & (lo_k[ib_b, 2] <= hi_k[ia_b, 2])
                        )
                        | ub_k[ia_b]
                        | ub_k[ib_b]
                    )
                    if not keep_k.any():
                        completed_intervals += 1
                        continue
                    ia_k = ia_b[keep_k]
                    ib_k = ib_b[keep_k]
                    p_ids = p_ids_b[keep_k]
                    dt_k = float(dt_seconds[k])
                    va0 = valid_mask[ia_k, k]
                    va1 = valid_mask[ia_k, k + 1]
                    vb0 = valid_mask[ib_k, k]
                    vb1 = valid_mask[ib_k, k + 1]
                    ep_k = va0 & vb0 & va1 & vb1
                    if not ep_k.all():
                        any_k = (va0 & vb0) | (va1 & vb1)
                        pairs_with_invalid[p_ids[~ep_k]] = True
                        pairs_ever_valid[p_ids[any_k]] = True
                        for m in np.where((~ep_k) & any_k)[0]:
                            if len(existing_candidates) >= COLLISION_MAX_CANDIDATE_INTERVALS:
                                budget_exceeded = True
                                break
                            existing_candidates.append(
                                (int(p_ids[m]), global_interval_offset + k, 1, True)
                            )
                            if len(existing_candidates) >= COLLISION_MAX_CANDIDATE_INTERVALS:
                                budget_exceeded = True
                                break
                        if budget_exceeded:
                            break
                        valid_idx = np.where(ep_k)[0]
                        ia_v = ia_k[valid_idx]
                        ib_v = ib_k[valid_idx]
                        p_v = p_ids[valid_idx]
                    else:
                        ia_v = ia_k
                        ib_v = ib_k
                        p_v = p_ids

                    if ia_v.size > 0:
                        r0_c = pos_km[ib_v, k, :] - pos_km[ia_v, k, :]
                        r1_c = pos_km[ib_v, k + 1, :] - pos_km[ia_v, k + 1, :]
                        v0_c = vel_km_s[ib_v, k, :] - vel_km_s[ia_v, k, :]
                        v1_c = vel_km_s[ib_v, k + 1, :] - vel_km_s[ia_v, k + 1, :]
                        d0_sq = np.sum(r0_c * r0_c, axis=1)
                        d1_sq = np.sum(r1_c * r1_c, axis=1)
                        min_d_sq_c = np.minimum(d0_sq, d1_sq)
                        sp_sum0 = speed_all[ia_v, k] + speed_all[ib_v, k]
                        sp_sum1 = speed_all[ia_v, k + 1] + speed_all[ib_v, k + 1]
                        max_v_ub_c = np.maximum(sp_sum0, sp_sum1)
                        r_min_c = np.minimum(r_min_obj_safe[ia_v, k], r_min_obj_safe[ib_v, k])
                        orb_c = r_min_c >= R_EARTH_MIN_KM
                        dv_c = np.sqrt(np.sum((v1_c - v0_c) ** 2, axis=1))
                        d_approx = np.sqrt(min_d_sq_c)
                        d_max_est = d_approx + 0.5 * max_v_ub_c * dt_k
                        tidal_applicable = orb_c & (d_max_est <= 2000.0) & (
                            r_min_c * r_min_c - 0.25 * d_max_est * d_max_est >= R_EARTH_MIN_KM * R_EARTH_MIN_KM
                        )
                        r_seg_min = np.where(
                            tidal_applicable,
                            np.sqrt(np.maximum(R_EARTH_MIN_KM * R_EARTH_MIN_KM, r_min_c * r_min_c - 0.25 * d_max_est * d_max_est)),
                            R_EARTH_MIN_KM,
                        )
                        a_tidal = (
                            1.5 * (2.0 * MU_EARTH_KM3_S2 / (r_seg_min ** 3)) * d_max_est
                            + ORBITAL_PERTURBATION_ALLOWANCE_KM_S2
                        )
                        a_two_body = (
                            1.25 * (2.0 * MU_EARTH_KM3_S2 / np.maximum(r_min_c, R_EARTH_MIN_KM) ** 2)
                            + ORBITAL_PERTURBATION_ALLOWANCE_KM_S2
                        )
                        a_orb_c = np.where(
                            tidal_applicable,
                            np.minimum(a_tidal, a_two_body),
                            np.where(orb_c, a_two_body, 0.05),
                        )
                        a_bound = np.where(
                            orb_c,
                            np.maximum(a_orb_c, 2.0 * dv_c / max(dt_k, 1e-6)),
                            np.maximum(0.05, 4.0 * dv_c / max(dt_k, 1e-6)),
                        )
                        err_c = 0.125 * a_bound * (dt_k ** 2)
                        dr_c = r1_c - r0_c
                        dr_sq = np.sum(dr_c * dr_c, axis=1)
                        dot_r0_dr = np.sum(r0_c * dr_c, axis=1)
                        s = np.where(dr_sq > 1e-18, np.clip(-dot_r0_dr / np.maximum(dr_sq, 1e-18), 0.0, 1.0), 0.0)
                        closest_lin = r0_c + s[:, None] * dr_c
                        d_seg_sq = np.sum(closest_lin * closest_lin, axis=1)
                        keep = (~orb_c) | (d_seg_sq <= (threshold_km + err_c) ** 2)
                        for m in np.where(keep)[0]:
                            if len(existing_candidates) >= COLLISION_MAX_CANDIDATE_INTERVALS:
                                budget_exceeded = True
                                break
                            existing_candidates.append(
                                (int(p_v[m]), global_interval_offset + k, 0, False)
                            )
                            if len(existing_candidates) >= COLLISION_MAX_CANDIDATE_INTERVALS:
                                budget_exceeded = True
                                break
                        if budget_exceeded:
                            break
                    completed_intervals += 1
                if budget_exceeded:
                    break
            else:
                completed_intervals += b_len

        evaluated_intervals_ref[0] += active_count * completed_intervals
        if completed_intervals > 0:
            pairs_with_evaluated_intervals |= active_mask
        if not budget_exceeded:
            fully_evaluated_pairs_in_window |= active_mask
        return budget_exceeded

    if diag_acc is not None and not diag_acc.get("actual_algorithm"):
        diag_acc["actual_algorithm"] = "pair_batch"
        if eff_mode == "reference" and num_pairs > 25000 and num_objects > 1500:
            diag_acc["fallback_reason"] = "num_objects_gt_1500_for_reference_aabb"
        elif eff_mode == "auto" and num_pairs <= 25000:
            diag_acc["fallback_reason"] = "num_pairs_le_25000_auto_pair_batch"
    time_chunk = min(256, num_intervals)
    for p_start in range(0, num_pairs, pair_batch):
        if cancel_event is not None and cancel_event.is_set():
            return True
        p_end = min(p_start + pair_batch, num_pairs)
        pb = pair_arr[p_start:p_end]
        idx_a = pb[:, 0]
        idx_b = pb[:, 1]

        both_valid_win = all_valid_obj[idx_a] & all_valid_obj[idx_b]
        both_orbital_win = (
            in_orbital_obj[idx_a]
            & in_orbital_obj[idx_b]
            & (r_env_min_obj[idx_a] >= R_EARTH_MIN_KM)
            & (r_env_min_obj[idx_b] >= R_EARTH_MIN_KM)
        )
        shell_disjoint = both_orbital_win & (
            (r_env_min_obj[idx_b] > r_env_max_obj[idx_a] + threshold_km)
            | (r_env_min_obj[idx_a] > r_env_max_obj[idx_b] + threshold_km)
        )

        pairs_ever_valid[p_start:p_end] |= both_valid_win

        active_local = np.where(~shell_disjoint)[0]
        skipped_local = np.where(shell_disjoint)[0]
        evaluated_intervals_ref[0] += int(skipped_local.size) * num_intervals
        if skipped_local.size > 0:
            skipped_global = p_start + skipped_local
            fully_evaluated_pairs_in_window[skipped_global] = True
            pairs_with_evaluated_intervals[skipped_global] = True

        if active_local.size == 0:
            continue

        act_pairs = p_start + active_local
        act_a = idx_a[active_local]
        act_b = idx_b[active_local]
        pair_completed_all_chunks = np.ones(active_local.size, dtype=bool)

        for t_start in range(0, num_intervals, time_chunk):
            t_end = min(t_start + time_chunk, num_intervals)
            t_slice_end = t_end + 1
            dt_chunk = dt_seconds[t_start:t_end][None, :]
            chunk_len = t_end - t_start

            va = valid_mask[act_a, t_start:t_slice_end]
            vb = valid_mask[act_b, t_start:t_slice_end]
            ep_valid = va[:, :-1] & vb[:, :-1] & va[:, 1:] & vb[:, 1:]
            any_valid = (va[:, :-1] & vb[:, :-1]) | (va[:, 1:] & vb[:, 1:])

            has_any_pair = any_valid.any(axis=1)
            if has_any_pair.any():
                pairs_ever_valid[act_pairs[has_any_pair]] = True

            if not ep_valid.all():
                inv_mask = ~ep_valid.all(axis=1)
                if inv_mask.any():
                    pairs_with_invalid[act_pairs[inv_mask]] = True
                trans_p, trans_t = np.where((~ep_valid) & any_valid)
                for lp, lt in zip(trans_p, trans_t):
                    existing_candidates.append(
                        (int(act_pairs[lp]), global_interval_offset + t_start + int(lt), 1, True)
                    )
                    if len(existing_candidates) >= COLLISION_MAX_CANDIDATE_INTERVALS:
                        budget_exceeded = True
                        pair_completed_all_chunks[lp:] = False
                        break
                if budget_exceeded:
                    evaluated_intervals_ref[0] += int(np.sum(pair_completed_all_chunks)) * chunk_len
                    break

            r_chunk = pos_km[act_b, t_start:t_slice_end, :] - pos_km[act_a, t_start:t_slice_end, :]
            d_sq_pts = np.sum(r_chunk * r_chunk, axis=2)
            min_d_sq = np.minimum(d_sq_pts[:, :-1], d_sq_pts[:, 1:])

            sp_sum = speed_all[act_a, t_start:t_slice_end] + speed_all[act_b, t_start:t_slice_end]
            max_v_ub = np.maximum(sp_sum[:, :-1], sp_sum[:, 1:])

            r_min_int_safe = np.minimum(r_min_obj_safe[act_a, t_start:t_end], r_min_obj_safe[act_b, t_start:t_end])
            in_orbital_domain = orb_obj_int[act_a, t_start:t_end] & orb_obj_int[act_b, t_start:t_end]

            a_orb_pre = np.where(
                in_orbital_domain,
                1.25 * (2.0 * MU_EARTH_KM3_S2 / np.maximum(r_min_int_safe, R_EARTH_MIN_KM) ** 2)
                + ORBITAL_PERTURBATION_ALLOWANCE_KM_S2,
                0.05,
            )
            safe_reach = threshold_km + 0.5 * max_v_ub * dt_chunk + 0.125 * a_orb_pre * (dt_chunk ** 2)
            pre_mask = ep_valid & ((min_d_sq <= safe_reach * safe_reach) | (~in_orbital_domain))

            cand_p, cand_t = np.where(pre_mask)
            if cand_p.size > 0:
                ia_c = act_a[cand_p]
                ib_c = act_b[cand_p]
                t0_c = t_start + cand_t
                t1_c = t0_c + 1
                dt_c = dt_seconds[t0_c]

                r0_c = r_chunk[cand_p, cand_t, :]
                r1_c = r_chunk[cand_p, cand_t + 1, :]
                v0_c = vel_km_s[ib_c, t0_c, :] - vel_km_s[ia_c, t0_c, :]
                v1_c = vel_km_s[ib_c, t1_c, :] - vel_km_s[ia_c, t1_c, :]

                dv_c = np.sqrt(np.sum((v1_c - v0_c) ** 2, axis=1))
                r_min_c = r_min_int_safe[cand_p, cand_t]
                orb_c = in_orbital_domain[cand_p, cand_t]
                d_approx = np.sqrt(min_d_sq[cand_p, cand_t])
                d_max_est = d_approx + 0.5 * max_v_ub[cand_p, cand_t] * dt_c
                tidal_applicable = orb_c & (d_max_est <= 2000.0) & (
                    r_min_c * r_min_c - 0.25 * d_max_est * d_max_est >= R_EARTH_MIN_KM * R_EARTH_MIN_KM
                )
                r_seg_min = np.where(
                    tidal_applicable,
                    np.sqrt(np.maximum(R_EARTH_MIN_KM * R_EARTH_MIN_KM, r_min_c * r_min_c - 0.25 * d_max_est * d_max_est)),
                    R_EARTH_MIN_KM,
                )
                a_tidal = (
                    1.5 * (2.0 * MU_EARTH_KM3_S2 / (r_seg_min ** 3)) * d_max_est
                    + ORBITAL_PERTURBATION_ALLOWANCE_KM_S2
                )
                a_two_body = (
                    1.25 * (2.0 * MU_EARTH_KM3_S2 / np.maximum(r_min_c, R_EARTH_MIN_KM) ** 2)
                    + ORBITAL_PERTURBATION_ALLOWANCE_KM_S2
                )
                a_orb_c = np.where(
                    tidal_applicable,
                    np.minimum(a_tidal, a_two_body),
                    np.where(orb_c, a_two_body, 0.05),
                )
                a_bound = np.where(
                    orb_c,
                    np.maximum(a_orb_c, 2.0 * dv_c / np.maximum(dt_c, 1e-6)),
                    np.maximum(0.05, 4.0 * dv_c / np.maximum(dt_c, 1e-6)),
                )
                err_c = 0.125 * a_bound * (dt_c ** 2)

                dr_c = r1_c - r0_c
                dr_sq = np.sum(dr_c * dr_c, axis=1)
                dot_r0_dr = np.sum(r0_c * dr_c, axis=1)
                s = np.where(dr_sq > 1e-18, np.clip(-dot_r0_dr / np.maximum(dr_sq, 1e-18), 0.0, 1.0), 0.0)
                closest_lin = r0_c + s[:, None] * dr_c
                d_seg_sq = np.sum(closest_lin * closest_lin, axis=1)

                keep = (~orb_c) | (d_seg_sq <= (threshold_km + err_c) ** 2)

                kept_p = cand_p[keep]
                kept_t = cand_t[keep]
                for lp, lt in zip(kept_p, kept_t):
                    existing_candidates.append(
                        (int(act_pairs[lp]), global_interval_offset + t_start + int(lt), 0, False)
                    )
                    pairs_with_evaluated_intervals[int(act_pairs[lp])] = True
                    if len(existing_candidates) >= COLLISION_MAX_CANDIDATE_INTERVALS:
                        budget_exceeded = True
                        pair_completed_all_chunks[lp:] = False
                        break

            evaluated_intervals_ref[0] += int(np.sum(pair_completed_all_chunks)) * chunk_len
            if pair_completed_all_chunks.any():
                pairs_with_evaluated_intervals[act_pairs[pair_completed_all_chunks]] = True
            if budget_exceeded:
                break

        if pair_completed_all_chunks.any():
            fully_evaluated_pairs_in_window[act_pairs[pair_completed_all_chunks]] = True
        if budget_exceeded:
            break

    return budget_exceeded


def _make_sgp4_pair_evaluator(
    records: Sequence[SatelliteRecord],
) -> StateEvaluator:
    ts = satellite_service.get_shared_timescale()

    def _evaluate(obj_idx: int, times: Sequence[datetime]) -> Tuple[np.ndarray, np.ndarray, np.ndarray]:
        n = len(times)
        sat, err = orbit_service.get_or_build_earth_satellite(records[obj_idx])
        if sat is None or err is not None:
            return (
                np.full((n, 3), np.nan, dtype=np.float64),
                np.full((n, 3), np.nan, dtype=np.float64),
                np.zeros(n, dtype=bool),
            )
        t_vec = ts.from_datetimes(list(times))
        geocentric = sat.at(t_vec)
        pos = np.asarray(geocentric.position.km, dtype=np.float64).T
        vel = np.asarray(geocentric.velocity.km_per_s, dtype=np.float64).T
        msgs = geocentric.message if isinstance(geocentric.message, list) else [geocentric.message] * n
        valid = (
            np.isfinite(pos).all(axis=1)
            & np.isfinite(vel).all(axis=1)
            & np.array([m is None for m in msgs], dtype=bool)
        )
        return pos, vel, valid

    return _evaluate


def _evaluate_pair_at_offsets(
    idx_a: int,
    idx_b: int,
    t0: datetime,
    offsets_sec: Sequence[float],
    evaluator: StateEvaluator,
) -> Tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    times = [t0 + timedelta(seconds=float(off)) for off in offsets_sec]
    pa, va, ma = evaluator(idx_a, times)
    pb, vb, mb = evaluator(idx_b, times)
    valid = ma & mb & np.isfinite(pa).all(axis=1) & np.isfinite(pb).all(axis=1) & np.isfinite(va).all(axis=1) & np.isfinite(vb).all(axis=1)
    r_rel = pb - pa
    d2 = np.where(valid, np.sum(r_rel * r_rel, axis=1), np.nan)
    return pa, va, pb, vb, valid, d2


def _golden_section_refine(
    idx_a: int,
    idx_b: int,
    t0: datetime,
    a_sec: float,
    b_sec: float,
    evaluator: StateEvaluator,
    eval_counter: List[int],
    max_evals: int,
    deadline_monotonic: float,
    cancel_event: Optional[threading.Event] = None,
    use_sgp4_batch: bool = False,
    diag_extra: Optional[Dict[str, Any]] = None,
    progress_callback: Optional[Callable[[str, Optional[int], Optional[int]], None]] = None,
) -> Tuple[Optional[float], Optional[float], str, Optional[float]]:
    if (cancel_event is not None and cancel_event.is_set()) or time.monotonic() > deadline_monotonic:
        return None, None, "timeout", None
    if eval_counter[0] + 4 > max_evals:
        return None, None, "budget_exhausted", None

    c_sec = b_sec - GOLDEN_RATIO * (b_sec - a_sec)
    d_sec = a_sec + GOLDEN_RATIO * (b_sec - a_sec)
    _, _, _, _, valid_cd, d2_cd = _evaluate_pair_at_offsets(idx_a, idx_b, t0, [c_sec, d_sec], evaluator)
    eval_counter[0] += 2
    if not (valid_cd[0] and valid_cd[1]):
        return None, None, "invalid_state_during_refinement", None
    fc = float(d2_cd[0])
    fd = float(d2_cd[1])

    for _ in range(45):
        if (b_sec - a_sec) <= COLLISION_REFINE_TOLERANCE_SECONDS:
            break
        if (cancel_event is not None and cancel_event.is_set()) or time.monotonic() > deadline_monotonic:
            return None, None, "timeout", None
        if eval_counter[0] + 2 > max_evals:
            return None, None, "budget_exhausted", None
        if fc < fd:
            b_sec = d_sec
            d_sec = c_sec
            fd = fc
            c_sec = b_sec - GOLDEN_RATIO * (b_sec - a_sec)
            _, _, _, _, v_arr, d2_arr = _evaluate_pair_at_offsets(idx_a, idx_b, t0, [c_sec], evaluator)
            eval_counter[0] += 1
            if not v_arr[0]:
                return None, None, "invalid_state_during_refinement", None
            fc = float(d2_arr[0])
        else:
            a_sec = c_sec
            c_sec = d_sec
            fc = fd
            d_sec = a_sec + GOLDEN_RATIO * (b_sec - a_sec)
            _, _, _, _, v_arr, d2_arr = _evaluate_pair_at_offsets(idx_a, idx_b, t0, [d_sec], evaluator)
            eval_counter[0] += 1
            if not v_arr[0]:
                return None, None, "invalid_state_during_refinement", None
            fd = float(d2_arr[0])

    width = b_sec - a_sec
    best_off = 0.5 * (a_sec + b_sec)
    best_d2 = min(fc, fd)
    if width <= COLLISION_REFINE_TOLERANCE_SECONDS:
        return best_off, best_d2, "converged", width
    return best_off, best_d2, "max_iterations", width


def _build_object_state(
    record: SatelliteRecord,
    pos: np.ndarray,
    vel: np.ndarray,
    tca_utc: datetime,
    obj_source_status: DataSourceStatus,
) -> Tuple[ConjunctionObjectState, Optional[str]]:
    age_sec, age_warn = orbit_service.compute_epoch_age_and_warning(record, tca_utc)
    speed = float(np.linalg.norm(vel))
    return (
        ConjunctionObjectState(
            object_name=record.object_name,
            norad_cat_id=record.norad_cat_id,
            category=record.category,
            orbital_epoch_utc=orbit_service.format_orbital_epoch_utc(record.epoch),
            retrieved_at_utc=record.retrieved_at,
            position_gcrs_km=CartesianPosition(x_km=float(pos[0]), y_km=float(pos[1]), z_km=float(pos[2])),
            velocity_gcrs_km_s=CartesianVelocity(
                vx_km_s=float(vel[0]),
                vy_km_s=float(vel[1]),
                vz_km_s=float(vel[2]),
                speed_km_s=speed,
            ),
            orbital_element_age_at_tca_seconds=age_sec,
            freshness=record.freshness,
            data_source_status=obj_source_status.value,
        ),
        age_warn,
    )


def _count_missing_evals(
    requests_by_obj: Dict[int, set],
    state_cache: Dict[Tuple[int, datetime], Tuple[np.ndarray, np.ndarray, bool]],
) -> int:
    total = 0
    for obj_idx, times_set in requests_by_obj.items():
        for t in times_set:
            if (obj_idx, t) not in state_cache:
                total += 1
    return total


def _batch_eval_missing(
    requests_by_obj: Dict[int, set],
    evaluator: StateEvaluator,
    state_cache: Dict[Tuple[int, datetime], Tuple[np.ndarray, np.ndarray, bool]],
    eval_counter: List[int],
    records: Optional[Sequence[SatelliteRecord]] = None,
    max_evals: Optional[int] = None,
) -> None:
    if len(state_cache) > MAX_STATE_CACHE_ENTRIES:
        evict_count = len(state_cache) - (MAX_STATE_CACHE_ENTRIES // 2)
        for k in list(state_cache.keys())[:evict_count]:
            state_cache.pop(k, None)

    remaining_budget: Optional[int] = None
    if max_evals is not None:
        remaining_budget = max(0, max_evals - eval_counter[0])
        if remaining_budget == 0:
            return

    missing_by_obj: Dict[int, List[datetime]] = {}
    all_unique_times: set = set()
    total_missing = 0
    for obj_idx, times_set in requests_by_obj.items():
        missing = [t for t in times_set if (obj_idx, t) not in state_cache]
        if missing:
            missing.sort()
            if remaining_budget is not None and total_missing + len(missing) > remaining_budget:
                allowed = remaining_budget - total_missing
                if allowed <= 0:
                    break
                missing = missing[:allowed]
            missing_by_obj[obj_idx] = missing
            all_unique_times.update(missing)
            total_missing += len(missing)
            if remaining_budget is not None and total_missing >= remaining_budget:
                break

    if not missing_by_obj:
        return

    if (
        records is not None
        and len(missing_by_obj) >= 8
        and len(all_unique_times) <= 2500
        and len(all_unique_times) * len(missing_by_obj) <= 300000
    ):
        ts = satellite_service.get_shared_timescale()
        sorted_times = sorted(all_unique_times)
        time_to_idx = {t_dt: i for i, t_dt in enumerate(sorted_times)}
        t_vec = ts.from_datetimes(sorted_times)
        n_all = len(sorted_times)
        for obj_idx, missing in missing_by_obj.items():
            sat, err = orbit_service.get_or_build_earth_satellite(records[obj_idx])
            if sat is None or err is not None:
                nan3 = np.full(3, np.nan, dtype=np.float64)
                for t_dt in missing:
                    state_cache[(obj_idx, t_dt)] = (nan3, nan3, False)
                eval_counter[0] += len(missing)
                continue
            geocentric = sat.at(t_vec)
            pos_all = np.asarray(geocentric.position.km, dtype=np.float64).T
            vel_all = np.asarray(geocentric.velocity.km_per_s, dtype=np.float64).T
            msgs = geocentric.message if isinstance(geocentric.message, list) else [geocentric.message] * n_all
            eval_counter[0] += len(missing)
            for t_dt in missing:
                k = time_to_idx[t_dt]
                pk = pos_all[k]
                vk = vel_all[k]
                ok = msgs[k] is None and bool(np.isfinite(pk).all() and np.isfinite(vk).all())
                state_cache[(obj_idx, t_dt)] = (pk, vk, ok)
        return

    for obj_idx, missing in missing_by_obj.items():
        pos, vel, valid = evaluator(obj_idx, missing)
        eval_counter[0] += len(missing)
        finite_p = np.isfinite(pos).all(axis=1)
        finite_v = np.isfinite(vel).all(axis=1)
        ok_arr = valid.astype(bool) & finite_p & finite_v
        for k, t_dt in enumerate(missing):
            state_cache[(obj_idx, t_dt)] = (pos[k], vel[k], bool(ok_arr[k]))


def _refine_candidate_intervals(
    candidates: Sequence[Tuple[int, int, int, bool]],
    pairs: Sequence[Tuple[int, int]],
    selected: Sequence[SatelliteRecord],
    coarse_times: Sequence[datetime],
    evaluator: StateEvaluator,
    threshold_km: float,
    dataset_id: str,
    eval_ref_time: datetime,
    origins_by_cat: Dict[SatelliteCategory, DataSourceStatus],
    deadline_monotonic: float,
    cancel_event: Optional[threading.Event] = None,
    use_sgp4_batch: bool = False,
    diag_extra: Optional[Dict[str, Any]] = None,
    progress_callback: Optional[Callable[[str, Optional[int], Optional[int]], None]] = None,
) -> Tuple[
    List[ConjunctionEvent],
    int,
    int,
    int,
    set,
    List[str],
]:
    events: List[ConjunctionEvent] = []
    subdivided_count = 0
    unresolved_count = 0
    refinement_failures = 0
    unresolved_pair_indices = set()
    warnings: List[str] = []
    eval_counter = [0]
    max_evals = COLLISION_MAX_REFINEMENT_EVALS_PER_SCREENING
    screen_start = coarse_times[0]
    screen_end = coarse_times[-1]

    if not candidates:
        return events, subdivided_count, unresolved_count, refinement_failures, unresolved_pair_indices, warnings

    sgp4_recs = selected if use_sgp4_batch else None
    state_cache: Dict[Tuple[int, datetime], Tuple[np.ndarray, np.ndarray, bool]] = {}
    has_active_spacecraft = [
        (selected[ia].category != SatelliteCategory.DEBRIS) or (selected[ib].category != SatelliteCategory.DEBRIS)
        for ia, ib in pairs
    ]
    spacecraft_candidates: List[Tuple[int, int, int, bool]] = []
    debris_candidates: List[Tuple[int, int, int, bool]] = []
    for item in candidates:
        if has_active_spacecraft[item[0]]:
            spacecraft_candidates.append(item)
        else:
            debris_candidates.append(item)
    spacecraft_candidates.sort(key=lambda item: (item[1], item[0]))
    debris_candidates.sort(key=lambda item: (item[1], item[0]))

    def _emit_conjunction_event(
        pair_idx: int,
        tca_utc: datetime,
        pa0: np.ndarray,
        va0: np.ndarray,
        pb0: np.ndarray,
        vb0: np.ndarray,
        status_label: str,
        tol_seconds: Optional[float],
    ) -> None:
        ia, ib = pairs[pair_idx]
        r_rel = pb0 - pa0
        v_rel = vb0 - va0
        sep = float(np.linalg.norm(r_rel))
        rel_speed = float(np.linalg.norm(v_rel))
        if not (math.isfinite(sep) and math.isfinite(rel_speed)):
            nonlocal refinement_failures, unresolved_count
            refinement_failures += 1
            unresolved_count += 1
            unresolved_pair_indices.add(pair_idx)
            return
        if sep <= threshold_km + THRESHOLD_BOUNDARY_EPSILON_KM:
            status_a = origins_by_cat.get(selected[ia].category, DataSourceStatus.UNAVAILABLE)
            status_b = origins_by_cat.get(selected[ib].category, DataSourceStatus.UNAVAILABLE)
            obj_a_state, w_a = _build_object_state(selected[ia], pa0, va0, tca_utc, status_a)
            obj_b_state, w_b = _build_object_state(selected[ib], pb0, vb0, tca_utc, status_b)
            ev_warns = [w for w in (w_a, w_b) if w]
            t_until = (tca_utc - eval_ref_time).total_seconds()
            ev_id = hashlib.sha256(
                f"{dataset_id}:{obj_a_state.norad_cat_id}:{obj_b_state.norad_cat_id}:{tca_utc.isoformat()}".encode("utf-8")
            ).hexdigest()[:16]
            events.append(
                ConjunctionEvent(
                    event_id=ev_id,
                    dataset_id=dataset_id,
                    tca_utc=tca_utc,
                    minimum_separation_km=sep,
                    relative_speed_km_s=rel_speed,
                    relative_position_gcrs_km=CartesianPosition(
                        x_km=float(r_rel[0]), y_km=float(r_rel[1]), z_km=float(r_rel[2])
                    ),
                    relative_velocity_gcrs_km_s=CartesianVelocity(
                        vx_km_s=float(v_rel[0]),
                        vy_km_s=float(v_rel[1]),
                        vz_km_s=float(v_rel[2]),
                        speed_km_s=rel_speed,
                    ),
                    time_until_tca_seconds=t_until,
                    has_passed=t_until < 0.0,
                    refinement_status=status_label,
                    achieved_tolerance_seconds=tol_seconds,
                    is_boundary_constrained=(
                        abs((tca_utc - screen_start).total_seconds()) <= COLLISION_REFINE_TOLERANCE_SECONDS
                        or abs((screen_end - tca_utc).total_seconds()) <= COLLISION_REFINE_TOLERANCE_SECONDS
                    ),
                    object_a=obj_a_state,
                    object_b=obj_b_state,
                    warnings=ev_warns,
                )
            )

    def _flush_flat_checks(flat_checks: List[Tuple[int, datetime, float, float]]) -> None:
        nonlocal unresolved_count
        if not flat_checks:
            return
        req_flat: Dict[int, set] = {}
        accepted_flat: List[Tuple[int, datetime, float, float]] = []
        pending_new = 0
        for pair_idx, t_start, mid_off, span in flat_checks:
            idx_a, idx_b = pairs[pair_idx]
            t_dt = t_start + timedelta(seconds=float(mid_off))
            add_a = 1 if ((idx_a, t_dt) not in state_cache and t_dt not in req_flat.get(idx_a, ())) else 0
            add_b = 1 if ((idx_b, t_dt) not in state_cache and t_dt not in req_flat.get(idx_b, ())) else 0
            if idx_a == idx_b:
                add_b = 0
            if eval_counter[0] + pending_new + add_a + add_b > max_evals:
                unresolved_count += 1
                unresolved_pair_indices.add(pair_idx)
                continue
            pending_new += add_a + add_b
            req_flat.setdefault(idx_a, set()).add(t_dt)
            req_flat.setdefault(idx_b, set()).add(t_dt)
            accepted_flat.append((pair_idx, t_start, mid_off, span))
        _batch_eval_missing(req_flat, evaluator, state_cache, eval_counter, records=sgp4_recs, max_evals=max_evals)
        for pair_idx, t_start, mid_off, span in accepted_flat:
            idx_a, idx_b = pairs[pair_idx]
            t_dt = t_start + timedelta(seconds=float(mid_off))
            sa = state_cache.get((idx_a, t_dt))
            sb = state_cache.get((idx_b, t_dt))
            if sa is None or sb is None:
                unresolved_count += 1
                unresolved_pair_indices.add(pair_idx)
                continue
            pa0, va0, oka = sa
            pb0, vb0, okb = sb
            if oka and okb:
                _emit_conjunction_event(pair_idx, t_dt, pa0, va0, pb0, vb0, "flat_minimum", span)
        flat_checks.clear()

    def _flush_golden_brackets(golden_brackets: List[Tuple[int, datetime, float, float]]) -> None:
        nonlocal refinement_failures, unresolved_count
        if not golden_brackets:
            return
        golden_batch_size = 1024
        for g_start in range(0, len(golden_brackets), golden_batch_size):
            g_batch = golden_brackets[g_start:g_start + golden_batch_size]
            states: List[Dict[str, Any]] = []
            ready_for_init: List[int] = []

            for idx_g, (pair_idx, t_start, left_off, right_off) in enumerate(g_batch):
                if right_off - left_off <= COLLISION_REFINE_TOLERANCE_SECONDS:
                    states.append({
                        "pair_idx": pair_idx,
                        "t_start": t_start,
                        "a": left_off,
                        "b": right_off,
                        "cand_off": 0.5 * (left_off + right_off),
                        "status": "converged",
                        "tol": right_off - left_off,
                        "done": True,
                    })
                elif (cancel_event is not None and cancel_event.is_set()) or time.monotonic() > deadline_monotonic or eval_counter[0] + 4 > max_evals:
                    refinement_failures += 1
                    unresolved_count += 1
                    unresolved_pair_indices.add(pair_idx)
                    states.append({"done": True, "cand_off": None})
                else:
                    c_sec = right_off - GOLDEN_RATIO * (right_off - left_off)
                    d_sec = left_off + GOLDEN_RATIO * (right_off - left_off)
                    states.append({
                        "pair_idx": pair_idx,
                        "t_start": t_start,
                        "a": left_off,
                        "b": right_off,
                        "c": c_sec,
                        "d": d_sec,
                        "fc": 0.0,
                        "fd": 0.0,
                        "cand_off": None,
                        "status": "max_iterations",
                        "tol": right_off - left_off,
                        "done": False,
                    })
                    ready_for_init.append(idx_g)

            if ready_for_init:
                req_init: Dict[int, set] = {}
                accepted_init: List[int] = []
                pending_init = 0
                for idx_g in ready_for_init:
                    st = states[idx_g]
                    ia, ib = pairs[st["pair_idx"]]
                    tc = st["t_start"] + timedelta(seconds=float(st["c"]))
                    td = st["t_start"] + timedelta(seconds=float(st["d"]))
                    new_cnt = 0
                    for oid in (ia, ib) if ia != ib else (ia,):
                        s_oid = req_init.get(oid, ())
                        if (oid, tc) not in state_cache and tc not in s_oid:
                            new_cnt += 1
                        if td != tc and (oid, td) not in state_cache and td not in s_oid:
                            new_cnt += 1
                    if eval_counter[0] + pending_init + new_cnt > max_evals:
                        refinement_failures += 1
                        unresolved_count += 1
                        unresolved_pair_indices.add(st["pair_idx"])
                        st["done"] = True
                        continue
                    pending_init += new_cnt
                    req_init.setdefault(ia, set()).update((tc, td))
                    req_init.setdefault(ib, set()).update((tc, td))
                    accepted_init.append(idx_g)
                _batch_eval_missing(req_init, evaluator, state_cache, eval_counter, records=sgp4_recs, max_evals=max_evals)

                active_gs: List[int] = []
                for idx_g in accepted_init:
                    st = states[idx_g]
                    ia, ib = pairs[st["pair_idx"]]
                    tc = st["t_start"] + timedelta(seconds=float(st["c"]))
                    td = st["t_start"] + timedelta(seconds=float(st["d"]))
                    sac = state_cache.get((ia, tc))
                    sbc = state_cache.get((ib, tc))
                    sad = state_cache.get((ia, td))
                    sbd = state_cache.get((ib, td))
                    if sac is None or sbc is None or sad is None or sbd is None:
                        refinement_failures += 1
                        unresolved_count += 1
                        unresolved_pair_indices.add(st["pair_idx"])
                        st["done"] = True
                        continue
                    pac, _, okac = sac
                    pbc, _, okbc = sbc
                    pad, _, okad = sad
                    pbd, _, okbd = sbd
                    if not (okac and okbc and okad and okbd):
                        refinement_failures += 1
                        unresolved_count += 1
                        unresolved_pair_indices.add(st["pair_idx"])
                        st["done"] = True
                        continue
                    rc = pbc - pac
                    rd = pbd - pad
                    st["fc"] = float(np.dot(rc, rc))
                    st["fd"] = float(np.dot(rd, rd))
                    active_gs.append(idx_g)

                for _ in range(45):
                    next_active: List[int] = []
                    req_wave: Dict[int, set] = {}
                    probe_info: List[Tuple[int, bool, float]] = []
                    pending_wave = 0

                    for idx_g in active_gs:
                        st = states[idx_g]
                        if (st["b"] - st["a"]) <= COLLISION_REFINE_TOLERANCE_SECONDS:
                            st["cand_off"] = 0.5 * (st["a"] + st["b"])
                            st["status"] = "converged"
                            st["tol"] = st["b"] - st["a"]
                            st["done"] = True
                            continue
                        if (cancel_event is not None and cancel_event.is_set()) or time.monotonic() > deadline_monotonic:
                            refinement_failures += 1
                            unresolved_count += 1
                            unresolved_pair_indices.add(st["pair_idx"])
                            st["done"] = True
                            continue
                        if st["fc"] < st["fd"]:
                            new_b = st["d"]
                            new_off = new_b - GOLDEN_RATIO * (new_b - st["a"])
                            is_c_branch = True
                        else:
                            new_a = st["c"]
                            new_off = new_a + GOLDEN_RATIO * (st["b"] - new_a)
                            is_c_branch = False
                        t_probe = st["t_start"] + timedelta(seconds=float(new_off))
                        ia, ib = pairs[st["pair_idx"]]
                        add_w = 0
                        for oid in (ia, ib) if ia != ib else (ia,):
                            if (oid, t_probe) not in state_cache and t_probe not in req_wave.get(oid, ()):
                                add_w += 1
                        if eval_counter[0] + pending_wave + add_w > max_evals:
                            refinement_failures += 1
                            unresolved_count += 1
                            unresolved_pair_indices.add(st["pair_idx"])
                            st["done"] = True
                            continue
                        pending_wave += add_w
                        if is_c_branch:
                            st["b"] = st["d"]
                            st["d"] = st["c"]
                            st["fd"] = st["fc"]
                            st["c"] = new_off
                        else:
                            st["a"] = st["c"]
                            st["c"] = st["d"]
                            st["fc"] = st["fd"]
                            st["d"] = new_off
                        req_wave.setdefault(ia, set()).add(t_probe)
                        req_wave.setdefault(ib, set()).add(t_probe)
                        probe_info.append((idx_g, is_c_branch, new_off))

                    if not probe_info:
                        break
                    _batch_eval_missing(req_wave, evaluator, state_cache, eval_counter, records=sgp4_recs, max_evals=max_evals)
                    for idx_g, is_c, off_val in probe_info:
                        st = states[idx_g]
                        ia, ib = pairs[st["pair_idx"]]
                        t_probe = st["t_start"] + timedelta(seconds=float(off_val))
                        sap = state_cache.get((ia, t_probe))
                        sbp = state_cache.get((ib, t_probe))
                        if sap is None or sbp is None:
                            refinement_failures += 1
                            unresolved_count += 1
                            unresolved_pair_indices.add(st["pair_idx"])
                            st["done"] = True
                            continue
                        pa_p, _, oka = sap
                        pb_p, _, okb = sbp
                        if not (oka and okb):
                            refinement_failures += 1
                            unresolved_count += 1
                            unresolved_pair_indices.add(st["pair_idx"])
                            st["done"] = True
                            continue
                        r_p = pb_p - pa_p
                        val = float(np.dot(r_p, r_p))
                        if is_c:
                            st["fc"] = val
                        else:
                            st["fd"] = val
                        next_active.append(idx_g)
                    active_gs = next_active
                    if not active_gs:
                        break

                for idx_g in active_gs:
                    st = states[idx_g]
                    if not st["done"]:
                        width = st["b"] - st["a"]
                        st["cand_off"] = 0.5 * (st["a"] + st["b"])
                        st["tol"] = width
                        st["status"] = "converged" if width <= COLLISION_REFINE_TOLERANCE_SECONDS else "max_iterations"
                        st["done"] = True

            final_eval_req: Dict[int, set] = {}
            final_items: List[Dict[str, Any]] = []
            pending_fin = 0
            for st in states:
                if st.get("cand_off") is not None:
                    ia, ib = pairs[st["pair_idx"]]
                    t_fin = st["t_start"] + timedelta(seconds=float(st["cand_off"]))
                    add_f = 0
                    for oid in (ia, ib) if ia != ib else (ia,):
                        if (oid, t_fin) not in state_cache and t_fin not in final_eval_req.get(oid, ()):
                            add_f += 1
                    if eval_counter[0] + pending_fin + add_f > max_evals:
                        refinement_failures += 1
                        unresolved_count += 1
                        unresolved_pair_indices.add(st["pair_idx"])
                        continue
                    pending_fin += add_f
                    final_eval_req.setdefault(ia, set()).add(t_fin)
                    final_eval_req.setdefault(ib, set()).add(t_fin)
                    final_items.append(st)

            if final_items:
                _batch_eval_missing(final_eval_req, evaluator, state_cache, eval_counter, records=sgp4_recs, max_evals=max_evals)
                for st in final_items:
                    pair_idx = st["pair_idx"]
                    ia, ib = pairs[pair_idx]
                    tca_utc = st["t_start"] + timedelta(seconds=float(st["cand_off"]))
                    sa0 = state_cache.get((ia, tca_utc))
                    sb0 = state_cache.get((ib, tca_utc))
                    if sa0 is None or sb0 is None:
                        refinement_failures += 1
                        unresolved_count += 1
                        unresolved_pair_indices.add(pair_idx)
                        continue
                    pa0, va0, oka = sa0
                    pb0, vb0, okb = sb0
                    if not (oka and okb):
                        refinement_failures += 1
                        unresolved_count += 1
                        unresolved_pair_indices.add(pair_idx)
                        continue
                    _emit_conjunction_event(
                        pair_idx,
                        tca_utc,
                        pa0,
                        va0,
                        pb0,
                        vb0,
                        st["status"],
                        st["tol"],
                    )
        golden_brackets.clear()

    def _refine_tier(tier_candidates: Sequence[Tuple[int, int, int, bool]]) -> None:
        nonlocal subdivided_count, unresolved_count
        if not tier_candidates:
            return
        subdiv_queue: List[Tuple[int, datetime, float, float, int]] = []
        for pair_idx, interval_idx, init_depth, _ in tier_candidates:
            t_start = coarse_times[interval_idx]
            t_end = coarse_times[interval_idx + 1]
            dt_sec = (t_end - t_start).total_seconds()
            if dt_sec > 0:
                subdiv_queue.append((pair_idx, t_start, 0.0, dt_sec, init_depth))

        flat_checks: List[Tuple[int, datetime, float, float]] = []
        golden_brackets: List[Tuple[int, datetime, float, float]] = []
        subdiv_batch_size = 128

        while subdiv_queue:
            if (cancel_event is not None and cancel_event.is_set()) or time.monotonic() > deadline_monotonic:
                for item in subdiv_queue:
                    unresolved_count += 1
                    unresolved_pair_indices.add(item[0])
                subdiv_queue.clear()
                break

            batch = subdiv_queue[:subdiv_batch_size]
            subdiv_queue = subdiv_queue[subdiv_batch_size:]
            if progress_callback is not None:
                try:
                    total_cands = max(1, len(tier_candidates))
                    done_cands = max(0, total_cands - len(subdiv_queue) - len(batch))
                    progress_callback("refining", done_cands, total_cands)
                except Exception:
                    pass

            if eval_counter[0] + 2 > max_evals:
                for item in batch:
                    unresolved_count += 1
                    unresolved_pair_indices.add(item[0])
                for item in subdiv_queue:
                    unresolved_count += 1
                    unresolved_pair_indices.add(item[0])
                subdiv_queue.clear()
                break

            req_by_obj: Dict[int, set] = {}
            batch_grid_times: List[Tuple[Tuple[int, datetime, float, float, int], np.ndarray, List[datetime]]] = []
            pending_grid = 0
            budget_stopped_in_batch = False
            for idx_b, item in enumerate(batch):
                pair_idx, t_start, a_off, b_off, _ = item
                idx_a, idx_b_obj = pairs[pair_idx]
                offsets = np.linspace(a_off, b_off, 9)
                t_list = [t_start + timedelta(seconds=float(off)) for off in offsets]
                add_g = 0
                for oid in (idx_a, idx_b_obj) if idx_a != idx_b_obj else (idx_a,):
                    s_oid = req_by_obj.get(oid, ())
                    for t_dt in t_list:
                        if (oid, t_dt) not in state_cache and t_dt not in s_oid:
                            add_g += 1
                if eval_counter[0] + pending_grid + add_g > max_evals:
                    for rem in batch[idx_b:]:
                        unresolved_count += 1
                        unresolved_pair_indices.add(rem[0])
                    for rem in subdiv_queue:
                        unresolved_count += 1
                        unresolved_pair_indices.add(rem[0])
                    subdiv_queue.clear()
                    budget_stopped_in_batch = True
                    break
                pending_grid += add_g
                batch_grid_times.append((item, offsets, t_list))
                sa = req_by_obj.setdefault(idx_a, set())
                sa.update(t_list)
                sb = req_by_obj.setdefault(idx_b_obj, set())
                sb.update(t_list)

            _batch_eval_missing(req_by_obj, evaluator, state_cache, eval_counter, records=sgp4_recs, max_evals=max_evals)

            next_children: List[Tuple[int, datetime, float, float, int]] = []
            for (pair_idx, t_start, a_off, b_off, depth), offsets, t_list in batch_grid_times:
                span = b_off - a_off
                if span <= 0:
                    continue
                if (cancel_event is not None and cancel_event.is_set()) or time.monotonic() > deadline_monotonic:
                    unresolved_count += 1
                    unresolved_pair_indices.add(pair_idx)
                    continue

                subdivided_count += 1
                idx_a, idx_b = pairs[pair_idx]
                pa_s = np.empty((9, 3), dtype=np.float64)
                va_s = np.empty((9, 3), dtype=np.float64)
                pb_s = np.empty((9, 3), dtype=np.float64)
                vb_s = np.empty((9, 3), dtype=np.float64)
                valid = np.zeros(9, dtype=bool)
                cache_miss = False
                for k, t_dt in enumerate(t_list):
                    sa = state_cache.get((idx_a, t_dt))
                    sb = state_cache.get((idx_b, t_dt))
                    if sa is None or sb is None:
                        cache_miss = True
                        break
                    pa_k, va_k, oka = sa
                    pb_k, vb_k, okb = sb
                    pa_s[k] = pa_k
                    va_s[k] = va_k
                    pb_s[k] = pb_k
                    vb_s[k] = vb_k
                    valid[k] = oka and okb
                if cache_miss:
                    unresolved_count += 1
                    unresolved_pair_indices.add(pair_idx)
                    continue

                if not valid.any():
                    unresolved_count += 1
                    unresolved_pair_indices.add(pair_idx)
                    continue

                if not valid.all():
                    if depth < COLLISION_MAX_SUBDIVISION_DEPTH and span > COLLISION_MIN_SUBDIVISION_INTERVAL_SECONDS * 2:
                        mid = 0.5 * (a_off + b_off)
                        next_children.append((pair_idx, t_start, a_off, mid, depth + 1))
                        next_children.append((pair_idx, t_start, mid, b_off, depth + 1))
                    else:
                        unresolved_count += 1
                        unresolved_pair_indices.add(pair_idx)
                    continue

                r_rel_s = pb_s - pa_s
                d2 = np.sum(r_rel_s * r_rel_s, axis=1)

                if np.nanmax(d2) - np.nanmin(d2) <= 1e-9:
                    flat_checks.append((pair_idx, t_start, 0.5 * (a_off + b_off), span))
                    continue

                sub_dt = span / 8.0
                v_rel_s = vb_s - va_s
                dv_sub = float(np.max(np.linalg.norm(v_rel_s[1:] - v_rel_s[:-1], axis=1)))
                r_min_s = float(min(np.min(np.linalg.norm(pa_s, axis=1)), np.min(np.linalg.norm(pb_s, axis=1))))
                in_orb = r_min_s >= R_EARTH_MIN_KM

                if in_orb:
                    d_sub_min = float(np.sqrt(np.min(d2)))
                    a_tidal_s = 1.5 * (2.0 * MU_EARTH_KM3_S2 / (R_EARTH_MIN_KM ** 3)) * min(d_sub_min + 200.0, 2000.0) + ORBITAL_PERTURBATION_ALLOWANCE_KM_S2
                    a_sub = max(a_tidal_s, 2.0 * dv_sub / max(sub_dt, 1e-6))
                else:
                    a_sub = max(0.05, 4.0 * dv_sub / max(sub_dt, 1e-6))

                sub_err = 0.125 * a_sub * (sub_dt ** 2)
                dr_s = r_rel_s[1:] - r_rel_s[:-1]
                dr_s_sq = np.sum(dr_s * dr_s, axis=1)
                dot_s = np.sum(r_rel_s[:-1] * dr_s, axis=1)
                s_sub = np.where(dr_s_sq > 1e-18, np.clip(-dot_s / np.maximum(dr_s_sq, 1e-18), 0.0, 1.0), 0.0)
                seg_min_sq = float(np.min(np.sum((r_rel_s[:-1] + s_sub[:, None] * dr_s) ** 2, axis=1)))

                if seg_min_sq > (threshold_km + sub_err) ** 2 and (in_orb or dv_sub > 0.0):
                    continue

                if sub_dt > 10.0 and seg_min_sq <= (threshold_km + sub_err + 2.0) ** 2 and depth < 2:
                    mid = 0.5 * (a_off + b_off)
                    next_children.append((pair_idx, t_start, a_off, mid, depth + 1))
                    next_children.append((pair_idx, t_start, mid, b_off, depth + 1))
                    continue

                rdot_s = np.sum(r_rel_s * v_rel_s, axis=1)
                bracket_set = set()
                for k in range(len(d2) - 1):
                    if rdot_s[k] <= 0.0 <= rdot_s[k + 1] and (rdot_s[k] < 0.0 or rdot_s[k + 1] > 0.0):
                        bracket_set.add((float(offsets[k]), float(offsets[k + 1])))

                for k in range(len(d2)):
                    is_local = False
                    if k == 0:
                        if d2[0] < d2[1] or (d2[0] == d2[1] and len(d2) > 2 and d2[0] <= d2[2]):
                            is_local = True
                    elif k == len(d2) - 1:
                        if d2[-1] < d2[-2] or (d2[-1] == d2[-2] and len(d2) > 2 and d2[-1] <= d2[-3]):
                            is_local = True
                    else:
                        if d2[k] <= d2[k - 1] and d2[k] <= d2[k + 1] and (d2[k] < d2[k - 1] or d2[k] < d2[k + 1]):
                            is_local = True
                    if is_local:
                        left_off = float(offsets[max(0, k - 1)])
                        right_off = float(offsets[min(len(offsets) - 1, k + 1)])
                        bracket_set.add((left_off, right_off))

                for left_off, right_off in sorted(bracket_set):
                    golden_brackets.append((pair_idx, t_start, left_off, right_off))

            if next_children:
                subdiv_queue = next_children + subdiv_queue

            if len(golden_brackets) >= 128:
                _flush_golden_brackets(golden_brackets)

        _flush_flat_checks(flat_checks)
        _flush_golden_brackets(golden_brackets)

    _refine_tier(spacecraft_candidates)
    _refine_tier(debris_candidates)

    if refinement_failures > 0:
        warnings.append(f"{refinement_failures} candidate refinement(s) failed.")
    if unresolved_count > 0:
        warnings.append(f"{unresolved_count} candidate interval(s) could not be resolved.")
    if diag_extra is not None:
        diag_extra["refinement_evals_used"] = int(eval_counter[0])
        diag_extra["refinement_eval_budget"] = int(max_evals)
        diag_extra["refinement_budget_exhausted"] = bool(eval_counter[0] + 2 > max_evals)
        diag_extra["invalid_refinement_states"] = int(refinement_failures)
    return events, subdivided_count, unresolved_count, refinement_failures, unresolved_pair_indices, warnings


def _deduplicate_and_sort_events(
    events: List[ConjunctionEvent],
    pairs: Sequence[Tuple[int, int]],
    selected: Sequence[SatelliteRecord],
    evaluator: StateEvaluator,
    step_seconds: int = 60,
) -> List[ConjunctionEvent]:
    converged_dup_sec = max(4.0 * COLLISION_REFINE_TOLERANCE_SECONDS, 0.1)
    flat_merge_window_sec = max(1.0, float(step_seconds) * 1.5)
    idx_by_pair_ids = {
        (selected[ia].norad_cat_id, selected[ib].norad_cat_id): (ia, ib)
        for ia, ib in pairs
    }

    by_pair: Dict[Tuple[int, int], List[ConjunctionEvent]] = {}
    for ev in events:
        key = (ev.object_a.norad_cat_id, ev.object_b.norad_cat_id)
        by_pair.setdefault(key, []).append(ev)

    merged: List[ConjunctionEvent] = []
    for pair_key, pair_events in by_pair.items():
        pair_events.sort(key=lambda e: (e.tca_utc, e.minimum_separation_km))
        kept: List[ConjunctionEvent] = []
        last_flat_tca: Optional[datetime] = None
        ia, ib = idx_by_pair_ids.get(pair_key, (0, 0))

        for ev in pair_events:
            if kept:
                prev = kept[-1]
                dt_prev = abs((ev.tca_utc - prev.tca_utc).total_seconds())
                if dt_prev <= converged_dup_sec:
                    if ev.minimum_separation_km < prev.minimum_separation_km:
                        kept[-1] = ev
                    if ev.refinement_status == "flat_minimum":
                        last_flat_tca = ev.tca_utc
                    continue
                if (
                    ev.refinement_status == "flat_minimum"
                    and prev.refinement_status == "flat_minimum"
                    and abs(ev.minimum_separation_km - prev.minimum_separation_km) <= 1e-6
                    and last_flat_tca is not None
                    and abs((ev.tca_utc - last_flat_tca).total_seconds()) <= flat_merge_window_sec
                ):
                    last_flat_tca = ev.tca_utc
                    continue
                if dt_prev <= 1.0 and pair_key in idx_by_pair_ids:
                    mid_t = prev.tca_utc + timedelta(seconds=0.5 * dt_prev)
                    pa, _, pb, _, v_arr, _ = _evaluate_pair_at_offsets(ia, ib, mid_t, [0.0], evaluator)
                    if v_arr[0]:
                        mid_sep = float(np.linalg.norm(pb[0] - pa[0]))
                        if mid_sep <= max(prev.minimum_separation_km, ev.minimum_separation_km) + 1e-6:
                            if ev.minimum_separation_km < prev.minimum_separation_km:
                                kept[-1] = ev
                            continue

            kept.append(ev)
            last_flat_tca = ev.tca_utc if ev.refinement_status == "flat_minimum" else None
        merged.extend(kept)

    merged.sort(
        key=lambda e: (
            e.minimum_separation_km,
            e.tca_utc,
            e.object_a.norad_cat_id,
            e.object_b.norad_cat_id,
        )
    )
    return merged


def _runtime_config_signature() -> Tuple[Any, ...]:
    return (
        orbit_service.ORBIT_EPOCH_AGE_WARNING_DAYS,
        COLLISION_REFINE_TOLERANCE_SECONDS,
        COLLISION_MAX_CANDIDATE_INTERVALS,
        COLLISION_MAX_REFINEMENT_EVALS_PER_SCREENING,
        COLLISION_MAX_STORED_EVENTS,
        _get_broadphase_mode(),
    )


def _build_metadata_digest(
    origins_by_cat: Dict[SatelliteCategory, DataSourceStatus],
    snapshot_warnings: Sequence[str],
    data_status: DataSourceStatus,
    missing_required_cat: bool,
    selected: Sequence[SatelliteRecord],
) -> str:
    payload = (
        tuple(
            (c.value, origins_by_cat.get(c, DataSourceStatus.UNAVAILABLE).value)
            for c in SatelliteCategory
        ),
        tuple(snapshot_warnings),
        data_status.value,
        missing_required_cat,
        tuple((r.norad_cat_id, r.freshness.value) for r in selected),
    )
    return hashlib.sha256(repr(payload).encode("utf-8")).hexdigest()[:16]


def _conjunction_event_digest(event: ConjunctionEvent) -> str:
    payload = event.model_dump(mode="json")
    return hashlib.sha256(repr(payload).encode("utf-8")).hexdigest()


def _evict_unreferenced_evidence_for(needed_slots: int, needed_bytes: int) -> bool:
    max_entries = config.MANEUVER_MAX_EVIDENCE_ENTRIES
    max_bytes = int(config.MANEUVER_MAX_EVIDENCE_MEMORY_MB * 1024 * 1024)
    cur_bytes = sum(ev.estimated_bytes for ev in _trusted_evidence_store.values())
    if (len(_trusted_evidence_store) + needed_slots <= max_entries) and (cur_bytes + needed_bytes <= max_bytes):
        return True
    candidates = [eid for eid in _trusted_evidence_store if not _trusted_evidence_owners.get(eid)]
    for eid in candidates:
        if (len(_trusted_evidence_store) + needed_slots <= max_entries) and (cur_bytes + needed_bytes <= max_bytes):
            break
        removed = _trusted_evidence_store.pop(eid, None)
        _trusted_evidence_owners.pop(eid, None)
        if removed is not None:
            cur_bytes -= removed.estimated_bytes
            if _trusted_evidence_by_event.get((removed.dataset_id, removed.event_id)) == eid:
                _trusted_evidence_by_event.pop((removed.dataset_id, removed.event_id), None)
    return (len(_trusted_evidence_store) + needed_slots <= max_entries) and (cur_bytes + needed_bytes <= max_bytes)


def _register_trusted_screening_evidence(
    events: Sequence[ConjunctionEvent],
    selected: Sequence[SatelliteRecord],
    dataset_id: str,
    metadata_digest: str,
    completeness: ScreeningCompleteness,
    eval_ref_time: datetime,
    returned_events: Optional[Sequence[ConjunctionEvent]] = None,
) -> None:
    if not events:
        return
    by_norad = {r.norad_cat_id: r for r in selected}
    with _evidence_lock:
        max_entries = max(1, config.MANEUVER_MAX_EVIDENCE_ENTRIES)
        returned_list = list(returned_events) if returned_events is not None else []
        returned_ids = {ev.event_id for ev in returned_list}
        maneuverable_evs = [
            ev for ev in events
            if ev.event_id not in returned_ids
            and (ev.object_a.category != SatelliteCategory.DEBRIS or ev.object_b.category != SatelliteCategory.DEBRIS)
        ]
        passive_evs = [
            ev for ev in events
            if ev.event_id not in returned_ids
            and ev.object_a.category == SatelliteCategory.DEBRIS
            and ev.object_b.category == SatelliteCategory.DEBRIS
        ]
        prioritized = (returned_list + maneuverable_evs + passive_evs)[:max_entries]
        # Register lowest-priority first so maneuverable/closest events sit at the MRU end and never self-evict
        for ev in reversed(prioritized):
            rec_a = by_norad.get(ev.object_a.norad_cat_id)
            rec_b = by_norad.get(ev.object_b.norad_cat_id)
            if rec_a is None or rec_b is None:
                continue
            ev_digest = _conjunction_event_digest(ev)
            ev_id = hashlib.sha256(
                f"{dataset_id}|{metadata_digest}|{ev.event_id}|{ev_digest}".encode("utf-8")
            ).hexdigest()[:24]
            if ev_id in _trusted_evidence_store:
                _trusted_evidence_store.move_to_end(ev_id)
                _trusted_evidence_by_event[(dataset_id, ev.event_id)] = ev_id
                continue
            ev_json = ev.model_dump_json()
            rec_a_json = rec_a.model_dump_json()
            rec_b_json = rec_b.model_dump_json()
            est_bytes = 2048 + len(ev_json) + len(rec_a_json) + len(rec_b_json)
            if not _evict_unreferenced_evidence_for(1, est_bytes):
                continue
            _trusted_evidence_store[ev_id] = TrustedScreeningEvidence(
                evidence_id=ev_id,
                dataset_id=dataset_id,
                metadata_digest=metadata_digest,
                screening_completeness=completeness,
                evaluation_reference_time_utc=eval_ref_time,
                event_digest=ev_digest,
                event_id=ev.event_id,
                tca_utc=ev.tca_utc,
                minimum_separation_km=ev.minimum_separation_km,
                norad_a=ev.object_a.norad_cat_id,
                norad_b=ev.object_b.norad_cat_id,
                event_json=ev_json,
                object_a_json=rec_a_json,
                object_b_json=rec_b_json,
                estimated_bytes=est_bytes,
            )
            _trusted_evidence_owners.setdefault(ev_id, set())
            _trusted_evidence_by_event[(dataset_id, ev.event_id)] = ev_id


def acquire_trusted_conjunction_evidence(event: ConjunctionEvent) -> Tuple[TrustedScreeningEvidence, str]:
    ev_digest = _conjunction_event_digest(event)
    with _evidence_lock:
        eid = _trusted_evidence_by_event.get((event.dataset_id, event.event_id))
        if eid is None:
            max_entries = config.MANEUVER_MAX_EVIDENCE_ENTRIES
            max_bytes = int(config.MANEUVER_MAX_EVIDENCE_MEMORY_MB * 1024 * 1024)
            cur_bytes = sum(ev.estimated_bytes for ev in _trusted_evidence_store.values())
            all_pinned = all(bool(_trusted_evidence_owners.get(k)) for k in _trusted_evidence_store)
            if len(_trusted_evidence_store) > 0 and all_pinned and (
                len(_trusted_evidence_store) >= max_entries or cur_bytes >= max_bytes
            ):
                raise TrustedEvidenceCapacityError(
                    "Trusted screening evidence capacity exhausted while all retained entries remain referenced."
                )
            raise ValueError(
                f"Conjunction '{event.event_id}' for dataset '{event.dataset_id}' lacks trusted collision-engine screening evidence."
            )
        evidence = _trusted_evidence_store.get(eid)
        if evidence is None:
            raise ValueError(
                f"Trusted screening evidence for conjunction '{event.event_id}' is no longer available."
            )
        if evidence.event_digest != ev_digest:
            raise ValueError(
                f"Conjunction '{event.event_id}' content does not match trusted collision-engine screening evidence."
            )
        lease_id = uuid.uuid4().hex
        _trusted_evidence_owners.setdefault(eid, set()).add(lease_id)
        _lease_to_evidence[lease_id] = eid
        _trusted_evidence_store.move_to_end(eid)
        return evidence, lease_id


def acquire_trusted_evidence_lease_by_id(evidence_id: str) -> str:
    with _evidence_lock:
        evidence = _trusted_evidence_store.get(evidence_id)
        if evidence is None:
            raise ValueError(f"Trusted screening evidence '{evidence_id}' is unavailable.")
        lease_id = uuid.uuid4().hex
        _trusted_evidence_owners.setdefault(evidence_id, set()).add(lease_id)
        _lease_to_evidence[lease_id] = evidence_id
        _trusted_evidence_store.move_to_end(evidence_id)
        return lease_id


def verify_trusted_conjunction_evidence(
    evidence_id: str,
    expected_dataset_id: str,
    expected_metadata_digest: str,
    expected_event_id: str,
    expected_tca_utc: datetime,
    expected_sep_km: float,
    target_norad_id: int,
    secondary_norad_id: int,
) -> TrustedScreeningEvidence:
    with _evidence_lock:
        evidence = _trusted_evidence_store.get(evidence_id)
        if evidence is None:
            raise ValueError(f"Missing trusted screening evidence '{evidence_id}'.")
        if evidence.dataset_id != expected_dataset_id:
            raise ValueError("Trusted screening evidence dataset_id mismatch.")
        if evidence.metadata_digest != expected_metadata_digest:
            raise ValueError("Trusted screening evidence metadata_digest mismatch.")
        if evidence.event_id != expected_event_id:
            raise ValueError("Trusted screening evidence event_id mismatch.")
        if evidence.tca_utc != expected_tca_utc:
            raise ValueError("Trusted screening evidence TCA mismatch.")
        if abs(evidence.minimum_separation_km - expected_sep_km) > 1e-12:
            raise ValueError("Trusted screening evidence minimum_separation_km mismatch.")
        pair_ids = {evidence.norad_a, evidence.norad_b}
        if pair_ids != {target_norad_id, secondary_norad_id}:
            raise ValueError("Trusted screening evidence participating NORAD IDs mismatch.")
        return evidence


def release_trusted_evidence_lease(lease_id: Optional[str]) -> bool:
    if not lease_id:
        return False
    with _evidence_lock:
        eid = _lease_to_evidence.pop(lease_id, None)
        if eid is None:
            return False
        owners = _trusted_evidence_owners.get(eid)
        if owners is not None:
            owners.discard(lease_id)
            if not owners:
                max_entries = config.MANEUVER_MAX_EVIDENCE_ENTRIES
                max_bytes = int(config.MANEUVER_MAX_EVIDENCE_MEMORY_MB * 1024 * 1024)
                cur_bytes = sum(ev.estimated_bytes for ev in _trusted_evidence_store.values())
                if len(_trusted_evidence_store) > max_entries or cur_bytes > max_bytes:
                    removed = _trusted_evidence_store.pop(eid, None)
                    _trusted_evidence_owners.pop(eid, None)
                    if removed is not None and _trusted_evidence_by_event.get((removed.dataset_id, removed.event_id)) == eid:
                        _trusted_evidence_by_event.pop((removed.dataset_id, removed.event_id), None)
        return True


def get_trusted_evidence_stats() -> Dict[str, int]:
    with _evidence_lock:
        return {
            "total_entries": len(_trusted_evidence_store),
            "referenced_entries": sum(1 for owners in _trusted_evidence_owners.values() if len(owners) > 0),
            "active_leases": len(_lease_to_evidence),
            "total_bytes": sum(ev.estimated_bytes for ev in _trusted_evidence_store.values()),
        }


def register_catalog_snapshot(
    dataset_id: str,
    metadata_digest: str,
    records: Sequence[SatelliteRecord],
    data_status: DataSourceStatus,
    missing_required_cat: bool,
    offline_mode: bool,
    snapshot_warnings: Sequence[str],
) -> Tuple[str, str, str]:
    skey = (dataset_id, metadata_digest)
    with _evidence_lock:
        if skey in _catalog_snapshots:
            _catalog_snapshots.move_to_end(skey)
        else:
            rec_jsons = tuple(r.model_dump_json() for r in sorted(records, key=lambda x: (x.norad_cat_id, x.category.value)))
            est_bytes = 512 + sum(len(rj) for rj in rec_jsons)
            max_snaps = config.MANEUVER_MAX_CATALOG_SNAPSHOTS
            max_bytes = int(config.MANEUVER_MAX_CATALOG_SNAPSHOT_MEMORY_MB * 1024 * 1024)
            while (
                len(_catalog_snapshots) >= max_snaps
                or sum(s.estimated_bytes for s in _catalog_snapshots.values()) + est_bytes > max_bytes
            ):
                evicted = False
                for k in list(_catalog_snapshots.keys()):
                    if not _catalog_snapshot_owners.get(k):
                        _catalog_snapshots.pop(k, None)
                        _catalog_snapshot_owners.pop(k, None)
                        evicted = True
                        break
                if not evicted:
                    break
            if (
                len(_catalog_snapshots) >= max_snaps
                or sum(s.estimated_bytes for s in _catalog_snapshots.values()) + est_bytes > max_bytes
            ):
                raise TrustedEvidenceCapacityError("Catalog snapshot store capacity is exhausted by active owners.")
            _catalog_snapshots[skey] = ImmutableCatalogSnapshot(
                dataset_id=dataset_id,
                metadata_digest=metadata_digest,
                records_json=rec_jsons,
                data_status=data_status,
                missing_required_cat=missing_required_cat,
                offline_mode=offline_mode,
                snapshot_warnings=tuple(snapshot_warnings),
                estimated_bytes=est_bytes,
                created_at_utc=datetime.now(timezone.utc),
            )
            _catalog_snapshot_owners.setdefault(skey, set())
        lease_id = uuid.uuid4().hex
        _catalog_snapshot_owners[skey].add(lease_id)
        _lease_to_snapshot[lease_id] = skey
        return dataset_id, metadata_digest, lease_id


def acquire_catalog_snapshot_lease(dataset_id: str, metadata_digest: str) -> str:
    skey = (dataset_id, metadata_digest)
    with _evidence_lock:
        if skey not in _catalog_snapshots:
            raise ValueError("Bound catalog snapshot is no longer retained or does not exist.")
        _catalog_snapshots.move_to_end(skey)
        lease_id = uuid.uuid4().hex
        _catalog_snapshot_owners.setdefault(skey, set()).add(lease_id)
        _lease_to_snapshot[lease_id] = skey
        return lease_id


def release_catalog_snapshot_lease(lease_id: Optional[str]) -> bool:
    if not lease_id:
        return False
    with _evidence_lock:
        skey = _lease_to_snapshot.pop(lease_id, None)
        if skey is None:
            return False
        owners = _catalog_snapshot_owners.get(skey)
        if owners is not None:
            owners.discard(lease_id)
            if not owners:
                max_snaps = config.MANEUVER_MAX_CATALOG_SNAPSHOTS
                max_bytes = int(config.MANEUVER_MAX_CATALOG_SNAPSHOT_MEMORY_MB * 1024 * 1024)
                cur_bytes = sum(s.estimated_bytes for s in _catalog_snapshots.values())
                if len(_catalog_snapshots) > max_snaps or cur_bytes > max_bytes:
                    _catalog_snapshots.pop(skey, None)
                    _catalog_snapshot_owners.pop(skey, None)
        return True


def get_catalog_snapshot(dataset_id: str, metadata_digest: str) -> Optional[ImmutableCatalogSnapshot]:
    with _evidence_lock:
        snap = _catalog_snapshots.get((dataset_id, metadata_digest))
        if snap is not None:
            _catalog_snapshots.move_to_end((dataset_id, metadata_digest))
        return snap


def get_catalog_snapshot_stats() -> Dict[str, int]:
    with _evidence_lock:
        return {
            "total_snapshots": len(_catalog_snapshots),
            "referenced_snapshots": sum(1 for owners in _catalog_snapshot_owners.values() if len(owners) > 0),
            "active_snapshot_leases": len(_lease_to_snapshot),
            "total_bytes": sum(s.estimated_bytes for s in _catalog_snapshots.values()),
        }


def resolve_trusted_conjunction_by_id(
    event_id: str, dataset_id: Optional[str] = None
) -> Tuple[ConjunctionEvent, ScreeningCompleteness]:
    with _evidence_lock:
        if dataset_id is not None:
            eid = _trusted_evidence_by_event.get((dataset_id, event_id))
            if eid is not None:
                ev = _trusted_evidence_store.get(eid)
                if ev is not None:
                    return ev.materialize_event(), ev.screening_completeness
        for ev in reversed(list(_trusted_evidence_store.values())):
            if ev.event_id == event_id:
                return ev.materialize_event(), ev.screening_completeness
    raise SatelliteNotFoundError(
        f"Trusted conjunction event '{event_id}' was not found or has been evicted; run collision screening first."
    )


def _build_cache_key(
    dataset_id: str,
    mode: ScreeningMode,
    start_utc: datetime,
    horizon_hours: float,
    step_seconds: int,
    threshold_km: float,
    target_norad_id: Optional[int],
    category_filter: Optional[str],
    offline_mode: bool,
    ref_time_mode: str,
    metadata_digest: str = "",
) -> str:
    return (
        f"{ALGORITHM_VERSION}|{dataset_id}|{metadata_digest}|{mode.value}|{start_utc.isoformat()}|"
        f"{horizon_hours}|{step_seconds}|{threshold_km}|{target_norad_id}|"
        f"{category_filter}|{offline_mode}|{ref_time_mode}|{_runtime_config_signature()}"
    )


def _format_response_from_cached(
    summary: ScreeningSummary,
    all_events: List[ConjunctionEvent],
    limit: int,
    eval_ref_time: datetime,
    served_from_cache: bool,
) -> CollisionScreenResponse:
    sliced = all_events[:limit]
    updated_events: List[ConjunctionEvent] = []
    for ev in sliced:
        t_until = (ev.tca_utc - eval_ref_time).total_seconds()
        updated_events.append(
            ev.model_copy(
                update={
                    "time_until_tca_seconds": t_until,
                    "has_passed": t_until < 0.0,
                }
            )
        )
    updated_summary = summary.model_copy(
        update={
            "evaluation_reference_time_utc": eval_ref_time,
            "result_limit": limit,
            "returned_events": len(updated_events),
            "is_truncated": summary.total_events_detected > len(updated_events),
            "served_from_cache": served_from_cache,
        }
    )
    if served_from_cache:
        _record_diagnostics(
            ScreeningDiagnostics(
                algorithm_mode=_get_broadphase_mode(),
                requested_algorithm=_get_broadphase_mode(),
                actual_algorithm_used="cache_hit",
                cache_hit=True,
                interrupted=False,
                failed=False,
                fallback_reason="served_from_result_cache",
                valid_objects=summary.selected_objects - summary.failed_objects,
                unique_pairs=summary.eligible_pairs,
                intervals_processed=0,
                spatial_candidate_pairs=0,
                spatial_candidate_pair_intervals=0,
                swept_rejected_candidates=0,
                refinement_candidates=summary.candidate_intervals,
                distinct_events=summary.total_events_detected,
                invalid_states=summary.failed_propagation_samples,
                peak_candidate_batch=0,
                propagation_ms=0.0,
                radial_shell_ms=0.0,
                spatial_index_ms=0.0,
                spatial_query_ms=0.0,
                swept_interval_ms=0.0,
                refinement_ms=0.0,
                dedup_ms=0.0,
                total_ms=0.0,
            )
        )
    return CollisionScreenResponse(summary=updated_summary, events=updated_events)


def _run_screening_core(
    mode: ScreeningMode,
    start_utc: datetime,
    eval_ref_time: datetime,
    ref_time_mode: str,
    horizon_hours: float,
    step_seconds: int,
    threshold_km: float,
    target_norad_id: Optional[int],
    category_filter: Optional[str],
    selected: Sequence[SatelliteRecord],
    pairs: Sequence[Tuple[int, int]],
    available_count: int,
    filtered_out: int,
    snapshot_warnings: Sequence[str],
    origins_by_cat: Dict[SatelliteCategory, DataSourceStatus],
    data_status: DataSourceStatus,
    missing_required_cat: bool,
    offline_mode: bool,
    dataset_id: str,
    evaluator: Optional[StateEvaluator] = None,
    cancel_event: Optional[threading.Event] = None,
    timeout_seconds: Optional[float] = None,
    progress_callback: Optional[Callable[[str, Optional[int], Optional[int]], None]] = None,
    diag_out: Optional[Dict[str, Any]] = None,
) -> Tuple[ScreeningSummary, List[ConjunctionEvent], bool]:
    t0_wall = time.perf_counter()
    eff_timeout = COLLISION_SCREENING_TIMEOUT_SECONDS if timeout_seconds is None else float(timeout_seconds)
    deadline = t0_wall + eff_timeout

    def _emit_prog(stage: str, done: Optional[int] = None, total: Optional[int] = None) -> None:
        if progress_callback is not None:
            try:
                progress_callback(stage, done, total)
            except Exception:
                pass

    _emit_prog("preparing_dataset", None, None)
    coarse_times = orbit_service.generate_trajectory_timestamps(
        start_time=start_utc,
        duration_hours=horizon_hours,
        step_seconds=step_seconds,
        max_duration_hours=max(float(COLLISION_MAX_HORIZON_HOURS), float(COLLISION_BG_MAX_HORIZON_HOURS)),
        max_samples=max(ORBIT_MAX_SAMPLES_PER_OBJECT, 20165),
    )
    num_objects = len(selected)
    num_pairs = len(pairs)
    num_times = len(coarse_times)
    window_t, pair_batch = _compute_window_and_memory_budget(num_objects, num_pairs, num_times, sum(r.imported for r in selected))

    candidates: List[Tuple[int, int, int, bool]] = []
    pairs_with_invalid = np.zeros(num_pairs, dtype=bool)
    pairs_ever_valid = np.zeros(num_pairs, dtype=bool)
    pairs_with_evaluated_intervals = np.zeros(num_pairs, dtype=bool)
    fully_evaluated_pairs = np.ones(num_pairs, dtype=bool)
    evaluated_intervals_ref = [0]
    broad_budget_hit = False
    prop_warnings: List[str] = []
    failed_obj_indices = set(range(num_objects))
    total_failed_samples = 0
    affected_obj_ids_seen: set = set()
    affected_objects_map: Dict[int, Dict[str, Any]] = {}
    first_invalid_ts: Optional[datetime] = None
    last_invalid_ts: Optional[datetime] = None
    diag_acc: Dict[str, Any] = {
        "actual_algorithm": "",
        "fallback_reason": None,
        "propagation_ms": 0.0,
        "radial_shell_ms": 0.0,
        "spatial_index_ms": 0.0,
        "spatial_query_ms": 0.0,
        "swept_interval_ms": 0.0,
        "spatial_candidate_pairs": 0.0,
        "spatial_cands": 0.0,
        "swept_rejected": 0.0,
        "peak_batch": 0.0,
    }

    pair_arr = np.asarray(pairs, dtype=np.int32)
    w_start = 0
    w_step = max(1, window_t - 1)
    total_intervals_est = max(1, num_times - 1)
    while w_start < num_times:
        if cancel_event is not None and cancel_event.is_set():
            broad_budget_hit = True
            break
        w_end = min(w_start + window_t, num_times)
        _emit_prog("propagating", w_start, total_intervals_est)
        window_times = coarse_times[w_start:w_end]
        t_prop0 = time.perf_counter()
        pos_w, vel_w, valid_w, w_warns = _propagate_window(
            selected, window_times, evaluator=evaluator
        )
        diag_acc["propagation_ms"] += (time.perf_counter() - t_prop0) * 1000.0
        for w in w_warns:
            if w not in prop_warnings and len(prop_warnings) < 25:
                prop_warnings.append(w)

        valid_any_w = valid_w.any(axis=1)
        for oi in np.where(valid_any_w)[0]:
            failed_obj_indices.discard(int(oi))

        if w_start == 0:
            total_failed_samples += int((~valid_w).sum())
            invalid_slice = ~valid_w
            slice_offset = 0
        else:
            total_failed_samples += int((~valid_w[:, 1:]).sum())
            invalid_slice = ~valid_w[:, 1:]
            slice_offset = 1

        if invalid_slice.any():
            bad_rows, bad_cols = np.where(invalid_slice)
            for r_idx, c_idx in zip(bad_rows, bad_cols):
                oi = int(r_idx)
                ts_val = window_times[int(c_idx) + slice_offset]
                if first_invalid_ts is None or ts_val < first_invalid_ts:
                    first_invalid_ts = ts_val
                if last_invalid_ts is None or ts_val > last_invalid_ts:
                    last_invalid_ts = ts_val
                affected_obj_ids_seen.add(oi)
                if oi in affected_objects_map:
                    rec_info = affected_objects_map[oi]
                    rec_info["invalid_samples"] += 1
                    if ts_val.isoformat() < rec_info["first_invalid_utc"]:
                        rec_info["first_invalid_utc"] = ts_val.isoformat()
                    if ts_val.isoformat() > rec_info["last_invalid_utc"]:
                        rec_info["last_invalid_utc"] = ts_val.isoformat()
                elif len(affected_objects_map) < 20:
                    sat_rec = selected[oi]
                    ts_iso = ts_val.isoformat()
                    affected_objects_map[oi] = {
                        "norad_cat_id": int(sat_rec.norad_cat_id),
                        "object_name": sat_rec.object_name,
                        "category": sat_rec.category.value,
                        "source_category": sat_rec.source_category,
                        "epoch": sat_rec.epoch,
                        "invalid_samples": 1,
                        "first_invalid_utc": ts_iso,
                        "last_invalid_utc": ts_iso,
                    }

        dt_w = np.array(
            [(window_times[k + 1] - window_times[k]).total_seconds() for k in range(len(window_times) - 1)],
            dtype=np.float64,
        )
        win_fully_evaluated = np.zeros(num_pairs, dtype=bool)
        hit = _broad_phase_screen_window(
            pairs,
            pos_w,
            vel_w,
            valid_w,
            dt_w,
            w_start,
            threshold_km,
            pair_batch,
            candidates,
            pairs_with_invalid,
            pairs_ever_valid,
            pairs_with_evaluated_intervals,
            evaluated_intervals_ref,
            win_fully_evaluated,
            cancel_event=cancel_event,
            diag_acc=diag_acc,
            pair_arr=pair_arr,
        )
        fully_evaluated_pairs &= win_fully_evaluated
        _emit_prog("broad_phase", min(total_intervals_est, w_end - 1), total_intervals_est)
        if hit:
            broad_budget_hit = True
            break
        if w_end == num_times:
            break
        w_start += w_step

    active_eval = evaluator if evaluator is not None else _make_sgp4_pair_evaluator(selected)
    refine_diag_extra: Dict[str, Any] = {}
    _emit_prog("refining", 0, max(1, len(candidates)))
    t_ref0 = time.perf_counter()
    (
        raw_events,
        subdivided_count,
        unresolved_count,
        refinement_failures,
        unresolved_pairs,
        refine_warnings,
    ) = _refine_candidate_intervals(
        candidates,
        pairs,
        selected,
        coarse_times,
        active_eval,
        threshold_km,
        dataset_id,
        eval_ref_time,
        origins_by_cat,
        deadline,
        cancel_event=cancel_event,
        use_sgp4_batch=(evaluator is None),
        diag_extra=refine_diag_extra,
        progress_callback=progress_callback,
    )
    refinement_ms = (time.perf_counter() - t_ref0) * 1000.0

    _emit_prog("deduplicating", None, None)
    t_ded0 = time.perf_counter()
    deduped_events = _deduplicate_and_sort_events(
        raw_events, pairs, selected, active_eval, step_seconds=step_seconds
    )
    dedup_ms = (time.perf_counter() - t_ded0) * 1000.0
    total_events_detected = len(deduped_events)
    count_incomplete = broad_budget_hit or unresolved_count > 0 or refinement_failures > 0
    stored_capped = total_events_detected > COLLISION_MAX_STORED_EVENTS
    if stored_capped:
        retained_events = deduped_events[:COLLISION_MAX_STORED_EVENTS]
        count_incomplete = True
    else:
        retained_events = deduped_events

    total_pair_intervals = num_pairs * max(0, num_times - 1)
    unexamined_intervals = max(0, total_pair_intervals - evaluated_intervals_ref[0])

    unresolved_mask = np.zeros(num_pairs, dtype=bool)
    if unresolved_pairs:
        unresolved_mask[list(unresolved_pairs)] = True

    not_fully_eval = ~fully_evaluated_pairs
    partial_mask = (not_fully_eval & (pairs_with_evaluated_intervals | pairs_with_invalid)) | (
        fully_evaluated_pairs & pairs_ever_valid & (pairs_with_invalid | unresolved_mask)
    )
    unprocessed_mask = not_fully_eval & (~(pairs_with_evaluated_intervals | pairs_with_invalid))
    skipped_mask = fully_evaluated_pairs & (~pairs_ever_valid)
    fully_screened_mask = fully_evaluated_pairs & pairs_ever_valid & (~(pairs_with_invalid | unresolved_mask))

    partial_pairs = int(np.sum(partial_mask))
    unprocessed_pairs = int(np.sum(unprocessed_mask))
    skipped_pairs = int(np.sum(skipped_mask))
    fully_screened_pairs = int(np.sum(fully_screened_mask))

    completeness_reasons_list: List[str] = []
    if broad_budget_hit:
        completeness_reasons_list.append("broad_phase_budget_or_cancelled")
    if unresolved_count > 0:
        completeness_reasons_list.append("unresolved_intervals")
    if refinement_failures > 0:
        completeness_reasons_list.append("refinement_failures")
    if unexamined_intervals > 0:
        completeness_reasons_list.append("unexamined_intervals")
    if unprocessed_pairs > 0:
        completeness_reasons_list.append("unprocessed_pairs")
    if partial_pairs > 0:
        completeness_reasons_list.append("partial_pairs")
    if skipped_pairs > 0:
        completeness_reasons_list.append("skipped_pairs")
    if missing_required_cat:
        completeness_reasons_list.append("missing_required_category")
    if stored_capped:
        completeness_reasons_list.append("stored_events_capped")

    exhausted_budgets_list: List[str] = []
    if len(candidates) >= COLLISION_MAX_CANDIDATE_INTERVALS:
        exhausted_budgets_list.append("candidate_intervals")
    if refine_diag_extra.get("refinement_budget_exhausted"):
        exhausted_budgets_list.append("refinement_evals")
    if stored_capped:
        exhausted_budgets_list.append("stored_events")
    if time.monotonic() > deadline:
        exhausted_budgets_list.append("screening_timeout")

    req_alg = _get_broadphase_mode()
    act_alg = str(diag_acc.get("actual_algorithm") or "none")
    diag_obj = ScreeningDiagnostics(
            algorithm_mode=act_alg,
            requested_algorithm=req_alg,
            actual_algorithm_used=act_alg,
            cache_hit=False,
            interrupted=broad_budget_hit or (cancel_event is not None and cancel_event.is_set()),
            failed=False,
            fallback_reason=diag_acc.get("fallback_reason"),
            valid_objects=num_objects - len(failed_obj_indices),
            unique_pairs=num_pairs,
            intervals_processed=max(0, num_times - 1),
            spatial_candidate_pairs=int(diag_acc["spatial_candidate_pairs"]),
            spatial_candidate_pair_intervals=int(diag_acc["spatial_cands"]),
            swept_rejected_candidates=int(diag_acc["swept_rejected"]),
            refinement_candidates=len(candidates),
            distinct_events=total_events_detected,
            invalid_states=total_failed_samples,
            peak_candidate_batch=int(diag_acc["peak_batch"]),
            propagation_ms=round(float(diag_acc["propagation_ms"]), 3),
            radial_shell_ms=round(float(diag_acc["radial_shell_ms"]), 3),
            spatial_index_ms=round(float(diag_acc["spatial_index_ms"]), 3),
            spatial_query_ms=round(float(diag_acc["spatial_query_ms"]), 3),
            swept_interval_ms=round(float(diag_acc["swept_interval_ms"]), 3),
            refinement_ms=round(refinement_ms, 3),
            dedup_ms=round(dedup_ms, 3),
            total_ms=round((time.perf_counter() - t0_wall) * 1000.0, 3),
            invalid_coarse_states=total_failed_samples,
            invalid_refinement_states=int(refine_diag_extra.get("invalid_refinement_states", refinement_failures)),
            unique_affected_objects=len(affected_obj_ids_seen),
            affected_objects_summary=tuple(affected_objects_map.values()),
            first_invalid_timestamp_utc=first_invalid_ts.isoformat() if first_invalid_ts is not None else None,
            last_invalid_timestamp_utc=last_invalid_ts.isoformat() if last_invalid_ts is not None else None,
            refinement_evals_used=refine_diag_extra.get("refinement_evals_used"),
            refinement_eval_budget=refine_diag_extra.get("refinement_eval_budget"),
            candidate_budget_limit=COLLISION_MAX_CANDIDATE_INTERVALS,
            stored_event_limit=COLLISION_MAX_STORED_EVENTS,
            completeness_reasons=tuple(completeness_reasons_list),
            exhausted_budgets=tuple(exhausted_budgets_list),
    )
    _record_diagnostics(diag_obj)
    if diag_out is not None:
        diag_out.update(asdict(diag_obj))
    _emit_prog("preparing_results", None, None)

    if fully_screened_pairs == 0 and partial_pairs == 0 and num_pairs > 0:
        completeness = ScreeningCompleteness.FAILED
    elif (
        broad_budget_hit
        or unresolved_count > 0
        or unexamined_intervals > 0
        or unprocessed_pairs > 0
        or partial_pairs > 0
        or skipped_pairs > 0
        or missing_required_cat
    ):
        completeness = ScreeningCompleteness.PARTIAL
    else:
        completeness = ScreeningCompleteness.COMPLETE

    all_warnings = list(snapshot_warnings)
    for w in prop_warnings + refine_warnings:
        if w not in all_warnings:
            all_warnings.append(w)
    if broad_budget_hit:
        all_warnings.append(
            f"Candidate interval budget ({COLLISION_MAX_CANDIDATE_INTERVALS}) or execution limit reached; screening is partial."
        )
    if missing_required_cat:
        all_warnings.append(
            "One or more required satellite categories are unavailable; screening is partial."
        )
    if data_status in {DataSourceStatus.STALE, DataSourceStatus.PERSISTED, DataSourceStatus.DEMONSTRATION}:
        all_warnings.append(
            f"Screening used {data_status.value} orbital elements; predictions are preliminary estimates."
        )

    freshness_vals = {r.freshness for r in selected}
    overall_freshness = (
        DataFreshness.STALE
        if DataFreshness.STALE in freshness_vals
        else (DataFreshness.FRESH if DataFreshness.FRESH in freshness_vals else DataFreshness.UNKNOWN)
    )

    elapsed_ms = (time.perf_counter() - t0_wall) * 1000.0
    screening_id = hashlib.sha256(
        f"{dataset_id}:{mode.value}:{start_utc.isoformat()}:{elapsed_ms}".encode("utf-8")
    ).hexdigest()[:12]

    summary = ScreeningSummary(
        screening_id=screening_id,
        dataset_id=dataset_id,
        screening_mode=mode,
        start_time_utc=coarse_times[0],
        end_time_utc=coarse_times[-1],
        generated_at_utc=datetime.now(timezone.utc),
        evaluation_reference_time_utc=eval_ref_time,
        horizon_hours=horizon_hours,
        coarse_step_seconds=step_seconds,
        threshold_km=threshold_km,
        target_norad_id=target_norad_id,
        category_filter=category_filter,
        result_limit=len(retained_events),
        available_objects=available_count,
        selected_objects=num_objects,
        filtered_out_objects=filtered_out,
        eligible_pairs=num_pairs,
        fully_screened_pairs=fully_screened_pairs,
        partially_screened_pairs=partial_pairs,
        unprocessed_pairs=unprocessed_pairs,
        skipped_pairs=skipped_pairs,
        failed_objects=len(failed_obj_indices),
        failed_propagation_samples=total_failed_samples,
        candidate_intervals=len(candidates),
        subdivided_intervals=subdivided_count,
        unresolved_intervals=unresolved_count,
        unexamined_intervals=unexamined_intervals,
        refinement_failures=refinement_failures,
        total_events_detected=total_events_detected,
        retained_events=len(retained_events),
        returned_events=len(retained_events),
        is_truncated=False,
        is_count_incomplete=count_incomplete,
        served_from_cache=False,
        computation_time_ms=round(elapsed_ms, 2),
        data_source_status=data_status.value,
        freshness=overall_freshness,
        offline_mode=offline_mode,
        reference_time_mode=ref_time_mode,
        completeness=completeness,
        warnings=all_warnings,
    )
    return summary, retained_events, (completeness == ScreeningCompleteness.COMPLETE)


def screen_collisions(
    mode: ScreeningMode = ScreeningMode.SATELLITES_VS_DEBRIS,
    start_time: Optional[datetime] = None,
    horizon_hours: float = COLLISION_DEFAULT_HORIZON_HOURS,
    step_seconds: int = COLLISION_DEFAULT_STEP_SECONDS,
    threshold_km: float = COLLISION_DEFAULT_THRESHOLD_KM,
    target_norad_id: Optional[int] = None,
    category_filter: Optional[str] = None,
    limit: int = COLLISION_DEFAULT_LIMIT,
    evaluator: Optional[StateEvaluator] = None,
    max_horizon_hours: Optional[float] = None,
) -> CollisionScreenResponse:
    global _latest_completed_summary, _latest_completed_dataset_id, _latest_completed_scope

    norm_cat = _validate_screening_params(
        mode,
        horizon_hours,
        step_seconds,
        threshold_km,
        limit,
        target_norad_id,
        category_filter,
        max_horizon_hours=max_horizon_hours,
    )
    start_utc, eval_ref_time, ref_time_mode, _ = _resolve_reference_and_start_time(start_time)

    cfg_sig = _runtime_config_signature()
    fast_key: Optional[Tuple[Any, ...]] = None
    if evaluator is None:
        if _shutdown_flag.is_set():
            raise ScreeningOverloadError("Collision screening is shutting down.")
        ds_token = satellite_service.get_dataset_cache_token()
        if ds_token is not None:
            fast_key = (
                ALGORITHM_VERSION,
                ds_token,
                cfg_sig,
                mode.value,
                start_utc,
                horizon_hours,
                step_seconds,
                threshold_km,
                target_norad_id,
                norm_cat,
                ref_time_mode,
            )
            cached_hit: Optional[Tuple[ScreeningSummary, List[ConjunctionEvent], Optional[Tuple[Tuple[SatelliteRecord, ...], str, str]]]] = None
            with _cache_lock:
                if _shutdown_flag.is_set():
                    raise ScreeningOverloadError("Collision screening is shutting down.")
                mapped_key = _fast_cache_key_map.get(fast_key)
                if mapped_key is not None:
                    cached = _result_cache.get(mapped_key)
                    if cached is not None:
                        cached_at, cached_summary, cached_events, is_complete = cached
                        if is_complete and (time.monotonic() - cached_at) <= COLLISION_RESULT_CACHE_TTL_SECONDS:
                            _fast_cache_key_map.move_to_end(fast_key)
                            _result_cache.move_to_end(mapped_key)
                            cached_hit = (cached_summary, cached_events, _result_cache_evidence_meta.get(mapped_key))
                        else:
                            _fast_cache_key_map.pop(fast_key, None)
                    else:
                        _fast_cache_key_map.pop(fast_key, None)
            if cached_hit is not None:
                c_sum, c_evs, c_meta = cached_hit
                if c_meta is not None:
                    _register_trusted_screening_evidence(
                        c_evs[:limit], c_meta[0], c_meta[1], c_meta[2], c_sum.completeness, eval_ref_time
                    )
                return _format_response_from_cached(
                    c_sum, c_evs, limit, eval_ref_time, served_from_cache=True
                )

    if (
        evaluator is None
        and type(satellite_service.capture_dataset_snapshot) is type(satellite_service.capture_dataset_snapshot_with_token)
    ):
        records_by_cat, warnings_by_cat, origins_by_cat, offline_mode, snap_token = (
            satellite_service.capture_dataset_snapshot_with_token()
        )
        fast_key = (
            (
                ALGORITHM_VERSION,
                snap_token,
                cfg_sig,
                mode.value,
                start_utc,
                horizon_hours,
                step_seconds,
                threshold_km,
                target_norad_id,
                norm_cat,
                ref_time_mode,
            )
            if snap_token is not None
            else None
        )
    else:
        records_by_cat, warnings_by_cat, origins_by_cat, offline_mode = satellite_service.capture_dataset_snapshot()
        fast_key = None
    selected, pairs, available_count, filtered_out, snapshot_warnings, data_status, missing_required_cat = _select_objects_and_pairs(
        mode, records_by_cat, warnings_by_cat, origins_by_cat, target_norad_id, norm_cat
    )
    dataset_id = _compute_dataset_id(selected)
    metadata_digest = _build_metadata_digest(
        origins_by_cat, snapshot_warnings, data_status, missing_required_cat, selected
    )

    coarse_times = orbit_service.generate_trajectory_timestamps(
        start_time=start_utc,
        duration_hours=horizon_hours,
        step_seconds=step_seconds,
        max_duration_hours=max_horizon_hours,
        max_samples=max(ORBIT_MAX_SAMPLES_PER_OBJECT, 20165) if max_horizon_hours else None,
    )
    _compute_window_and_memory_budget(len(selected), len(pairs), len(coarse_times), sum(r.imported for r in selected))

    cache_key = _build_cache_key(
        dataset_id,
        mode,
        start_utc,
        horizon_hours,
        step_seconds,
        threshold_km,
        target_norad_id,
        norm_cat,
        offline_mode,
        ref_time_mode,
        metadata_digest=metadata_digest,
    )

    if evaluator is not None:
        if _shutdown_flag.is_set():
            raise ScreeningOverloadError("Collision screening is shutting down.")
        if not _capacity_semaphore.acquire(timeout=COLLISION_QUEUE_TIMEOUT_SECONDS):
            raise ScreeningOverloadError(
                "Collision screening capacity is temporarily exhausted; please retry shortly."
            )
        try:
            summary, events, is_complete = _run_screening_core(
                mode,
                start_utc,
                eval_ref_time,
                ref_time_mode,
                horizon_hours,
                step_seconds,
                threshold_km,
                target_norad_id,
                norm_cat,
                selected,
                pairs,
                available_count,
                filtered_out,
                snapshot_warnings,
                origins_by_cat,
                data_status,
                missing_required_cat,
                offline_mode,
                dataset_id,
                evaluator=evaluator,
                cancel_event=_shutdown_flag,
            )
            _register_trusted_screening_evidence(
                events,
                selected,
                dataset_id,
                metadata_digest,
                summary.completeness,
                eval_ref_time,
            )
            if is_complete:
                with _cache_lock:
                    _latest_completed_summary = summary
                    _latest_completed_dataset_id = dataset_id
                    _latest_completed_scope = (mode, target_norad_id, norm_cat)
            return _format_response_from_cached(summary, events, limit, eval_ref_time, served_from_cache=False)
        finally:
            _capacity_semaphore.release()

    if _shutdown_flag.is_set():
        raise ScreeningOverloadError("Collision screening is shutting down.")

    owned_slot: Optional[_InflightSlot] = None
    existing_slot: Optional[_InflightSlot] = None
    start_gen = 0

    cached_main_hit: Optional[Tuple[ScreeningSummary, List[ConjunctionEvent], Optional[Tuple[Tuple[SatelliteRecord, ...], str, str]]]] = None
    with _cache_lock:
        if _shutdown_flag.is_set():
            raise ScreeningOverloadError("Collision screening is shutting down.")
        now_mono = time.monotonic()
        cached = _result_cache.get(cache_key)
        if cached is not None:
            cached_at, cached_summary, cached_events, is_complete = cached
            if is_complete and (now_mono - cached_at) <= COLLISION_RESULT_CACHE_TTL_SECONDS:
                _result_cache.move_to_end(cache_key)
                cached_main_hit = (cached_summary, cached_events, _result_cache_evidence_meta.get(cache_key))
            else:
                _result_cache.pop(cache_key, None)
                _result_cache_evidence_meta.pop(cache_key, None)

        if cached_main_hit is None:
            existing_slot = _inflight_futures.get(cache_key)
            if existing_slot is None:
                owned_slot = _InflightSlot()
                _inflight_futures[cache_key] = owned_slot
                start_gen = _cache_generation

    if cached_main_hit is not None:
        c_sum, c_evs, c_meta = cached_main_hit
        if c_meta is not None:
            _register_trusted_screening_evidence(
                c_evs[:limit], c_meta[0], c_meta[1], c_meta[2], c_sum.completeness, eval_ref_time
            )
        return _format_response_from_cached(
            c_sum, c_evs, limit, eval_ref_time, served_from_cache=True
        )

    if existing_slot is not None:
        if not existing_slot.done.wait(timeout=COLLISION_SCREENING_TIMEOUT_SECONDS + 5.0):
            raise ScreeningOverloadError(
                "Equivalent collision screening is still running; please retry shortly."
            )
        if existing_slot.error is not None:
            raise existing_slot.error
        assert existing_slot.result is not None
        summary, events, _ = existing_slot.result
        return _format_response_from_cached(summary, events, limit, eval_ref_time, served_from_cache=True)

    assert owned_slot is not None
    acquired = False
    exec_acquired = False
    sem = _capacity_semaphore
    run_cancel_event = threading.Event()
    try:
        if _shutdown_flag.is_set():
            raise ScreeningOverloadError("Collision screening is shutting down.")
        acquired = sem.acquire(timeout=COLLISION_QUEUE_TIMEOUT_SECONDS)
        if not acquired:
            raise ScreeningOverloadError(
                "Collision screening capacity is temporarily exhausted; please retry shortly."
            )
        exec_acquired = acquire_execution_slot(blocking=True, timeout=COLLISION_QUEUE_TIMEOUT_SECONDS)
        if not exec_acquired:
            raise ScreeningOverloadError(
                "Collision screening execution slot is busy; please retry shortly."
            )
        if _shutdown_flag.is_set():
            raise ScreeningOverloadError("Collision screening is shutting down.")

        executor = _get_active_executor()
        if _shutdown_flag.is_set():
            raise ScreeningOverloadError("Collision screening is shutting down.")

        composite_cancel = _CompositeCancelEvent(run_cancel_event, _shutdown_flag)

        def _worker_task() -> None:
            global _latest_completed_summary, _latest_completed_dataset_id, _latest_completed_scope
            try:
                res = _run_screening_core(
                    mode,
                    start_utc,
                    eval_ref_time,
                    ref_time_mode,
                    horizon_hours,
                    step_seconds,
                    threshold_km,
                    target_norad_id,
                    norm_cat,
                    selected,
                    pairs,
                    available_count,
                    filtered_out,
                    snapshot_warnings,
                    origins_by_cat,
                    data_status,
                    missing_required_cat,
                    offline_mode,
                    dataset_id,
                    evaluator=None,
                    cancel_event=composite_cancel,  # type: ignore[arg-type]
                )
                summary, events, is_complete = res
                if not composite_cancel.is_set():
                    _register_trusted_screening_evidence(
                        events,
                        selected,
                        dataset_id,
                        metadata_digest,
                        summary.completeness,
                        eval_ref_time,
                        returned_events=events[:limit],
                    )
                    if is_complete:
                        with _cache_lock:
                            if _cache_generation == start_gen:
                                _result_cache[cache_key] = (time.monotonic(), summary, events, True)
                                _result_cache_evidence_meta[cache_key] = (tuple(selected), dataset_id, metadata_digest)
                                _result_cache.move_to_end(cache_key)
                                while len(_result_cache) > COLLISION_RESULT_CACHE_MAX_SIZE:
                                    evicted_k, _ = _result_cache.popitem(last=False)
                                    _result_cache_evidence_meta.pop(evicted_k, None)
                                if fast_key is not None:
                                    _fast_cache_key_map[fast_key] = cache_key
                                    _fast_cache_key_map.move_to_end(fast_key)
                                    while len(_fast_cache_key_map) > COLLISION_RESULT_CACHE_MAX_SIZE * 4:
                                        _fast_cache_key_map.popitem(last=False)
                                _latest_completed_summary = summary
                                _latest_completed_dataset_id = dataset_id
                                _latest_completed_scope = (mode, target_norad_id, norm_cat)
                owned_slot.result = res
            except BaseException as exc:
                owned_slot.error = exc
            finally:
                with _cache_lock:
                    if _inflight_futures.get(cache_key) is owned_slot:
                        _inflight_futures.pop(cache_key, None)
                owned_slot.done.set()
                release_execution_slot()
                sem.release()

        executor.submit(_worker_task)
    except BaseException as exc:
        if exec_acquired:
            release_execution_slot()
        if acquired:
            sem.release()
        with _cache_lock:
            if _inflight_futures.get(cache_key) is owned_slot:
                _inflight_futures.pop(cache_key, None)
        owned_slot.error = exc
        owned_slot.done.set()
        raise

    if not owned_slot.done.wait(timeout=COLLISION_SCREENING_TIMEOUT_SECONDS + 5.0):
        run_cancel_event.set()
        raise ScreeningOverloadError(
            "Collision screening exceeded execution time budget; reduce horizon_hours or use a narrower mode."
        )
    if owned_slot.error is not None:
        raise owned_slot.error
    assert owned_slot.result is not None
    summary, events, _ = owned_slot.result
    return _format_response_from_cached(summary, events, limit, eval_ref_time, served_from_cache=False)


def get_latest_summary() -> LatestCollisionSummaryResponse:
    with _cache_lock:
        summary = _latest_completed_summary
        saved_dataset_id = _latest_completed_dataset_id
        saved_scope = _latest_completed_scope

    if summary is None or saved_scope is None:
        return LatestCollisionSummaryResponse(
            has_completed_screening=False,
            is_based_on_older_dataset=False,
            message="No completed collision screening has been run yet.",
            summary=None,
        )

    mode, target_norad_id, norm_cat = saved_scope
    records_by_cat: Dict[SatelliteCategory, List[SatelliteRecord]] = {}
    origins_by_cat: Dict[SatelliteCategory, DataSourceStatus] = {}
    warnings_by_cat: Dict[SatelliteCategory, List[str]] = {}
    for cat in (SatelliteCategory.ISS, SatelliteCategory.STARLINK, SatelliteCategory.DEBRIS):
        entry = satellite_service._cache[cat]
        with entry.lock:
            records_by_cat[cat] = list(entry.records)
            origins_by_cat[cat] = entry.data_origin
            warnings_by_cat[cat] = []

    from app.services import import_service
    records_by_cat, _ = satellite_service.select_deterministic_catalog(records_by_cat)
    import_service.overlay(records_by_cat, import_service.records())
    is_older = False
    try:
        selected, _, _, _, _, _, _ = _select_objects_and_pairs(
            mode, records_by_cat, warnings_by_cat, origins_by_cat, target_norad_id, norm_cat
        )
        current_dataset_id = _compute_dataset_id(selected)
        is_older = saved_dataset_id is not None and current_dataset_id != saved_dataset_id
    except (ProviderUnavailableError, SatelliteNotFoundError, InvalidParametersError):
        is_older = True

    return LatestCollisionSummaryResponse(
        has_completed_screening=True,
        is_based_on_older_dataset=is_older,
        message="Latest completed collision screening summary.",
        summary=summary,
    )
