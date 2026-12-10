FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PORT=8000 \
    KESSLER_CACHE_DB_PATH=/app/data/kessler_expanded_master.db \
    STARLINK_SAMPLE_SIZE=500 \
    CATALOG_MAX_OBJECTS=2000 \
    CATALOG_SELECTION_STRATEGY=deterministic_nested \
    CELESTRAK_DEBRIS_GROUPS=cosmos-2251-debris,fengyun-1c-debris,iridium-33-debris,cosmos-1408-debris \
    ORBIT_POSITIONS_MAX_LIMIT=2000 \
    COLLISION_MAX_OBJECTS=2000 \
    COLLISION_MAX_PAIRS=2000000 \
    COLLISION_MAX_COARSE_PAIR_INTERVALS=4500000000 \
    COLLISION_MAX_CANDIDATE_INTERVALS=400000 \
    COLLISION_MAX_REFINEMENT_EVALS_PER_SCREENING=2000000

WORKDIR /app

RUN apt-get update \
    && apt-get install -y --no-install-recommends libgomp1 \
    && rm -rf /var/lib/apt/lists/* \
    && addgroup --system kessler \
    && adduser --system --ingroup kessler kessler

COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir --extra-index-url https://download.pytorch.org/whl/cpu -r /app/requirements.txt

COPY app /app/app
COPY knowledge_base /app/knowledge_base

RUN mkdir -p /app/data /app/knowledge_base/models && chown -R kessler:kessler /app

USER kessler

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=25s --retries=3 \
  CMD sh -c "python -c \"import os, urllib.request; urllib.request.urlopen(f'http://127.0.0.1:{os.environ.get(\\\"PORT\\\", \\\"8000\\\")}/ready', timeout=4)\"" || exit 1

# Single-worker uvicorn is mandatory for in-memory session, simulation, and background job state.
# --no-proxy-headers preserves scope["client"] so PublicTunnelSecurityMiddleware is the single trusted-proxy boundary.
CMD ["sh", "-c", "python -m uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8000} --workers 1 --no-proxy-headers"]
