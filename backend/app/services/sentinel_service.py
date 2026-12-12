"""24/7 Sentinel continuous orbital early-warning engine (Step 4).

Runs a single-worker monotonic scheduling loop in the backend process:
- Monitors all watchlisted satellites using ScreeningMode.SINGLE_VS_ALL + risk_service.
- Separates 2-hour CelesTrak refresh checks from collision scanning.
- Consolidates duplicate Scan Now / watchlist / catalog triggers without queues.
- Never overlaps scans; reports effective interval + performance warning if scan > interval.
- Persists enabled state and configuration across backend restarts.
"""

from __future__ import annotations

import logging
import math
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Callable, Dict, List, Optional, Sequence, Tuple

from app import config
from app.models.collision import ConjunctionEvent, ScreeningCompleteness, ScreeningMode
from app.models.sentinel import (
    InternalDashboardAlert,
    SentinelConfigUpdateRequest,
    SentinelEncounterSummary,
    SentinelFrequencyPreset,
    SentinelStatusResponse,
    SentinelWorkerState,
)
from app.services import catalog_refresh_service, collision_service, import_service, risk_service, satellite_service, watchlist_service
from app.services.sentinel_store import sentinel_transaction

logger = logging.getLogger("kessler.sentinel.engine")

_PRESET_SECONDS: Dict[SentinelFrequencyPreset, float] = {
    SentinelFrequencyPreset(label): seconds for seconds, label in config.SENTINEL_PRESETS.items()
}
_ALLOWED_HORIZONS: Tuple[float, ...] = (24.0, 72.0, 168.0)

_state_lock = threading.RLock()
_scan_lock = threading.Lock()
_lifecycle_lock = threading.RLock()
_measured_interval_seconds: Optional[float] = None
_wakeup_event = threading.Event()
_stop_event = threading.Event()
_worker_thread: Optional[threading.Thread] = None

_worker_state: SentinelWorkerState = SentinelWorkerState.STOPPED
_last_scan_at: Optional[datetime] = None
_last_complete_scope = None
_last_successful_scan_at: Optional[datetime] = None
_next_scheduled_scan_at: Optional[datetime] = None
_last_scan_duration_seconds: Optional[float] = None
_effective_interval_seconds: Optional[float] = None
_interval_performance_warning: Optional[str] = None
_monitored_satellite_count: int = 0
_screened_object_count: int = 0
_active_catalog_version: str = ""
_latest_encounters: List[SentinelEncounterSummary] = []
_last_error: Optional[str] = None
_consecutive_scan_failures: int = 0

_now_fn: Callable[[], datetime] = lambda: datetime.now(timezone.utc)
_monotonic_fn: Callable[[], float] = time.monotonic
_on_scan_completed_callback: Optional[Callable[[List[SentinelEncounterSummary]], None]] = None


def set_time_providers_for_testing(
    *,
    now_fn: Optional[Callable[[], datetime]] = None,
    monotonic_fn: Optional[Callable[[], float]] = None,
) -> None:
    global _now_fn, _monotonic_fn
    _now_fn = now_fn or (lambda: datetime.now(timezone.utc))
    _monotonic_fn = monotonic_fn or time.monotonic


def set_on_scan_completed_callback(cb: Optional[Callable[[List[SentinelEncounterSummary]], None]]) -> None:
    global _on_scan_completed_callback
    with _state_lock:
        _on_scan_completed_callback = cb


def _resolve_interval_seconds(
    preset: SentinelFrequencyPreset,
    custom_seconds: Optional[float],
) -> float:
    if preset == SentinelFrequencyPreset.CUSTOM:
        if custom_seconds is None or not math.isfinite(custom_seconds) or custom_seconds < config.SENTINEL_MIN_CUSTOM_INTERVAL_SECONDS:
            raise ValueError(
                f"Custom scan interval must be >= {config.SENTINEL_MIN_CUSTOM_INTERVAL_SECONDS} second(s)."
            )
        return float(custom_seconds)
    return _PRESET_SECONDS[preset]


def _load_persisted_config() -> Tuple[bool, SentinelFrequencyPreset, float, float]:
    with sentinel_transaction() as conn:
        row = conn.execute(
            "SELECT enabled, frequency_preset, scan_interval_seconds, horizon_hours FROM sentinel_config WHERE id = 1"
        ).fetchone()
    preset = SentinelFrequencyPreset(row["frequency_preset"])
    interval_s = float(row["scan_interval_seconds"])
    horizon_h = float(row["horizon_hours"])
    return bool(row["enabled"]), preset, interval_s, horizon_h


def _save_persisted_config(
    *,
    enabled: Optional[bool] = None,
    preset: Optional[SentinelFrequencyPreset] = None,
    interval_seconds: Optional[float] = None,
    horizon_hours: Optional[float] = None,
) -> None:
    # A concurrent preference edit must never restore the pre-stop enabled flag.
    with sentinel_transaction() as conn:
        conn.execute(
            """UPDATE sentinel_config SET enabled=COALESCE(?, enabled),
               frequency_preset=COALESCE(?, frequency_preset),
               scan_interval_seconds=COALESCE(?, scan_interval_seconds),
               horizon_hours=COALESCE(?, horizon_hours), updated_at=? WHERE id=1""",
            (enabled, preset.value if preset else None, interval_seconds, horizon_hours, _now_fn().isoformat()),
        )


def request_consolidated_rescan() -> None:
    """Coalesce duplicate rescan requests without creating queues or overlapping scans."""
    _wakeup_event.set()


_INTERNAL_ALERT_RISK_RANK: Dict[str, int] = {"LOW": 1, "MODERATE": 2, "HIGH": 3, "CRITICAL": 4}


def _internal_encounter_key(enc: SentinelEncounterSummary) -> str:
    lo = min(enc.primary_norad_id, enc.secondary_norad_id)
    hi = max(enc.primary_norad_id, enc.secondary_norad_id)
    tol = max(1.0, config.SENTINEL_ALERT_TCA_TOLERANCE_SECONDS)
    bucket = int(round(enc.tca_utc.timestamp() / tol))
    return f"{lo}:{hi}:{bucket}"


def record_internal_alerts(encounters: Sequence[SentinelEncounterSummary], freshness: str = "unknown") -> List[InternalDashboardAlert]:
    """Persist deduplicated HIGH/CRITICAL internal dashboard alerts independently of Telegram/Ollama."""
    now = _now_fn()
    created: List[InternalDashboardAlert] = []
    for enc in encounters:
        lvl = enc.risk_level.upper()
        if lvl not in ("HIGH", "CRITICAL"):
            continue
        ekey = ("demo:" if enc.is_archived_demo else "") + _internal_encounter_key(enc)
        with sentinel_transaction() as conn:
            prev = conn.execute(
                """
                SELECT risk_level, miss_distance_km
                FROM sentinel_internal_alerts
                WHERE encounter_key = ?
                ORDER BY created_at DESC LIMIT 1
                """,
                (ekey,),
            ).fetchone()
            if prev is not None:
                prev_rank = _INTERNAL_ALERT_RISK_RANK.get(str(prev["risk_level"]).upper(), 0)
                cur_rank = _INTERNAL_ALERT_RISK_RANK.get(lvl, 0)
                prev_miss = float(prev["miss_distance_km"])
                miss_dropped = prev_miss > 0 and enc.miss_distance_km <= prev_miss * 0.75
                if cur_rank <= prev_rank and not miss_dropped:
                    continue
            alert_id = f"ialrt_{uuid.uuid4().hex[:12]}"
            conn.execute(
                """
                INSERT INTO sentinel_internal_alerts (
                    alert_id, encounter_key, event_id, dataset_id,
                    primary_norad_id, primary_name, secondary_norad_id, secondary_name,
                    tca_utc, miss_distance_km, relative_velocity_km_s, risk_level, risk_score,
                    is_archived_demo, freshness, acknowledged, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?)
                """,
                (
                    alert_id,
                    ekey,
                    enc.event_id,
                    enc.dataset_id,
                    enc.primary_norad_id,
                    enc.primary_name,
                    enc.secondary_norad_id,
                    enc.secondary_name,
                    enc.tca_utc.astimezone(timezone.utc).isoformat(),
                    enc.miss_distance_km,
                    enc.relative_velocity_km_s,
                    lvl,
                    enc.risk_score,
                    1 if enc.is_archived_demo else 0,
                    freshness,
                    now.isoformat(),
                ),
            )
            conn.execute(
                """
                DELETE FROM sentinel_internal_alerts
                WHERE alert_id IN (
                    SELECT alert_id FROM sentinel_internal_alerts
                    WHERE acknowledged = 1
                    ORDER BY created_at DESC LIMIT -1 OFFSET 200
                )
                """
            )
        created.extend(get_internal_alerts(limit=1))
    return created


def get_internal_alerts(limit: int = 50) -> List[InternalDashboardAlert]:
    with sentinel_transaction() as conn:
        rows = conn.execute(
            "SELECT * FROM sentinel_internal_alerts ORDER BY created_at DESC LIMIT ?",
            (max(1, min(limit, 200)),),
        ).fetchall()
    return [
        InternalDashboardAlert(
            alert_id=r["alert_id"],
            encounter_key=r["encounter_key"],
            event_id=r["event_id"],
            dataset_id=r["dataset_id"],
            primary_norad_id=int(r["primary_norad_id"]),
            primary_name=r["primary_name"],
            secondary_norad_id=int(r["secondary_norad_id"]),
            secondary_name=r["secondary_name"],
            tca_utc=datetime.fromisoformat(r["tca_utc"]),
            miss_distance_km=float(r["miss_distance_km"]),
            relative_velocity_km_s=float(r["relative_velocity_km_s"]),
            risk_level=r["risk_level"],
            risk_score=float(r["risk_score"]),
            freshness=r["freshness"], is_archived_demo=bool(r["is_archived_demo"]),
            acknowledged=bool(r["acknowledged"]),
            acknowledged_at=datetime.fromisoformat(r["acknowledged_at"]) if r["acknowledged_at"] else None,
            created_at=datetime.fromisoformat(r["created_at"]),
        )
        for r in rows
    ]


def acknowledge_internal_alert(alert_id: str) -> InternalDashboardAlert:
    now_iso = _now_fn().isoformat()
    with sentinel_transaction() as conn:
        cur = conn.execute(
            "UPDATE sentinel_internal_alerts SET acknowledged = 1, acknowledged_at = ? WHERE alert_id = ?",
            (now_iso, alert_id),
        )
        if cur.rowcount == 0:
            raise KeyError(f"Internal alert '{alert_id}' not found.")
        r = conn.execute("SELECT * FROM sentinel_internal_alerts WHERE alert_id = ?", (alert_id,)).fetchone()
    return InternalDashboardAlert(
        alert_id=r["alert_id"],
        encounter_key=r["encounter_key"],
        event_id=r["event_id"],
        dataset_id=r["dataset_id"],
        primary_norad_id=int(r["primary_norad_id"]),
        primary_name=r["primary_name"],
        secondary_norad_id=int(r["secondary_norad_id"]),
        secondary_name=r["secondary_name"],
        tca_utc=datetime.fromisoformat(r["tca_utc"]),
        miss_distance_km=float(r["miss_distance_km"]),
        relative_velocity_km_s=float(r["relative_velocity_km_s"]),
        risk_level=r["risk_level"],
        risk_score=float(r["risk_score"]),
        freshness=r["freshness"], is_archived_demo=bool(r["is_archived_demo"]),
        acknowledged=bool(r["acknowledged"]),
        acknowledged_at=datetime.fromisoformat(r["acknowledged_at"]) if r["acknowledged_at"] else None,
        created_at=datetime.fromisoformat(r["created_at"]),
    )


def _execute_single_scan(
    *,
    horizon_hours: float,
    scan_interval_seconds: float,
    watchlist_snapshot: Sequence[int],
) -> List[SentinelEncounterSummary]:
    """Run one deterministic SINGLE_VS_ALL screening pass over watchlisted satellites."""
    global _worker_state, _last_scan_at, _last_successful_scan_at, _last_scan_duration_seconds
    global _effective_interval_seconds, _interval_performance_warning
    global _monitored_satellite_count, _screened_object_count, _active_catalog_version
    global _latest_encounters, _last_error, _consecutive_scan_failures, _last_complete_scope

    now = _now_fn()
    scan_ref_time = (
        config.KESSLER_DEMO_REFERENCE_TIME
        if config.KESSLER_OFFLINE_MODE and config.KESSLER_DEMO_REFERENCE_TIME is not None
        else now
    )
    t_start = _monotonic_fn()
    with _state_lock:
        _worker_state = SentinelWorkerState.SCANNING
        _last_scan_at = now
        _last_complete_scope = None
        _latest_encounters = []
        _monitored_satellite_count = len(watchlist_snapshot)

    # Separate 2-hour CelesTrak refresh check (no-op unless due)
    refresh_status = catalog_refresh_service.refresh_catalog_if_due(now_utc=now)
    catalog_ver = refresh_status.catalog_version
    base_token = satellite_service.get_dataset_cache_token()
    imports = import_service.records()
    imported = {r.norad_cat_id: r for r in imports}
    stale = {n for n, r in imported.items() if r.freshness.value != "fresh"}

    if not watchlist_snapshot:
        dur = max(0.001, _monotonic_fn() - t_start)
        with _state_lock:
            _last_scan_duration_seconds = dur
            _effective_interval_seconds = max(scan_interval_seconds, dur)
            _interval_performance_warning = None
            _screened_object_count = refresh_status.record_count
            _active_catalog_version = catalog_ver
            _latest_encounters = []
            _last_error = None
            _consecutive_scan_failures = 0
            _worker_state = (
                SentinelWorkerState.DEGRADED if refresh_status.degraded else SentinelWorkerState.MONITORING
            )
        return []

    dedup: Dict[Tuple[int, int, int], SentinelEncounterSummary] = {}
    max_screened = 0
    partial_or_incomplete = refresh_status.data_freshness == "stale"
    target_errors: List[str] = []

    for nid in watchlist_snapshot:
        if nid in imported and not import_service.eligible(imported[nid]):
            target_errors.append(f"NORAD {nid}: inactive or stale import.")
            continue
        if _stop_event.is_set():
            break
        if (_monotonic_fn() - t_start) > config.SENTINEL_SCAN_TIMEOUT_SECONDS:
            target_errors.append("Sentinel scan reached configured timeout budget.")
            partial_or_incomplete = True
            break
        try:
            resp = collision_service.screen_collisions(
                mode=ScreeningMode.SINGLE_VS_ALL,
                start_time=scan_ref_time,
                horizon_hours=horizon_hours,
                step_seconds=config.COLLISION_DEFAULT_STEP_SECONDS,
                threshold_km=config.COLLISION_DEFAULT_THRESHOLD_KM,
                target_norad_id=nid,
                limit=200,
                max_horizon_hours=config.COLLISION_BG_MAX_HORIZON_HOURS,
            )
            max_screened = max(max_screened, int(resp.summary.selected_objects))
            result = resp.summary
            if result.completeness == ScreeningCompleteness.FAILED:
                target_errors.append(f"NORAD {nid}: screening failed.")
                continue
            if (result.completeness != ScreeningCompleteness.COMPLETE or result.failed_objects
                    or result.failed_propagation_samples or result.refinement_failures
                    or result.unresolved_intervals or result.is_truncated or result.is_count_incomplete
                    or result.fully_screened_pairs < result.eligible_pairs or not result.eligible_pairs
                    or result.freshness.value != "fresh"):
                partial_or_incomplete = True
            events: List[ConjunctionEvent] = [
                e for e in resp.events if not e.has_passed and e.tca_utc > scan_ref_time
                and e.object_a.norad_cat_id not in stale and e.object_b.norad_cat_id not in stale
            ]
            if events:
                risk_resp = risk_service.assess_conjunctions_batch(
                    events=events,
                    summary=resp.summary,
                    reference_time=scan_ref_time,
                    sort_by_risk=False,
                )
                for ev, item in zip(events, risk_resp.assessments):
                    pair_lo = min(ev.object_a.norad_cat_id, ev.object_b.norad_cat_id)
                    pair_hi = max(ev.object_a.norad_cat_id, ev.object_b.norad_cat_id)
                    tca_bucket = int(ev.tca_utc.timestamp() // 120)
                    key = (pair_lo, pair_hi, tca_bucket)
                    remaining_s = max(0.0, (ev.tca_utc - scan_ref_time).total_seconds())
                    primary, secondary = ev.object_a, ev.object_b
                    if secondary.norad_cat_id == nid:
                        primary, secondary = secondary, primary
                    summary = SentinelEncounterSummary(
                        event_id=ev.event_id,
                        dataset_id=ev.dataset_id,
                        primary_norad_id=primary.norad_cat_id,
                        primary_name=primary.object_name,
                        secondary_norad_id=secondary.norad_cat_id,
                        secondary_name=secondary.object_name,
                        tca_utc=ev.tca_utc,
                        time_remaining_seconds=remaining_s,
                        miss_distance_km=float(ev.minimum_separation_km),
                        relative_velocity_km_s=float(ev.relative_speed_km_s),
                        risk_level=item.risk_classification.value,
                        risk_score=float(item.risk_score),
                        is_archived_demo=bool(config.KESSLER_OFFLINE_MODE and config.KESSLER_DEMO_REFERENCE_TIME is not None),
                    )
                    prev = dedup.get(key)
                    if prev is None or summary.miss_distance_km < prev.miss_distance_km:
                        dedup[key] = summary
        except Exception as exc:
            target_errors.append(f"NORAD {nid}: screening unavailable ({type(exc).__name__}).")

    if _stop_event.is_set():
        with _state_lock:
            _worker_state = SentinelWorkerState.STOPPED
        return []
    if (import_service.signature(imports) != import_service.signature(import_service.records())
            or (base_token is not None and base_token != satellite_service.get_dataset_cache_token())
            or catalog_refresh_service.get_refresh_status().catalog_version != catalog_ver
            or tuple(watchlist_snapshot) != watchlist_service.get_watchlist_snapshot()
            or _load_persisted_config()[3] != horizon_hours):
        dedup.clear()
        target_errors.append("Catalog or scan scope changed during scan. Results discarded.")
        request_consolidated_rescan()
    if stale:
        partial_or_incomplete = True

    completed_at = _now_fn()
    encounters = sorted(
        (e for e in dedup.values() if e.is_archived_demo or e.tca_utc > completed_at),
        key=lambda e: (e.miss_distance_km, e.tca_utc),
    )
    dur = max(0.001, _monotonic_fn() - t_start)

    perf_warn: Optional[str] = None
    if dur > scan_interval_seconds:
        perf_warn = (
            f"Scan duration ({dur:.1f}s) exceeded configured interval ({scan_interval_seconds:.1f}s); "
            f"missed intervals were consolidated."
        )

    with _state_lock:
        _last_scan_duration_seconds = dur
        _effective_interval_seconds = max(scan_interval_seconds, dur)
        _interval_performance_warning = perf_warn
        _screened_object_count = max_screened or refresh_status.record_count
        _active_catalog_version = catalog_ver
        if target_errors and not encounters and len(target_errors) == len(watchlist_snapshot):
            _consecutive_scan_failures += 1
            _latest_encounters = []
            _last_error = "; ".join(target_errors)[:500]
            _worker_state = SentinelWorkerState.FAILED
        else:
            _consecutive_scan_failures = 0
            _latest_encounters = encounters
            if target_errors or partial_or_incomplete or refresh_status.degraded:
                reason = "Stale imported data. Coverage incomplete." if stale else refresh_status.last_error
                _last_error = "; ".join(target_errors)[:500] if target_errors else reason or "Screening incomplete or data stale."
                _worker_state = SentinelWorkerState.DEGRADED
            else:
                _last_complete_scope = (tuple(watchlist_snapshot), horizon_hours, catalog_ver, import_service.signature(imports))
                _last_successful_scan_at = completed_at
                _last_error = None
                _worker_state = SentinelWorkerState.MONITORING

    complete = not (target_errors or partial_or_incomplete or refresh_status.degraded)
    if not target_errors:
        try:
            record_internal_alerts(encounters, refresh_status.data_freshness if complete else "incomplete")
        except Exception as exc:
            logger.warning("Internal alert recording failed: %s", exc)

    cb = _on_scan_completed_callback
    if cb is not None and complete and not _stop_event.is_set():
        try:
            cb(encounters)
        except Exception as exc:
            logger.warning("Sentinel scan-completed callback failed (%s).", type(exc).__name__)

    return encounters


def _run_scan_cycle(*, manual=False) -> List[SentinelEncounterSummary]:
    """Admit at most one scan. Concurrent manual requests share the current run."""
    global _worker_state, _last_error, _latest_encounters
    with _state_lock:
        if not _scan_lock.acquire(blocking=False):
            return []
        if manual and not (_worker_thread and _worker_thread.is_alive()):
            _stop_event.clear()
    try:
        if _stop_event.is_set():
            return []
        _, preset, interval_s, horizon_h = _load_persisted_config()
        if horizon_h not in _ALLOWED_HORIZONS or horizon_h > config.COLLISION_BG_MAX_HORIZON_HOURS:
            raise ValueError("Saved Sentinel horizon is unsupported by the current screening limits.")
        if not 1 <= interval_s <= 86400 or (
            preset == SentinelFrequencyPreset.CUSTOM and interval_s < config.SENTINEL_MIN_CUSTOM_INTERVAL_SECONDS
        ):
            raise ValueError("Saved Sentinel interval is outside the configured range.")
        return _execute_single_scan(
            horizon_hours=horizon_h,
            scan_interval_seconds=interval_s,
            watchlist_snapshot=watchlist_service.get_watchlist_snapshot(),
        )
    except Exception as exc:
        with _state_lock:
            _latest_encounters = []
            _worker_state = SentinelWorkerState.FAILED
            _last_error = f"Could not complete screening ({type(exc).__name__})."
        return []
    finally:
        _scan_lock.release()


def _worker_loop() -> None:
    global _worker_state, _next_scheduled_scan_at, _measured_interval_seconds
    previous_start = None
    try:
        while not _stop_event.is_set():
            enabled, _, _, _ = _load_persisted_config()
            if not enabled:
                break
            started = _monotonic_fn()
            with _state_lock:
                _next_scheduled_scan_at = None
                busy = _scan_lock.locked()
                if not busy:
                    if previous_start is not None:
                        _measured_interval_seconds = started - previous_start
                    previous_start = started
            if not busy:
                _run_scan_cycle()
            if _stop_event.is_set():
                break
            _, _, interval_s, _ = _load_persisted_config()
            if not 1 <= interval_s <= 86400:
                raise ValueError("Invalid saved scan interval")
            # Fixed start-to-start cadence. Skip elapsed ticks and leave a yield
            # between overrunning scans so manual operations can acquire capacity.
            elapsed = _monotonic_fn() - started
            delay = interval_s - elapsed if elapsed < interval_s else min(interval_s, 1.0)
            if busy:
                delay = min(interval_s, 1.0)
            with _state_lock:
                _next_scheduled_scan_at = _now_fn() + timedelta(seconds=delay)
            if _wakeup_event.wait(timeout=delay):
                _wakeup_event.clear()
    except Exception as exc:
        logger.error("Sentinel worker stopped (%s)", type(exc).__name__)
        with _state_lock:
            _worker_state = SentinelWorkerState.FAILED
    finally:
        with _state_lock:
            _next_scheduled_scan_at = None
            if _stop_event.is_set():
                _worker_state = SentinelWorkerState.STOPPED


def start_monitoring() -> SentinelStatusResponse:
    global _worker_thread, _worker_state, _measured_interval_seconds
    if not config.SENTINEL_ENABLED:
        raise RuntimeError("Sentinel monitoring is disabled via SENTINEL_ENABLED=0.")
    with _lifecycle_lock, _state_lock:
        if _worker_thread and _worker_thread.is_alive():
            if _stop_event.is_set():
                raise RuntimeError("Previous scan is stopping. Retry after it finishes.")
        else:
            if _stop_event.is_set() and _scan_lock.locked():
                raise RuntimeError("Previous manual scan is stopping.")
            _save_persisted_config(enabled=True)
            _stop_event.clear()
            _wakeup_event.clear()
            _measured_interval_seconds = None
            _worker_state = SentinelWorkerState.STARTING
            _worker_thread = threading.Thread(target=_worker_loop, name="kessler-sentinel-worker", daemon=True)
            _worker_thread.start()
    return get_status()


def _stop_worker(*, persist: bool) -> None:
    global _worker_thread, _worker_state, _next_scheduled_scan_at
    with _lifecycle_lock:
        with _state_lock:
            if persist:
                _save_persisted_config(enabled=False)
            _stop_event.set()
            _wakeup_event.set()
            th = _worker_thread
            _next_scheduled_scan_at = None
        if th and th.is_alive() and th is not threading.current_thread():
            th.join(timeout=5.0)
        with _state_lock:
            if not th or not th.is_alive():
                _worker_thread = None
            _worker_state = SentinelWorkerState.STOPPED


def stop_monitoring() -> SentinelStatusResponse:
    _stop_worker(persist=True)
    return get_status()


def scan_now() -> SentinelStatusResponse:
    if not config.SENTINEL_ENABLED:
        raise RuntimeError("Sentinel monitoring is disabled via SENTINEL_ENABLED=0.")
    _run_scan_cycle(manual=True)
    return get_status()


def update_config(req: SentinelConfigUpdateRequest) -> SentinelStatusResponse:
    if req.horizon_hours > config.COLLISION_BG_MAX_HORIZON_HOURS:
        raise ValueError("Horizon exceeds COLLISION_BG_MAX_HORIZON_HOURS.")
    if req.horizon_hours not in _ALLOWED_HORIZONS:
        raise ValueError("Horizon must be one of 24, 72, or 168 hours.")
    interval_s = _resolve_interval_seconds(req.frequency_preset, req.custom_interval_seconds)
    _save_persisted_config(
        preset=req.frequency_preset,
        interval_seconds=interval_s,
        horizon_hours=req.horizon_hours,
    )
    if _worker_thread is not None and _worker_thread.is_alive():
        request_consolidated_rescan()
    return get_status()


def restore_sentinel_on_startup() -> None:
    """Restore previously enabled Sentinel monitoring on backend startup."""
    if not config.SENTINEL_ENABLED:
        return
    from app.services import telegram_service

    def _safe_telegram_dispatch(encounters: List[SentinelEncounterSummary]) -> None:
        try:
            ref = catalog_refresh_service.get_refresh_status()
            telegram_service.enqueue_scan(encounters, freshness=ref.data_freshness)
        except Exception as exc:
            logger.warning("Telegram dispatch failed (%s). Monitoring continues.", type(exc).__name__)


    telegram_service.recover_interrupted_deliveries()
    set_on_scan_completed_callback(_safe_telegram_dispatch)
    catalog_refresh_service.set_on_catalog_changed_callback(lambda _ver, _cnt: request_consolidated_rescan())
    watchlist_service.set_on_watchlist_changed_callback(request_consolidated_rescan)
    catalog_refresh_service.sync_meta_from_loaded_cache(skip_db_load=config.skip_preload())
    enabled, _, _, _ = _load_persisted_config()
    if enabled:
        start_monitoring()


def shutdown_sentinel() -> None:
    """Leave the persisted monitoring preference intact for restart."""
    _stop_worker(persist=False)


def get_status() -> SentinelStatusResponse:
    enabled, preset, interval_s, horizon_h = _load_persisted_config()
    watchlist_snap = watchlist_service.get_watchlist_snapshot()
    refresh_status = catalog_refresh_service.get_refresh_status(last_successful_scan_at=_last_successful_scan_at)
    now = _now_fn()
    base = satellite_service.cached_selection()
    base_ids = {r.norad_cat_id for r in base}
    imports = import_service.records()
    extra = sum(r.norad_cat_id not in base_ids for r in imports)
    scope = (watchlist_snap, horizon_h, refresh_status.catalog_version, import_service.signature(imports))
    if (any(r.freshness.value == "stale" for r in imports)
            or any(entry.records and entry.is_expired for entry in satellite_service._cache.values())
            or refresh_status.data_freshness == "stale"):

        refresh_status = refresh_status.model_copy(update={"data_freshness": "stale", "degraded": True})

    with _state_lock:
        worker_alive = _worker_thread is not None and _worker_thread.is_alive()
        health = "healthy"
        if not config.SENTINEL_ENABLED:
            health = "disabled"
        elif _worker_state == SentinelWorkerState.STOPPED and not enabled:
            health = "stopped"
        elif _worker_state == SentinelWorkerState.FAILED:
            health = "failed"
        elif _worker_state == SentinelWorkerState.DEGRADED or refresh_status.degraded:
            health = "degraded"
        elif enabled and not worker_alive and _worker_state != SentinelWorkerState.SCANNING:
            health = "stopped"

        effective_screened = len(base) + extra
        return SentinelStatusResponse(
            sentinel_enabled=config.SENTINEL_ENABLED,
            worker_state=_worker_state,
            worker_health=health,
            monitoring_enabled=enabled,
            frequency_preset=preset,
            scan_interval_seconds=interval_s,
            effective_interval_seconds=_effective_interval_seconds,
            measured_interval_seconds=_measured_interval_seconds if enabled else None,
            interval_performance_warning=_interval_performance_warning,
            horizon_hours=horizon_h,
            last_scan_at=_last_scan_at,
            last_scan_complete=bool(_last_complete_scope == scope and health == "healthy"
                                    and _worker_state == SentinelWorkerState.MONITORING
                                    and not (_latest_encounters and all(
                                        not e.is_archived_demo and e.tca_utc <= now for e in _latest_encounters
                                    ))),
            last_successful_scan_at=_last_successful_scan_at,
            next_scheduled_scan_at=_next_scheduled_scan_at,
            last_scan_duration_seconds=_last_scan_duration_seconds,
            monitored_satellite_count=len(watchlist_snap),
            base_catalog_count=len(base),
            imported_count=extra,
            import_slots_used=len(imports),
            import_capacity=import_service.CAPACITY,
            screened_object_count=effective_screened,
            active_catalog_version=(catalog_refresh_service.compute_catalog_version(
                [*base, *(r for r in imports if r.norad_cat_id not in base_ids)]
            ) if imports else _active_catalog_version or refresh_status.catalog_version),
            screening_coverage_note=(
                f"Screens {len(watchlist_snap)} watchlisted satellite(s) against "
                f"{effective_screened} active catalog objects "
                f"(not the full orbital population)."
            ),
            encounters=[
                e if e.is_archived_demo else e.model_copy(update={
                    "time_remaining_seconds": (e.tca_utc - now).total_seconds()
                }) for e in _latest_encounters if (e.is_archived_demo or e.tca_utc > now)
                and (_last_complete_scope is None or _last_complete_scope == scope)
            ],
            last_error=_last_error,
            catalog_refresh=refresh_status,
        )
