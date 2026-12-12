# Kessler Sentinel — Step 1 Architecture & Codebase Audit

## 1. Repository & Baseline Summary
- **Baseline Commit:** `50f13dc` (`Complete Step 13: secure public deployment, demo authentication and production configuration`).
- **Existing Verified Baseline:**
  - Backend regression suite: `274 passed, 4 deselected` (`@pytest.mark.live`).
  - Frontend Vitest suite: `57 passed` across `8 test files`; `tsc -b && vite build` clean.
- **Reusable Existing Infrastructure:**
  - **Orbital Data & Validation:** `app/services/satellite_service.py` (CelesTrak OMM CSV ingestion, Skyfield `EarthSatellite` validation, SQLite WAL persistence in `data/kessler_expanded_master.db`).
  - **Propagation & Screening:** `app/services/orbit_service.py` (SGP4/GCRS/WGS84) and `app/services/collision_service.py` (cKDTree broad-phase + golden-section TCA narrow-phase, `ScreeningMode.SINGLE_VS_ALL`, trusted screening evidence registration).
  - **Risk & Maneuvers:** `app/services/risk_service.py` (heuristic risk scoring & tier classification), `app/services/maneuver_service.py` + `maneuver_dynamics.py` (DOP853 Central+J2 impulsive delta-v propagation), `app/services/secondary_screening_service.py`.
  - **Security:** `PublicTunnelSecurityMiddleware` in `app/main.py` (`X-Kessler-Demo-Code`, incremental streaming `413` body guard, trusted-proxy `429` rate limiting).
  - **Frontend Design System:** Strict Daylight palette (`frontend/src/lib/airglow.ts`), shared primitives (`Button`, `Badge`, `Input`, `Select`, `Card`, `Dialog`), `TopNavBar` navigation, `MissionControlContext`, React Query (`@tanstack/react-query`).

## 2. Sentinel Architecture Decisions
- **Zero New Infrastructure:** Uses Python stdlib (`threading`, `sqlite3`, `hmac`, `time`) + existing `httpx`, `FastAPI`, `Skyfield`, `SciPy/NumPy`, and `React`. No Redis, Celery, or external DBs.
- **Dedicated State Store (`data/sentinel_state.db`):** SQLite WAL database storing:
  1. `sentinel_catalog_meta` & `sentinel_catalog_records` (last-known-good per-NORAD orbital epoch tracking, catalog version SHA-256, refresh status/timestamps/backoff).
  2. `sentinel_watchlist` (persistent monitored NORAD IDs, default max 5, timestamps, added order).
  3. `sentinel_config` (enabled state, frequency preset/custom seconds, horizon hours, Telegram recipient and preferences, with the bot token loaded only from backend configuration).
  4. `sentinel_alerts` (persistent alert delivery history, encounter deduplication keys, escalation state, acknowledgement, retry counts).
- **Separated Refresh vs. Scanning:**
  - `catalog_refresh_service.py` checks CelesTrak every 2 hours (`>= 7200s` floor), compares per-record `EPOCH`, preserves newer/valid records on partial/failed downloads, invalidates caches on actual orbital changes, and triggers a consolidated Sentinel rescan.
  - `sentinel_service.py` runs a single background monitoring loop (`threading.Thread` + `threading.Event`), executing `ScreeningMode.SINGLE_VS_ALL` per watchlisted satellite on an immutable catalog snapshot without overlapping scans or unbounded queues.
- **Independent Alerting:** `telegram_service.py` delivers alerts asynchronously/independently with bounded retries, stable encounter keys, and escalation detection; Telegram failures never halt monitoring.
- **Feature Toggle & Rollback:** `SENTINEL_ENABLED=0` cleanly disables background workers and returns `HTTP 503` on `/api/sentinel/*` without affecting any existing Kessler endpoints or UI tabs.
