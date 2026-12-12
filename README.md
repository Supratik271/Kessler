# Kessler 🛰️

**AI-powered space traffic monitoring and collision-warning system.**

Built for a 48-hour hackathon.

## Features (Step 1)

- Fetches real satellite data from CelesTrak GP API (OMM CSV format)
- Tracks ISS, Starlink satellites, and Cosmos 2251 debris
- Validates orbital data with Pydantic models
- Verifies Skyfield OMM parsing compatibility
- In-memory caching with configurable refresh intervals
- FastAPI REST endpoints with Swagger docs

## Quick Start (Windows PowerShell)

```powershell
# 1. Navigate to the backend directory
cd backend

# 2. Create a virtual environment
python -m venv venv

# 3. Activate it
.\venv\Scripts\Activate.ps1

# 4. Install dependencies
pip install -r requirements.txt

# 5. Copy the example env file
if (!(Test-Path .env)) { Copy-Item .env.example .env }

# 6. Start the server
uvicorn app.main:app --reload

# 7. Open the API docs
# Navigate to http://127.0.0.1:8000/docs
```

## Environment setup

Start from the repository root. On macOS or Linux use `python3 -m venv venv`
inside backend, `source venv/bin/activate` and `cp -n .env.example .env`.
In a second terminal run `cd frontend`, `npm ci` and `npm run dev`.
The optional frontend template leaves the API base empty for the Vite proxy
on localhost port 5173 targeting 127.0.0.1 port 8000. Vite values are public
and applied at build time. Restart after edits.

Process variables override backend/.env, which overrides code defaults.
Keep one assignment per key. Omit optional overrides instead of leaving
numbers or booleans blank. Keep existing credentials and catalog preferences.
Older templates may pin legacy sampling or screening limits. Compare with
backend/.env.example before changing them. Omit KESSLER_CACHE_DB_PATH for
automatic expanded-master detection. AI_MODEL_ID selects an installed model.
Telegram management and imports require KESSLER_DEMO_ACCESS_CODE. Set
TELEGRAM_BOT_TOKEN only on the backend and pair via Sentinel. Existing
watchlists, schedules and alert preferences stay in the Sentinel database.
An empty offline catalog returns 503 from /ready. For public deployments
follow [the deployment guide](backend/DEPLOYMENT.md).
Run `python -m pytest tests/test_environment.py` from backend to check configuration.

## API Endpoints

| Method | Path | Description |
|--------|------|-------------|
| GET | `/` | Health check |
| GET | `/api/satellites` | List satellites (optional: `?category=iss&limit=10`) |
| GET | `/api/satellites/summary` | Dataset summary |
| GET | `/api/satellites/{norad_id}` | Satellite by NORAD ID |
| GET | `/api/orbits/positions` | Estimated GCRS & WGS84 positions (`?category=&limit=&at=`) |
| GET | `/api/orbits/{norad_id}/position` | Single satellite position & velocity (`?at=`) |
| GET | `/api/orbits/{norad_id}/trajectory` | Future SGP4 trajectory (`?duration_hours=24&step_seconds=60`) |
| GET | `/api/collisions/screen` | Conjunction screening (`?mode=&horizon_hours=&coarse_step_seconds=&threshold_km=`) |
| GET | `/api/collisions/satellite/{norad_id}` | Screen a single satellite against eligible objects |
| GET | `/api/collisions/summary` | Most recent completed collision screening summary |
| GET | `/api/knowledge/status` | Knowledge base index, corpus, and model readiness status |
| POST | `/api/knowledge/retrieve` | Hybrid semantic + BM25 + cross-encoder RAG evidence retrieval |

## Running Tests

```powershell
# Offline regression suite (mocked HTTP, real Skyfield/SGP4 math)
python -m pytest tests/ -v -m "not live"

# Coordinated live CelesTrak integration test
python -m pytest tests/test_orbits.py -v -m live -s
```

## Orbital Propagation & Reliability (Step 2)

- **Cache & Provider Protections**: Per-category `RLock` synchronization with **persistent SQLite caching** (optional `KESSLER_CACHE_DB_PATH` override) preserves orbital records, retrieval timestamps, refresh intervals, and failure cooldowns across restarts. Enforces a 2-hour (`CACHE_DURATION_SECONDS >= 7200`) minimum refresh interval and failure cooldown (`CELESTRAK_FAILURE_COOLDOWN_SECONDS=300`, respecting `Retry-After` headers). Expired cached data is served immediately without blocking while a background refresh runs; failed or "not updated" refreshes retain existing records.
- **Offline Demonstration Mode**: Set `KESSLER_OFFLINE_MODE=1` (and optionally `KESSLER_DEMO_REFERENCE_TIME=2026-11-27T15:15:00Z`) to run completely offline from persisted or imported (`export_dataset` / `import_dataset`) datasets without contacting CelesTrak. API responses expose `data_source_status` (`live`, `persisted`, `stale`, `demonstration`, `unavailable`), `offline_mode`, and `reference_time_mode`.
- **API Behavior**: `/api/orbits/*` endpoints return GCRS Cartesian positions (`km`), GCRS velocities (`km/s`), and WGS84 geodetic coordinates (`latitude_deg`, `longitude_deg`, `altitude_km`). Returns `404` when an object is confirmed untracked, `422` for invalid parameters or known-object propagation failures, and `503` when incomplete/unavailable provider data prevents lookup or propagation.
- **Orbital Element Age**: `orbital_epoch` (explicit UTC), `retrieved_at`, and `calculation_timestamp_utc` remain distinct. Elements older than `ORBIT_EPOCH_AGE_WARNING_DAYS` (default `7` days, a development heuristic) at either end of a prediction window emit accuracy warnings.
- **Batch Propagation & Memory Budget**: `orbit_service.propagate_batch()` returns `(N, T, 3)` GCRS position/velocity arrays, `(N, T)` boolean validity masks, and aligned per-object reliability metadata. `ORBIT_BATCH_MAX_OBJECT_TIME_SAMPLES` (`500,000`) bounds single-batch memory. Because 593 objects × 1,441 timestamps (24h @ 60s) = `854,513` samples exceeds `500,000`, Step 3 should slice the 24-hour window into bounded time windows (`<= 500,000 / N` timestamps per batch) with a small overlapping boundary window (e.g. `1–2` steps) so every object pair shares identical timestamps and no boundary encounter is missed.
- **Scientific Disclaimer**: Kessler uses public CelesTrak GP elements and SGP4 propagation for preliminary screening and hackathon demonstrations. It is **not** an operationally certified collision-avoidance system. A separation below the reporting threshold (default `15 km`) is a predicted close approach, not a confirmed physical collision or collision probability.
- **Collision Screening (Step 3)**: `/api/collisions/*` screens canonical object pairs (`satellites_vs_debris` default, `satellites_vs_satellites`, `single_vs_all`, `all_pairs`) over a coarse UTC grid (default `24h @ 60s`), using incremental memory-budgeted time windows (`COLLISION_MAX_TEMP_MEMORY_MB=256.0`), interval-wide Taylor radial-envelope shell filtering, hierarchical swept-AABB spatial broad-phase, heuristic orbital tidal-gradient/acceleration bounds (`r >= 6371 km`, `MU = 398600.4418 km^3/s^2`, `+0.002 km/s^2` J2/drag allowance, disabled outside the orbital domain), batched wave adaptive subdivision with `r · v` derivative root bracketing, screening-local object-time state reuse, and batched Golden-Section TCA refinement (`<= 0.005s` target tolerance). Concurrent equivalent requests are deduplicated via atomic single-flight slot ownership, and completed results are cached using an O(1) dataset-token fast path by scoped dataset SHA-256 identity and screening parameters. Note: broad-phase acceleration and radial-envelope bounds under SGP4 drag/J2 perturbations are heuristic rather than mathematically guaranteed across all physical conjunctions.

## Knowledge Base & RAG Retrieval (Step 5)

- **Corpus, Processing & Vector Index**:
  - **Six eligible source documents** (`corpus_version`: `56aab782668a0081`; Vallado Spacetrack Report #3 and ESA ESSB-ST-U-007 remain excluded from automated indexing due to unresolved permissions).
  - **1,496 processed segments** chunked into **899 indexed chunks** (`processing_id`: `d3adf3d70ad9492b`, `index_id`: `e52d7ec59a3c4dcf`).
  - **384-dimensional normalized embeddings** via `BAAI/bge-small-en-v1.5` (pinned revision `5c38ec7c405ec4b44b94cc5a9bb96e735b38267a`) stored in persistent ChromaDB (`kessler_kb_v1`).
- **Frozen Retrieval Configuration**:
  - `KB_RERANKER_TOP_N=8`, `KB_RERANKER_FUSION_WEIGHT=0.65`, `KB_RRF_FUSION_WEIGHT=0.35`, `KB_SUFFICIENCY_MIN_RERANK_SCORE=-2.5`, `KB_SUFFICIENCY_LIMITED_RERANK_SCORE=-1.2`.
  - Cross-encoder reranker: `BAAI/bge-reranker-base` (pinned revision `2cfc18c9415c912f9d8155881c133215df768a70`).
  - Frozen `RankingConfigID`: `2052ab0094fbf38d` | `Index ID`: `e52d7ec59a3c4dcf`.
- **Verified Performance, Concurrency & Regression Results**:
  - **Cold retrieval**: `42.42 seconds` (includes initial snapshot, ChromaDB, embedding, and reranker loading).
  - **Warm uncached median**: `3.90 seconds` | **Warm p95**: `5.11 seconds` | **Cached median**: `12.13 milliseconds`.
  - **Concurrency saturation (8 concurrent requests)**: `2` successful (`HTTP 200`), `6` controlled `HTTP 429` busy responses, `0` unexpected failures.
  - **Recovery & responsiveness**: Successful cached and uncached post-saturation recovery, and successful lightweight orbital propagation (`GET /api/orbits/25544/position`) during concurrent retrieval.
  - **Offline regression suite**: `186 passed, 0 failed, 4 deselected` (`178.03 seconds`, `pip check` and static compilation clean, satellite DB hashes unchanged).
- **Remaining Limitations**:
  - Held-out `nDCG@5` improvement was `0.0309`, below the predefined `0.05` improvement target.
  - Evaluation relevance labels were rule-adjudicated without independent human review.
  - Combined server peak RSS measurement remains unreliable and unverified.
  - Concurrent physics verification covers the tested lightweight endpoint (`GET /api/orbits/25544/position`) only.
  - Retrieval evidence is not operational spacecraft safety certification.

## LLM Foundation & Structured Response Infrastructure (Phase 6A)

- **Provider Architecture**: Provider-independent async LLM service (`app/services/llm_service.py`) using `httpx.AsyncClient` and Pydantic v2 (`app/models/llm.py`), supporting local **Ollama** (`http://127.0.0.1:11434` default) and explicit **OpenAI-compatible** endpoints (`AI_ALLOW_REMOTE_INFERENCE=1` + `https://` + `AI_API_KEY` required for remote hosts).
- **Disabled-by-Default & Safe Startup**: `AI_ENABLED=0` by default; disabled or invalid `AI_*` configuration never prevents satellite, orbit, collision, maneuver, or knowledge-retrieval services from starting.
- **Trust Boundaries & Structured Validation**: Strict separation between trusted system instructions, `TrustedApplicationContext`, and `<UNTRUSTED_USER_INPUT>`. Native provider JSON schema enforcement is preferred (`format` schema on Ollama, `response_format: json_schema` on OpenAI-compatible), with `AI_THINKING_MODE=off` by default (sending top-level `think: false` for thinking-capable Ollama models while preserving `message.thinking` separation and non-thinking model compatibility), explicit `AI_ALLOW_COMPATIBILITY_MODE=1` fallback, at most one bounded repair attempt within the single monotonic `AI_TOTAL_DEADLINE_SECONDS`, and server-owned metadata (`request_id`, `generated_at_utc`, `usage`, `timings`, `status`).
- **Context & Concurrency Bounds**: Conservative character-to-token accounting (or local `AI_TOKENIZER_DIR` when configured), streaming `AI_MAX_RESPONSE_BYTES` enforcement during transport, bounded active/queued permits (`AI_MAX_CONCURRENT_REQUESTS=2`, `AI_MAX_QUEUED_REQUESTS=4`), and explicit rejection of unsupported event-specific queries in foundation mode.
- **Manual Diagnostics & Smoke Test**: Run `python -m app.llm_cli llm-status --probe` and `python -m app.llm_cli llm-smoke-test`. No final Flight Director chat API or tool orchestration is exposed in Phase 6A.

## Grounded Physics & Scientific RAG Integration (Phase 6B)

- **Deterministic Context Orchestration**: `app/services/grounded_ai_service.py` and `app/services/grounded_context_service.py` connect satellite, orbit, collision, risk, maneuver, optimization, secondary-screening, and Step 5 RAG services in-process under a single monotonic deadline without blocking the FastAPI event loop.
- **Trusted Fact & Citation Integrity**: Authoritative numbers, units (`km`, `m`, `km/s`, `m/s`), `risk_score` vs. collision probability distinctions, `unverified_hypothetical` maneuver statuses, and Step 5 `CitationRecord` metadata are server-owned (`app/models/grounded_ai.py`). `app/services/grounded_validation_service.py` validates fact/evidence references, unit/numeric consistency, and safety constraints, and revalidates context before publication.
- **Complete 4096-Token Budgeting**: Priority-ordered context assembly validates the full serialized prompt (instructions, user query, trusted facts, warnings, complete evidence items, schema, repair reserve, and 1024-token output budget), omitting whole evidence items when needed without truncating instructions or passages.
- **Manual Verification**: Run `python -m app.llm_cli grounded-verify --scenario <1..10>` and `python benchmarks/verify_phase6b_combined.py`.

## AI Flight Director — Hybrid Deterministic Architecture (Step 6 / Phases 6C–6D)

- **Deterministic Scientific Authority (`app/services/decision_support_service.py`)**: All authoritative scientific conclusions—satellite identity, orbital parameters, data freshness, conjunction participants/TCA/separation/relative velocity, heuristic risk score/confidence, historical vs. upcoming classification, maneuver suitability (`no_suitable_candidate` vs. evaluated), secondary-screening availability/completeness, modeled constraint satisfaction (`operationally_approved=False`), and operational limitations—are owned exclusively by deterministic backend services.
- **Intent-Based Execution**:
  - **Deterministic factual requests** (`satellite_identification`, `orbital_trajectory`, `conjunction_analysis`, `risk_confidence`, `maneuver_analysis`, `maneuver_comparison`, `secondary_screening` without explanatory cues) execute directly from authoritative backend data (`outcome_status="succeeded_deterministic"`) with zero LLM inference and zero RAG retrieval (`include_rag_evidence=False`).
  - **General scientific requests** (`general_scientific`) continue using Step 5 grounded RAG + `qwen3:4b-instruct` with deterministic schema/citation/numeric validation.
  - **Mixed analytical requests** (entity-specific queries with explanatory cues) compute authoritative conclusions deterministically and invoke bounded LLM explanation separately; if LLM explanation fails or is rejected, `DecisionOutcomeStatus.PARTIAL_RESULTS` preserves the deterministic `direct_answer` and `authoritative_facts` rather than hiding server-owned conclusions.
- **Public AI API Contracts (`app/routers/ai_router.py`, `app/models/decision_support.py`)**:
  - `GET /api/ai/status` — provider, configuration, and session store status.
  - `POST /api/ai/grounded-generate` — low-level grounded generation (`GroundedGenerationRequest` -> `GroundedAIResponse`).
  - `POST /api/ai/decision-support` — conversational Flight Director (`DecisionSupportRequest` -> `DecisionSupportResponse` with `resolved_intent`, `outcome_status`, `direct_answer`, `authoritative_facts`, `ai_interpretation`, `risk_summary`, `modeled_constraint_outcome`, `candidate_comparison`, `resolved_citations`, `is_abstention`, and `provenance`).
  - `GET /api/ai/sessions/{session_id}` / `DELETE /api/ai/sessions/{session_id}` — multi-turn session context inspection and cleanup.
- **Key Configuration**:
  - `AI_ENABLED` (`0` default), `AI_PROVIDER` (`ollama`), `AI_MODEL_ID` (`qwen3:4b-instruct`), `AI_BASE_URL` (`http://127.0.0.1:11434`), `AI_TOTAL_DEADLINE_SECONDS`, `KESSLER_CACHE_DB_PATH` (optional path override for isolated verification copies without modifying `data/kessler_cache.db` or `data/kessler_cache_backup.db`).
- **Step 6 Final Verification Snapshot (Hackathon Closure)**:
  - **Offline regression**: `213` passed initially; remaining `2` passed after removing the database environment override.
  - **Unified runtime verification (`phase6-verify`)**: `30/33`.
  - **Automated AI evaluation (`eval-run`)**: `17/23` (`overall_passed: false` in preserved `docs/reports/phase6d_eval_report.json` with unmet acceptance targets).
  - **Grounded LLM explanation success**: `64.29%`.
  - **Deterministic factual correctness**: `100%` across `4` applicable evaluation cases.
  - **Intent & entity resolution**: `100%`.
  - **Reported scientific safeguard violations**: `0`.
  - **Multi-turn evaluation accuracy**: `0%`.
  - **Warm AI evaluation latency**: `20.91` seconds.
  - **Database integrity**: Both original database SHA-256 hashes unchanged (`data/kessler_cache.db`: `668f8893080baa657c5f6bb7b80bb2e152e4ea47c3547a92c800ac2cc51ecb02`; `data/kessler_cache_backup.db`: `e44ff2fbcd6b4b213f5d88d367e9f40353c9845def6e6c682a8c281a3f216100`).
- **Known Limitations (Step 6)**:
  - **Evaluation-contract mismatch**: Several historical evaluation expectations in `docs/reports/phase6d_eval_report.json` still reflect pre-hybrid expectations and remain preserved as-is alongside unmet acceptance targets.
  - **Abstention classification**: Honest insufficient-evidence abstentions (`is_abstention=True`) are tracked separately, but prompt-level abstention vs. partial-explanation boundaries remain heuristic.
  - **Estimated orbital parameters**: `Estimated Perigee Altitude` and `Estimated Apogee Altitude` in satellite context are two-body Keplerian estimates derived from OMM `mean_motion` and `eccentricity` (not osculating ephemeris extrema).
  - **Incomplete LLM explanation reliability & graceful fallback**: Small local `qwen3:4b-instruct` explanations can still fail validation or time out on complex prompts (`64.29%` grounded LLM success; `0%` multi-turn eval accuracy); the backend falls back gracefully to deterministic authority (`PARTIAL_RESULTS` or `DETERMINISTIC_FALLBACK`).
  - **No operational flight readiness or guaranteed hallucination prevention**: Kessler is a hackathon decision-support prototype; it does not certify maneuvers (`operationally_approved=False`) and does not guarantee complete hallucination prevention.

## Project Structure

```
Kessler/
├── backend/
│   ├── app/
│   │   ├── __init__.py
│   │   ├── main.py          # FastAPI app & endpoints
│   │   ├── config.py        # Configuration via env vars
│   │   ├── models/
│   │   │   ├── __init__.py
│   │   │   └── satellite.py # Pydantic data models
│   │   ├── routers/
│   │   │   ├── __init__.py
│   │   │   └── satellite_router.py  # API route handlers
│   │   └── services/
│   │       ├── __init__.py
│   │       └── satellite_service.py # Data fetching & caching
│   ├── tests/
│   │   └── test_satellites.py       # Pytest suite
│   ├── requirements.txt
│   └── .env.example
├── frontend/
│   └── .gitkeep
├── .gitignore
└── README.md
```

## Data Sources

- [CelesTrak GP API](https://celestrak.org/NORAD/elements/gp.php)
- Format: OMM-compatible CSV

## Tech Stack

- Python, FastAPI, Uvicorn
- Skyfield (orbital mechanics)
- HTTPX (async HTTP client)
- Pydantic (data validation)
- Pytest (testing)

## License

Hackathon project — not for production use.
