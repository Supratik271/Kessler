"""Pydantic models for Kessler Sentinel (Steps 2–7)."""

from __future__ import annotations

from datetime import datetime
from enum import Enum
from typing import List, Optional

from pydantic import BaseModel, Field


class SentinelFrequencyPreset(str, Enum):
    ONE_MIN = "1m"
    FIVE_MIN = "5m"
    FIFTEEN_MIN = "15m"
    THIRTY_MIN = "30m"
    CUSTOM = "custom"


class SentinelWorkerState(str, Enum):
    STOPPED = "stopped"
    STARTING = "starting"
    MONITORING = "monitoring"
    SCANNING = "scanning"
    DEGRADED = "degraded"
    FAILED = "failed"


class CatalogRefreshStatusResponse(BaseModel):
    catalog_version: str
    data_source: str
    refresh_status: str
    data_freshness: str
    degraded: bool
    last_refresh_attempt_at: Optional[datetime] = None
    last_successful_refresh_at: Optional[datetime] = None
    next_eligible_refresh_at: Optional[datetime] = None
    latest_orbital_epoch: Optional[datetime] = None
    last_successful_scan_at: Optional[datetime] = None
    consecutive_failures: int = 0
    last_error: Optional[str] = None
    last_changed_count: int = 0
    record_count: int = 0
    refresh_interval_seconds: int


class WatchlistItemResponse(BaseModel):
    norad_cat_id: int
    object_name: str
    category: str
    added_at: datetime
    in_catalog: bool
    orbital_epoch: Optional[str] = None
    data_freshness: str = "unknown"
    monitoring_status: str = "ready"
    status_detail: Optional[str] = None


class WatchlistResponse(BaseModel):
    items: List[WatchlistItemResponse]
    count: int
    max_satellites: int


class WatchlistAddRequest(BaseModel):
    norad_cat_id: int = Field(..., gt=0, le=999999999, strict=True)


class SentinelEncounterSummary(BaseModel):
    event_id: str
    dataset_id: str
    primary_norad_id: int
    primary_name: str
    secondary_norad_id: int
    secondary_name: str
    tca_utc: datetime
    time_remaining_seconds: float
    miss_distance_km: float
    relative_velocity_km_s: float
    risk_level: str
    risk_score: float
    is_archived_demo: bool = False


class SentinelConfigUpdateRequest(BaseModel):
    frequency_preset: SentinelFrequencyPreset
    custom_interval_seconds: Optional[float] = Field(default=None, ge=1.0, le=86400.0, strict=True, allow_inf_nan=False)
    horizon_hours: float = Field(default=24.0)


class SentinelStatusResponse(BaseModel):
    sentinel_enabled: bool
    worker_state: SentinelWorkerState
    worker_health: str
    monitoring_enabled: bool
    frequency_preset: SentinelFrequencyPreset
    scan_interval_seconds: float
    effective_interval_seconds: Optional[float] = None
    measured_interval_seconds: Optional[float] = None
    interval_performance_warning: Optional[str] = None
    horizon_hours: float
    last_scan_at: Optional[datetime] = None
    last_scan_complete: bool = False
    last_successful_scan_at: Optional[datetime] = None
    next_scheduled_scan_at: Optional[datetime] = None
    last_scan_duration_seconds: Optional[float] = None
    monitored_satellite_count: int = 0
    base_catalog_count: int = 0
    imported_count: int = 0
    import_slots_used: int = 0
    import_capacity: int = 10
    screened_object_count: int = 0
    active_catalog_version: str = ""
    screening_coverage_note: str
    encounters: List[SentinelEncounterSummary] = Field(default_factory=list)
    last_error: Optional[str] = None
    catalog_refresh: CatalogRefreshStatusResponse


class TelegramConfigUpdateRequest(BaseModel):
    enabled: bool
    alert_risk_levels: List[str] = Field(default_factory=lambda: ["HIGH", "CRITICAL"])


class TelegramStatusResponse(BaseModel):
    configured: bool
    enabled: bool
    verified: bool
    chat_id: str = ""
    alert_risk_levels: List[str]
    last_delivery_status: Optional[str] = None
    last_delivery_at: Optional[datetime] = None
    last_error: Optional[str] = None
    total_alerts_sent: int = 0


class TelegramAlertRecord(BaseModel):
    alert_id: str
    encounter_key: str
    primary_norad_id: int
    primary_name: str
    secondary_norad_id: int
    secondary_name: str
    tca_utc: datetime
    miss_distance_km: float
    relative_velocity_km_s: float
    risk_level: str
    risk_score: float
    status: str
    attempts: int
    is_test: bool
    acknowledged: bool
    acknowledged_at: Optional[datetime] = None
    last_error: Optional[str] = None
    created_at: datetime
    sent_at: Optional[datetime] = None


class InternalDashboardAlert(BaseModel):
    freshness: str = "unknown"
    alert_id: str
    encounter_key: str
    event_id: str
    dataset_id: str
    primary_norad_id: int
    primary_name: str
    secondary_norad_id: int
    secondary_name: str
    tca_utc: datetime
    miss_distance_km: float
    relative_velocity_km_s: float
    risk_level: str
    risk_score: float
    is_archived_demo: bool = False
    acknowledged: bool = False
    acknowledged_at: Optional[datetime] = None
    created_at: datetime


class SentinelManualManeuverRequest(BaseModel):
    event_id: str = Field(..., min_length=1, max_length=128)
    dataset_id: str = Field(..., min_length=1, max_length=64)
    target_norad_id: int = Field(..., gt=0)
    lead_time_seconds: float = Field(..., gt=0.0, le=604800.0)
    delta_v_magnitude_m_s: Optional[float] = Field(default=None, ge=0.0, le=50.0)
    direction: Optional[str] = Field(default="along_track")
    radial_m_s: float = Field(default=0.0, ge=-50.0, le=50.0)
    along_track_m_s: float = Field(default=0.0, ge=-50.0, le=50.0)
    cross_track_m_s: float = Field(default=0.0, ge=-50.0, le=50.0)
    run_secondary_screening: bool = True


class SentinelManualManeuverResponse(BaseModel):
    event_id: str
    dataset_id: str
    target_norad_id: int
    original_miss_distance_km: float
    modified_miss_distance_km: float
    miss_distance_delta_km: float
    original_tca_utc: datetime
    modified_tca_utc: datetime
    tca_shift_seconds: float
    delta_v_magnitude_m_s: float
    delta_v_rtn_m_s: List[float]
    lead_time_seconds: float
    secondary_screening_performed: bool
    secondary_conjunctions_count: Optional[int] = None
    secondary_screening_status: str
    recommendation_note: str
    scientific_disclaimer: str
