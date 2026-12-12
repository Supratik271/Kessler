"""FastAPI router for Kessler Sentinel 24/7 early-warning & watchlist endpoints."""

from __future__ import annotations

from typing import List

from fastapi import APIRouter, Depends, HTTPException, Query

from app import config
from app.models.satellite import SatelliteRecord
from app.models.sentinel import (
    CatalogRefreshStatusResponse,
    InternalDashboardAlert,
    SentinelConfigUpdateRequest,
    SentinelManualManeuverRequest,
    SentinelManualManeuverResponse,
    SentinelStatusResponse,
    TelegramAlertRecord,
    TelegramConfigUpdateRequest,
    TelegramStatusResponse,
    WatchlistAddRequest,
    WatchlistResponse,
)
from app.services import (
    catalog_refresh_service,
    import_service,
    sentinel_maneuver_service,
    sentinel_service,
    telegram_service,
    watchlist_service,
)

router = APIRouter(prefix="/api/sentinel", tags=["Sentinel"])


def _require_sentinel_enabled() -> None:
    if not config.SENTINEL_ENABLED:
        raise HTTPException(
            status_code=503,
            detail="Kessler Sentinel is disabled on this server (SENTINEL_ENABLED=0).",
        )


@router.get("/status", response_model=SentinelStatusResponse, dependencies=[Depends(_require_sentinel_enabled)])
def get_sentinel_status() -> SentinelStatusResponse:
    return sentinel_service.get_status()


@router.post("/start", response_model=SentinelStatusResponse, dependencies=[Depends(_require_sentinel_enabled)])
def start_sentinel() -> SentinelStatusResponse:
    try:
        return sentinel_service.start_monitoring()
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@router.post("/stop", response_model=SentinelStatusResponse, dependencies=[Depends(_require_sentinel_enabled)])
def stop_sentinel() -> SentinelStatusResponse:
    return sentinel_service.stop_monitoring()


@router.post("/scan-now", response_model=SentinelStatusResponse, dependencies=[Depends(_require_sentinel_enabled)])
def scan_now() -> SentinelStatusResponse:
    try:
        return sentinel_service.scan_now()
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@router.post("/config", response_model=SentinelStatusResponse, dependencies=[Depends(_require_sentinel_enabled)])
def update_sentinel_config(req: SentinelConfigUpdateRequest) -> SentinelStatusResponse:
    try:
        return sentinel_service.update_config(req)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.get("/catalog/status", response_model=CatalogRefreshStatusResponse, dependencies=[Depends(_require_sentinel_enabled)])
def get_catalog_refresh_status() -> CatalogRefreshStatusResponse:
    return catalog_refresh_service.sync_meta_from_loaded_cache()


@router.post("/catalog/refresh", response_model=CatalogRefreshStatusResponse, dependencies=[Depends(_require_sentinel_enabled)])
def trigger_catalog_refresh(force: bool = Query(default=False)) -> CatalogRefreshStatusResponse:
    if force and config.KESSLER_DISABLE_FORCE_REFRESH:
        raise HTTPException(
            status_code=403,
            detail="Force refresh is disabled in public deployment mode.",
        )
    return catalog_refresh_service.refresh_catalog_if_due(force=force)


@router.get("/watchlist", response_model=WatchlistResponse, dependencies=[Depends(_require_sentinel_enabled)])
def get_watchlist() -> WatchlistResponse:
    return watchlist_service.get_watchlist()


@router.post("/watchlist", response_model=WatchlistResponse, dependencies=[Depends(_require_sentinel_enabled)])
def add_to_watchlist(req: WatchlistAddRequest) -> WatchlistResponse:
    try:
        return watchlist_service.add_to_watchlist(req.norad_cat_id)
    except watchlist_service.WatchlistError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc


@router.delete("/watchlist/{norad_cat_id}", response_model=WatchlistResponse, dependencies=[Depends(_require_sentinel_enabled)])
def remove_from_watchlist(norad_cat_id: int) -> WatchlistResponse:
    try:
        return watchlist_service.remove_from_watchlist(norad_cat_id)
    except watchlist_service.WatchlistError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc


def _require_import_access() -> None:
    _require_sentinel_enabled()
    if not config.KESSLER_DEMO_ACCESS_CODE:
        raise HTTPException(503, "Server access code required for imports.")


@router.post("/imports/{norad}", response_model=SatelliteRecord, dependencies=[Depends(_require_import_access)])
def import_object(norad: int):
    try:
        return import_service.add(norad)
    except import_service.ImportFailure as exc:
        raise HTTPException(exc.status, str(exc)) from exc


@router.delete("/imports/{norad}", dependencies=[Depends(_require_import_access)])
def remove_import(norad: int):
    try:
        import_service.remove(norad)
        return {"removed": norad}
    except import_service.ImportFailure as exc:
        raise HTTPException(exc.status, str(exc)) from exc


def _require_telegram_access() -> None:
    _require_sentinel_enabled()
    # The API middleware validates X-Kessler-Demo-Code whenever configured.
    if not config.KESSLER_DEMO_ACCESS_CODE:
        raise HTTPException(503, "Configure KESSLER_DEMO_ACCESS_CODE to manage Telegram.")


@router.get("/telegram", response_model=TelegramStatusResponse, dependencies=[Depends(_require_telegram_access)])
def get_telegram_status() -> TelegramStatusResponse:
    return telegram_service.get_telegram_status()


@router.post("/telegram/config", response_model=TelegramStatusResponse, dependencies=[Depends(_require_telegram_access)])
def update_telegram_config(req: TelegramConfigUpdateRequest) -> TelegramStatusResponse:
    try:
        return telegram_service.update_telegram_config(req)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.post("/telegram/test", response_model=TelegramAlertRecord, dependencies=[Depends(_require_telegram_access)])
def send_telegram_test() -> TelegramAlertRecord:
    try:
        return telegram_service.send_test_notification()
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.get("/alerts", response_model=List[TelegramAlertRecord], dependencies=[Depends(_require_telegram_access)])
def list_alerts(limit: int = Query(default=50, ge=1, le=200)) -> List[TelegramAlertRecord]:
    return telegram_service.get_alert_history(limit=limit)


@router.post("/alerts/{alert_id}/acknowledge", response_model=TelegramAlertRecord, dependencies=[Depends(_require_telegram_access)])
def acknowledge_alert(alert_id: str) -> TelegramAlertRecord:
    try:
        return telegram_service.acknowledge_alert(alert_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.get("/internal-alerts", response_model=List[InternalDashboardAlert], dependencies=[Depends(_require_sentinel_enabled)])
def list_internal_alerts(limit: int = Query(default=50, ge=1, le=200)) -> List[InternalDashboardAlert]:
    return sentinel_service.get_internal_alerts(limit=limit)


@router.post("/internal-alerts/{alert_id}/acknowledge", response_model=InternalDashboardAlert, dependencies=[Depends(_require_sentinel_enabled)])
def acknowledge_internal_alert(alert_id: str) -> InternalDashboardAlert:
    try:
        return sentinel_service.acknowledge_internal_alert(alert_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.post("/maneuver/test", response_model=SentinelManualManeuverResponse, dependencies=[Depends(_require_sentinel_enabled)])
def test_sentinel_maneuver(req: SentinelManualManeuverRequest) -> SentinelManualManeuverResponse:
    try:
        return sentinel_maneuver_service.test_manual_maneuver(req)
    except sentinel_maneuver_service.SentinelManeuverValidationError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
