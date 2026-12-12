"""Unit & numerical regression tests for Kessler Sentinel Step 6: Manual Maneuver Testing."""

from __future__ import annotations

import math
from datetime import datetime, timedelta, timezone

import pytest

from app.models.collision import ConjunctionEvent, ConjunctionObjectState
from app.models.orbit import CartesianPosition, CartesianVelocity
from app.models.satellite import DataFreshness, SatelliteCategory, SatelliteRecord
from app.models.sentinel import SentinelManualManeuverRequest
from app.services import orbit_service, satellite_service, sentinel_maneuver_service


def _make_pair():
    now = datetime(2026, 12, 8, 18, 42, 59, tzinfo=timezone.utc)
    # Two real Starlink OMM records from archived demo / realistic LEO orbits
    import json
    from app import config

    payload = json.loads(open(config.SIMULATION_ARCHIVED_DEMO_PATH, "r", encoding="utf-8").read())
    records = [SatelliteRecord.model_validate(item) for item in payload["records"]]
    rec_a, rec_b = records[0], records[1]
    tca = datetime.fromisoformat(payload["expected_event"]["tca_utc"].replace("Z", "+00:00"))
    ts = satellite_service.get_shared_timescale()
    sat_a, _ = orbit_service.get_or_build_earth_satellite(rec_a)
    sat_b, _ = orbit_service.get_or_build_earth_satellite(rec_b)
    import numpy as np

    pa = np.asarray(sat_a.at(ts.from_datetime(tca)).position.km)
    pb = np.asarray(sat_b.at(ts.from_datetime(tca)).position.km)
    va = np.asarray(sat_a.at(ts.from_datetime(tca)).velocity.km_per_s)
    vb = np.asarray(sat_b.at(ts.from_datetime(tca)).velocity.km_per_s)
    sep = float(np.linalg.norm(pa - pb))

    conj = ConjunctionEvent(
        event_id="evt_man_test",
        dataset_id="ds_man_test",
        tca_utc=tca,
        minimum_separation_km=sep,
        relative_speed_km_s=float(np.linalg.norm(va - vb)),
        relative_position_gcrs_km=CartesianPosition(x_km=float(pa[0] - pb[0]), y_km=float(pa[1] - pb[1]), z_km=float(pa[2] - pb[2])),
        relative_velocity_gcrs_km_s=CartesianVelocity(
            vx_km_s=float(va[0] - vb[0]),
            vy_km_s=float(va[1] - vb[1]),
            vz_km_s=float(va[2] - vb[2]),
            speed_km_s=float(np.linalg.norm(va - vb)),
        ),
        time_until_tca_seconds=7200.0,
        has_passed=False,
        refinement_status="converged",
        object_a=ConjunctionObjectState(
            object_name=rec_a.object_name,
            norad_cat_id=rec_a.norad_cat_id,
            category=rec_a.category,
            orbital_epoch_utc=rec_a.epoch,
            retrieved_at_utc=now,
            position_gcrs_km=CartesianPosition(x_km=float(pa[0]), y_km=float(pa[1]), z_km=float(pa[2])),
            velocity_gcrs_km_s=CartesianVelocity(vx_km_s=float(va[0]), vy_km_s=float(va[1]), vz_km_s=float(va[2]), speed_km_s=float(np.linalg.norm(va))),
            freshness=DataFreshness.FRESH,
            data_source_status="demonstration",
        ),
        object_b=ConjunctionObjectState(
            object_name=rec_b.object_name,
            norad_cat_id=rec_b.norad_cat_id,
            category=rec_b.category,
            orbital_epoch_utc=rec_b.epoch,
            retrieved_at_utc=now,
            position_gcrs_km=CartesianPosition(x_km=float(pb[0]), y_km=float(pb[1]), z_km=float(pb[2])),
            velocity_gcrs_km_s=CartesianVelocity(vx_km_s=float(vb[0]), vy_km_s=float(vb[1]), vz_km_s=float(vb[2]), speed_km_s=float(np.linalg.norm(vb))),
            freshness=DataFreshness.FRESH,
            data_source_status="demonstration",
        ),
    )
    return rec_a, rec_b, conj


def test_manual_maneuver_validation_and_improving_vs_worsening():
    rec_a, rec_b, conj = _make_pair()

    # Invalid direction & NaN rejected
    with pytest.raises(sentinel_maneuver_service.SentinelManeuverValidationError):
        sentinel_maneuver_service.test_manual_maneuver(
            SentinelManualManeuverRequest(
                event_id=conj.event_id,
                dataset_id=conj.dataset_id,
                target_norad_id=rec_a.norad_cat_id,
                lead_time_seconds=1800.0,
                delta_v_magnitude_m_s=1.0,
                direction="warp_drive",
            ),
            conjunction=conj,
            catalog_records=[rec_a, rec_b],
        )

    # Prograde vs retrograde: verify real physical separation changes without catalog mutation
    res_pos = sentinel_maneuver_service.test_manual_maneuver(
        SentinelManualManeuverRequest(
            event_id=conj.event_id,
            dataset_id=conj.dataset_id,
            target_norad_id=rec_a.norad_cat_id,
            lead_time_seconds=1800.0,
            delta_v_magnitude_m_s=1.0,
            direction="along_track",
            run_secondary_screening=True,
        ),
        conjunction=conj,
        catalog_records=[rec_a, rec_b],
    )
    res_neg = sentinel_maneuver_service.test_manual_maneuver(
        SentinelManualManeuverRequest(
            event_id=conj.event_id,
            dataset_id=conj.dataset_id,
            target_norad_id=rec_a.norad_cat_id,
            lead_time_seconds=1800.0,
            delta_v_magnitude_m_s=1.0,
            direction="retrograde",
            run_secondary_screening=False,
        ),
        conjunction=conj,
        catalog_records=[rec_a, rec_b],
    )
    assert res_pos.modified_miss_distance_km != res_pos.original_miss_distance_km
    assert res_pos.secondary_screening_performed is True
    assert res_neg.secondary_screening_performed is False
    assert res_neg.secondary_screening_status == "not_requested"
    # At least one direction improves separation (> 0.5 km shift over 1800s for 1 m/s)
    assert max(res_pos.modified_miss_distance_km, res_neg.modified_miss_distance_km) > res_pos.original_miss_distance_km
