# Kessler Sentinel — User & Operations Guide

## 1. How Sentinel Works
Kessler Sentinel is a single-worker, 24/7 early-warning monitoring module built directly into the Kessler FastAPI backend:
- **Catalog Refresh vs. Collision Scanning:** `catalog_refresh_service.py` checks CelesTrak at most once every 2 hours (`SENTINEL_REFRESH_INTERVAL_SECONDS >= 7200`), validates OMM/Skyfield compatibility, compares per-NORAD orbital `EPOCH` (never replacing a newer record with an older one, and never deleting valid records on partial/failed downloads), and triggers a consolidated rescan when orbital elements change.
- **Continuous Screening:** `sentinel_service.py` runs `ScreeningMode.SINGLE_VS_ALL` for every satellite in the persistent SQLite watchlist (`data/sentinel_state.db`, default max 5 satellites) over a rolling `24h` (default), `72h`, or `168h` horizon.
- **No Overlapping Scans:** Duplicate `Scan Now`, watchlist, and catalog-change triggers coalesce into a single pending rescan. If a scan takes longer than the configured interval, missed intervals are skipped and `interval_performance_warning` is displayed.
- **Telegram Alerts:** `telegram_service.py` delivers independent early-warning notifications with a backend-only bot token, explicit private-chat authorization, `[TEST]` labeling, stable encounter-key deduplication, escalation re-notification, and bounded retries. Telegram failures never halt monitoring.
- **Manual Maneuver Testing:** `sentinel_maneuver_service.py` evaluates hypothetical RTN delta-v burns using Kessler's DOP853 Central + J2 relative deflection model and optional bounded secondary screening without mutating the live catalog.

## 2. Local Startup
Run the backend and frontend commands in separate terminals from the repository root.

1. Configure `backend/.env` or PowerShell environment variables (`STARLINK_SAMPLE_SIZE=500`, `CATALOG_MAX_OBJECTS=2000`, `SENTINEL_ENABLED=1`).
2. Start backend:
   ```powershell
   Set-Location .\backend
   .\venv\Scripts\python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8000 --workers 1 --no-proxy-headers
   ```
3. Start frontend (`Set-Location .\frontend; npm run dev` or `npx vite preview`), open **More -> Sentinel**.

## 3. Scan Interval Recommendations & Limitations
- **Recommended Interval:** **5 minutes** (default) or **15 minutes** for 24-hour screening of 1–5 satellites against 2,000 objects. Use **1 minute** only for small watchlists when measured cold/warm scan times stay well below the interval. `1 second` custom intervals are supported by validation for fast mocked/small workloads, not full 2,000-object cold SGP4 screening.
- **Restart & Sleep:** Enabled monitoring state and watchlist persist in `data/sentinel_state.db` and automatically resume when the backend restarts. Monitoring does **not** run when the host machine is sleeping, powered off, or the backend process is stopped.
- **Scientific Limitations:** Heuristic risk scores (0–100) are not calibrated collision probabilities; DOP853 maneuvers are hypothetical impulsive simulations without atmospheric drag, solar radiation pressure, or covariance bounds; Sentinel screens only the selected base catalog and up to ten additional unique imports, not the entire orbital population.

## 4. Disabling Sentinel
Set `SENTINEL_ENABLED=0` in the backend environment and restart. Sentinel background workers will not start and `/api/sentinel/*` returns `HTTP 503` while all other Kessler features remain unaffected.

## Pair Telegram locally

1. Set a strong private `KESSLER_DEMO_ACCESS_CODE` alongside `TELEGRAM_BOT_TOKEN` in `backend/.env`. Restart the backend. The existing access code applies to all API routes. Anyone who knows it can manage notifications for the paired chat.
2. From `backend` using the backend virtual environment, run `python -m app.services.telegram_service`. Use the same database and environment as the server. Send the generated command privately to the intended bot within five minutes. Keep the command private. Pairing uses pending Telegram updates and requires a bot without a webhook or competing poller.
3. Press Enter locally. Confirm the displayed chat ID by typing it only if it belongs to the intended recipient. Cancelling leaves the previous authorization unchanged. Pairing replaces the previous recipient and turns automatic delivery off. Repeat after a token change.
4. Sign in, open Sentinel, and click **Test Notification** once. Check the private chat for the **[TEST]** message. A sent record means Telegram accepted the message for that chat. If delivery is unconfirmed, check the chat before trying again.
5. Under **Configure**, enable automatic alerts and save. Archived simulations stay on the dashboard. Live notifications use the configured risk levels. Disable automatic alerts here to pause delivery.

Live sends use up to three attempts for transient failures and honor Telegram cooldowns. A timeout leaves delivery unconfirmed to avoid repeating a possible success. Scan delivery runs in a bounded background worker. Busy workers can skip scans, and interrupted sends can leave pending records that suppress duplicates. Check the internal dashboard for all monitored high and critical encounters.
