# Kessler Backend — Frontend Integration & Handover Guide

This document is the self-contained integration contract for building a new frontend against the Kessler backend (`FastAPI` + `Skyfield` + `SciPy` + `RAG` + `AI Flight Director`). Live interactive OpenAPI schemas are served at `/openapi.json`, `/docs` (Swagger UI), and `/redoc`.

---

## 1. Backend Startup & Offline Demonstration Configuration

### 1.1 Local Development / Offline Demonstration (Windows PowerShell)

From the repository root, after supplying the optional backup dataset (excluded from Git), use an isolated copy of `data/kessler_cache_backup.db` so neither `data/kessler_cache.db` nor `data/kessler_cache_backup.db` is overwritten:

```powershell
cd backend
Copy-Item .\data\kessler_cache_backup.db .\data\kessler_cache_verify_copy.db -Force
$env:KESSLER_CACHE_DB_PATH = "data/kessler_cache_verify_copy.db"
$env:KESSLER_OFFLINE_MODE = "1"
$env:KESSLER_DEMO_REFERENCE_TIME = "2026-11-28T06:30:00Z"
$env:KESSLER_CORS_ORIGINS = "http://localhost:5173,http://127.0.0.1:5173"
$env:AI_ENABLED = "0"   # Set to "1" with local Ollama (qwen3:4b-instruct) if AI explanations are needed
.\venv\Scripts\python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

### 1.2 Genuine Offline Demonstration Screening Preset

- **Reference Time:** `2026-11-28T06:30:00Z`
- **Screening Mode:** `satellites_vs_debris`
- **Horizon:** `72` hours
- **Threshold:** `50` km
- **Coarse Step:** `60` seconds
- **Verified Catalog Pair (Reference Only):** `STARLINK-1047` (`44752`) vs `COSMOS 2251 DEB` (`34452`), predicted separation ~`39.0795 km`, relative speed ~`13.6593 km/s`, TCA ~`2026-11-30T09:55:41.688504Z`. Locate events dynamically by `norad_cat_id`, never by array index or hardcoded `event_id`.

---

## 2. Recommended Frontend Integration Sequence

1. **Health & Readiness:** Poll `GET /health` (or `GET /`) for liveness and `GET /ready` for readiness (`200` when session store and catalog are ready, `503` otherwise).
2. **Catalog & Status:** Fetch `GET /api/satellites/summary` and `GET /api/satellites` to get `total_tracked`, category counts (`iss_count`, `starlink_count`, `debris_count`), `data_source_status`, `offline_mode`, and `warnings`.
3. **3D Orbital Positions:** Fetch `GET /api/orbits/positions?limit=1000` (capped at `ORBIT_POSITIONS_MAX_LIMIT=1000`; pass `at` ISO-8601 UTC timestamp in fixed demo mode). Render **WGS84** `geographic` (`longitude_deg`, `latitude_deg`, `altitude_km * 1000` m) on Earth-fixed globes—never pass `position` (`GCRS`) directly into Earth-fixed coordinates.
4. **Selected Satellite Trajectory:** On user selection, call `GET /api/orbits/{norad_id}/position` and `GET /api/orbits/{norad_id}/trajectory`. Never fetch trajectories for all catalog objects automatically.
5. **Conjunction Screening:** Only on explicit user action, call `GET /api/collisions/screen` (omit `target_norad_id` unless `mode=single_vs_all`).
6. **Deterministic Risk Assessment:** Call `POST /api/risk/assess` with trusted `conjunction_event_ids`.
7. **Maneuver Analysis:** Only allow non-debris spacecraft (`category != "debris"`) as `target_norad_id`. Call `POST /api/maneuvers/assess` as the primary workflow (or `POST /api/maneuvers/simulate` for trajectory preview).
8. **AI Flight Director:** Check `GET /api/ai/status?probe_provider=false`, manage sessions via `POST /api/ai/sessions`, and submit queries via `POST /api/ai/chat` using optimistic `expected_context_version`.

---

## 3. Coordinate Frames, Units & Scientific Constraints

- **Coordinate Frames:**
  - `position` (`x_km`, `y_km`, `z_km`) and `velocity` (`vx_km_s`, `vy_km_s`, `vz_km_s`, `speed_km_s`): **GCRS** (Geocentric Celestial Reference System), in `km` and `km/s`.
  - `geographic` (`latitude_deg`, `longitude_deg`, `altitude_km`): **WGS84** reference ellipsoid, degrees and `km`.
  - Maneuver `delta_v`: **m/s** in `rtn` (`radial_m_s`, `along_track_m_s`, `cross_track_m_s`) or `gcrs` (`vx_m_s`, `vy_m_s`, `vz_m_s`).
  - Maneuver `ManeuverSimulationResult` trajectories (`baseline_numerical_trajectory`, `maneuvered_numerical_trajectory`): **GCRS** (`timestamps_utc`, `positions_gcrs_km`, `velocities_gcrs_km_s`). Transform GCRS→ITRF at each sample timestamp before Earth-fixed rendering.
- **Timestamps:** All timestamps are timezone-aware **UTC ISO-8601**.
- **Risk Scores Are Not Probabilities:** `risk_score` (`0–100`) is a deterministic engineering heuristic. Covariance matrices and hard-body radii are absent in TLE/OMM data, so probability of collision (`Pc`) is unavailable (`pc_available=false`).
- **Hypothetical Maneuvers:** `capability_status` is `unverified_hypothetical` and `operationally_approved` is always `false`. `no_suitable_candidate` is a valid scientific outcome, not an application error. Missing/incomplete `secondary_screening` must never be treated as zero conflicts.
- **Result Lifetimes:** Screening cache TTL is `300s` (max `32`). Public maneuver/secondary-screening results (`/api/maneuvers/results/{result_id}`) have a `1800s` TTL (max `32`), returning `404` if never created and `410` if expired/evicted.

---

## 4. Public API Endpoints & Contracts

### 4.1 Health & Readiness

| Method | Path | Response Model | Notes |
| --- | --- | --- | --- |
| `GET` | `/` | `HealthResponse` | `{ "application": "Kessler", "status": "operational", "version": "0.1.0" }` |
| `GET` | `/health` | `HealthResponse` | Liveness probe (same payload as `/`) |
| `GET` | `/ready` | JSON object | `200` with `{ status: "ready", version, total_tracked, data_source_status, offline_mode, session_store_initialized }`, or `503` if uninitialized or offline with 0 records |

### 4.2 Satellites & Orbits

- **`GET /api/satellites/summary`** -> `SatelliteSummaryResponse`
  - Example response:
    ```json
    {
      "total_tracked": 592,
      "iss_count": 1,
      "starlink_count": 10,
      "debris_count": 581,
      "last_retrieved_at": "2026-11-28T06:00:00+00:00",
      "data_source_status": "persisted",
      "offline_mode": true,
      "warnings": []
    }
    ```
- **`GET /api/satellites`** (`category?: iss|starlink|debris`, `limit?: int >= 1`, `force_refresh?: bool=false`) -> `SatelliteListResponse` (`total`, `satellites[]`, `last_retrieved_at`, `cache_status`, `data_source_status`, `offline_mode`, `warnings`).
- **`GET /api/satellites/{norad_id}`** -> `SatelliteRecord` (`404` if absent).
- **`GET /api/orbits/positions`** (`category?`, `limit: 1..1000` default `100`, `at?: ISO-8601 UTC`) -> `OrbitPositionsResponse` (`calculation_timestamp_utc`, `total_available`, `selected_count`, `successful_count`, `failed_count`, `positions[]`, `cache_status`, `data_source_status`, `offline_mode`, `reference_time_mode`, `propagation_failures[]`).
- **`GET /api/orbits/{norad_id}/position`** (`at?: ISO-8601 UTC`) -> `SingleOrbitPositionResponse` (`404`, `422`, `503`).
- **`GET /api/orbits/{norad_id}/trajectory`** (`start_time?`, `duration_hours: 0<d<=72` default `24`, `step_seconds: 10..3600` default `60`) -> `OrbitPredictionResponse` (`trajectory[]`, `failed_samples_detail[]`, `requested_samples`, `successful_samples`, `failed_samples`).

### 4.3 Collision Screening & Deterministic Risk

- **`GET /api/collisions/summary`** -> `LatestCollisionSummaryResponse` (`available`, `summary`, `note`).
- **`GET /api/collisions/screen`**
  - Query params: `mode` (`satellites_vs_debris` | `satellites_vs_satellites` | `single_vs_all` | `all_pairs`), `start_time?`, `horizon_hours` (`0 < h <= 72`, default `24`), `coarse_step_seconds` (`10..120`, default `60`), `threshold_km` (`0.1..100`, default `15`), `target_norad_id?` (**only** supported with `mode=single_vs_all`), `category?`, `limit` (`1..1000`, default `100`).
  - Example response (`CollisionScreenResponse`):
    ```json
    {
      "summary": {
        "screening_id": "2c8d...",
        "dataset_id": "ba2f4959ae9e230f",
        "screening_mode": "satellites_vs_debris",
        "evaluation_reference_time_utc": "2026-11-28T06:30:00+00:00",
        "eligible_pairs": 6391,
        "fully_screened_pairs": 6391,
        "total_events_detected": 2,
        "returned_events": 2,
        "is_truncated": false,
        "completeness": "complete"
      },
      "events": [
        {
          "event_id": "29cc50a7d6770e14",
          "dataset_id": "ba2f4959ae9e230f",
          "tca_utc": "2026-11-30T09:55:41.688504+00:00",
          "minimum_separation_km": 39.0795,
          "relative_speed_km_s": 13.6593,
          "has_passed": false,
          "object_a": { "object_name": "COSMOS 2251 DEB", "norad_cat_id": 34452, "category": "debris" },
          "object_b": { "object_name": "STARLINK-1047", "norad_cat_id": 44752, "category": "starlink" }
        }
      ]
    }
    ```
- **`GET /api/collisions/satellite/{norad_id}`** -> `CollisionScreenResponse`.
- **`POST /api/risk/assess`**
  - Request: `{ "conjunction_event_ids": ["29cc50a7d6770e14"], "reference_time_utc": "2026-11-28T06:30:00Z" }`
  - Response (`BatchRiskAssessmentResponse`): `summary` + `assessments[]` containing `risk_score`, `risk_classification` (`critical|high|medium|low`), `score_contributions`, `data_confidence` (`high|medium|low`), `recommended_priority`, and structured `recommended_action` (`{ action_code, urgency_tier, requires_data_verification, requires_additional_validation, summary }`).

### 4.4 Maneuver Simulation, Optimization & Secondary Screening

- **`POST /api/maneuvers/assess`** (Primary end-to-end workflow) -> `FinalManeuverAssessmentResponse`
  - Request example:
    ```json
    {
      "conjunction_event_id": "29cc50a7d6770e14",
      "target_norad_id": 44752,
      "secondary_norad_id": 34452,
      "burn_window_start_utc": "2026-11-30T08:40:00Z",
      "burn_window_end_utc": "2026-11-30T09:40:00Z",
      "evaluation_horizon_hours": 4.0,
      "min_delta_v_m_s": 0.05,
      "max_delta_v_m_s": 2.0,
      "target_separation_km": 45.0,
      "search_profile": "fast_triage",
      "max_candidates": 6,
      "max_wall_clock_seconds": 15.0,
      "dynamics_model": "central_plus_j2",
      "evaluation_reference_time_utc": "2026-11-28T06:30:00Z"
    }
    ```
  - Key response fields: `result_id`, `optimization_status` (`suitable_candidates_found`, `only_below_target_candidates_found`, `no_suitable_candidate`, `aborted_budget_exhausted`, `invalid_inputs`), `final_status` (`screened_candidate_meets_modeled_constraints`, `no_suitable_candidate`, etc.), `capability_status` (`unverified_hypothetical`), `selected_delta_v`, `representation_consistent_improvement_km`, `secondary_screening`, `screening_completeness`, `model_disagreement`, `reason_codes`, `expires_at_utc`.
- **`POST /api/maneuvers/simulate`** (`PublicManeuverSimulateRequest`) -> `ManeuverSimulationResult`
- **`POST /api/maneuvers/optimize`** (`PublicManeuverOptimizeRequest`) -> `PublicManeuverOptimizeResponse`
- **`POST /api/maneuvers/secondary-screen`** (`SecondaryScreeningRequest`) -> `SecondaryScreeningResult`
- **`GET /api/maneuvers/results/{result_id}`** -> `PublicResultEnvelope` (`404` unknown, `410` expired/evicted)
- **`DELETE /api/maneuvers/results/{result_id}`** -> releases finalist reconstruction leases.

### 4.5 AI Flight Director & Knowledge Retrieval

- **`GET /api/ai/status?probe_provider=false`** -> `AIStatusResponse` (`llm.enabled`, `llm.provider`, `llm.model`, `active_sessions`, `session_store_initialized`).
- **`POST /api/ai/sessions`** -> `201 Created` (`session_id`, `context_version`, `created_at_utc`, `expires_at_utc`).
- **`GET /api/ai/sessions/{session_id}`** -> `SessionContextState` (`404` if missing/expired).
- **`POST /api/ai/sessions/{session_id}/reset`** (`{ "expected_context_version": 2 }`) -> `SessionContextState` (`404`, `409` on version mismatch).
- **`DELETE /api/ai/sessions/{session_id}`** -> `SessionDeleteResponse`.
- **`POST /api/ai/chat`** (`DecisionSupportRequest`) -> `DecisionSupportResponse`
  - Request example:
    ```json
    {
      "user_query": "What is the predicted separation and risk classification for this conjunction?",
      "session_id": "sess_...",
      "expected_context_version": 1,
      "explicit_conjunction_event_id": "29cc50a7d6770e14",
      "include_rag_evidence": true,
      "allow_llm_interpretation": true,
      "allow_historical_snapshot": true
    }
    ```
  - Outcome statuses (`outcome_status`): `succeeded_deterministic`, `succeeded_grounded`, `partial_results`, `deterministic_fallback`, `clarification_required`, `unsupported_request`, `rejected_generation`, `dependency_unavailable`, `timed_out`, `cancelled`.
  - Validation statuses (`validation_status`): `deterministically_verified`, `reference_validated`, `interpretation_not_independently_verified`, `limited_or_unsupported`, `rejected`.
  - Always render `authoritative_facts` separately from optional `ai_interpretation` and check `is_abstention`, `physics_completeness`, and `evidence_sufficiency`.
- **`GET /api/knowledge/status`** -> `KnowledgeStatusResponse`
- **`POST /api/knowledge/retrieve`** -> `KnowledgeRetrievalResponse`

---

## 5. Error Handling & Limits

- **HTTP Status Codes:** `400` (malformed header), `404` (unknown NORAD/event/result/session), `409` (`CONTEXT_STALE` — fetch `GET /api/ai/sessions/{id}` to reconcile `context_version`), `410` (expired/evicted maneuver result), `413` (request body > `KESSLER_MAX_REQUEST_BODY_BYTES`, default `1048576`), `422` (Pydantic/domain validation error), `429` (screening/maneuver/AI saturation, includes `Retry-After` header), `503` (provider/catalog unavailable or not ready), `504` (timeout).
- **Rate Limiting & Overload:** Never auto-retry expensive `POST` requests (`/api/collisions/screen`, `/api/maneuvers/*`, `/api/ai/chat`) on `429` or `503`.

---

## 6. Known Limitations & Unverified Deployment Configurations

- **No Built-In User Authentication:** `session_id` isolates local conversation context only; public deployments require external TLS and reverse-proxy authentication.
- **AI Reliability & Latency:** Local `qwen3:4b-instruct` grounded explanations had `64.29%` automated grounded success, `0%` multi-turn evaluation accuracy, and `20.91s` warm latency in Step 6 targeted evaluation (`docs/reports/phase6d_eval_report.json` has `overall_passed: false` with unmet acceptance targets); deterministic factual queries (`succeeded_deterministic`) and `partial_results` fallback do not depend on LLM reliability.
- **Unverified Deployment Targets:** Containerized Docker builds, multi-replica horizontal scaling (in-memory session/result caches are single-process), and remote OpenAI-compatible inference providers have not been runtime-verified in this repository.

---

## 7. Step 11 — Simulation-Aware AI Flight Director & Reporting Contracts

- **`GET /api/simulations/{scenario_id}/context`** (requires `X-Kessler-Session-Id` header matching the scenario owner) -> `SimulationEvidenceSnapshot`:
  - Returns authoritative server-side simulation state (`scenario_id`, `mode`, `scenario_version`, `avoidance_version`, genuine encounter metrics, hypothetical collision context if Mode B, and deterministic `maneuver_comparison` if avoidance was computed).
  - Enforces scenario TTL (`410` on expired scenario, `403` on session mismatch, `404` on unknown scenario).
- **`POST /api/ai/chat` (Simulation Context Extension):**
  - Optional fields: `simulation_scenario_id`, `simulation_session_id`, `expected_simulation_version`, `expected_avoidance_version`.
  - When `simulation_scenario_id` is supplied, the backend loads the authoritative `SimulationEvidenceSnapshot` directly from `simulation_service` (never trusting client-supplied metrics), validates version/session match (`409` on stale version/avoidance), retrieves KB citations via `kb_retrieval_service.retrieve_evidence`, and returns `simulation_evidence` in `DecisionSupportResponse`.
  - If the local LLM (`qwen3:4b-instruct`) is unavailable, times out, or fails numerical/grounding validation, `outcome_status` degrades cleanly to `deterministic_fallback` with deterministic physics-grounded explanations and explicit distinction between genuine Mode A evidence and counterfactual Mode B impact assumptions.
- **`GET /api/simulations/{scenario_id}/report`** (requires `X-Kessler-Session-Id`) -> `SimulationReportResponse`:
  - Returns structured executive dossier, genuine encounter evidence, hypothetical Mode B impact section (if applicable), deterministic avoidance comparison (`improved`, `worsened`, or `no_meaningful_change` using `0.0001 km` threshold), methodology, limitations, and KB citations.
- **`GET /api/simulations/{scenario_id}/report.pdf`** (requires `X-Kessler-Session-Id`) -> `application/pdf`:
  - Streams an in-memory PDF 1.4 mission report (`Content-Disposition: attachment; filename="kessler-simulation-{scenario_id}.pdf"`) generated with zero orbital re-propagation.
- **Local Ollama Configuration (`backend/.env`):** To enable live AI Flight Director narration locally with the verified `qwen3:4b-instruct` model, set `AI_ENABLED=1`, `AI_PROVIDER=ollama`, `AI_MODEL_ID=qwen3:4b-instruct`, `AI_BASE_URL=http://127.0.0.1:11434`, `AI_READ_TIMEOUT_SECONDS=120`, and `AI_TOTAL_DEADLINE_SECONDS=120`. When `AI_ENABLED=0` or Ollama is unavailable, `direct_answer` still delivers full deterministic physics and `ai_interpretation` is `null`.
