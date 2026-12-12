import logging
import secrets
import threading
import time
from collections import OrderedDict, deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Deque, Dict, List, Optional, Tuple

from app.config import (
    COLLISION_BG_IDEMPOTENCY_MAX_ENTRIES,
    COLLISION_BG_JOB_TTL_SECONDS,
    COLLISION_BG_JOB_TIMEOUT_SECONDS,
    COLLISION_BG_MAX_CONCURRENT_JOBS,
    COLLISION_BG_MAX_HORIZON_HOURS,
    COLLISION_BG_MAX_JOBS,
    COLLISION_BG_MAX_QUEUED_JOBS,
    COLLISION_BG_MAX_RESULT_MEMORY_MB,
    COLLISION_BG_MAX_SNAPSHOT_MEMORY_MB,
    COLLISION_BG_QUEUE_TIMEOUT_SECONDS,
    ORBIT_MAX_SAMPLES_PER_OBJECT,
)
from app.models.collision import (
    CollisionJobError,
    CollisionJobProgress,
    CollisionJobStatus,
    CollisionJobStatusResponse,
    CollisionJobSubmitRequest,
    CollisionScreenResponse,
    ScreeningCompleteness,
    ScreeningMode,
    ScreeningSummary,
)
from app.models.satellite import DataSourceStatus, SatelliteCategory, SatelliteRecord
from app.services import collision_service, orbit_service, satellite_service
from app.services.collision_service import ScreeningOverloadError
from app.services.orbit_service import InvalidParametersError, SatelliteNotFoundError

logger = logging.getLogger("kessler.collision_jobs")

_TERMINAL_STATES = frozenset({
    CollisionJobStatus.COMPLETED,
    CollisionJobStatus.FAILED,
    CollisionJobStatus.CANCELLED,
    CollisionJobStatus.TIMED_OUT,
    CollisionJobStatus.EXPIRED,
})

_STAGE_PROGRESS_BANDS: Dict[str, Tuple[float, float]] = {
    "queued": (0.0, 0.0),
    "preparing_dataset": (0.0, 5.0),
    "selecting_pairs": (5.0, 8.0),
    "propagating": (8.0, 35.0),
    "broad_phase": (35.0, 60.0),
    "refining": (60.0, 95.0),
    "deduplicating": (95.0, 98.0),
    "preparing_results": (98.0, 99.5),
    "completed": (100.0, 100.0),
}


@dataclass
class _ManagedJob:
    job_id: str
    session_id: Optional[str]
    dedup_key: Tuple[Any, ...]
    request: CollisionJobSubmitRequest
    norm_cat: Optional[str]
    start_utc: datetime
    eval_ref_time: datetime
    ref_time_mode: str
    dataset_id: str
    metadata_digest: str
    offline_mode: bool
    data_status: DataSourceStatus
    missing_required_cat: bool
    snapshot_warnings: Tuple[str, ...]
    origins_by_cat: Dict[SatelliteCategory, DataSourceStatus]
    selected_count: int
    estimated_pairs: int
    available_count: int
    filtered_out: int
    records_by_cat: Optional[Dict[SatelliteCategory, List[SatelliteRecord]]]
    warnings_by_cat: Optional[Dict[SatelliteCategory, List[str]]]
    estimated_snapshot_bytes: int
    status: CollisionJobStatus = CollisionJobStatus.QUEUED
    stage: str = "queued"
    completed_units: Optional[int] = None
    total_units: Optional[int] = None
    max_percent: float = 0.0
    indeterminate: bool = True
    created_at_utc: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    started_at_utc: Optional[datetime] = None
    updated_at_utc: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    completed_at_utc: Optional[datetime] = None
    expires_at_utc: Optional[datetime] = None
    created_mono: float = field(default_factory=time.monotonic)
    started_mono: Optional[float] = None
    completed_mono: Optional[float] = None
    expires_at_mono: Optional[float] = None
    last_progress_emit_mono: float = 0.0
    cancel_event: threading.Event = field(default_factory=threading.Event)
    timed_out_flag: threading.Event = field(default_factory=threading.Event)
    consumer_count: int = 1
    summary: Optional[ScreeningSummary] = None
    result_response: Optional[CollisionScreenResponse] = None
    retained_evidence_records: List[SatelliteRecord] = field(default_factory=list)
    estimated_result_bytes: int = 0
    diagnostics: Optional[Dict[str, Any]] = None
    error: Optional[CollisionJobError] = None


class JobAccessDeniedError(PermissionError):
    pass


class JobNotReadyError(RuntimeError):
    pass


class JobExpiredError(RuntimeError):
    pass


class JobTerminalError(RuntimeError):
    def __init__(self, status_code: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message


def _estimate_pairs_count(
    mode: ScreeningMode,
    records_by_cat: Dict[SatelliteCategory, List[SatelliteRecord]],
    target_norad_id: Optional[int],
    norm_cat: Optional[str],
) -> Tuple[int, int]:
    """Estimate selected objects and eligible pairs without materializing pair tuples."""
    iss = records_by_cat.get(SatelliteCategory.ISS, [])
    sl = records_by_cat.get(SatelliteCategory.STARLINK, [])
    deb = records_by_cat.get(SatelliteCategory.DEBRIS, [])
    payloads = records_by_cat.get(SatelliteCategory.PAYLOAD, [])
    all_recs = iss + sl + deb + payloads
    n_total = len(all_recs)

    if mode == ScreeningMode.ALL_PAIRS:
        if norm_cat is not None:
            n = len(records_by_cat.get(SatelliteCategory(norm_cat), []))
        else:
            n = n_total
        return n, (n * max(0, n - 1)) // 2

    n_sat = len(records_by_cat.get(SatelliteCategory(norm_cat), [])) if norm_cat else len(iss) + len(sl) + len(payloads)
    if mode == ScreeningMode.SATELLITES_VS_SATELLITES:
        n = n_sat
        return n, (n * max(0, n - 1)) // 2

    if mode == ScreeningMode.SATELLITES_VS_DEBRIS:
        n_deb = len(deb)
        return n_sat + n_deb, n_sat * n_deb

    # SINGLE_VS_ALL
    if target_norad_id is None or not any(r.norad_cat_id == target_norad_id for r in all_recs):
        return 0, 0
    if norm_cat is not None:
        partner_recs = records_by_cat.get(SatelliteCategory(norm_cat), [])
        n_partners = sum(1 for r in partner_recs if r.norad_cat_id != target_norad_id)
        return 1 + n_partners, n_partners
    return n_total, max(0, n_total - 1)


def _estimate_snapshot_bytes(records_by_cat: Dict[SatelliteCategory, List[SatelliteRecord]]) -> int:
    total_recs = sum(len(v) for v in records_by_cat.values())
    return total_recs * 2048


def _estimate_result_bytes(res: CollisionScreenResponse) -> int:
    return 4096 + len(res.events) * 1536


class ScreeningJobManager:
    """
    Bounded, single-process background screening manager sharing collision_service's
    unified execution capacity and executor.
    """

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._jobs: "OrderedDict[str, _ManagedJob]" = OrderedDict()
        self._queue: Deque[str] = deque()
        self._active_by_dedup: Dict[Tuple[Any, ...], str] = {}
        self._idempotency: "OrderedDict[Tuple[str, str], Tuple[Tuple[Any, ...], str]]" = OrderedDict()
        self._expired_tombstones: "OrderedDict[str, Optional[str]]" = OrderedDict()
        self._shutting_down = False
        self._active_bg_count = 0
        collision_service.register_execution_slot_listener(self._on_slot_released)

    def _on_slot_released(self) -> None:
        self._dispatch_next()

    def _purge_expired_locked(self) -> None:
        now_mono = time.monotonic()
        # Expire queued jobs that exceeded queue waiting deadline
        for jid in list(self._queue):
            job = self._jobs.get(jid)
            if job is not None and (now_mono - job.created_mono) > COLLISION_BG_QUEUE_TIMEOUT_SECONDS:
                self._queue.remove(jid)
                self._finalize_terminal_locked(
                    job,
                    CollisionJobStatus.TIMED_OUT,
                    stage="timed_out",
                    error=CollisionJobError(
                        code="queue_timeout",
                        message="Queued screening job exceeded maximum queue wait time.",
                        status_code=504,
                    ),
                )

        # Expire terminal jobs past TTL (never evict active QUEUED/RUNNING/CANCELLING jobs)
        for jid, job in list(self._jobs.items()):
            if job.status in _TERMINAL_STATES and job.expires_at_mono is not None and now_mono >= job.expires_at_mono:
                self._evict_job_locked(jid, record_tombstone=True)

        # Enforce max jobs & max aggregate result memory among terminal jobs
        while len(self._jobs) > COLLISION_BG_MAX_JOBS:
            victim = next((jid for jid, j in self._jobs.items() if j.status in _TERMINAL_STATES), None)
            if victim is None:
                break
            self._evict_job_locked(victim, record_tombstone=True)

        max_res_bytes = int(COLLISION_BG_MAX_RESULT_MEMORY_MB * 1024 * 1024)
        total_res_bytes = sum(j.estimated_result_bytes for j in self._jobs.values())
        while total_res_bytes > max_res_bytes:
            victim = next(
                (jid for jid, j in self._jobs.items() if j.status in _TERMINAL_STATES and j.result_response is not None),
                None,
            )
            if victim is None:
                break
            total_res_bytes -= self._jobs[victim].estimated_result_bytes
            self._evict_job_locked(victim, record_tombstone=True)

    def _evict_job_locked(self, job_id: str, record_tombstone: bool) -> None:
        job = self._jobs.pop(job_id, None)
        if job is None:
            return
        job.records_by_cat = None
        job.warnings_by_cat = None
        job.result_response = None
        if self._active_by_dedup.get(job.dedup_key) == job_id:
            self._active_by_dedup.pop(job.dedup_key, None)
        if record_tombstone:
            self._expired_tombstones[job_id] = job.session_id
            self._expired_tombstones.move_to_end(job_id)
            while len(self._expired_tombstones) > COLLISION_BG_MAX_JOBS * 4:
                self._expired_tombstones.popitem(last=False)

    def _finalize_terminal_locked(
        self,
        job: _ManagedJob,
        status: CollisionJobStatus,
        *,
        stage: str,
        summary: Optional[ScreeningSummary] = None,
        result_response: Optional[CollisionScreenResponse] = None,
        diagnostics: Optional[Dict[str, Any]] = None,
        error: Optional[CollisionJobError] = None,
    ) -> None:
        now_utc = datetime.now(timezone.utc)
        now_mono = time.monotonic()
        job.status = status
        job.stage = stage
        job.updated_at_utc = now_utc
        job.completed_at_utc = now_utc
        job.completed_mono = now_mono
        job.expires_at_utc = now_utc + timedelta(seconds=COLLISION_BG_JOB_TTL_SECONDS)
        job.expires_at_mono = now_mono + COLLISION_BG_JOB_TTL_SECONDS
        job.records_by_cat = None
        job.warnings_by_cat = None
        job.estimated_snapshot_bytes = 0
        if summary is not None:
            job.summary = summary
        if result_response is not None:
            job.result_response = result_response
            job.estimated_result_bytes = _estimate_result_bytes(result_response)
        if diagnostics is not None:
            job.diagnostics = diagnostics
        if error is not None:
            job.error = error
        if status == CollisionJobStatus.COMPLETED:
            job.max_percent = 100.0
            job.indeterminate = False
        if self._active_by_dedup.get(job.dedup_key) == job.job_id:
            self._active_by_dedup.pop(job.dedup_key, None)
        self._jobs.move_to_end(job.job_id)

    def _build_status_response_locked(self, job: _ManagedJob, deduplicated: bool = False) -> CollisionJobStatusResponse:
        q_pos: Optional[int] = None
        if job.status == CollisionJobStatus.QUEUED:
            try:
                q_pos = list(self._queue).index(job.job_id) + 1
            except ValueError:
                q_pos = None

        now_mono = time.monotonic()
        if job.started_mono is not None:
            queue_wait = round(job.started_mono - job.created_mono, 3)
            end_mono = job.completed_mono if job.completed_mono is not None else now_mono
            elapsed_exec = round(max(0.0, end_mono - job.started_mono), 3)
        else:
            end_q_mono = job.completed_mono if job.completed_mono is not None else now_mono
            queue_wait = round(max(0.0, end_q_mono - job.created_mono), 3)
            elapsed_exec = None

        return CollisionJobStatusResponse(
            job_id=job.job_id,
            status=job.status,
            deduplicated=deduplicated,
            queue_position=q_pos,
            progress=CollisionJobProgress(
                stage=job.stage,
                completed_units=job.completed_units,
                total_units=job.total_units,
                percent=round(job.max_percent, 1) if not job.indeterminate else None,
                indeterminate=job.indeterminate,
                updated_at_utc=job.updated_at_utc,
            ),
            elapsed_execution_seconds=elapsed_exec,
            queue_wait_seconds=queue_wait,
            created_at_utc=job.created_at_utc,
            started_at_utc=job.started_at_utc,
            updated_at_utc=job.updated_at_utc,
            completed_at_utc=job.completed_at_utc,
            expires_at_utc=job.expires_at_utc,
            dataset_id=job.dataset_id,
            resolved_reference_time_utc=job.eval_ref_time,
            summary=job.summary,
            diagnostics=job.diagnostics,
            error=job.error,
        )

    def submit_job(self, req: CollisionJobSubmitRequest) -> Tuple[CollisionJobStatusResponse, int]:
        if self._shutting_down or collision_service._shutdown_flag.is_set():
            raise ScreeningOverloadError("Collision screening is shutting down.")

        # 1. Cheap parameter validation before snapshot capture or queueing
        norm_cat = collision_service._validate_screening_params(
            req.mode,
            req.horizon_hours,
            req.coarse_step_seconds,
            req.threshold_km,
            req.limit,
            req.target_norad_id,
            req.category,
            max_horizon_hours=COLLISION_BG_MAX_HORIZON_HOURS,
        )

        sess_key = req.session_id or "default"
        # Check idempotency key early for consistent start_time across retries
        if req.idempotency_key:
            with self._lock:
                self._purge_expired_locked()
                idem_entry = self._idempotency.get((sess_key, req.idempotency_key))
                if idem_entry is not None:
                    prev_param_sig, existing_jid = idem_entry
                    req_param_sig = (
                        req.mode.value,
                        req.horizon_hours,
                        req.coarse_step_seconds,
                        req.threshold_km,
                        req.target_norad_id,
                        norm_cat,
                        req.limit,
                    )
                    if prev_param_sig != req_param_sig:
                        raise InvalidParametersError(
                            "Idempotency key reused with incompatible screening parameters."
                        )
                    existing_job = self._jobs.get(existing_jid)
                    if existing_job is not None and existing_job.status != CollisionJobStatus.EXPIRED:
                        if existing_job.status in {CollisionJobStatus.QUEUED, CollisionJobStatus.RUNNING}:
                            existing_job.consumer_count += 1
                        code = 200 if existing_job.status == CollisionJobStatus.COMPLETED else 202
                        return self._build_status_response_locked(existing_job, deduplicated=True), code

        start_utc, eval_ref_time, ref_time_mode, _ = collision_service._resolve_reference_and_start_time(req.start_time)

        # 2. Capture immutable catalog snapshot & validate workload budget without materializing pairs
        records_by_cat, warnings_by_cat, origins_by_cat, offline_mode, _ = (
            satellite_service.capture_dataset_snapshot_with_token()
        )
        n_sel, est_pairs = _estimate_pairs_count(req.mode, records_by_cat, req.target_norad_id, norm_cat)
        if req.mode == ScreeningMode.SINGLE_VS_ALL and n_sel == 0:
            raise SatelliteNotFoundError(
                f"Target NORAD ID {req.target_norad_id} was not found in the tracked dataset."
            )
        coarse_times = orbit_service.generate_trajectory_timestamps(
            start_time=start_utc,
            duration_hours=req.horizon_hours,
            step_seconds=req.coarse_step_seconds,
            max_duration_hours=COLLISION_BG_MAX_HORIZON_HOURS,
            max_samples=max(ORBIT_MAX_SAMPLES_PER_OBJECT, 20165),
        )

        # Compute deterministic dataset_id + dedup key (skip materializing pairs list at admission)
        selected_preview, _, available_count, filtered_out, snapshot_warnings, data_status, missing_required_cat = (
            collision_service._select_objects_and_pairs(
                req.mode,
                records_by_cat,
                warnings_by_cat,
                origins_by_cat,
                req.target_norad_id,
                norm_cat,
                include_pairs=False,
            )
        )
        collision_service._compute_window_and_memory_budget(
            n_sel, est_pairs, len(coarse_times), sum(r.imported for r in selected_preview)
        )
        dataset_id = collision_service._compute_dataset_id(selected_preview)
        metadata_digest = collision_service._build_metadata_digest(
            origins_by_cat, snapshot_warnings, data_status, missing_required_cat, selected_preview
        )
        del selected_preview

        cfg_sig = collision_service._runtime_config_signature()
        dedup_key = (
            sess_key,
            collision_service.ALGORITHM_VERSION,
            dataset_id,
            metadata_digest,
            cfg_sig,
            req.mode.value,
            start_utc,
            req.horizon_hours,
            req.coarse_step_seconds,
            req.threshold_km,
            req.target_norad_id,
            norm_cat,
            req.limit,
            offline_mode,
            ref_time_mode,
        )

        # 3. Atomic deduplication, queue admission & snapshot memory check
        with self._lock:
            if self._shutting_down or collision_service._shutdown_flag.is_set():
                raise ScreeningOverloadError("Collision screening is shutting down.")
            self._purge_expired_locked()

            active_jid = self._active_by_dedup.get(dedup_key)
            if active_jid is not None and active_jid in self._jobs:
                existing = self._jobs[active_jid]
                if existing.status in {CollisionJobStatus.QUEUED, CollisionJobStatus.RUNNING}:
                    existing.consumer_count += 1
                    return self._build_status_response_locked(existing, deduplicated=True), 202
                if existing.status == CollisionJobStatus.COMPLETED:
                    return self._build_status_response_locked(existing, deduplicated=True), 200

            # Also check completed jobs matching dedup_key
            for existing in reversed(list(self._jobs.values())):
                if existing.dedup_key == dedup_key and existing.status == CollisionJobStatus.COMPLETED:
                    return self._build_status_response_locked(existing, deduplicated=True), 200

            if len(self._queue) >= COLLISION_BG_MAX_QUEUED_JOBS:
                raise ScreeningOverloadError(
                    f"Background screening queue is full ({COLLISION_BG_MAX_QUEUED_JOBS} queued); retry shortly."
                )

            snap_bytes = _estimate_snapshot_bytes(records_by_cat)
            cur_snap_bytes = sum(j.estimated_snapshot_bytes for j in self._jobs.values())
            if cur_snap_bytes + snap_bytes > int(COLLISION_BG_MAX_SNAPSHOT_MEMORY_MB * 1024 * 1024):
                raise ScreeningOverloadError(
                    "Queued dataset snapshot memory budget exceeded; wait for active jobs to complete."
                )

            # Deep-copy snapshot so subsequent catalog refreshes cannot mutate queued inputs
            frozen_records = {
                cat: [r.model_copy(deep=True) for r in recs]
                for cat, recs in records_by_cat.items()
            }
            frozen_warnings = {cat: list(w) for cat, w in warnings_by_cat.items()}

            job_id = secrets.token_urlsafe(12)
            job = _ManagedJob(
                job_id=job_id,
                session_id=req.session_id,
                dedup_key=dedup_key,
                request=req,
                norm_cat=norm_cat,
                start_utc=start_utc,
                eval_ref_time=eval_ref_time,
                ref_time_mode=ref_time_mode,
                dataset_id=dataset_id,
                metadata_digest=metadata_digest,
                offline_mode=offline_mode,
                data_status=data_status,
                missing_required_cat=missing_required_cat,
                snapshot_warnings=tuple(snapshot_warnings),
                origins_by_cat=dict(origins_by_cat),
                selected_count=n_sel,
                estimated_pairs=est_pairs,
                available_count=available_count,
                filtered_out=filtered_out,
                records_by_cat=frozen_records,
                warnings_by_cat=frozen_warnings,
                estimated_snapshot_bytes=snap_bytes,
            )
            self._jobs[job_id] = job
            self._queue.append(job_id)
            self._active_by_dedup[dedup_key] = job_id
            if req.idempotency_key:
                req_param_sig = (
                    req.mode.value,
                    req.horizon_hours,
                    req.coarse_step_seconds,
                    req.threshold_km,
                    req.target_norad_id,
                    norm_cat,
                    req.limit,
                )
                self._idempotency[(sess_key, req.idempotency_key)] = (req_param_sig, job_id)
                self._idempotency.move_to_end((sess_key, req.idempotency_key))
                while len(self._idempotency) > COLLISION_BG_IDEMPOTENCY_MAX_ENTRIES:
                    self._idempotency.popitem(last=False)

            logger.info("Background screening job %s queued (mode=%s, pairs=%d)", job_id, req.mode.value, est_pairs)

        self._dispatch_next()
        with self._lock:
            return self._build_status_response_locked(self._jobs[job_id], deduplicated=False), 202

    def _dispatch_next(self) -> None:
        while True:
            job_to_run: Optional[_ManagedJob] = None
            slot_acquired = False
            with self._lock:
                if self._shutting_down or collision_service._shutdown_flag.is_set():
                    return
                self._purge_expired_locked()
                if self._active_bg_count >= COLLISION_BG_MAX_CONCURRENT_JOBS:
                    return
                if not self._queue:
                    return
                if not collision_service.acquire_execution_slot(blocking=False):
                    return
                slot_acquired = True
                jid = self._queue.popleft()
                job = self._jobs.get(jid)
                if job is None or job.status != CollisionJobStatus.QUEUED:
                    # Released below
                    pass
                else:
                    now_utc = datetime.now(timezone.utc)
                    job.status = CollisionJobStatus.RUNNING
                    job.stage = "preparing_dataset"
                    job.started_at_utc = now_utc
                    job.updated_at_utc = now_utc
                    job.started_mono = time.monotonic()
                    self._active_bg_count += 1
                    job_to_run = job

            if job_to_run is None:
                if slot_acquired:
                    collision_service.release_execution_slot()
                continue

            try:
                executor = collision_service._get_active_executor()
                executor.submit(self._run_job_worker, job_to_run)
                return
            except BaseException as exc:
                with self._lock:
                    self._active_bg_count = max(0, self._active_bg_count - 1)
                    self._finalize_terminal_locked(
                        job_to_run,
                        CollisionJobStatus.FAILED,
                        stage="failed",
                        error=CollisionJobError(
                            code="executor_submit_failed",
                            message=f"Failed to submit screening job: {exc}",
                            status_code=500,
                        ),
                    )
                if slot_acquired:
                    collision_service.release_execution_slot()
                return

    def _run_job_worker(self, job: _ManagedJob) -> None:
        composite_cancel = collision_service._CompositeCancelEvent(
            job.cancel_event, collision_service._shutdown_flag
        )
        diag_out: Dict[str, Any] = {}
        start_mono = job.started_mono or time.monotonic()
        exec_deadline = start_mono + COLLISION_BG_JOB_TIMEOUT_SECONDS

        def _on_progress(stage: str, completed: Optional[int], total: Optional[int]) -> None:
            now_m = time.monotonic()
            if now_m > exec_deadline:
                job.timed_out_flag.set()
                job.cancel_event.set()
            with self._lock:
                if job.status not in {CollisionJobStatus.RUNNING, CollisionJobStatus.CANCELLING}:
                    return
                if stage == job.stage and (now_m - job.last_progress_emit_mono) < 0.25:
                    return
                job.last_progress_emit_mono = now_m
                job.stage = stage
                job.completed_units = completed
                job.total_units = total
                job.updated_at_utc = datetime.now(timezone.utc)
                band = _STAGE_PROGRESS_BANDS.get(stage)
                if band is not None and completed is not None and total is not None and total > 0:
                    frac = min(1.0, max(0.0, float(completed) / float(total)))
                    pct = band[0] + (band[1] - band[0]) * frac
                    job.max_percent = max(job.max_percent, pct)
                    job.indeterminate = False
                elif band is not None:
                    job.max_percent = max(job.max_percent, band[0])
                    job.indeterminate = completed is None or total is None

        try:
            with self._lock:
                records_by_cat = job.records_by_cat
                warnings_by_cat = job.warnings_by_cat
                if job.cancel_event.is_set() or collision_service._shutdown_flag.is_set():
                    self._finalize_terminal_locked(
                        job,
                        CollisionJobStatus.CANCELLED,
                        stage="cancelled",
                        error=CollisionJobError(code="cancelled", message="Screening job was cancelled.", status_code=499),
                    )
                    return

            if records_by_cat is None or warnings_by_cat is None:
                raise RuntimeError("Job dataset snapshot was released before execution.")

            _on_progress("selecting_pairs", None, None)
            selected, pairs, available_count, filtered_out, snapshot_warnings, data_status, missing_required_cat = (
                collision_service._select_objects_and_pairs(
                    job.request.mode,
                    records_by_cat,
                    warnings_by_cat,
                    job.origins_by_cat,
                    job.request.target_norad_id,
                    job.norm_cat,
                )
            )
            if composite_cancel.is_set():
                raise InterruptedError("Screening cancelled before computation.")

            res = collision_service._run_screening_core(
                job.request.mode,
                job.start_utc,
                job.eval_ref_time,
                job.ref_time_mode,
                job.request.horizon_hours,
                job.request.coarse_step_seconds,
                job.request.threshold_km,
                job.request.target_norad_id,
                job.norm_cat,
                selected,
                pairs,
                available_count,
                filtered_out,
                snapshot_warnings,
                job.origins_by_cat,
                data_status,
                missing_required_cat,
                job.offline_mode,
                job.dataset_id,
                evaluator=None,
                cancel_event=composite_cancel,  # type: ignore[arg-type]
                timeout_seconds=COLLISION_BG_JOB_TIMEOUT_SECONDS,
                progress_callback=_on_progress,
                diag_out=diag_out,
            )
            summary, events, is_complete = res

            if time.monotonic() > exec_deadline:
                job.timed_out_flag.set()

            formatted: Optional[CollisionScreenResponse] = None
            retained_records: List[SatelliteRecord] = []
            if not job.timed_out_flag.is_set() and not job.cancel_event.is_set() and not collision_service._shutdown_flag.is_set():
                formatted = collision_service._format_response_from_cached(
                    summary, events, job.request.limit, job.eval_ref_time, served_from_cache=False
                )
                needed_norads = set()
                for ev in formatted.events:
                    needed_norads.add(ev.object_a.norad_cat_id)
                    needed_norads.add(ev.object_b.norad_cat_id)
                retained_records = [r for r in selected if r.norad_cat_id in needed_norads]
                # Register trusted evidence BEFORE publishing COMPLETED so risk/maneuver requests never race
                collision_service._register_trusted_screening_evidence(
                    events,
                    selected,
                    job.dataset_id,
                    job.metadata_digest,
                    summary.completeness,
                    job.eval_ref_time,
                    returned_events=formatted.events,
                )

            # Atomic terminalization + conditional publication
            with self._lock:
                if job.timed_out_flag.is_set():
                    self._finalize_terminal_locked(
                        job,
                        CollisionJobStatus.TIMED_OUT,
                        stage="timed_out",
                        diagnostics=diag_out or None,
                        error=CollisionJobError(
                            code="timed_out",
                            message="Background screening job exceeded execution time budget.",
                            status_code=504,
                        ),
                    )
                    logger.warning(
                        "Background screening job timed out: job_id=%s dataset_id=%s mode=%s horizon_h=%s step_s=%s "
                        "duration_s=%.3f worker_exited=True propagation_ms=%s broad_phase_ms=%s refinement_ms=%s "
                        "candidates=%s refine_evals=%s",
                        job.job_id,
                        job.dataset_id,
                        job.request.mode.value,
                        job.request.horizon_hours,
                        job.request.coarse_step_seconds,
                        round(time.monotonic() - (job.started_mono or time.monotonic()), 3),
                        diag_out.get("propagation_ms"),
                        diag_out.get("swept_interval_ms"),
                        diag_out.get("refinement_ms"),
                        diag_out.get("refinement_candidates"),
                        diag_out.get("refinement_evals_used"),
                    )
                    return
                if job.cancel_event.is_set() or collision_service._shutdown_flag.is_set():
                    self._finalize_terminal_locked(
                        job,
                        CollisionJobStatus.CANCELLED,
                        stage="cancelled",
                        diagnostics=diag_out or None,
                        error=CollisionJobError(
                            code="cancelled",
                            message="Screening job was cancelled.",
                            status_code=499,
                        ),
                    )
                    logger.info(
                        "Background screening job cancelled: job_id=%s dataset_id=%s mode=%s duration_s=%.3f worker_exited=True",
                        job.job_id,
                        job.dataset_id,
                        job.request.mode.value,
                        round(time.monotonic() - (job.started_mono or time.monotonic()), 3),
                    )
                    return

                assert formatted is not None
                job.retained_evidence_records = retained_records
                self._finalize_terminal_locked(
                    job,
                    CollisionJobStatus.COMPLETED,
                    stage="completed",
                    summary=formatted.summary,
                    result_response=formatted,
                    diagnostics=diag_out or None,
                )

            logger.info(
                "Background screening job completed: job_id=%s dataset_id=%s mode=%s horizon_h=%s step_s=%s "
                "threshold_km=%s duration_s=%.3f completeness=%s reasons=%s exhausted_budgets=%s "
                "invalid_coarse=%s invalid_refine=%s affected_objects=%s candidates=%s refine_evals=%s "
                "detected=%d retained=%d returned=%d",
                job.job_id,
                job.dataset_id,
                job.request.mode.value,
                job.request.horizon_hours,
                job.request.coarse_step_seconds,
                job.request.threshold_km,
                round(time.monotonic() - (job.started_mono or time.monotonic()), 3),
                summary.completeness.value,
                diag_out.get("completeness_reasons", ()),
                diag_out.get("exhausted_budgets", ()),
                diag_out.get("invalid_coarse_states", summary.failed_propagation_samples),
                diag_out.get("invalid_refinement_states", summary.refinement_failures),
                diag_out.get("unique_affected_objects", summary.failed_objects),
                summary.candidate_intervals,
                diag_out.get("refinement_evals_used"),
                summary.total_events_detected,
                summary.retained_events,
                summary.returned_events,
            )
        except InterruptedError:
            with self._lock:
                self._finalize_terminal_locked(
                    job,
                    CollisionJobStatus.CANCELLED,
                    stage="cancelled",
                    diagnostics=diag_out or None,
                    error=CollisionJobError(code="cancelled", message="Screening job was cancelled.", status_code=499),
                )
        except BaseException as exc:
            logger.warning("Background screening job %s failed: %s", job.job_id, exc)
            with self._lock:
                if job.timed_out_flag.is_set():
                    self._finalize_terminal_locked(
                        job,
                        CollisionJobStatus.TIMED_OUT,
                        stage="timed_out",
                        diagnostics=diag_out or None,
                        error=CollisionJobError(
                            code="timed_out",
                            message="Background screening job exceeded execution time budget.",
                            status_code=504,
                        ),
                    )
                elif job.cancel_event.is_set() or collision_service._shutdown_flag.is_set():
                    self._finalize_terminal_locked(
                        job,
                        CollisionJobStatus.CANCELLED,
                        stage="cancelled",
                        diagnostics=diag_out or None,
                        error=CollisionJobError(code="cancelled", message="Screening job was cancelled.", status_code=499),
                    )
                else:
                    self._finalize_terminal_locked(
                        job,
                        CollisionJobStatus.FAILED,
                        stage="failed",
                        diagnostics=diag_out or None,
                        error=CollisionJobError(
                            code="screening_failed",
                            message=str(exc),
                            status_code=500,
                        ),
                    )
        finally:
            with self._lock:
                self._active_bg_count = max(0, self._active_bg_count - 1)
                self._purge_expired_locked()
            collision_service.release_execution_slot()

    def _get_job_locked(self, job_id: str, session_id: Optional[str]) -> _ManagedJob:
        self._purge_expired_locked()
        if job_id in self._expired_tombstones:
            owner = self._expired_tombstones[job_id]
            if owner is not None and session_id is not None and owner != session_id:
                raise JobAccessDeniedError("Job belongs to a different session.")
            raise JobExpiredError(f"Screening job '{job_id}' has expired.")
        job = self._jobs.get(job_id)
        if job is None:
            raise KeyError(f"Screening job '{job_id}' was not found.")
        if job.session_id is not None and session_id is not None and job.session_id != session_id:
            raise JobAccessDeniedError("Job belongs to a different session.")
        return job

    def get_status(self, job_id: str, session_id: Optional[str] = None) -> CollisionJobStatusResponse:
        with self._lock:
            job = self._get_job_locked(job_id, session_id)
            return self._build_status_response_locked(job)

    def cancel_job(self, job_id: str, session_id: Optional[str] = None) -> CollisionJobStatusResponse:
        with self._lock:
            job = self._get_job_locked(job_id, session_id)
            if job.status in _TERMINAL_STATES:
                return self._build_status_response_locked(job)
            if job.consumer_count > 1:
                job.consumer_count -= 1
                return self._build_status_response_locked(job)
            if job.status == CollisionJobStatus.QUEUED:
                try:
                    self._queue.remove(job_id)
                except ValueError:
                    pass
                self._finalize_terminal_locked(
                    job,
                    CollisionJobStatus.CANCELLED,
                    stage="cancelled",
                    error=CollisionJobError(code="cancelled", message="Queued screening job cancelled.", status_code=499),
                )
                return self._build_status_response_locked(job)
            # RUNNING or CANCELLING
            job.cancel_event.set()
            job.status = CollisionJobStatus.CANCELLING
            job.stage = "cancelling"
            job.updated_at_utc = datetime.now(timezone.utc)
            return self._build_status_response_locked(job)

    def get_result(self, job_id: str, session_id: Optional[str] = None) -> CollisionScreenResponse:
        rehydrate_payload: Optional[Tuple[CollisionScreenResponse, List[SatelliteRecord], str, str, ScreeningCompleteness, datetime]] = None
        with self._lock:
            job = self._get_job_locked(job_id, session_id)
            if job.status in {CollisionJobStatus.QUEUED, CollisionJobStatus.RUNNING, CollisionJobStatus.CANCELLING}:
                raise JobNotReadyError(f"Screening job '{job_id}' is not finished (status={job.status.value}).")
            if job.status == CollisionJobStatus.COMPLETED and job.result_response is not None:
                if job.retained_evidence_records and job.result_response.events:
                    rehydrate_payload = (
                        job.result_response,
                        list(job.retained_evidence_records),
                        job.dataset_id,
                        job.metadata_digest,
                        job.result_response.summary.completeness,
                        job.eval_ref_time,
                    )
                else:
                    return job.result_response
            elif job.error is not None:
                raise JobTerminalError(job.error.status_code, job.error.code, job.error.message)
            else:
                raise JobTerminalError(500, "job_unavailable", f"Screening job '{job_id}' ended in state {job.status.value}.")

        resp, recs, ds_id, meta_dig, comp, ref_time = rehydrate_payload
        collision_service._register_trusted_screening_evidence(
            resp.events,
            recs,
            ds_id,
            meta_dig,
            comp,
            ref_time,
            returned_events=resp.events,
        )
        return resp

    def shutdown(self) -> None:
        with self._lock:
            self._shutting_down = True
            for jid in list(self._queue):
                job = self._jobs.get(jid)
                if job is not None and job.status == CollisionJobStatus.QUEUED:
                    self._finalize_terminal_locked(
                        job,
                        CollisionJobStatus.CANCELLED,
                        stage="cancelled",
                        error=CollisionJobError(
                            code="shutdown",
                            message="Queued screening job cancelled due to server shutdown.",
                            status_code=503,
                        ),
                    )
            self._queue.clear()
            for job in self._jobs.values():
                if job.status in {CollisionJobStatus.RUNNING, CollisionJobStatus.CANCELLING}:
                    job.cancel_event.set()

    def reset_for_tests(self) -> None:
        with self._lock:
            self._shutting_down = False
            self._jobs.clear()
            self._queue.clear()
            self._active_by_dedup.clear()
            self._idempotency.clear()
            self._expired_tombstones.clear()
            self._active_bg_count = 0


_job_manager = ScreeningJobManager()


def get_job_manager() -> ScreeningJobManager:
    return _job_manager


def shutdown_collision_jobs() -> None:
    _job_manager.shutdown()
