"""Bounded performance benchmark for Kessler Sentinel SINGLE_VS_ALL screening."""

from __future__ import annotations

import os
import sys
import tempfile
import time
import tracemalloc
from datetime import datetime, timezone
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BACKEND_DIR))

tmp_dir = tempfile.mkdtemp(prefix="kessler_sentinel_bench_")
os.environ.setdefault("KESSLER_CACHE_DB_PATH", str(BACKEND_DIR / "data" / "kessler_expanded_master.db"))
os.environ["SENTINEL_DB_PATH"] = str(Path(tmp_dir) / "sentinel_bench.db")
os.environ["KESSLER_OFFLINE_MODE"] = "1"
os.environ["KESSLER_DEMO_REFERENCE_TIME"] = "2026-12-08T18:42:59Z"
os.environ["STARLINK_SAMPLE_SIZE"] = "500"
os.environ["CATALOG_MAX_OBJECTS"] = "2000"
os.environ["CATALOG_SELECTION_STRATEGY"] = "deterministic_nested"

from app.services import collision_service, satellite_service, sentinel_service, watchlist_service


def _process_rss_mb() -> float:
    try:
        import psutil  # type: ignore

        return psutil.Process(os.getpid()).memory_info().rss / (1024 * 1024)
    except Exception:
        return 0.0


def main() -> None:
    satellite_service.load_persisted_cache()
    all_recs, _, _ = satellite_service.get_all_satellites()
    summary = satellite_service.get_summary()
    print(f"Master records: {summary['total_tracked']}, loaded: {len(all_recs)}")

    # Select 1 ISS + up to 2 Starlink satellites present in catalog
    targets = [r.norad_cat_id for r in all_recs if r.category.value in ("iss", "starlink")][:3]
    for nid in targets:
        watchlist_service.add_to_watchlist(nid)

    collision_service.clear_collision_cache()
    tracemalloc.start()
    t0 = time.perf_counter()
    st_cold = sentinel_service.scan_now()
    cold_s = time.perf_counter() - t0
    _, peak_traced = tracemalloc.get_traced_memory()
    tracemalloc.stop()

    t1 = time.perf_counter()
    st_warm = sentinel_service.scan_now()
    warm_s = time.perf_counter() - t1

    print(
        f"Watchlist={len(targets)} ({targets}), Horizon={st_cold.horizon_hours}h, "
        f"ScreenedObjects={st_cold.screened_object_count}, Encounters={len(st_cold.encounters)}"
    )
    print(
        f"ColdScan={cold_s:.3f}s, WarmScan={warm_s:.3f}s, "
        f"PeakTracedMB={peak_traced / (1024 * 1024):.2f}, ProcessRSS_MB={_process_rss_mb():.2f}"
    )
    print(f"WorkerState={st_warm.worker_state.value}, Health={st_warm.worker_health}")


if __name__ == "__main__":
    main()
