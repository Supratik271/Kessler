# Kessler Sentinel final audit

12 December 2026 • Local Windows workspace • [Judge briefing](docs/SENTINEL_JUDGE_BRIEF.md)

## 1. Executive summary

**Real automatic Telegram delivery was verified.** The user confirmed receiving a genuine HIGH warning for A-SEANSAT-PG1 (NORAD 57197) and SL-14 DEB (NORAD 25454). A read-only check of local delivery history found one matching non-test HIGH record marked sent. No private recipient identifiers or delivery logs are included here.

Earlier isolated verification screened one watchlisted payload against 2,001 other objects. It recorded one internal alert and one mocked Telegram response in a temporary database. The subsequent user-confirmed delivery was separate. The pre-commit audit sent no messages and changed no runtime settings.

## 2. Completed features

- Authenticated targeted GP JSON imports with SATCAT classification, identity checks, SGP4 validation, separate epoch and retrieval timestamps, cooldowns, and an atomic SQLite registry capped at ten entries.
- Imported objects participate in catalog search, visualization, risk screening and refresh. Debris and rocket bodies can be threats. Watchlist admission requires an eligible spacecraft. Remove a watched import from the watchlist before removing its registration.
- A backend worker owns scheduling, independent of browser polling and Ollama. Monitoring preferences and the watchlist survive restart. The dashboard shows current encounters and persistent warning and delivery history.
- Start, Stop, Scan Now, preset and custom intervals, and 24, 72 and 168 hour horizons use the same deterministic screening path. Automatic Telegram delivery uses existing authorized pairing and HIGH or CRITICAL thresholds.

## 3. Reliability fixes

- A timed-out Stop previously dropped the worker reference while a scan could still be running. Stop now signals cancellation, retains the worker until exit and blocks a conflicting restart. Concurrent manual scans share the running scan. Repeated Start is idempotent. Configuration writes update only the intended columns.
- Scheduling previously waited a full interval after completion. Scheduling now accounts for execution time and allows other work between overruns. The dashboard separates requested and observed scheduled intervals, showing pending until a second start is observed.
- Empty, failed, partial, stale, changed-scope and expired results could resemble successful empty scans. The engine tracks successful completion separately, checks scope changes, hides expired events and blocks incomplete automatic dispatch. A failed scan does not advance the success timestamp.
- Stale background refresh data could be promoted to fresh. Such results now enter backoff. Scan cycles no longer reload the entire persisted catalog on every refresh check.
- A long Telegram cooldown previously suppressed the same encounter permanently. Explicit 429 rejections can resume on subsequent eligible scans after cooldown within a cumulative three-attempt budget. Interrupted sends become unconfirmed on startup. Ambiguous timeouts are not automatically repeated.
- Tests isolate the Sentinel database and credentials and reject unmocked Telegram transport. Dashboard controls now distinguish scanning, waiting, stopped, disconnected and failed states. Delivery history refreshes separately. Test messages no longer display fictitious orbital metrics.

## 4. Files touched in this audit

| Files | Purpose |
|---|---|
| backend/app/models/sentinel.py | Input validation and scan status fields |
| backend/app/services/sentinel_service.py | Lifecycle, cadence, freshness, completion and scope checks |
| backend/app/services/catalog_refresh_service.py | Cache reuse, epoch validation and stale refresh handling |
| backend/app/services/telegram_service.py | Delivery recovery, expiry and retry limits |
| backend/tests/conftest.py | Test isolation |
| backend/tests/test_sentinel_api.py, test_sentinel_engine.py, test_sentinel_imports.py, test_sentinel_refresh.py, test_sentinel_telegram.py | Targeted regression coverage |
| frontend/src/api/queries.ts, frontend/src/types/api.ts | Status polling and measured cadence |
| frontend/src/components/dashboard/SentinelView.tsx, frontend/src/test/sentinel.test.tsx | Controls, status, feedback and interaction checks |
| KESSLER_SENTINEL_FINAL_AUDIT.md, docs/SENTINEL_JUDGE_BRIEF.md | Audit and demonstration material |

The working tree already contained uncommitted import, catalog, screening, visualization, authentication and Telegram changes. They were retained. The table separates this audit's work from the larger pre-existing diff.

## 5. Automated verification

| Check | Result |
|---|---|
| Targeted backend pytest run | **56 passed** in 8.71 s. One Starlette TestClient deprecation warning |
| Sentinel dashboard Vitest run | **3 passed** in 2.31 s using the test DOM and mocked API responses |
| TypeScript project compilation | **PASS** with tsc -b |
| Genuine isolated Scan Now | **PASS** with 2,001 of 2,001 eligible pairs fully screened, zero failed objects, propagation failures, skipped pairs or refinement failures |
| Git whitespace audit | **PASS** |

Backend coverage included Sentinel API authentication, import validation, registry reload, capacity, refresh, watchlist limits, start and stop contention, cadence, scheduled and manual scans, restart, stale and failed propagation, scope changes, expiry, maneuver regression, retry budgets, escalation and duplicate prevention. Existing satellite list, filtering and six-digit parsing regressions also passed.

The new completion gate exposed a synthetic fixture with missing base categories. Valid synthetic base records were added to the success case. A separate failure case verifies that incomplete results cannot advance last success or send an automatic alert. Synthetic data stayed in tests. The genuine run used a temporary registry and watchlist, the existing fresh local orbital cache, and a mocked Telegram transport.

## 6. Verified conjunction prediction

Verified on 12 December 2026 at 15:19:53 UTC. The independently computed results below use the same Sentinel screening, refinement and batch risk calculation used in normal monitoring.

| Field | Result |
|---|---|
| Primary | A-SEANSAT-PG1, NORAD 57197, operational payload |
| Threat | SL-14 DEB, NORAD 25454, debris |
| Predicted miss distance | **1.135417 km** |
| Closest approach UTC | 16 December 2026, 22:19:45.139 |
| Closest approach IST | 17 December 2026, 03:49:45.139 |
| Relative velocity | 15.299552 km/s |
| Risk | **HIGH**, 52.4339/100. Heuristic, not collision probability |
| Automatic eligibility | Yes at verification time, with a 168-hour horizon and primary on the watchlist |
| Primary GP data | Fresh. Retrieved 12 Dec 15:00:56.671 UTC. Epoch 12 Dec 06:09:13.481 UTC |
| Threat GP data | Fresh. Retrieved 12 Dec 15:00:57.456 UTC. Epoch 12 Dec 03:54:46.777 UTC |
| Registry | Both persisted and reloaded |

[SOCRATES discovery record](https://celestrak.org/SOCRATES/table-socrates.php?CATNR=57197,25454&MAX=5&ORDER=MINTIME) from the preceding import pass gave 0.374 km at 22:19:44.285 UTC. Kessler predicted about 761 m more separation and a TCA about 0.854 s later. The external prediction did not determine the alert.

The preceding targeted search covered five proposed pairs and two nearer-term alternatives. The other checks yielded LOW or MODERATE classifications, stale elements, or no encounter in the examined window. This audit reused that search and reverified the qualifying pair. It did not conduct a worldwide search. [CelesTrak GP format](https://celestrak.org/NORAD/documentation/gp-data-formats.php) and [usage policy](https://celestrak.org/usage-policy.php) describe the source.

## 7. Catalog and persistence

The verification snapshot contained 2,000 base objects and 2 additional imports, for 2,002 effective objects. Both members of the verified pair persisted across reloads. Local databases, imported runtime state, credentials and private history are excluded from Git.

## 8. Performance observations

Available RAM was approximately 948 MiB at the initial check and about 1.9 GiB before the targeted verification. Heavy work ran sequentially. No new server, model, worldwide download or repeated performance benchmark was needed. The single genuine 168-hour scan took 20.296 seconds for one monitored satellite. One-second configuration is supported. Sustained one-second operation was not demonstrated. Keep the existing five-minute interval for the demo.

## 9. Security verification

Git ignored backend/.env and the Sentinel state database. The environment file was untracked. Targeted scans found no embedded bot credentials or hardcoded demonstration pair in application code. Telegram settings, delivery actions and import mutations require the existing access control and fail closed if it is unconfigured. Unauthorized HTTP tests, invalid ID checks and configuration validation passed. The browser never needs a bot token. This was a scoped application audit.

## 10. Remaining blockers

No blocker remains for the verified automatic delivery. The score was close to the HIGH cutoff of 50. Updated orbital elements can change the prediction.

## 11. Demonstration outcome

No further action is required to verify this warning. The recipient confirmed automatic delivery for the pair in section 6. Leave duplicate prevention and history intact. A repeated scan may correctly produce no additional message.

If the encounter expires or no longer qualifies, use [SOCRATES](https://celestrak.org/SOCRATES/) to identify an upcoming active primary and partner. Search each exact ID and use **Import from CelesTrak** only for missing records. Select the shortest supported horizon covering the TCA. Watch the active primary only. Accept a replacement only if fresh, complete Sentinel results independently rate it HIGH or CRITICAL. A small published separation alone is insufficient.

## 12. Verification limits and gates

A separate real-browser run was not performed. The frontend was exercised through the test DOM. Backend-only tests exercised scheduling without dashboard requests and restart recovery in isolation. No reboot, prolonged unattended soak, external Telegram send by the audit, multi-process worker deployment or long-term provider refresh cycle was attempted. Keep a single monitoring backend running and the host awake. An interrupted delivery without a receipt remains unconfirmed to avoid duplicate sends.

| Acceptance gate | Status | Evidence |
|---|---|---|
| Satellite import implementation | PASS | Authenticated import and removal, validation and search tests |
| Catalog persistence | PASS | Two genuine records reloaded, restart and refresh tests |
| Sentinel monitoring | PASS | Manual, scheduled, overlap, failure, stop and restart checks |
| Scanning frequency controls | PASS | Custom 1 s input, cadence and slow-scan tests |
| Telegram integration | PASS | User-confirmed automatic warning plus mocked transport and retry checks |
| Automatic alert pipeline using mocked delivery | PASS | One genuine HIGH event reached the mock once |
| Genuine live conjunction verification | PASS | Complete fresh 2,002-object snapshot |
| Frontend integration | PASS | Three dashboard tests and TypeScript build |
| Security | PASS | Scoped Git, authentication, isolation and validation checks |
| Regression testing | PASS | 59 targeted tests passed |
| Ready for real automatic Telegram verification | PASS | Both records persisted and the live warning was received |
| Actual automatic Telegram receipt | PASS | Recipient confirmed receipt of the genuine HIGH warning for 57197 and 25454 |
