"""
Kessler — AI-powered space traffic monitoring.

This is the FastAPI application entry point.  It wires up the routers,
configures CORS for the future frontend, and exposes the root health-check
endpoint.
"""

import hmac
import logging
import threading
import time
from collections import deque
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from app import config as app_config
from app.config import API_VERSION, KESSLER_CORS_ORIGINS, KESSLER_DISABLE_DOCS
from app.models.satellite import HealthResponse
from app.routers.ai_router import router as ai_router
from app.routers.collision_router import router as collision_router
from app.routers.knowledge_router import router as knowledge_router
from app.routers.maneuver_router import router as maneuver_router
from app.routers.orbit_router import router as orbit_router
from app.routers.risk_router import router as risk_router
from app.routers.satellite_router import router as satellite_router
from app.routers.sentinel_router import router as sentinel_router
from app.routers.simulation_router import router as simulation_router

# ---------------------------------------------------------------------------
# Logging setup
# ---------------------------------------------------------------------------
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(name)-24s  %(levelname)-8s  %(message)s",
)
logger = logging.getLogger("kessler")


# ---------------------------------------------------------------------------
# Application lifespan — runs on startup / shutdown
# ---------------------------------------------------------------------------

@asynccontextmanager
async def lifespan(app: FastAPI):
    """Pre-load satellite data on startup so the first request is fast."""
    import os
    from app.services import collision_service, llm_service, optimization_service, satellite_service, secondary_screening_service, session_context_service

    collision_service.ensure_collision_executor()
    secondary_screening_service.ensure_secondary_screening_ready()
    llm_service.initialize_llm_service(allow_invalid_startup=True)
    session_context_service.initialize_session_store()

    if os.getenv("KESSLER_SKIP_PRELOAD") != "1":
        logger.info("Kessler starting up — loading persistent satellite cache …")
        db_warnings = satellite_service.load_persisted_cache()
        for w in db_warnings:
            logger.warning("Persistent cache warning: %s", w)

        summary = satellite_service.get_summary()
        if summary["total_tracked"] > 0:
            logger.info(
                "Loaded %d persisted satellite records (status=%s).",
                summary["total_tracked"],
                satellite_service.get_data_source_status(),
            )
        elif not satellite_service._is_offline_mode():
            records, warnings, _ = satellite_service.get_all_satellites()
            logger.info("Pre-loaded %d satellite records.", len(records))
            for w in warnings:
                logger.warning("Startup warning: %s", w)
        else:
            logger.info("Offline mode active with no persisted satellite records.")
    else:
        logger.info("Kessler starting up — preload skipped (KESSLER_SKIP_PRELOAD=1).")

    from app.services import sentinel_service

    sentinel_service.restore_sentinel_on_startup()

    yield  # application runs

    sentinel_service.shutdown_sentinel()
    secondary_screening_service.shutdown_secondary_screening()
    from app.services import kb_retrieval_service

    await llm_service.shutdown_llm_service()
    session_context_service.shutdown_session_store()
    kb_retrieval_service.shutdown_retrieval_service()
    optimization_service.release_all_reconstructions()
    from app.services import collision_job_service, simulation_ai_service, simulation_service

    await simulation_ai_service.close_shared_http_client()
    simulation_service.shutdown_simulation_service()
    collision_job_service.shutdown_collision_jobs()
    collision_service.shutdown_collision_executor()
    satellite_service.shutdown_background_tasks()
    logger.info("Kessler shutting down.")


# ---------------------------------------------------------------------------
# Create the FastAPI app
# ---------------------------------------------------------------------------

app = FastAPI(
    title="Kessler",
    description="AI-powered space traffic monitoring and collision-warning system.",
    version=API_VERSION,
    docs_url=None if KESSLER_DISABLE_DOCS else "/docs",
    redoc_url=None if KESSLER_DISABLE_DOCS else "/redoc",
    openapi_url=None if KESSLER_DISABLE_DOCS else "/openapi.json",
    lifespan=lifespan,
)

_rate_limit_lock = threading.Lock()
_rate_limit_buckets: dict[str, deque[float]] = {}
_MAX_RATE_LIMIT_IPS = 2048


def _reset_rate_limiter_for_testing() -> None:
    with _rate_limit_lock:
        _rate_limit_buckets.clear()


class _PayloadTooLargeError(Exception):
    def __init__(self, limit: int) -> None:
        self.limit = limit


def _extract_client_ip(scope, raw_headers: dict[str, str]) -> str:
    """Resolve client IP using a single trusted-proxy boundary."""
    client = scope.get("client")
    peer_ip = client[0] if client else "unknown"
    trusted = app_config.KESSLER_TRUSTED_PROXY_IPS
    if peer_ip not in trusted:
        return peer_ip

    cf_ip = (raw_headers.get("cf-connecting-ip") or "").strip()
    if cf_ip:
        return cf_ip

    xff_raw = raw_headers.get("x-forwarded-for") or ""
    if xff_raw:
        # Walk right-to-left and pick the first IP not in trusted proxies so
        # client-supplied left-most entries cannot spoof the rate-limit key.
        for candidate in reversed([part.strip() for part in xff_raw.split(",") if part.strip()]):
            if candidate not in trusted:
                return candidate
    return peer_ip


class PublicTunnelSecurityMiddleware:
    """Pure ASGI middleware enforcing streaming body size limits, demo auth, and trusted-proxy rate limits."""

    def __init__(self, app_inner) -> None:
        self.app = app_inner

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        method = (scope.get("method") or "GET").upper()
        path = scope.get("path") or "/"
        raw_headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in (scope.get("headers") or [])}

        # 1. Pre-check Content-Length on mutating methods
        max_bytes = app_config.KESSLER_MAX_REQUEST_BODY_BYTES
        if method in {"POST", "PUT", "PATCH"}:
            cl_raw = raw_headers.get("content-length")
            if cl_raw is not None:
                try:
                    if int(cl_raw) > max_bytes:
                        resp = JSONResponse(
                            status_code=413,
                            content={"detail": f"Request body exceeds limit of {max_bytes} bytes."},
                        )
                        await resp(scope, receive, send)
                        return
                except ValueError:
                    resp = JSONResponse(status_code=400, content={"detail": "Invalid Content-Length header."})
                    await resp(scope, receive, send)
                    return

        # 2. Optional shared demo access code for public API routes
        demo_code = app_config.KESSLER_DEMO_ACCESS_CODE
        if demo_code and method != "OPTIONS" and path.startswith("/api/"):
            supplied = (raw_headers.get("x-kessler-demo-code") or "").strip()
            if not supplied or not hmac.compare_digest(supplied, demo_code):
                resp = JSONResponse(
                    status_code=401,
                    content={"detail": "Valid X-Kessler-Demo-Code header is required."},
                )
                await resp(scope, receive, send)
                return

        # 3. Trusted-proxy-aware per-IP sliding-window rate limit
        rpm = app_config.KESSLER_PUBLIC_RATE_LIMIT_PER_MINUTE
        if rpm > 0 and method != "OPTIONS" and path not in {"/", "/health", "/ready"}:
            client_ip = _extract_client_ip(scope, raw_headers)

            now = time.monotonic()
            cutoff = now - 60.0
            with _rate_limit_lock:
                bucket = _rate_limit_buckets.get(client_ip)
                if bucket is None:
                    if len(_rate_limit_buckets) >= _MAX_RATE_LIMIT_IPS:
                        oldest_ip = next(iter(_rate_limit_buckets))
                        del _rate_limit_buckets[oldest_ip]
                    bucket = deque()
                    _rate_limit_buckets[client_ip] = bucket
                while bucket and bucket[0] < cutoff:
                    bucket.popleft()
                if len(bucket) >= rpm:
                    resp = JSONResponse(
                        status_code=429,
                        headers={"Retry-After": "60"},
                        content={"detail": "Rate limit exceeded. Retry after 60 seconds."},
                    )
                    await resp(scope, receive, send)
                    return
                bucket.append(now)

        # 4. Incremental streaming body size guard (no unbounded request.body() buffering)
        if method not in {"POST", "PUT", "PATCH"}:
            await self.app(scope, receive, send)
            return

        received_bytes = 0
        response_started = False

        async def guarded_receive():
            nonlocal received_bytes
            message = await receive()
            if message.get("type") == "http.request":
                chunk = message.get("body", b"")
                received_bytes += len(chunk)
                if received_bytes > max_bytes:
                    raise _PayloadTooLargeError(max_bytes)
            return message

        async def tracked_send(message):
            nonlocal response_started
            if message.get("type") == "http.response.start":
                response_started = True
            await send(message)

        try:
            await self.app(scope, guarded_receive, tracked_send)
        except _PayloadTooLargeError as exc:
            if not response_started:
                resp = JSONResponse(
                    status_code=413,
                    content={"detail": f"Request body exceeds limit of {exc.limit} bytes."},
                )
                await resp(scope, receive, send)


# Add PublicTunnelSecurityMiddleware first, then CORSMiddleware outside it so
# 401/413/429 responses still carry valid CORS headers for the allowed origin.
app.add_middleware(PublicTunnelSecurityMiddleware)
app.add_middleware(
    CORSMiddleware,
    allow_origins=KESSLER_CORS_ORIGINS,
    allow_credentials=False,
    allow_methods=["GET", "POST", "DELETE", "OPTIONS"],
    allow_headers=["*"],
)

# Mount routers
app.include_router(ai_router)
app.include_router(satellite_router)
app.include_router(orbit_router)
app.include_router(collision_router)
app.include_router(risk_router)
app.include_router(maneuver_router)
app.include_router(knowledge_router)
app.include_router(simulation_router)
app.include_router(sentinel_router)


# ---------------------------------------------------------------------------
# Root health-check endpoint
# ---------------------------------------------------------------------------

@app.get(
    "/",
    response_model=HealthResponse,
    tags=["Health"],
    summary="API health check",
)
def health_check():
    """Return basic API status information."""
    return HealthResponse(version=API_VERSION)


@app.get(
    "/health",
    response_model=HealthResponse,
    tags=["Health"],
    summary="API liveness check",
)
def liveness_check():
    return HealthResponse(version=API_VERSION)


@app.get(
    "/ready",
    tags=["Health"],
    summary="API readiness check",
)
def readiness_check():
    from app.services import satellite_service, session_context_service

    summary = satellite_service.get_summary()
    stats = session_context_service.get_session_stats()
    if not stats["initialized"]:
        raise HTTPException(status_code=503, detail="Session store is not initialized.")
    if summary["total_tracked"] == 0 and satellite_service._is_offline_mode():
        raise HTTPException(status_code=503, detail="Offline mode active with empty satellite catalog.")
    return {
        "status": "ready",
        "version": API_VERSION,
        "total_tracked": summary["total_tracked"],
        "data_source_status": satellite_service.get_data_source_status(),
        "offline_mode": satellite_service._is_offline_mode(),
        "session_store_initialized": bool(stats["initialized"]),
    }
