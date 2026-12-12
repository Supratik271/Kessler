"""
Kessler configuration module.

Loads settings from environment variables (or a .env file) and provides
sensible defaults. All tuneable knobs live here so the rest of the code
never hard-codes magic values.
"""

import math
import os
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit
from dotenv import load_dotenv

# Load .env file if present (won't override existing env vars)
load_dotenv(Path(__file__).resolve().parents[1] / ".env")
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()


def _parse_int_env(name: str, default: str, minimum: int, maximum: int | None = None) -> int:
    raw = os.getenv(name, default)
    try:
        value = int(raw)
    except (TypeError, ValueError):
        raise ValueError(f"Invalid integer for {name}") from None
    if value < minimum or (maximum is not None and value > maximum):
        raise ValueError(f"{name} must be >= {minimum}" + (f" and <= {maximum}" if maximum is not None else ""))
    return value


def _parse_float_env(name: str, default: str, minimum: float, exclusive_min: bool = False) -> float:
    raw = os.getenv(name, default)
    try:
        value = float(raw)
    except (TypeError, ValueError):
        raise ValueError(f"Invalid float for {name}") from None
    if not math.isfinite(value):
        raise ValueError(f"{name} must be finite")
    if (exclusive_min and value <= minimum) or (not exclusive_min and value < minimum):
        op = ">" if exclusive_min else ">="
        raise ValueError(f"{name} must be {op} {minimum}")
    return value


def _parse_bool_env(name: str, default: str = "0") -> bool:
    raw = os.getenv(name, default).strip().lower()
    if raw in {"1", "true", "yes", "on"}:
        return True
    if raw in {"0", "false", "no", "off"}:
        return False
    if name.startswith("AI_"):
        # Fail closed here. llm_config_service validates the original environment
        # and reports invalid provider settings without stopping orbital services.
        return False
    raise ValueError(f"Invalid boolean for {name}")


def _resolve_db_path(raw: str) -> str:
    if not raw.strip():
        raise ValueError("KESSLER_CACHE_DB_PATH and SENTINEL_DB_PATH cannot be blank")
    candidate = Path(raw)
    if candidate.is_absolute():
        return str(candidate)
    backend_root = Path(__file__).resolve().parent.parent
    return str((backend_root / candidate).resolve())


def _parse_optional_utc_env(name: str) -> datetime | None:
    raw = os.getenv(name, "").strip()
    if not raw:
        return None
    cleaned = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
    try:
        parsed = datetime.fromisoformat(cleaned)
    except ValueError:
        raise ValueError(f"Invalid ISO-8601 timestamp for {name}") from None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError(f"{name} must be timezone-aware")
    return parsed.astimezone(timezone.utc)


def skip_preload() -> bool:
    return _parse_bool_env("KESSLER_SKIP_PRELOAD")


def _validate_url(name: str, value: str, *, origin: bool = False) -> None:
    try:
        url = urlsplit(value)
        if (url.scheme in {"http", "https"} and url.hostname and url.port != 0
                and url.username is None and not url.query and not url.fragment
                and not any(c.isspace() or c == "\\" for c in value)
                and (not origin or not url.path)):
            return
    except ValueError:
        pass
    raise ValueError(f"{name} requires an HTTP(S) {'origin without a path' if origin else 'URL'} without credentials, query or fragment")


def validate_config() -> None:
    skip_preload()
    if KESSLER_REQUIRE_AUTH and not KESSLER_DEMO_ACCESS_CODE:
        raise ValueError("Set KESSLER_DEMO_ACCESS_CODE when KESSLER_REQUIRE_AUTH is enabled")
    if not KESSLER_DEMO_ACCESS_CODE.isascii():
        raise ValueError("KESSLER_DEMO_ACCESS_CODE must use ASCII for HTTP headers")
    _validate_url("CELESTRAK_BASE_URL", CELESTRAK_BASE_URL)
    if SENTINEL_PUBLIC_APP_URL:
        _validate_url("SENTINEL_PUBLIC_APP_URL", SENTINEL_PUBLIC_APP_URL)
    if not KESSLER_CORS_ORIGINS:
        raise ValueError("KESSLER_CORS_ORIGINS must include an origin")
    for origin in KESSLER_CORS_ORIGINS:
        if origin != "*" or len(KESSLER_CORS_ORIGINS) != 1 or KESSLER_DEMO_ACCESS_CODE:
            _validate_url("KESSLER_CORS_ORIGINS", origin, origin=True)
    if not SENTINEL_ALERT_RISK_LEVELS or set(SENTINEL_ALERT_RISK_LEVELS) - {"LOW", "MODERATE", "HIGH", "CRITICAL"}:
        raise ValueError("SENTINEL_ALERT_RISK_LEVELS requires LOW, MODERATE, HIGH or CRITICAL")
    if SENTINEL_DEFAULT_HORIZON_HOURS not in (24, 72, 168) or SENTINEL_DEFAULT_HORIZON_HOURS > COLLISION_BG_MAX_HORIZON_HOURS:
        raise ValueError("SENTINEL_DEFAULT_HORIZON_HOURS must be 24, 72 or 168 within COLLISION_BG_MAX_HORIZON_HOURS")
    if max(SENTINEL_DEFAULT_SCAN_INTERVAL_SECONDS, SENTINEL_MIN_CUSTOM_INTERVAL_SECONDS) > 86400:
        raise ValueError("SENTINEL_DEFAULT_SCAN_INTERVAL_SECONDS and SENTINEL_MIN_CUSTOM_INTERVAL_SECONDS cannot exceed 86400")
    if SENTINEL_DEFAULT_SCAN_INTERVAL_SECONDS not in SENTINEL_PRESETS and SENTINEL_DEFAULT_SCAN_INTERVAL_SECONDS < SENTINEL_MIN_CUSTOM_INTERVAL_SECONDS:
        raise ValueError("SENTINEL_DEFAULT_SCAN_INTERVAL_SECONDS below SENTINEL_MIN_CUSTOM_INTERVAL_SECONDS")
    if ORBIT_DEFAULT_DURATION_HOURS > ORBIT_MAX_DURATION_HOURS:
        raise ValueError("ORBIT_DEFAULT_DURATION_HOURS cannot exceed ORBIT_MAX_DURATION_HOURS")
    if ORBIT_MIN_STEP_SECONDS > ORBIT_MAX_STEP_SECONDS:
        raise ValueError("ORBIT_MIN_STEP_SECONDS cannot exceed ORBIT_MAX_STEP_SECONDS")
    if not (ORBIT_MIN_STEP_SECONDS <= ORBIT_DEFAULT_STEP_SECONDS <= ORBIT_MAX_STEP_SECONDS):
        raise ValueError("ORBIT_DEFAULT_STEP_SECONDS must be within [ORBIT_MIN_STEP_SECONDS, ORBIT_MAX_STEP_SECONDS]")
    if ORBIT_POSITIONS_DEFAULT_LIMIT > ORBIT_POSITIONS_MAX_LIMIT:
        raise ValueError("ORBIT_POSITIONS_DEFAULT_LIMIT cannot exceed ORBIT_POSITIONS_MAX_LIMIT")
    if COLLISION_MAX_HORIZON_HOURS > 168:
        raise ValueError("COLLISION_MAX_HORIZON_HOURS cannot exceed 168")
    if COLLISION_BG_MAX_HORIZON_HOURS > 168.0 or COLLISION_BG_MAX_HORIZON_HOURS < COLLISION_MAX_HORIZON_HOURS:
        raise ValueError(
            "COLLISION_BG_MAX_HORIZON_HOURS must be in [COLLISION_MAX_HORIZON_HOURS, 168.0]"
        )
    if COLLISION_DEFAULT_HORIZON_HOURS > COLLISION_MAX_HORIZON_HOURS:
        raise ValueError("COLLISION_DEFAULT_HORIZON_HOURS cannot exceed COLLISION_MAX_HORIZON_HOURS")
    if COLLISION_MIN_STEP_SECONDS > COLLISION_MAX_STEP_SECONDS:
        raise ValueError("COLLISION_MIN_STEP_SECONDS cannot exceed COLLISION_MAX_STEP_SECONDS")
    if not (COLLISION_MIN_STEP_SECONDS <= COLLISION_DEFAULT_STEP_SECONDS <= COLLISION_MAX_STEP_SECONDS):
        raise ValueError("COLLISION_DEFAULT_STEP_SECONDS must be within [COLLISION_MIN_STEP_SECONDS, COLLISION_MAX_STEP_SECONDS]")
    if COLLISION_MIN_THRESHOLD_KM > COLLISION_MAX_THRESHOLD_KM:
        raise ValueError("COLLISION_MIN_THRESHOLD_KM cannot exceed COLLISION_MAX_THRESHOLD_KM")
    if not (COLLISION_MIN_THRESHOLD_KM <= COLLISION_DEFAULT_THRESHOLD_KM <= COLLISION_MAX_THRESHOLD_KM):
        raise ValueError("COLLISION_DEFAULT_THRESHOLD_KM must be within [COLLISION_MIN_THRESHOLD_KM, COLLISION_MAX_THRESHOLD_KM]")
    if COLLISION_DEFAULT_LIMIT > COLLISION_MAX_LIMIT:
        raise ValueError("COLLISION_DEFAULT_LIMIT cannot exceed COLLISION_MAX_LIMIT")
    if COLLISION_BG_MAX_CONCURRENT_JOBS > COLLISION_MAX_CONCURRENT_SCREENINGS:
        raise ValueError("COLLISION_BG_MAX_CONCURRENT_JOBS cannot exceed COLLISION_MAX_CONCURRENT_SCREENINGS")
    if COLLISION_BG_QUEUE_TIMEOUT_SECONDS < COLLISION_BG_JOB_TIMEOUT_SECONDS:
        raise ValueError("COLLISION_BG_QUEUE_TIMEOUT_SECONDS must be >= COLLISION_BG_JOB_TIMEOUT_SECONDS")
    if not (0.0 < RISK_THRESHOLD_MODERATE < RISK_THRESHOLD_HIGH < RISK_THRESHOLD_CRITICAL <= 100.0):
        raise ValueError("Risk thresholds must satisfy 0 < MODERATE < HIGH < CRITICAL <= 100")
    if (RISK_WEIGHT_SEPARATION + RISK_WEIGHT_URGENCY + RISK_WEIGHT_VELOCITY) <= 0.0:
        raise ValueError("Risk weights must sum to a positive value")
    if MANEUVER_MIN_SUPPORTED_RADIUS_KM >= MANEUVER_MAX_SUPPORTED_RADIUS_KM:
        raise ValueError("MANEUVER_MIN_SUPPORTED_RADIUS_KM must be < MANEUVER_MAX_SUPPORTED_RADIUS_KM")
    if MANEUVER_DISAGREEMENT_ACCEPTABLE_POS_KM > MANEUVER_DISAGREEMENT_EXCESSIVE_POS_KM:
        raise ValueError("MANEUVER_DISAGREEMENT_ACCEPTABLE_POS_KM cannot exceed EXCESSIVE")
    if MANEUVER_DISAGREEMENT_ACCEPTABLE_VEL_KM_S > MANEUVER_DISAGREEMENT_EXCESSIVE_VEL_KM_S:
        raise ValueError("MANEUVER_DISAGREEMENT_ACCEPTABLE_VEL_KM_S cannot exceed EXCESSIVE")
    if not (1e-13 <= MANEUVER_SOLVER_RTOL <= 1e-4):
        raise ValueError("MANEUVER_SOLVER_RTOL must be in [1e-13, 1e-4]")
    if not (1e-13 <= MANEUVER_SOLVER_ATOL_POS_KM <= 1e-3):
        raise ValueError("MANEUVER_SOLVER_ATOL_POS_KM must be in [1e-13, 1e-3]")
    if not (1e-15 <= MANEUVER_SOLVER_ATOL_VEL_KM_S <= 1e-6):
        raise ValueError("MANEUVER_SOLVER_ATOL_VEL_KM_S must be in [1e-15, 1e-6]")
    if not (0.1 <= MANEUVER_SOLVER_MAX_STEP_SECONDS <= 300.0):
        raise ValueError("MANEUVER_SOLVER_MAX_STEP_SECONDS must be in [0.1, 300.0]")
    if STARLINK_SAMPLE_SIZE > 500:
        raise ValueError("STARLINK_SAMPLE_SIZE cannot exceed 500")
    if CATALOG_MAX_OBJECTS > 2000:
        raise ValueError("CATALOG_MAX_OBJECTS cannot exceed 2000 in Step 3")
    if CATALOG_SELECTION_STRATEGY not in {"legacy", "deterministic_nested"}:
        raise ValueError("CATALOG_SELECTION_STRATEGY must be 'legacy' or 'deterministic_nested'")
    if not CELESTRAK_DEBRIS_GROUPS:
        raise ValueError("CELESTRAK_DEBRIS_GROUPS must contain at least one group")
    if SIMULATION_MIN_STEP_SECONDS > SIMULATION_DEFAULT_STEP_SECONDS or SIMULATION_DEFAULT_STEP_SECONDS > SIMULATION_MAX_STEP_SECONDS:
        raise ValueError("SIMULATION_DEFAULT_STEP_SECONDS must lie within [SIMULATION_MIN_STEP_SECONDS, SIMULATION_MAX_STEP_SECONDS]")
    if SIMULATION_DEFAULT_WINDOW_BEFORE_SECONDS > SIMULATION_MAX_HALF_WINDOW_SECONDS or SIMULATION_DEFAULT_WINDOW_AFTER_SECONDS > SIMULATION_MAX_HALF_WINDOW_SECONDS:
        raise ValueError("Default simulation half-windows cannot exceed SIMULATION_MAX_HALF_WINDOW_SECONDS")
    if SIMULATION_MAX_SAMPLES_PER_SCENARIO < 10:
        raise ValueError("SIMULATION_MAX_SAMPLES_PER_SCENARIO must be at least 10")

# ---------------------------------------------------------------------------
# CelesTrak API
# ---------------------------------------------------------------------------

# Base URL for the CelesTrak General Perturbations (GP) API
CELESTRAK_BASE_URL: str = os.getenv(
    "CELESTRAK_BASE_URL",
    "https://celestrak.org/NORAD/elements/gp.php",
)

# HTTP request timeout in seconds
REQUEST_TIMEOUT_SECONDS: int = _parse_int_env("REQUEST_TIMEOUT_SECONDS", "30", minimum=1)

# ---------------------------------------------------------------------------
# Caching
# ---------------------------------------------------------------------------

# Minimum cache refresh interval (seconds).
# CelesTrak updates GP data approximately every 2 hours; we must NOT
# poll more frequently.  See https://celestrak.org/usage-policy.php
CACHE_DURATION_SECONDS: int = _parse_int_env("CACHE_DURATION_SECONDS", "7200", minimum=7200)

# Cooldown after a failed CelesTrak request (seconds) to avoid hammering the
# provider on consecutive API calls when the cache is empty or expired.
CELESTRAK_FAILURE_COOLDOWN_SECONDS: int = _parse_int_env(
    "CELESTRAK_FAILURE_COOLDOWN_SECONDS", "300", minimum=0
)
_DEFAULT_CACHE_DB = (
    "data/kessler_expanded_master.db"
    if (Path(__file__).resolve().parent.parent / "data" / "kessler_expanded_master.db").is_file()
    else "data/kessler_cache.db"
)
KESSLER_CACHE_DB_PATH: str = _resolve_db_path(
    os.getenv("KESSLER_CACHE_DB_PATH", _DEFAULT_CACHE_DB)
)
KESSLER_OFFLINE_MODE: bool = _parse_bool_env("KESSLER_OFFLINE_MODE", "0")
KESSLER_DEMO_REFERENCE_TIME: datetime | None = _parse_optional_utc_env(
    "KESSLER_DEMO_REFERENCE_TIME"
)

# ---------------------------------------------------------------------------
# Orbital propagation (Step 2)
# ---------------------------------------------------------------------------

ORBIT_DEFAULT_DURATION_HOURS: float = _parse_float_env(
    "ORBIT_DEFAULT_DURATION_HOURS", "24", minimum=0.0, exclusive_min=True
)
ORBIT_MAX_DURATION_HOURS: float = _parse_float_env(
    "ORBIT_MAX_DURATION_HOURS", "72", minimum=0.0, exclusive_min=True
)
ORBIT_DEFAULT_STEP_SECONDS: int = _parse_int_env(
    "ORBIT_DEFAULT_STEP_SECONDS", "60", minimum=1
)
ORBIT_MIN_STEP_SECONDS: int = _parse_int_env(
    "ORBIT_MIN_STEP_SECONDS", "10", minimum=1
)
ORBIT_MAX_STEP_SECONDS: int = _parse_int_env(
    "ORBIT_MAX_STEP_SECONDS", "3600", minimum=1
)
ORBIT_MAX_SAMPLES_PER_OBJECT: int = _parse_int_env(
    "ORBIT_MAX_SAMPLES_PER_OBJECT", "10000", minimum=1
)
ORBIT_POSITIONS_DEFAULT_LIMIT: int = _parse_int_env(
    "ORBIT_POSITIONS_DEFAULT_LIMIT", "100", minimum=1
)
ORBIT_POSITIONS_MAX_LIMIT: int = _parse_int_env(
    "ORBIT_POSITIONS_MAX_LIMIT", "2000", minimum=1
)
ORBIT_EPOCH_AGE_WARNING_DAYS: float = _parse_float_env(
    "ORBIT_EPOCH_AGE_WARNING_DAYS", "7", minimum=0.0, exclusive_min=True
)
ORBIT_BATCH_MAX_OBJECT_TIME_SAMPLES: int = _parse_int_env(
    "ORBIT_BATCH_MAX_OBJECT_TIME_SAMPLES", "500000", minimum=1
)
ORBIT_BATCH_OBJECT_CHUNK_SIZE: int = _parse_int_env(
    "ORBIT_BATCH_OBJECT_CHUNK_SIZE", "100", minimum=1
)

COLLISION_DEFAULT_HORIZON_HOURS: float = _parse_float_env(
    "COLLISION_DEFAULT_HORIZON_HOURS", "24", minimum=0.0, exclusive_min=True
)
COLLISION_MAX_HORIZON_HOURS: float = _parse_float_env(
    "COLLISION_MAX_HORIZON_HOURS", "72", minimum=0.0, exclusive_min=True
)
COLLISION_DEFAULT_STEP_SECONDS: int = _parse_int_env(
    "COLLISION_DEFAULT_STEP_SECONDS", "60", minimum=1
)
COLLISION_MIN_STEP_SECONDS: int = _parse_int_env(
    "COLLISION_MIN_STEP_SECONDS", "10", minimum=1
)
COLLISION_MAX_STEP_SECONDS: int = _parse_int_env(
    "COLLISION_MAX_STEP_SECONDS", "120", minimum=1
)
COLLISION_DEFAULT_THRESHOLD_KM: float = _parse_float_env(
    "COLLISION_DEFAULT_THRESHOLD_KM", "15", minimum=0.0, exclusive_min=True
)
COLLISION_MIN_THRESHOLD_KM: float = _parse_float_env(
    "COLLISION_MIN_THRESHOLD_KM", "0.1", minimum=0.0, exclusive_min=True
)
COLLISION_MAX_THRESHOLD_KM: float = _parse_float_env(
    "COLLISION_MAX_THRESHOLD_KM", "100", minimum=0.0, exclusive_min=True
)
COLLISION_DEFAULT_LIMIT: int = _parse_int_env(
    "COLLISION_DEFAULT_LIMIT", "100", minimum=1
)
COLLISION_MAX_LIMIT: int = _parse_int_env(
    "COLLISION_MAX_LIMIT", "1000", minimum=1
)
COLLISION_TIME_BUCKET_SECONDS: int = _parse_int_env(
    "COLLISION_TIME_BUCKET_SECONDS", "60", minimum=1
)
COLLISION_REFINE_TOLERANCE_SECONDS: float = _parse_float_env(
    "COLLISION_REFINE_TOLERANCE_SECONDS", "0.005", minimum=0.0, exclusive_min=True
)
COLLISION_MAX_SUBDIVISION_DEPTH: int = _parse_int_env(
    "COLLISION_MAX_SUBDIVISION_DEPTH", "10", minimum=1
)
COLLISION_MIN_SUBDIVISION_INTERVAL_SECONDS: float = _parse_float_env(
    "COLLISION_MIN_SUBDIVISION_INTERVAL_SECONDS", "0.05", minimum=0.0, exclusive_min=True
)
COLLISION_MAX_REFINEMENT_EVALS_PER_SCREENING: int = _parse_int_env(
    "COLLISION_MAX_REFINEMENT_EVALS_PER_SCREENING", "2000000", minimum=100
)
COLLISION_MAX_OBJECTS: int = _parse_int_env(
    "COLLISION_MAX_OBJECTS", "2000", minimum=2
)
COLLISION_MAX_PAIRS: int = _parse_int_env(
    "COLLISION_MAX_PAIRS", "2000000", minimum=1
)
COLLISION_MAX_COARSE_PAIR_INTERVALS: int = _parse_int_env(
    "COLLISION_MAX_COARSE_PAIR_INTERVALS", "4500000000", minimum=1000
)
COLLISION_MAX_CANDIDATE_INTERVALS: int = _parse_int_env(
    "COLLISION_MAX_CANDIDATE_INTERVALS", "400000", minimum=100
)
COLLISION_MAX_CONCURRENT_SCREENINGS: int = _parse_int_env(
    "COLLISION_MAX_CONCURRENT_SCREENINGS", "1", minimum=1
)
COLLISION_MAX_QUEUED_SCREENINGS: int = _parse_int_env(
    "COLLISION_MAX_QUEUED_SCREENINGS", "4", minimum=0
)
COLLISION_QUEUE_TIMEOUT_SECONDS: float = _parse_float_env(
    "COLLISION_QUEUE_TIMEOUT_SECONDS", "5.0", minimum=0.0, exclusive_min=True
)
COLLISION_SCREENING_TIMEOUT_SECONDS: float = _parse_float_env(
    "COLLISION_SCREENING_TIMEOUT_SECONDS", "30.0", minimum=0.0, exclusive_min=True
)
COLLISION_BG_MAX_CONCURRENT_JOBS: int = _parse_int_env(
    "COLLISION_BG_MAX_CONCURRENT_JOBS", "1", minimum=1
)
COLLISION_BG_MAX_HORIZON_HOURS: float = _parse_float_env(
    "COLLISION_BG_MAX_HORIZON_HOURS", "168", minimum=1.0
)
COLLISION_BG_MAX_QUEUED_JOBS: int = _parse_int_env(
    "COLLISION_BG_MAX_QUEUED_JOBS", "4", minimum=0
)
COLLISION_BG_JOB_TIMEOUT_SECONDS: float = _parse_float_env(
    "COLLISION_BG_JOB_TIMEOUT_SECONDS", "300.0", minimum=1.0
)
COLLISION_BG_QUEUE_TIMEOUT_SECONDS: float = _parse_float_env(
    "COLLISION_BG_QUEUE_TIMEOUT_SECONDS", "360.0", minimum=1.0
)
COLLISION_BG_MAX_JOBS: int = _parse_int_env(
    "COLLISION_BG_MAX_JOBS", "16", minimum=1
)
COLLISION_BG_JOB_TTL_SECONDS: int = _parse_int_env(
    "COLLISION_BG_JOB_TTL_SECONDS", "600", minimum=10
)
COLLISION_BG_MAX_RESULT_MEMORY_MB: float = _parse_float_env(
    "COLLISION_BG_MAX_RESULT_MEMORY_MB", "128.0", minimum=4.0
)
COLLISION_BG_MAX_SNAPSHOT_MEMORY_MB: float = _parse_float_env(
    "COLLISION_BG_MAX_SNAPSHOT_MEMORY_MB", "64.0", minimum=4.0
)
COLLISION_BG_IDEMPOTENCY_MAX_ENTRIES: int = _parse_int_env(
    "COLLISION_BG_IDEMPOTENCY_MAX_ENTRIES", "64", minimum=8
)
COLLISION_RESULT_CACHE_MAX_SIZE: int = _parse_int_env(
    "COLLISION_RESULT_CACHE_MAX_SIZE", "32", minimum=1
)
COLLISION_RESULT_CACHE_TTL_SECONDS: int = _parse_int_env(
    "COLLISION_RESULT_CACHE_TTL_SECONDS", "300", minimum=1
)
COLLISION_MAX_STORED_EVENTS: int = _parse_int_env(
    "COLLISION_MAX_STORED_EVENTS", "5000", minimum=1
)
COLLISION_PAIR_BATCH_SIZE: int = _parse_int_env(
    "COLLISION_PAIR_BATCH_SIZE", "5000", minimum=100
)
COLLISION_MAX_TEMP_MEMORY_MB: float = _parse_float_env(
    "COLLISION_MAX_TEMP_MEMORY_MB", "256.0", minimum=1.0
)

RISK_WEIGHT_SEPARATION: float = _parse_float_env(
    "RISK_WEIGHT_SEPARATION", "75.0", minimum=0.0
)
RISK_WEIGHT_URGENCY: float = _parse_float_env(
    "RISK_WEIGHT_URGENCY", "15.0", minimum=0.0
)
RISK_WEIGHT_VELOCITY: float = _parse_float_env(
    "RISK_WEIGHT_VELOCITY", "10.0", minimum=0.0
)
RISK_SEPARATION_SCALE_KM: float = _parse_float_env(
    "RISK_SEPARATION_SCALE_KM", "2.5", minimum=0.0, exclusive_min=True
)
RISK_URGENCY_HALF_LIFE_HOURS: float = _parse_float_env(
    "RISK_URGENCY_HALF_LIFE_HOURS", "12.0", minimum=0.0, exclusive_min=True
)
RISK_VELOCITY_HALF_KM_S: float = _parse_float_env(
    "RISK_VELOCITY_HALF_KM_S", "5.0", minimum=0.0, exclusive_min=True
)
RISK_THRESHOLD_MODERATE: float = _parse_float_env(
    "RISK_THRESHOLD_MODERATE", "25.0", minimum=0.0
)
RISK_THRESHOLD_HIGH: float = _parse_float_env(
    "RISK_THRESHOLD_HIGH", "50.0", minimum=0.0
)
RISK_THRESHOLD_CRITICAL: float = _parse_float_env(
    "RISK_THRESHOLD_CRITICAL", "75.0", minimum=0.0
)

MANEUVER_MAX_DELTA_V_M_S: float = _parse_float_env(
    "MANEUVER_MAX_DELTA_V_M_S", "100.0", minimum=0.0, exclusive_min=True
)
MANEUVER_MAX_HORIZON_HOURS: float = _parse_float_env(
    "MANEUVER_MAX_HORIZON_HOURS", "72.0", minimum=0.0, exclusive_min=True
)
MANEUVER_DEFAULT_POST_TCA_HOURS: float = _parse_float_env(
    "MANEUVER_DEFAULT_POST_TCA_HOURS", "2.0", minimum=0.0
)
MANEUVER_MAX_SOLVER_EVALS: int = _parse_int_env(
    "MANEUVER_MAX_SOLVER_EVALS", "200000", minimum=1000
)
MANEUVER_MAX_OUTPUT_SAMPLES: int = _parse_int_env(
    "MANEUVER_MAX_OUTPUT_SAMPLES", "20000", minimum=10
)
MANEUVER_SOLVER_RTOL: float = _parse_float_env(
    "MANEUVER_SOLVER_RTOL", "1e-10", minimum=0.0, exclusive_min=True
)
MANEUVER_SOLVER_ATOL_POS_KM: float = _parse_float_env(
    "MANEUVER_SOLVER_ATOL_POS_KM", "1e-9", minimum=0.0, exclusive_min=True
)
MANEUVER_SOLVER_ATOL_VEL_KM_S: float = _parse_float_env(
    "MANEUVER_SOLVER_ATOL_VEL_KM_S", "1e-12", minimum=0.0, exclusive_min=True
)
MANEUVER_SOLVER_MAX_STEP_SECONDS: float = _parse_float_env(
    "MANEUVER_SOLVER_MAX_STEP_SECONDS", "30.0", minimum=0.0, exclusive_min=True
)
MANEUVER_MIN_SUPPORTED_RADIUS_KM: float = _parse_float_env(
    "MANEUVER_MIN_SUPPORTED_RADIUS_KM", "6356.75", minimum=1000.0
)
MANEUVER_MAX_SUPPORTED_RADIUS_KM: float = _parse_float_env(
    "MANEUVER_MAX_SUPPORTED_RADIUS_KM", "100000.0", minimum=7000.0
)
MANEUVER_BASELINE_CACHE_MAX_SIZE: int = _parse_int_env(
    "MANEUVER_BASELINE_CACHE_MAX_SIZE", "32", minimum=1
)
MANEUVER_BASELINE_CACHE_MAX_MEMORY_MB: float = _parse_float_env(
    "MANEUVER_BASELINE_CACHE_MAX_MEMORY_MB", "64.0", minimum=1.0
)
MANEUVER_MAX_CONCURRENT_INTEGRATIONS: int = _parse_int_env(
    "MANEUVER_MAX_CONCURRENT_INTEGRATIONS", "4", minimum=1
)
MANEUVER_MAX_QUEUED_INTEGRATIONS: int = _parse_int_env(
    "MANEUVER_MAX_QUEUED_INTEGRATIONS", "8", minimum=0
)
MANEUVER_MAX_SINGLE_FLIGHT_WAITERS: int = _parse_int_env(
    "MANEUVER_MAX_SINGLE_FLIGHT_WAITERS", "16", minimum=1
)
MANEUVER_QUEUE_TIMEOUT_SECONDS: float = _parse_float_env(
    "MANEUVER_QUEUE_TIMEOUT_SECONDS", "15.0", minimum=0.05
)
MANEUVER_ENGINE_MEMORY_BUDGET_MB: float = _parse_float_env(
    "MANEUVER_ENGINE_MEMORY_BUDGET_MB", "128.0", minimum=8.0
)
MANEUVER_MAX_INTEGRATION_STEPS: int = _parse_int_env(
    "MANEUVER_MAX_INTEGRATION_STEPS", "100000", minimum=100
)
MANEUVER_MAX_EVIDENCE_ENTRIES: int = _parse_int_env(
    "MANEUVER_MAX_EVIDENCE_ENTRIES", "2048", minimum=1
)
MANEUVER_MAX_EVIDENCE_MEMORY_MB: float = _parse_float_env(
    "MANEUVER_MAX_EVIDENCE_MEMORY_MB", "32.0", minimum=0.01
)
MANEUVER_DOMAIN_MAX_SUBDIVISIONS: int = _parse_int_env(
    "MANEUVER_DOMAIN_MAX_SUBDIVISIONS", "30", minimum=1
)
MANEUVER_DOMAIN_MAX_INTERVALS: int = _parse_int_env(
    "MANEUVER_DOMAIN_MAX_INTERVALS", "50000", minimum=100
)
MANEUVER_DOMAIN_TIMEOUT_SECONDS: float = _parse_float_env(
    "MANEUVER_DOMAIN_TIMEOUT_SECONDS", "2.0", minimum=0.05
)
MANEUVER_MAX_INTERNAL_ASSESSMENT_SAMPLES: int = _parse_int_env(
    "MANEUVER_MAX_INTERNAL_ASSESSMENT_SAMPLES", "4321", minimum=25
)
MANEUVER_MAX_BATCH_EVAL_SAMPLES: int = _parse_int_env(
    "MANEUVER_MAX_BATCH_EVAL_SAMPLES", "20000", minimum=10
)
MANEUVER_DISAGREEMENT_ACCEPTABLE_POS_KM: float = _parse_float_env(
    "MANEUVER_DISAGREEMENT_ACCEPTABLE_POS_KM", "5.0", minimum=0.0, exclusive_min=True
)
MANEUVER_DISAGREEMENT_EXCESSIVE_POS_KM: float = _parse_float_env(
    "MANEUVER_DISAGREEMENT_EXCESSIVE_POS_KM", "25.0", minimum=0.0, exclusive_min=True
)
MANEUVER_DISAGREEMENT_ACCEPTABLE_VEL_KM_S: float = _parse_float_env(
    "MANEUVER_DISAGREEMENT_ACCEPTABLE_VEL_KM_S", "0.01", minimum=0.0, exclusive_min=True
)
MANEUVER_DISAGREEMENT_EXCESSIVE_VEL_KM_S: float = _parse_float_env(
    "MANEUVER_DISAGREEMENT_EXCESSIVE_VEL_KM_S", "0.05", minimum=0.0, exclusive_min=True
)
MANEUVER_DISAGREEMENT_REL_SEP_MAX: float = _parse_float_env(
    "MANEUVER_DISAGREEMENT_REL_SEP_MAX", "0.5", minimum=0.0, exclusive_min=True
)
MANEUVER_DISAGREEMENT_REL_DISP_MAX: float = _parse_float_env(
    "MANEUVER_DISAGREEMENT_REL_DISP_MAX", "0.5", minimum=0.0, exclusive_min=True
)

OPTIMIZATION_DEFAULT_MAX_CANDIDATES: int = _parse_int_env(
    "OPTIMIZATION_DEFAULT_MAX_CANDIDATES", "48", minimum=4
)
OPTIMIZATION_EXTENDED_MAX_CANDIDATES: int = _parse_int_env(
    "OPTIMIZATION_EXTENDED_MAX_CANDIDATES", "120", minimum=4
)
OPTIMIZATION_DEFAULT_WALL_CLOCK_SECONDS: float = _parse_float_env(
    "OPTIMIZATION_DEFAULT_WALL_CLOCK_SECONDS", "30.0", minimum=1.0
)
OPTIMIZATION_CA_INITIAL_SCAN_POINTS: int = _parse_int_env(
    "OPTIMIZATION_CA_INITIAL_SCAN_POINTS", "500", minimum=10
)
OPTIMIZATION_CA_TIME_TOLERANCE_SECONDS: float = _parse_float_env(
    "OPTIMIZATION_CA_TIME_TOLERANCE_SECONDS", "0.005", minimum=1e-5
)
OPTIMIZATION_CA_MAX_REFINEMENT_ITERS: int = _parse_int_env(
    "OPTIMIZATION_CA_MAX_REFINEMENT_ITERS", "60", minimum=5
)
OPTIMIZATION_CA_MAX_FUNCTION_EVALS: int = _parse_int_env(
    "OPTIMIZATION_CA_MAX_FUNCTION_EVALS", "5000", minimum=50
)
OPTIMIZATION_CROSS_BURN_SEP_TOL_KM: float = _parse_float_env(
    "OPTIMIZATION_CROSS_BURN_SEP_TOL_KM", "0.05", minimum=0.0, exclusive_min=True
)
OPTIMIZATION_CROSS_BURN_TCA_TOL_SECONDS: float = _parse_float_env(
    "OPTIMIZATION_CROSS_BURN_TCA_TOL_SECONDS", "0.5", minimum=0.0, exclusive_min=True
)
OPTIMIZATION_CROSS_BURN_POS_TOL_KM: float = _parse_float_env(
    "OPTIMIZATION_CROSS_BURN_POS_TOL_KM", "1.0", minimum=0.0, exclusive_min=True
)
OPTIMIZATION_MAX_TOTAL_NUMERICAL_EVALS: int = _parse_int_env(
    "OPTIMIZATION_MAX_TOTAL_NUMERICAL_EVALS", "10000000", minimum=1000
)
OPTIMIZATION_MAX_RETAINED_RECONSTRUCTIONS: int = _parse_int_env(
    "OPTIMIZATION_MAX_RETAINED_RECONSTRUCTIONS", "64", minimum=1
)
OPTIMIZATION_RECONSTRUCTION_TTL_SECONDS: float = _parse_float_env(
    "OPTIMIZATION_RECONSTRUCTION_TTL_SECONDS", "3600.0", minimum=1.0
)
OPTIMIZATION_FINALIST_COUNT: int = _parse_int_env(
    "OPTIMIZATION_FINALIST_COUNT", "5", minimum=1
)

SECONDARY_DEFAULT_HORIZON_HOURS: float = _parse_float_env(
    "SECONDARY_DEFAULT_HORIZON_HOURS", "24.0", minimum=0.0, exclusive_min=True
)
SECONDARY_DEFAULT_THRESHOLD_KM: float = _parse_float_env(
    "SECONDARY_DEFAULT_THRESHOLD_KM", "15.0", minimum=0.1
)
SECONDARY_MIN_SEPARATION_KM: float = _parse_float_env(
    "SECONDARY_MIN_SEPARATION_KM", "5.0", minimum=0.01
)
SECONDARY_COARSE_STEP_SECONDS: int = _parse_int_env(
    "SECONDARY_COARSE_STEP_SECONDS", "60", minimum=10
)
SECONDARY_HEURISTIC_ACCEL_BOUND_KM_S2: float = _parse_float_env(
    "SECONDARY_HEURISTIC_ACCEL_BOUND_KM_S2", "0.022", minimum=0.001
)
SECONDARY_MAX_WALL_CLOCK_SECONDS: float = _parse_float_env(
    "SECONDARY_MAX_WALL_CLOCK_SECONDS", "15.0", minimum=1.0
)
SECONDARY_MAX_CONCURRENT_SCREENINGS: int = _parse_int_env(
    "SECONDARY_MAX_CONCURRENT_SCREENINGS", "2", minimum=1
)
SECONDARY_MAX_QUEUED_SCREENINGS: int = _parse_int_env(
    "SECONDARY_MAX_QUEUED_SCREENINGS", "4", minimum=0
)
SECONDARY_QUEUE_TIMEOUT_SECONDS: float = _parse_float_env(
    "SECONDARY_QUEUE_TIMEOUT_SECONDS", "5.0", minimum=0.05
)
SECONDARY_MAX_MEMORY_MB: float = _parse_float_env(
    "SECONDARY_MAX_MEMORY_MB", "64.0", minimum=4.0
)
SECONDARY_MAX_OUTPUT_ENCOUNTERS: int = _parse_int_env(
    "SECONDARY_MAX_OUTPUT_ENCOUNTERS", "200", minimum=1
)
SECONDARY_RESULT_CACHE_MAX_SIZE: int = _parse_int_env(
    "SECONDARY_RESULT_CACHE_MAX_SIZE", "32", minimum=1
)
SECONDARY_RESULT_TTL_SECONDS: float = _parse_float_env(
    "SECONDARY_RESULT_TTL_SECONDS", "1800.0", minimum=1.0
)
MANEUVER_MAX_CATALOG_SNAPSHOTS: int = _parse_int_env(
    "MANEUVER_MAX_CATALOG_SNAPSHOTS", "8", minimum=1
)
MANEUVER_MAX_CATALOG_SNAPSHOT_MEMORY_MB: float = _parse_float_env(
    "MANEUVER_MAX_CATALOG_SNAPSHOT_MEMORY_MB", "32.0", minimum=1.0
)
STEP4_ASSESS_MAX_FINALISTS: int = _parse_int_env(
    "STEP4_ASSESS_MAX_FINALISTS", "3", minimum=1
)

# ---------------------------------------------------------------------------
# Data sampling & catalog expansion (Step 3)
# ---------------------------------------------------------------------------

# How many Starlink records to keep from the full dataset (up to 500)
STARLINK_SAMPLE_SIZE: int = _parse_int_env("STARLINK_SAMPLE_SIZE", "500", minimum=1)

# Optional cap on debris records (0 = unlimited / all valid records from configured groups)
DEBRIS_SAMPLE_SIZE: int = _parse_int_env("DEBRIS_SAMPLE_SIZE", "0", minimum=0)

# Optional cap on total selected catalog objects (0 = unlimited / legacy per-category; max 2000 in Step 3)
CATALOG_MAX_OBJECTS: int = _parse_int_env("CATALOG_MAX_OBJECTS", "2000", minimum=0)

# Catalog selection strategy: 'legacy' (preserve existing order) or 'deterministic_nested'
CATALOG_SELECTION_STRATEGY: str = os.getenv("CATALOG_SELECTION_STRATEGY", "deterministic_nested").strip().lower()

# Comma-separated CelesTrak debris groups (Step 3 expanded groups)
CELESTRAK_DEBRIS_GROUPS: tuple[str, ...] = tuple(
    g.strip()
    for g in os.getenv(
        "CELESTRAK_DEBRIS_GROUPS",
        "cosmos-2251-debris,fengyun-1c-debris,iridium-33-debris,cosmos-1408-debris",
    ).split(",")
    if g.strip()
)

# Bounded retries for transient CelesTrak network/5xx errors (never retries 4xx/429)
CELESTRAK_MAX_RETRIES: int = _parse_int_env("CELESTRAK_MAX_RETRIES", "2", minimum=0, maximum=5)

# ---------------------------------------------------------------------------
# API metadata
# ---------------------------------------------------------------------------

API_VERSION: str = os.getenv("API_VERSION", "0.1.0")

# ISS NORAD catalog number
ISS_NORAD_ID: int = 25544

KB_BASE_DIR: str = os.getenv(
    "KB_BASE_DIR",
    os.path.abspath(os.path.join(os.path.dirname(os.path.dirname(__file__)), "knowledge_base")),
)
KB_SOURCES_PATH: str = os.getenv("KB_SOURCES_PATH", os.path.join(KB_BASE_DIR, "sources.json"))
KB_RAW_DIR: str = os.getenv("KB_RAW_DIR", os.path.join(KB_BASE_DIR, "raw"))
KB_MANIFEST_PATH: str = os.getenv("KB_MANIFEST_PATH", os.path.join(KB_BASE_DIR, "manifest.json"))
KB_CONNECT_TIMEOUT_SECONDS: float = _parse_float_env("KB_CONNECT_TIMEOUT_SECONDS", "10.0", minimum=1.0)
KB_READ_TIMEOUT_SECONDS: float = _parse_float_env("KB_READ_TIMEOUT_SECONDS", "30.0", minimum=1.0)
KB_MAX_RETRIES: int = _parse_int_env("KB_MAX_RETRIES", "2", minimum=0)
KB_MAX_DOWNLOAD_BYTES: int = _parse_int_env("KB_MAX_DOWNLOAD_BYTES", str(50 * 1024 * 1024), minimum=1024)
KB_MAX_HTML_CHAPTERS: int = _parse_int_env("KB_MAX_HTML_CHAPTERS", "25", minimum=1)
KB_PROCESSED_DIR: str = os.getenv("KB_PROCESSED_DIR", os.path.join(KB_BASE_DIR, "processed"))
KB_TOKENIZER_DIR: str = os.getenv("KB_TOKENIZER_DIR", os.path.join(KB_BASE_DIR, "tokenizer"))
KB_EMBEDDING_MODEL_ID: str = os.getenv("KB_EMBEDDING_MODEL_ID", "BAAI/bge-small-en-v1.5")
KB_EMBEDDING_MODEL_REVISION: str = os.getenv(
    "KB_EMBEDDING_MODEL_REVISION", "5c38ec7c405ec4b44b94cc5a9bb96e735b38267a"
)
KB_EMBEDDING_MAX_TOKENS: int = _parse_int_env("KB_EMBEDDING_MAX_TOKENS", "512", minimum=64)
KB_CHUNK_PREFERRED_TOKENS: int = _parse_int_env("KB_CHUNK_PREFERRED_TOKENS", "300", minimum=16)
KB_CHUNK_HARD_MAX_TOKENS: int = _parse_int_env("KB_CHUNK_HARD_MAX_TOKENS", "384", minimum=32)
KB_CHUNK_OVERLAP_TOKENS: int = _parse_int_env("KB_CHUNK_OVERLAP_TOKENS", "48", minimum=0)
KB_CHUNK_MIN_TOKENS: int = _parse_int_env("KB_CHUNK_MIN_TOKENS", "80", minimum=1)
KB_EMBEDDING_MODEL_DIR: str = os.getenv(
    "KB_EMBEDDING_MODEL_DIR", os.path.join(KB_BASE_DIR, "models")
)
KB_CHROMA_DIR: str = os.getenv("KB_CHROMA_DIR", os.path.join(KB_BASE_DIR, "chroma"))
KB_EMBEDDING_DIM: int = _parse_int_env("KB_EMBEDDING_DIM", "384", minimum=16)
KB_EMBEDDING_BATCH_SIZE: int = _parse_int_env("KB_EMBEDDING_BATCH_SIZE", "32", minimum=1)
KB_EMBEDDING_DEVICE: str = os.getenv("KB_EMBEDDING_DEVICE", "cpu")
KB_EMBEDDING_NORM_TOLERANCE: float = _parse_float_env(
    "KB_EMBEDDING_NORM_TOLERANCE", "1e-5", minimum=1e-9
)
KB_QUERY_INSTRUCTION: str = os.getenv(
    "KB_QUERY_INSTRUCTION",
    "Represent this sentence for searching relevant passages: ",
)
KB_CHROMA_COLLECTION_NAME: str = os.getenv("KB_CHROMA_COLLECTION_NAME", "kessler_kb_v1")
KB_RERANKER_MODEL_ID: str = os.getenv("KB_RERANKER_MODEL_ID", "BAAI/bge-reranker-base")
KB_RERANKER_MODEL_REVISION: str = os.getenv(
    "KB_RERANKER_MODEL_REVISION", "2cfc18c9415c912f9d8155881c133215df768a70"
)
KB_RERANKER_MAX_TOKENS: int = _parse_int_env("KB_RERANKER_MAX_TOKENS", "512", minimum=64)
KB_RERANKER_BATCH_SIZE: int = _parse_int_env("KB_RERANKER_BATCH_SIZE", "8", minimum=1)
KB_RERANKER_DEVICE: str = os.getenv("KB_RERANKER_DEVICE", "cpu")
KB_RERANKER_TOP_N: int = _parse_int_env("KB_RERANKER_TOP_N", "8", minimum=1)
KB_RERANKER_FUSION_WEIGHT: float = _parse_float_env("KB_RERANKER_FUSION_WEIGHT", "0.65", minimum=0.0)
KB_RRF_FUSION_WEIGHT: float = _parse_float_env("KB_RRF_FUSION_WEIGHT", "0.35", minimum=0.0)
KB_SUFFICIENCY_MIN_RERANK_SCORE: float = _parse_float_env("KB_SUFFICIENCY_MIN_RERANK_SCORE", "-2.5", minimum=-20.0)
KB_SUFFICIENCY_LIMITED_RERANK_SCORE: float = _parse_float_env("KB_SUFFICIENCY_LIMITED_RERANK_SCORE", "-1.2", minimum=-20.0)
KB_QUERY_MAX_TOKENS: int = _parse_int_env("KB_QUERY_MAX_TOKENS", "256", minimum=16)
KB_BM25_K1: float = _parse_float_env("KB_BM25_K1", "1.5", minimum=0.0)
KB_BM25_B: float = _parse_float_env("KB_BM25_B", "0.75", minimum=0.0)
KB_RRF_K: int = _parse_int_env("KB_RRF_K", "60", minimum=1)
KB_RRF_WEIGHT_SEMANTIC: float = _parse_float_env("KB_RRF_WEIGHT_SEMANTIC", "1.0", minimum=0.0)
KB_RRF_WEIGHT_LEXICAL: float = _parse_float_env("KB_RRF_WEIGHT_LEXICAL", "1.0", minimum=0.0)
KB_SEMANTIC_CANDIDATES: int = _parse_int_env("KB_SEMANTIC_CANDIDATES", "30", minimum=1)
KB_LEXICAL_CANDIDATES: int = _parse_int_env("KB_LEXICAL_CANDIDATES", "30", minimum=1)
KB_RETRIEVAL_DEFAULT_TOP_K: int = _parse_int_env("KB_RETRIEVAL_DEFAULT_TOP_K", "5", minimum=1)
KB_RETRIEVAL_MAX_TOP_K: int = _parse_int_env("KB_RETRIEVAL_MAX_TOP_K", "10", minimum=1)
KB_RETRIEVAL_CONTEXT_BUDGET_CHARS: int = _parse_int_env("KB_RETRIEVAL_CONTEXT_BUDGET_CHARS", "8000", minimum=500)
KB_RETRIEVAL_MAX_CONCURRENT: int = _parse_int_env("KB_RETRIEVAL_MAX_CONCURRENT", "2", minimum=1)
KB_RETRIEVAL_MAX_QUEUED: int = _parse_int_env("KB_RETRIEVAL_MAX_QUEUED", "4", minimum=0)
KB_RETRIEVAL_QUEUE_TIMEOUT_SECONDS: float = _parse_float_env("KB_RETRIEVAL_QUEUE_TIMEOUT_SECONDS", "5.0", minimum=0.05)
KB_RETRIEVAL_CACHE_MAX_SIZE: int = _parse_int_env("KB_RETRIEVAL_CACHE_MAX_SIZE", "64", minimum=0)
KB_EVAL_DATASET_PATH: str = os.getenv(
    "KB_EVAL_DATASET_PATH", os.path.join(KB_BASE_DIR, "eval", "evaluation_dataset.json")
)
KB_EVAL_REPORTS_DIR: str = os.getenv(
    "KB_EVAL_REPORTS_DIR", os.path.join(KB_BASE_DIR, "eval_reports")
)

AI_ENABLED: bool = _parse_bool_env("AI_ENABLED", "0")
AI_PROVIDER: str = os.getenv("AI_PROVIDER", "ollama")
AI_MODEL_ID: str = os.getenv("AI_MODEL_ID", "")
AI_BASE_URL: str = os.getenv("AI_BASE_URL", "http://127.0.0.1:11434")
AI_API_KEY: str = os.getenv("AI_API_KEY", "")
AI_ALLOW_REMOTE_INFERENCE: bool = _parse_bool_env("AI_ALLOW_REMOTE_INFERENCE", "0")
AI_ALLOW_COMPATIBILITY_MODE: bool = _parse_bool_env("AI_ALLOW_COMPATIBILITY_MODE", "0")
AI_TRUST_ENV_PROXY: bool = _parse_bool_env("AI_TRUST_ENV_PROXY", "0")
AI_CONNECT_TIMEOUT_SECONDS: str = os.getenv("AI_CONNECT_TIMEOUT_SECONDS", "5.0")
AI_READ_TIMEOUT_SECONDS: str = os.getenv("AI_READ_TIMEOUT_SECONDS", "30.0")
AI_TOTAL_DEADLINE_SECONDS: str = os.getenv("AI_TOTAL_DEADLINE_SECONDS", "45.0")
AI_MAX_INPUT_CHARS: str = os.getenv("AI_MAX_INPUT_CHARS", "16000")
AI_MAX_RESPONSE_BYTES: str = os.getenv("AI_MAX_RESPONSE_BYTES", "131072")
AI_CONTEXT_BUDGET_TOKENS: str = os.getenv("AI_CONTEXT_BUDGET_TOKENS", "4096")
AI_MAX_OUTPUT_TOKENS: str = os.getenv("AI_MAX_OUTPUT_TOKENS", "1024")
AI_TEMPERATURE: str = os.getenv("AI_TEMPERATURE", "0.1")
AI_MAX_CONCURRENT_REQUESTS: str = os.getenv("AI_MAX_CONCURRENT_REQUESTS", "2")
AI_MAX_QUEUED_REQUESTS: str = os.getenv("AI_MAX_QUEUED_REQUESTS", "4")
AI_QUEUE_TIMEOUT_SECONDS: str = os.getenv("AI_QUEUE_TIMEOUT_SECONDS", "5.0")
AI_MAX_RETRIES: str = os.getenv("AI_MAX_RETRIES", "1")
AI_RETRY_BACKOFF_SECONDS: str = os.getenv("AI_RETRY_BACKOFF_SECONDS", "0.5")
AI_MAX_REPAIR_ATTEMPTS: str = os.getenv("AI_MAX_REPAIR_ATTEMPTS", "1")
AI_THINKING_MODE: str = os.getenv("AI_THINKING_MODE", "off")
AI_OLLAMA_KEEP_ALIVE: str = os.getenv("AI_OLLAMA_KEEP_ALIVE", "5m")
AI_TOKENIZER_DIR: str = os.getenv("AI_TOKENIZER_DIR", "")

def _parse_cors_origins(raw: str) -> list[str]:
    items = [o.strip() for o in raw.split(",") if o.strip()]
    return items

KESSLER_CORS_ORIGINS: list[str] = _parse_cors_origins(
    os.getenv(
        "KESSLER_CORS_ORIGINS",
        "http://localhost:5173,http://127.0.0.1:5173,http://localhost:4173,http://127.0.0.1:4173",
    )
)
KESSLER_MAX_REQUEST_BODY_BYTES: int = _parse_int_env(
    "KESSLER_MAX_REQUEST_BODY_BYTES", "1048576", minimum=4096
)
KESSLER_REQUIRE_AUTH = _parse_bool_env("KESSLER_REQUIRE_AUTH", "0")
KESSLER_DISABLE_DOCS: bool = _parse_bool_env("KESSLER_DISABLE_DOCS", "0")
KESSLER_DISABLE_FORCE_REFRESH: bool = _parse_bool_env("KESSLER_DISABLE_FORCE_REFRESH", "0")
KESSLER_PUBLIC_RATE_LIMIT_PER_MINUTE: int = _parse_int_env(
    "KESSLER_PUBLIC_RATE_LIMIT_PER_MINUTE", "0", minimum=0
)
KESSLER_DEMO_ACCESS_CODE: str = os.getenv("KESSLER_DEMO_ACCESS_CODE", "").strip()
KESSLER_TRUSTED_PROXY_IPS: tuple[str, ...] = tuple(
    ip.strip()
    for ip in os.getenv("KESSLER_TRUSTED_PROXY_IPS", "127.0.0.1,::1").split(",")
    if ip.strip()
)

# ---------------------------------------------------------------------------
# Collision Simulation Laboratory (Step 7)
# ---------------------------------------------------------------------------

SIMULATION_DEFAULT_WINDOW_BEFORE_SECONDS: float = _parse_float_env(
    "SIMULATION_DEFAULT_WINDOW_BEFORE_SECONDS", "120.0", minimum=1.0
)
SIMULATION_DEFAULT_WINDOW_AFTER_SECONDS: float = _parse_float_env(
    "SIMULATION_DEFAULT_WINDOW_AFTER_SECONDS", "120.0", minimum=1.0
)
SIMULATION_DEFAULT_STEP_SECONDS: float = _parse_float_env(
    "SIMULATION_DEFAULT_STEP_SECONDS", "1.0", minimum=0.1
)
SIMULATION_MAX_HALF_WINDOW_SECONDS: float = _parse_float_env(
    "SIMULATION_MAX_HALF_WINDOW_SECONDS", "600.0", minimum=10.0
)
SIMULATION_MIN_STEP_SECONDS: float = _parse_float_env(
    "SIMULATION_MIN_STEP_SECONDS", "0.25", minimum=0.05
)
SIMULATION_MAX_STEP_SECONDS: float = _parse_float_env(
    "SIMULATION_MAX_STEP_SECONDS", "60.0", minimum=1.0
)
SIMULATION_MAX_SAMPLES_PER_SCENARIO: int = _parse_int_env(
    "SIMULATION_MAX_SAMPLES_PER_SCENARIO", "2500", minimum=10
)
SIMULATION_MAX_SCENARIOS: int = _parse_int_env(
    "SIMULATION_MAX_SCENARIOS", "32", minimum=1
)
SIMULATION_SCENARIO_TTL_SECONDS: int = _parse_int_env(
    "SIMULATION_SCENARIO_TTL_SECONDS", "1800", minimum=30
)
SIMULATION_MAX_CONCURRENT_GENERATIONS: int = _parse_int_env(
    "SIMULATION_MAX_CONCURRENT_GENERATIONS", "2", minimum=1
)
SIMULATION_ARCHIVED_DEMO_PATH: str = os.getenv(
    "SIMULATION_ARCHIVED_DEMO_PATH",
    os.path.join(os.path.dirname(__file__), "data", "archived_demo_encounter.json"),
)

# ---------------------------------------------------------------------------
# Kessler Sentinel (24/7 Early-Warning & Watchlist Monitoring)
# ---------------------------------------------------------------------------

SENTINEL_PRESETS = {60: "1m", 300: "5m", 900: "15m", 1800: "30m"}
SENTINEL_ENABLED: bool = _parse_bool_env("SENTINEL_ENABLED", "1")
SENTINEL_DB_PATH: str = _resolve_db_path(
    os.getenv("SENTINEL_DB_PATH", "data/sentinel_state.db")
)
SENTINEL_WATCHLIST_MAX_SATELLITES: int = _parse_int_env(
    "SENTINEL_WATCHLIST_MAX_SATELLITES", "5", minimum=1
)
SENTINEL_REFRESH_INTERVAL_SECONDS: int = _parse_int_env(
    "SENTINEL_REFRESH_INTERVAL_SECONDS", "7200", minimum=7200
)
SENTINEL_REFRESH_RETRY_BASE_SECONDS: float = _parse_float_env(
    "SENTINEL_REFRESH_RETRY_BASE_SECONDS", "300.0", minimum=60.0
)
SENTINEL_REFRESH_MAX_RETRIES: int = _parse_int_env(
    "SENTINEL_REFRESH_MAX_RETRIES", "5", minimum=1
)
SENTINEL_DEFAULT_SCAN_INTERVAL_SECONDS: float = _parse_float_env(
    "SENTINEL_DEFAULT_SCAN_INTERVAL_SECONDS", "300.0", minimum=1.0
)
SENTINEL_MIN_CUSTOM_INTERVAL_SECONDS: float = _parse_float_env(
    "SENTINEL_MIN_CUSTOM_INTERVAL_SECONDS", "1.0", minimum=1.0
)
SENTINEL_DEFAULT_HORIZON_HOURS: float = _parse_float_env(
    "SENTINEL_DEFAULT_HORIZON_HOURS", "24.0", minimum=1.0
)
SENTINEL_SCAN_TIMEOUT_SECONDS: float = _parse_float_env(
    "SENTINEL_SCAN_TIMEOUT_SECONDS", "180.0", minimum=5.0
)
SENTINEL_ALERT_RISK_LEVELS: tuple[str, ...] = tuple(
    lvl.strip().upper()
    for lvl in os.getenv("SENTINEL_ALERT_RISK_LEVELS", "HIGH,CRITICAL").split(",")
    if lvl.strip()
)
SENTINEL_ALERT_TCA_TOLERANCE_SECONDS: float = _parse_float_env(
    "SENTINEL_ALERT_TCA_TOLERANCE_SECONDS", "180.0", minimum=1.0
)
SENTINEL_PUBLIC_APP_URL: str = os.getenv("SENTINEL_PUBLIC_APP_URL", "").strip().rstrip("/")

validate_config()
