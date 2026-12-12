# Kessler Backend — Production & Cloud Deployment Guide

The Kessler backend is a standalone FastAPI + Skyfield + SciPy + RAG + AI Flight Director service (`--workers 1` single-process architecture). It operates independently of any frontend and exposes OpenAPI schemas at `/openapi.json`, `/docs`, and `/redoc`.

---

## 1. Recommended Cloud Architecture (Vercel + AWS EC2)

- **Frontend (Vercel):** Deploy `frontend/` using [vercel.json](../frontend/vercel.json) (`npm run build`, `dist/` output, SPA rewrites excluding `/cesium/*`, `/assets/*`, `/models/*`, immutable cache headers for Cesium static assets).
  - Set Vercel environment variables:
    - `VITE_API_BASE_URL=https://api.your-domain.example` (no trailing slash)
    - `VITE_DEFAULT_POSITIONS_LIMIT=2000`
- **Backend (AWS EC2 / Docker):** Deploy via [docker-compose.prod.yml](../docker-compose.prod.yml) and [Dockerfile](./Dockerfile) behind Nginx or Caddy terminating TLS (`https://api.your-domain.example` -> `127.0.0.1:8000`).
  - **Single-Worker Requirement:** Always run Uvicorn with `--workers 1`. Session context, simulation scenarios, avoidance results, and background collision job queues are stored in-memory within the single process.

---

## 2. Persistent Storage, 2,000-Object Catalog & NASA RAG

- **SQLite Catalog (`/app/data/kessler_expanded_master.db`):**
  - Mount a persistent EBS volume at `./backend/data:/app/data`.
  - Copy the verified 3,183-record master database (`kessler_expanded_master.db`: `1` ISS, `500` Starlink, `2,682` debris) into `/app/data/`.
  - Active 2,000-object defaults: `STARLINK_SAMPLE_SIZE=500`, `CATALOG_MAX_OBJECTS=2000`, `CATALOG_SELECTION_STRATEGY=deterministic_nested`, `ORBIT_POSITIONS_MAX_LIMIT=2000`, `COLLISION_MAX_OBJECTS=2000`, `COLLISION_MAX_PAIRS=2000000`, `COLLISION_MAX_COARSE_PAIR_INTERVALS=4500000000`.
  - If external CelesTrak endpoints return `403`/`500`/`429`, set `KESSLER_OFFLINE_MODE=1` to serve the persisted 2,000-object catalog safely.
- **NASA RAG & Embedding Models (`/app/knowledge_base`):**
  - Mount persistent volumes for `models/` (~1.21 GB), `processed/` (~5.6 MB), and `chroma/` (~5.6 MB).
  - To provision or rebuild the 902-chunk NASA handbook index on a fresh Linux host:
    ```bash
    python -m app.kb_cli provision-tokenizer
    python -m app.kb_cli provision-model
    python -m app.kb_cli provision-reranker
    python -m app.kb_cli process --rebuild
    python -m app.kb_cli build-index --rebuild
    python -m app.kb_cli validate-index
    ```

---

## 3. Secure Production Environment Variables (`backend/.env.prod`)

Create this private file before running Compose. Set a unique high-entropy ASCII
access code and the real frontend origin. Compose enforces authentication,
disabled docs, disabled forced refresh and port 8000 over env_file settings.
For a public tunnel without Compose use the same protections and start Uvicorn
with `--workers 1 --no-proxy-headers`. Trust only the actual proxy peer IPs.
The public health and readiness probes remain available. Grant the container
user write access to the data mount. Back up Sentinel state alongside the cache.
Keep AI disabled until one provider is configured. The optional Ollama service
shares backend loopback. Pull models inside the service with
`docker compose -f docker-compose.prod.yml exec ollama ollama pull qwen3:4b-instruct`.

```env
KESSLER_REQUIRE_AUTH=1
KESSLER_DEMO_ACCESS_CODE=
KESSLER_DISABLE_DOCS=1
KESSLER_DISABLE_FORCE_REFRESH=1
KESSLER_PUBLIC_RATE_LIMIT_PER_MINUTE=120

# Catalog & Screening
KESSLER_CACHE_DB_PATH=/app/data/kessler_expanded_master.db
STARLINK_SAMPLE_SIZE=500
CATALOG_MAX_OBJECTS=2000
CATALOG_SELECTION_STRATEGY=deterministic_nested
CELESTRAK_DEBRIS_GROUPS=cosmos-2251-debris,fengyun-1c-debris,iridium-33-debris,cosmos-1408-debris
ORBIT_POSITIONS_MAX_LIMIT=2000
COLLISION_MAX_OBJECTS=2000
COLLISION_MAX_PAIRS=2000000
COLLISION_MAX_COARSE_PAIR_INTERVALS=4500000000
COLLISION_BG_MAX_HORIZON_HOURS=168

# CORS & Request Limits (restrict strictly to your Vercel HTTPS origin)
KESSLER_CORS_ORIGINS=https://your-kessler-app.vercel.app
KESSLER_MAX_REQUEST_BODY_BYTES=1048576

# Set AI_ENABLED=1 and AI_ALLOW_REMOTE_INFERENCE=1 only for a configured remote provider.
# Option A: Cloud OpenAI-Compatible AI Provider (recommended for 4 GB EC2)
AI_ENABLED=0
AI_PROVIDER=openai_compatible
AI_ALLOW_REMOTE_INFERENCE=0
AI_MODEL_ID=your-model-id
AI_BASE_URL=https://api.your-provider.example/v1
AI_API_KEY=<set-secret-on-server-only>
AI_READ_TIMEOUT_SECONDS=60
AI_TOTAL_DEADLINE_SECONDS=75

# For local AI replace option A, clear AI_API_KEY and set AI_ENABLED=1.
# Option B: Self-Hosted Ollama (--profile local-ai; requires >= 8-16 GB RAM)
# AI_PROVIDER=ollama
# AI_ALLOW_REMOTE_INFERENCE=0
# AI_MODEL_ID=qwen3:4b-instruct
# AI_BASE_URL=http://127.0.0.1:11434
# AI_READ_TIMEOUT_SECONDS=120
# AI_TOTAL_DEADLINE_SECONDS=120
```

Never place `AI_API_KEY` or any credentials in `frontend/` or commit `.env.prod`.

---

## 4. Minimum Resource & Monthly Cost Estimates (USD)

- **Vercel Frontend:** Hobby ($0/mo for personal/demo) or Pro ($20/mo).
- **EC2 Backend + Cloud AI API (or `AI_ENABLED=0`):**
  - `t3.medium` (2 vCPU, 4 GB RAM, 20 GB gp3 EBS) — ~$30–$35/mo. Supports 2,000-object catalog, SGP4, 168h `single_vs_all`, RAG retrieval (~960 MB peak RSS), and PDF export.
- **EC2 Backend + Self-Hosted `ollama` (`qwen3:4b-instruct` 3.5 GB):**
  - `t3.large` / `t3.xlarge` (8–16 GB RAM, 30 GB gp3 EBS) — ~$65–$130/mo, or GPU `g4dn.xlarge` for fast inference.

---

## 5. Post-Deployment Verification & Rollback

1. **Automated Verification:**
   ```bash
   python backend/scripts/verify_deployment.py --base-url https://api.your-domain.example --expected-objects 2000
   ```
2. **Health Checks:** `GET /health` (liveness) and `GET /ready` (catalog & session readiness, `200` ready / `503` degraded).
3. **Rollback Procedure:**
   - **Frontend (Vercel):** Promote the previous immutable deployment in the Vercel dashboard (`Rollback`).
   - **Backend (EC2):**
     ```bash
     git checkout 4eae0b8
     cp /backups/kessler_expanded_master.db ./backend/data/kessler_expanded_master.db
     docker compose -f docker-compose.prod.yml up -d --build
     ```
