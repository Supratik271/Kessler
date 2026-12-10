"""
FastAPI router for satellite endpoints.

All satellite-related routes are grouped here and mounted on the main app
under the ``/api`` prefix.
"""

from typing import Optional

from fastapi import APIRouter, HTTPException, Query

from app import config as app_config
from app.models.satellite import (
    DataFreshness,
    SatelliteListResponse,
    SatelliteRecord,
    SatelliteSummaryResponse,
)
from app.services import satellite_service

router = APIRouter(prefix="/api/satellites", tags=["Satellites"])


# ---------------------------------------------------------------------------
# GET /api/satellites/summary
# NOTE: This route MUST be declared before /{norad_id} so FastAPI does not
#       try to interpret "summary" as a NORAD ID.
# ---------------------------------------------------------------------------

@router.get(
    "/summary",
    response_model=SatelliteSummaryResponse,
    summary="Dataset summary",
    description="Returns counts of tracked objects by category and the last retrieval time.",
)
def get_summary():
    # Make sure data is loaded (uses cache if available)
    _, all_warnings, _ = satellite_service.get_all_satellites()
    summary = satellite_service.get_summary()
    return SatelliteSummaryResponse(
        **summary,
        data_source_status=satellite_service.get_data_source_status(),
        offline_mode=satellite_service._is_offline_mode(),
        warnings=all_warnings,
    )


# ---------------------------------------------------------------------------
# GET /api/satellites
# ---------------------------------------------------------------------------

@router.get(
    "",
    response_model=SatelliteListResponse,
    summary="List satellites",
    description=(
        "Returns satellite records with optional filtering by category "
        "(iss / starlink / debris) and a limit on the number of records."
    ),
)
def list_satellites(
    category: Optional[str] = Query(
        None,
        description="Filter by category: iss, starlink, or debris",
    ),
    limit: Optional[int] = Query(
        None,
        ge=1,
        description="Maximum number of records to return",
    ),
    force_refresh: bool = Query(
        False,
        description="Force a data refresh (subject to 2-hour minimum interval)",
    ),
):
    if force_refresh and app_config.KESSLER_DISABLE_FORCE_REFRESH:
        raise HTTPException(
            status_code=403,
            detail="Public force_refresh is disabled in restricted deployment mode.",
        )
    records, warnings, freshness = satellite_service.get_all_satellites(
        category=category,
        limit=limit,
        force=force_refresh,
    )
    return SatelliteListResponse(
        total=len(records),
        satellites=records,
        last_retrieved_at=satellite_service.get_last_retrieved_at(),
        cache_status=freshness,
        data_source_status=satellite_service.get_data_source_status(category=category),
        offline_mode=satellite_service._is_offline_mode(),
        warnings=warnings,
    )


# ---------------------------------------------------------------------------
# GET /api/satellites/{norad_id}
# ---------------------------------------------------------------------------

@router.get(
    "/{norad_id}",
    response_model=SatelliteRecord,
    summary="Get satellite by NORAD ID",
    description="Returns the details for a single satellite identified by its NORAD catalog number.",
    responses={
        404: {"description": "Satellite not found"},
    },
)
def get_satellite(norad_id: int):
    # Make sure data is loaded first
    satellite_service.get_all_satellites()

    record = satellite_service.get_satellite_by_norad_id(norad_id)
    if record is None:
        raise HTTPException(
            status_code=404,
            detail=f"No satellite found with NORAD catalog ID {norad_id}.",
        )
    return record
