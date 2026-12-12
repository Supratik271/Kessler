"""
Pydantic models for satellite orbital data.

Each record mirrors the OMM (Orbit Mean-elements Message) fields returned by
the CelesTrak GP API in CSV format, plus Kessler-specific metadata fields
(retrieval timestamp, source, freshness, etc.).
"""

from datetime import datetime
from enum import Enum
from typing import Any, Dict, Optional

from pydantic import BaseModel, Field


# ---------------------------------------------------------------------------
# Enumerations
# ---------------------------------------------------------------------------

class SatelliteCategory(str, Enum):
    """High-level category we assign to each tracked object."""
    ISS = "iss"
    STARLINK = "starlink"
    DEBRIS = "debris"
    PAYLOAD = "payload"


class DataFreshness(str, Enum):
    """Indicates how trustworthy the cached data is."""
    FRESH = "fresh"       # Within the cache window
    STALE = "stale"       # Cache expired but we served old data after a failed refresh
    UNKNOWN = "unknown"   # First load / no timestamp available


class DataSourceStatus(str, Enum):
    LIVE = "live"
    PERSISTED = "persisted"
    STALE = "stale"
    DEMONSTRATION = "demonstration"
    UNAVAILABLE = "unavailable"


# ---------------------------------------------------------------------------
# Core satellite model
# ---------------------------------------------------------------------------

class SatelliteRecord(BaseModel):
    """
    Represents a single satellite / debris object with its orbital elements.

    Identification fields come directly from the OMM CSV.  Orbital elements
    use Python float / Optional[float] so that missing values are explicit
    rather than silently zero.
    """

    # --- Identification ---------------------------------------------------
    object_name: str = Field(..., description="Satellite / debris common name")
    norad_cat_id: int = Field(
        ...,
        description="NORAD catalog number (supports 6+ digit modern IDs)",
    )
    object_id: Optional[str] = Field(
        None,
        description="International designator (e.g. 1998-067A)",
    )
    category: SatelliteCategory = Field(
        ...,
        description="Kessler-assigned category: iss / starlink / debris",
    )

    # --- Orbital elements (from OMM CSV) -----------------------------------
    epoch: Optional[str] = Field(
        None,
        description="Epoch of the orbital elements (ISO 8601 string from provider)",
    )
    inclination: Optional[float] = Field(None, description="Inclination (degrees)")
    eccentricity: Optional[float] = Field(None, description="Eccentricity")
    ra_of_asc_node: Optional[float] = Field(
        None, description="Right ascension of the ascending node (degrees)"
    )
    arg_of_pericenter: Optional[float] = Field(
        None, description="Argument of pericenter (degrees)"
    )
    mean_anomaly: Optional[float] = Field(None, description="Mean anomaly (degrees)")
    mean_motion: Optional[float] = Field(
        None, description="Mean motion (revolutions per day)"
    )
    bstar: Optional[float] = Field(
        None,
        description="BSTAR drag term (1/Earth radii) — may be absent for some objects",
    )

    # --- Data / provenance metadata ----------------------------------------
    retrieved_at: datetime = Field(
        ...,
        description="UTC timestamp when our backend downloaded this record",
    )
    source_provider: str = Field(
        default="celestrak",
        description="Data provider identifier",
    )
    source_category: str = Field(
        ...,
        description="CelesTrak query category used to fetch this record",
    )
    freshness: DataFreshness = Field(
        default=DataFreshness.FRESH,
        description="Whether the cached record is still considered fresh",
    )
    skyfield_valid: bool = Field(
        default=False,
        description="Whether EarthSatellite.from_omm() successfully validated this record",
    )

    # --- Raw OMM record (preserved for Skyfield) ---------------------------
    imported: bool = False
    object_type: Optional[str] = None
    operational_status: Optional[str] = None
    raw_omm: Dict[str, Any] = Field(
        default_factory=dict,
        description="Complete original OMM CSV row as a dict, kept for Skyfield parsing",
    )

    model_config = {
        "json_schema_extra": {
            "examples": [
                {
                    "object_name": "ISS (ZARYA)",
                    "norad_cat_id": 25544,
                    "object_id": "1998-067A",
                    "category": "iss",
                    "epoch": "2024-01-15T12:00:00.000",
                    "inclination": 51.6435,
                    "eccentricity": 0.0006,
                    "ra_of_asc_node": 200.123,
                    "arg_of_pericenter": 50.456,
                    "mean_anomaly": 310.789,
                    "mean_motion": 15.5,
                    "bstar": 0.0001,
                    "retrieved_at": "2024-01-15T14:30:00Z",
                    "source_provider": "celestrak",
                    "source_category": "CATNR_25544",
                    "freshness": "fresh",
                    "raw_omm": {},
                }
            ]
        }
    }


# ---------------------------------------------------------------------------
# API response models
# ---------------------------------------------------------------------------

class SatelliteListResponse(BaseModel):
    """Response envelope for the satellite list endpoint."""
    total: int = Field(..., description="Total records matching the query")
    satellites: list[SatelliteRecord]
    last_retrieved_at: Optional[datetime] = Field(
        None, description="Most recent successful retrieval timestamp (UTC)"
    )
    cache_status: DataFreshness = Field(
        default=DataFreshness.UNKNOWN,
        description="Overall freshness of the returned dataset",
    )
    data_source_status: str = Field(
        default="unknown",
        description="Origin status: live, persisted, stale, demonstration, or unavailable",
    )
    offline_mode: bool = Field(
        default=False,
        description="Whether offline demonstration mode is active",
    )
    warnings: list[str] = Field(
        default_factory=list,
        description="Any data-source or staleness warnings",
    )


class SatelliteSummaryResponse(BaseModel):
    """Response envelope for the summary endpoint."""
    total_tracked: int
    iss_count: int
    starlink_count: int
    payload_count: int = 0
    debris_count: int
    last_retrieved_at: Optional[datetime] = None
    data_source_status: str = "unknown"
    offline_mode: bool = False
    warnings: list[str] = Field(default_factory=list)


class HealthResponse(BaseModel):
    """Response envelope for the root health-check endpoint."""
    application: str = "Kessler"
    status: str = "operational"
    version: str
