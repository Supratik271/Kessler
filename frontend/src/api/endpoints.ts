import { apiFetchJson, getDemoAccessCode, notifyDemoAuthRequired } from '@/api/client';
import { frontendEnv } from '@/lib/env';
import type {
  AIStatusResponse,
  BatchRiskAssessmentResponse,
  CollisionScreenResponse,
  DecisionSupportRequest,
  DecisionSupportResponse,
  FinalManeuverAssessmentRequest,
  FinalManeuverAssessmentResponse,
  HealthResponse,
  KnowledgeRetrievalResponse,
  KnowledgeStatusResponse,
  LatestCollisionSummaryResponse,
  ManeuverSimulationResult,
  OrbitPredictionResponse,
  OrbitPositionsResponse,
  PublicManeuverOptimizeRequest,
  PublicManeuverOptimizeResponse,
  PublicManeuverSimulateRequest,
  PublicResultEnvelope,
  ReadinessResponse,
  SatelliteCategory,
  SatelliteListResponse,
  SatelliteRecord,
  SatelliteSummaryResponse,
  ScreeningMode,
  SessionContextState,
  SessionCreateResponse,
  SingleOrbitPositionResponse,
} from '@/types/api';

const isRecord = (v: unknown): v is Record<string, unknown> => Boolean(v && typeof v === 'object');

const isHealthResponse = (v: unknown): v is HealthResponse =>
  isRecord(v) && typeof v.application === 'string' && typeof v.status === 'string';

const isSummaryResponse = (v: unknown): v is SatelliteSummaryResponse =>
  isRecord(v) && typeof v.total_tracked === 'number' && typeof v.iss_count === 'number';

const isSatelliteListResponse = (v: unknown): v is SatelliteListResponse =>
  isRecord(v) && typeof v.total === 'number' && Array.isArray(v.satellites);

const isOrbitPositionsResponse = (v: unknown): v is OrbitPositionsResponse =>
  isRecord(v) && Array.isArray(v.positions) && typeof v.calculation_timestamp_utc === 'string';

const isSingleOrbitPositionResponse = (v: unknown): v is SingleOrbitPositionResponse =>
  isRecord(v) && typeof v.norad_cat_id === 'number' && isRecord(v.geographic);

const isOrbitPredictionResponse = (v: unknown): v is OrbitPredictionResponse =>
  isRecord(v) && typeof v.norad_cat_id === 'number' && Array.isArray(v.trajectory);

export function fetchHealth(signal?: AbortSignal): Promise<HealthResponse> {
  const healthPath = frontendEnv.apiBaseUrl ? '/' : '/health';
  return apiFetchJson<HealthResponse>(healthPath, { signal, timeoutMs: 8000, validate: isHealthResponse });
}

export function fetchReadiness(signal?: AbortSignal): Promise<ReadinessResponse> {
  return apiFetchJson<ReadinessResponse>('/ready', { signal, timeoutMs: 8000 });
}

export function fetchCollisionSummary(signal?: AbortSignal): Promise<LatestCollisionSummaryResponse> {
  return apiFetchJson<LatestCollisionSummaryResponse>('/api/collisions/summary', { signal, timeoutMs: 10000 });
}

export function fetchSatelliteSummary(signal?: AbortSignal): Promise<SatelliteSummaryResponse> {
  return apiFetchJson<SatelliteSummaryResponse>('/api/satellites/summary', {
    signal,
    timeoutMs: 12000,
    validate: isSummaryResponse,
  });
}

export function fetchSatellites(
  params: { category?: SatelliteCategory; limit?: number } = {},
  signal?: AbortSignal,
): Promise<SatelliteListResponse> {
  const qs = new URLSearchParams();
  if (params.category) qs.set('category', params.category);
  if (params.limit !== undefined) qs.set('limit', String(params.limit));
  const suffix = qs.toString() ? `?${qs.toString()}` : '';
  return apiFetchJson<SatelliteListResponse>(`/api/satellites${suffix}`, {
    signal,
    timeoutMs: 20000,
    validate: isSatelliteListResponse,
  });
}

export function fetchSatelliteByNorad(noradId: number, signal?: AbortSignal): Promise<SatelliteRecord> {
  return apiFetchJson<SatelliteRecord>(`/api/satellites/${noradId}`, { signal, timeoutMs: 10000 });
}

export function fetchOrbitPositions(
  params: { category?: SatelliteCategory; limit?: number; at?: string | null } = {},
  signal?: AbortSignal,
): Promise<OrbitPositionsResponse> {
  const qs = new URLSearchParams();
  if (params.category) qs.set('category', params.category);
  if (params.limit !== undefined) qs.set('limit', String(params.limit));
  if (params.at) qs.set('at', params.at);
  const suffix = qs.toString() ? `?${qs.toString()}` : '';
  return apiFetchJson<OrbitPositionsResponse>(`/api/orbits/positions${suffix}`, {
    signal,
    timeoutMs: 25000,
    validate: isOrbitPositionsResponse,
  });
}

export function fetchSingleOrbitPosition(
  noradId: number,
  at?: string | null,
  signal?: AbortSignal,
): Promise<SingleOrbitPositionResponse> {
  const qs = new URLSearchParams();
  if (at) qs.set('at', at);
  const suffix = qs.toString() ? `?${qs.toString()}` : '';
  return apiFetchJson<SingleOrbitPositionResponse>(`/api/orbits/${noradId}/position${suffix}`, {
    signal,
    timeoutMs: 12000,
    validate: isSingleOrbitPositionResponse,
  });
}

export function fetchOrbitTrajectory(
  params: { noradId: number; startTime?: string | null; durationHours: number; stepSeconds: number },
  signal?: AbortSignal,
): Promise<OrbitPredictionResponse> {
  const qs = new URLSearchParams();
  if (params.startTime) qs.set('start_time', params.startTime);
  qs.set('duration_hours', String(params.durationHours));
  qs.set('step_seconds', String(params.stepSeconds));
  return apiFetchJson<OrbitPredictionResponse>(`/api/orbits/${params.noradId}/trajectory?${qs.toString()}`, {
    signal,
    timeoutMs: 25000,
    validate: isOrbitPredictionResponse,
  });
}

export function fetchAiStatus(signal?: AbortSignal): Promise<AIStatusResponse> {
  return apiFetchJson<AIStatusResponse>('/api/ai/status?probe_provider=false', { signal, timeoutMs: 8000 });
}

export function fetchCollisionScreen(
  params: {
    mode: ScreeningMode;
    startTime?: string | null;
    horizonHours?: number;
    coarseStepSeconds?: number;
    thresholdKm?: number;
    targetNoradId?: number | null;
    category?: SatelliteCategory | null;
    limit?: number;
  },
  signal?: AbortSignal,
): Promise<CollisionScreenResponse> {
  const qs = new URLSearchParams();
  qs.set('mode', params.mode);
  if (params.startTime) qs.set('start_time', params.startTime);
  if (params.horizonHours !== undefined) qs.set('horizon_hours', String(params.horizonHours));
  if (params.coarseStepSeconds !== undefined) qs.set('coarse_step_seconds', String(params.coarseStepSeconds));
  if (params.thresholdKm !== undefined) qs.set('threshold_km', String(params.thresholdKm));
  if (params.mode === 'single_vs_all' && params.targetNoradId) {
    qs.set('target_norad_id', String(params.targetNoradId));
  }
  if (params.category) qs.set('category', params.category);
  if (params.limit !== undefined) qs.set('limit', String(params.limit));
  return apiFetchJson<CollisionScreenResponse>(`/api/collisions/screen?${qs.toString()}`, {
    signal,
    timeoutMs: 35000,
  });
}

const COLLISION_SESSION_STORAGE_KEY = 'kessler.collision_client_session_v1';
let fallbackCollisionSessionId: string | null = null;

export function getCollisionClientSessionId(): string {
  try {
    if (typeof window !== 'undefined' && window.sessionStorage) {
      const existing = window.sessionStorage.getItem(COLLISION_SESSION_STORAGE_KEY);
      if (existing && existing.trim().length > 0) {
        return existing;
      }
      const created =
        typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function'
          ? crypto.randomUUID()
          : `sess_${Date.now().toString(36)}_${Math.random().toString(36).slice(2, 10)}`;
      window.sessionStorage.setItem(COLLISION_SESSION_STORAGE_KEY, created);
      return created;
    }
  } catch {
    // Ignore storage access errors in restricted environments
  }
  if (!fallbackCollisionSessionId) {
    fallbackCollisionSessionId = `sess_${Date.now().toString(36)}_${Math.random().toString(36).slice(2, 10)}`;
  }
  return fallbackCollisionSessionId;
}

export function fetchCollisionCapabilities(signal?: AbortSignal) {
  return apiFetchJson<import('../types/api').CollisionCapabilitiesResponse>(
    '/api/collisions/capabilities',
    {
      signal,
      timeoutMs: 5000,
    },
  );
}

export function submitCollisionJob(
  params: {
    mode?: ScreeningMode;
    startTime?: string;
    horizonHours?: number;
    coarseStepSeconds?: number;
    thresholdKm?: number;
    targetNoradId?: number;
    category?: string;
    limit?: number;
    idempotencyKey?: string;
  },
  signal?: AbortSignal,
) {
  const sessionId = getCollisionClientSessionId();
  return apiFetchJson<import('../types/api').CollisionJobStatusResponse>('/api/collisions/jobs', {
    method: 'POST',
    headers: { 'X-Kessler-Session-Id': sessionId },
    body: {
      mode: params.mode,
      start_time: params.startTime,
      horizon_hours: params.horizonHours,
      coarse_step_seconds: params.coarseStepSeconds,
      threshold_km: params.thresholdKm,
      target_norad_id: params.targetNoradId,
      category: params.category,
      limit: params.limit,
      idempotency_key: params.idempotencyKey,
      session_id: sessionId,
    },
    signal,
    timeoutMs: 15000,
  });
}

export function fetchCollisionJobStatus(jobId: string, signal?: AbortSignal) {
  const sessionId = getCollisionClientSessionId();
  return apiFetchJson<import('../types/api').CollisionJobStatusResponse>(
    `/api/collisions/jobs/${encodeURIComponent(jobId)}`,
    {
      headers: { 'X-Kessler-Session-Id': sessionId },
      signal,
      timeoutMs: 10000,
    },
  );
}

export function cancelCollisionJob(jobId: string, signal?: AbortSignal) {
  const sessionId = getCollisionClientSessionId();
  return apiFetchJson<import('../types/api').CollisionJobStatusResponse>(
    `/api/collisions/jobs/${encodeURIComponent(jobId)}/cancel`,
    {
      method: 'POST',
      headers: { 'X-Kessler-Session-Id': sessionId },
      signal,
      timeoutMs: 10000,
    },
  );
}

export function fetchCollisionJobResult(jobId: string, signal?: AbortSignal) {
  const sessionId = getCollisionClientSessionId();
  return apiFetchJson<CollisionScreenResponse>(
    `/api/collisions/jobs/${encodeURIComponent(jobId)}/result`,
    {
      headers: { 'X-Kessler-Session-Id': sessionId },
      signal,
      timeoutMs: 60000,
    },
  );
}

export function assessConjunctionRisk(
  params: { conjunctionEventIds: string[]; referenceTimeUtc?: string | null },
  signal?: AbortSignal,
): Promise<BatchRiskAssessmentResponse> {
  return apiFetchJson<BatchRiskAssessmentResponse>('/api/risk/assess', {
    method: 'POST',
    body: {
      conjunction_event_ids: params.conjunctionEventIds,
      ...(params.referenceTimeUtc ? { reference_time_utc: params.referenceTimeUtc } : {}),
    },
    signal,
    timeoutMs: 20000,
  });
}

export function assessManeuver(
  request: FinalManeuverAssessmentRequest,
  signal?: AbortSignal,
): Promise<FinalManeuverAssessmentResponse> {
  return apiFetchJson<FinalManeuverAssessmentResponse>('/api/maneuvers/assess', {
    method: 'POST',
    body: request,
    signal,
    timeoutMs: 65000,
  });
}

export function optimizeManeuver(
  request: PublicManeuverOptimizeRequest,
  signal?: AbortSignal,
): Promise<PublicManeuverOptimizeResponse> {
  return apiFetchJson<PublicManeuverOptimizeResponse>('/api/maneuvers/optimize', {
    method: 'POST',
    body: request,
    signal,
    timeoutMs: 45000,
  });
}

export function simulateManeuver(
  request: PublicManeuverSimulateRequest,
  signal?: AbortSignal,
): Promise<ManeuverSimulationResult> {
  return apiFetchJson<ManeuverSimulationResult>('/api/maneuvers/simulate', {
    method: 'POST',
    body: request,
    signal,
    timeoutMs: 35000,
  });
}

export function fetchManeuverResult(resultId: string, signal?: AbortSignal): Promise<PublicResultEnvelope> {
  return apiFetchJson<PublicResultEnvelope>(`/api/maneuvers/results/${encodeURIComponent(resultId)}`, {
    signal,
    timeoutMs: 10000,
  });
}

export function createAiSession(signal?: AbortSignal): Promise<SessionCreateResponse> {
  return apiFetchJson<SessionCreateResponse>('/api/ai/sessions', {
    method: 'POST',
    signal,
    timeoutMs: 10000,
  });
}

export function getAiSession(sessionId: string, signal?: AbortSignal): Promise<SessionContextState> {
  return apiFetchJson<SessionContextState>(`/api/ai/sessions/${encodeURIComponent(sessionId)}`, {
    signal,
    timeoutMs: 10000,
  });
}

export function resetAiSession(
  sessionId: string,
  expectedContextVersion?: number | null,
  signal?: AbortSignal,
): Promise<SessionContextState> {
  return apiFetchJson<SessionContextState>(`/api/ai/sessions/${encodeURIComponent(sessionId)}/reset`, {
    method: 'POST',
    body: expectedContextVersion ? { expected_context_version: expectedContextVersion } : {},
    signal,
    timeoutMs: 10000,
  });
}

export function deleteAiSession(
  sessionId: string,
  signal?: AbortSignal,
): Promise<{ deleted: boolean; session_id: string }> {
  return apiFetchJson<{ deleted: boolean; session_id: string }>(`/api/ai/sessions/${encodeURIComponent(sessionId)}`, {
    method: 'DELETE',
    signal,
    timeoutMs: 10000,
  });
}

export function sendAiChat(
  request: DecisionSupportRequest,
  signal?: AbortSignal,
): Promise<DecisionSupportResponse> {
  return apiFetchJson<DecisionSupportResponse>('/api/ai/chat', {
    method: 'POST',
    body: request,
    signal,
    timeoutMs: 130000,
  });
}

export function fetchKnowledgeStatus(signal?: AbortSignal): Promise<KnowledgeStatusResponse> {
  return apiFetchJson<KnowledgeStatusResponse>('/api/knowledge/status', { signal, timeoutMs: 8000 });
}

export function retrieveKnowledgeEvidence(
  params: {
    query: string;
    top_k?: number;
    mode?: 'hybrid_reranked' | 'hybrid_rrf' | 'semantic_only' | 'lexical_only';
  },
  signal?: AbortSignal,
): Promise<KnowledgeRetrievalResponse> {
  return apiFetchJson<KnowledgeRetrievalResponse>('/api/knowledge/retrieve', {
    method: 'POST',
    body: {
      query: params.query,
      top_k: params.top_k ?? 5,
      ...(params.mode ? { mode: params.mode } : {}),
    },
    signal,
    timeoutMs: 25000,
  });
}

// ---------------------------------------------------------------------------
// Collision Simulation Laboratory (Step 7)
// ---------------------------------------------------------------------------

export function fetchSimulationCapabilities(
  signal?: AbortSignal,
): Promise<import('@/types/api').SimulationCapabilitiesResponse> {
  return apiFetchJson<import('@/types/api').SimulationCapabilitiesResponse>('/api/simulations/capabilities', {
    signal,
    timeoutMs: 10000,
  });
}

export function createSimulationFromConjunction(
  request: import('@/types/api').SimulationFromConjunctionRequest,
  signal?: AbortSignal,
): Promise<import('@/types/api').SimulationScenarioMetadata> {
  return apiFetchJson<import('@/types/api').SimulationScenarioMetadata>('/api/simulations/from-conjunction', {
    method: 'POST',
    body: request,
    headers: {
      'X-Kessler-Session-Id': getCollisionClientSessionId(),
    },
    signal,
    timeoutMs: 30000,
  });
}

export function createArchivedDemoSimulation(
  request: import('@/types/api').SimulationArchivedDemoRequest,
  signal?: AbortSignal,
): Promise<import('@/types/api').SimulationScenarioMetadata> {
  return apiFetchJson<import('@/types/api').SimulationScenarioMetadata>('/api/simulations/archived-demo', {
    method: 'POST',
    body: request,
    headers: {
      'X-Kessler-Session-Id': getCollisionClientSessionId(),
    },
    signal,
    timeoutMs: 30000,
  });
}

export function fetchSimulationScenario(
  scenarioId: string,
  signal?: AbortSignal,
): Promise<import('@/types/api').SimulationScenarioMetadata> {
  return apiFetchJson<import('@/types/api').SimulationScenarioMetadata>(
    `/api/simulations/${encodeURIComponent(scenarioId)}`,
    {
      headers: {
        'X-Kessler-Session-Id': getCollisionClientSessionId(),
      },
      signal,
      timeoutMs: 15000,
    },
  );
}

export function fetchSimulationTrajectory(
  scenarioId: string,
  frame: import('@/types/api').SimulationFrame = 'encounter_local',
  signal?: AbortSignal,
): Promise<import('@/types/api').SimulationTrajectoryResponse> {
  return apiFetchJson<import('@/types/api').SimulationTrajectoryResponse>(
    `/api/simulations/${encodeURIComponent(scenarioId)}/trajectory?frame=${encodeURIComponent(frame)}`,
    {
      headers: {
        'X-Kessler-Session-Id': getCollisionClientSessionId(),
      },
      signal,
      timeoutMs: 30000,
    },
  );
}

export function deleteSimulationScenario(
  scenarioId: string,
  signal?: AbortSignal,
): Promise<{ scenario_id: string; deleted: boolean }> {
  return apiFetchJson<{ scenario_id: string; deleted: boolean }>(
    `/api/simulations/${encodeURIComponent(scenarioId)}`,
    {
      method: 'DELETE',
      headers: {
        'X-Kessler-Session-Id': getCollisionClientSessionId(),
      },
      signal,
      timeoutMs: 10000,
    },
  );
}

export function computeSimulationAvoidance(
  scenarioId: string,
  request: import('@/types/api').SimulationAvoidanceRequest,
  signal?: AbortSignal,
): Promise<import('@/types/api').SimulationAvoidanceResponse> {
  return apiFetchJson<import('@/types/api').SimulationAvoidanceResponse>(
    `/api/simulations/${encodeURIComponent(scenarioId)}/avoidance`,
    {
      method: 'POST',
      body: request,
      headers: {
        'X-Kessler-Session-Id': getCollisionClientSessionId(),
      },
      signal,
      timeoutMs: 30000,
    },
  );
}

export function clearSimulationAvoidance(
  scenarioId: string,
  signal?: AbortSignal,
): Promise<{ scenario_id: string; deleted: boolean }> {
  return apiFetchJson<{ scenario_id: string; deleted: boolean }>(
    `/api/simulations/${encodeURIComponent(scenarioId)}/avoidance`,
    {
      method: 'DELETE',
      headers: {
        'X-Kessler-Session-Id': getCollisionClientSessionId(),
      },
      signal,
      timeoutMs: 10000,
    },
  );
}

export function fetchSimulationContextSnapshot(
  scenarioId: string,
  expectedScenarioVersion?: string | null,
  expectedAvoidanceVersion?: string | null,
  signal?: AbortSignal,
): Promise<import('@/types/api').SimulationEvidenceSnapshot> {
  const qs = new URLSearchParams();
  if (expectedScenarioVersion) qs.set('expected_scenario_version', expectedScenarioVersion);
  if (expectedAvoidanceVersion) qs.set('expected_avoidance_version', expectedAvoidanceVersion);
  const query = qs.toString();
  return apiFetchJson<import('@/types/api').SimulationEvidenceSnapshot>(
    `/api/simulations/${encodeURIComponent(scenarioId)}/context${query ? `?${query}` : ''}`,
    {
      headers: {
        'X-Kessler-Session-Id': getCollisionClientSessionId(),
      },
      signal,
      timeoutMs: 15000,
    },
  );
}

export function fetchSimulationReport(
  scenarioId: string,
  aiInterpretation?: string | null,
  aiEvidenceVersion?: string | null,
  signal?: AbortSignal,
): Promise<import('@/types/api').SimulationReportResponse> {
  const qs = new URLSearchParams();
  if (aiInterpretation) qs.set('ai_interpretation', aiInterpretation);
  if (aiEvidenceVersion) qs.set('ai_evidence_version', aiEvidenceVersion);
  const query = qs.toString();
  return apiFetchJson<import('@/types/api').SimulationReportResponse>(
    `/api/simulations/${encodeURIComponent(scenarioId)}/report${query ? `?${query}` : ''}`,
    {
      headers: {
        'X-Kessler-Session-Id': getCollisionClientSessionId(),
      },
      signal,
      timeoutMs: 20000,
    },
  );
}

export async function downloadSimulationReportPdf(
  scenarioId: string,
  aiInterpretation?: string | null,
  aiEvidenceVersion?: string | null,
  signal?: AbortSignal,
): Promise<{ blob: Blob; filename: string }> {
  const qs = new URLSearchParams();
  if (aiInterpretation) qs.set('ai_interpretation', aiInterpretation);
  if (aiEvidenceVersion) qs.set('ai_evidence_version', aiEvidenceVersion);
  const query = qs.toString();
  const demoCode = getDemoAccessCode();
  const res = await fetch(
    `${frontendEnv.apiBaseUrl}/api/simulations/${encodeURIComponent(scenarioId)}/report.pdf${query ? `?${query}` : ''}`,
    {
      method: 'GET',
      headers: {
        'X-Kessler-Session-Id': getCollisionClientSessionId(),
        ...(demoCode ? { 'X-Kessler-Demo-Code': demoCode } : {}),
      },
      signal,
    },
  );
  if (!res.ok) {
    if (res.status === 401) {
      notifyDemoAuthRequired();
    }
    let msg = `PDF export failed (HTTP ${res.status}).`;
    try {
      const data = (await res.json()) as { detail?: string };
      if (data?.detail) msg = data.detail;
    } catch {
      // ignore non-json error body
    }
    throw new Error(msg);
  }
  const blob = await res.blob();
  const safeId = scenarioId.replace(/[^A-Za-z0-9_-]/g, '_');
  return { blob, filename: `kessler-simulation-${safeId}.pdf` };
}

// ---------------------------------------------------------------------------
// Kessler Sentinel (24/7 Early-Warning & Watchlist Monitoring)
// ---------------------------------------------------------------------------

import type {
  CatalogRefreshStatusResponse,
  SentinelFrequencyPreset,
  SentinelManualManeuverRequest,
  SentinelManualManeuverResponse,
  SentinelStatusResponse,
  TelegramAlertRecord,
  TelegramStatusResponse,
  WatchlistResponse,
} from '@/types/api';

export function fetchSentinelStatus(signal?: AbortSignal): Promise<SentinelStatusResponse> {
  return apiFetchJson<SentinelStatusResponse>('/api/sentinel/status', { signal, timeoutMs: 10000 });
}

export function startSentinelMonitoring(): Promise<SentinelStatusResponse> {
  return apiFetchJson<SentinelStatusResponse>('/api/sentinel/start', { method: 'POST', timeoutMs: 10000 });
}

export function stopSentinelMonitoring(): Promise<SentinelStatusResponse> {
  return apiFetchJson<SentinelStatusResponse>('/api/sentinel/stop', { method: 'POST', timeoutMs: 10000 });
}

export function triggerSentinelScanNow(): Promise<SentinelStatusResponse> {
  return apiFetchJson<SentinelStatusResponse>('/api/sentinel/scan-now', { method: 'POST', timeoutMs: 120000 });
}

export function updateSentinelConfig(body: {
  frequency_preset: SentinelFrequencyPreset;
  custom_interval_seconds?: number | null;
  horizon_hours: number;
}): Promise<SentinelStatusResponse> {
  return apiFetchJson<SentinelStatusResponse>('/api/sentinel/config', {
    method: 'POST',
    body,
    timeoutMs: 10000,
  });
}

export function fetchSentinelWatchlist(signal?: AbortSignal): Promise<WatchlistResponse> {
  return apiFetchJson<WatchlistResponse>('/api/sentinel/watchlist', { signal, timeoutMs: 10000 });
}

export function addSentinelWatchlist(noradCatId: number): Promise<WatchlistResponse> {
  return apiFetchJson<WatchlistResponse>('/api/sentinel/watchlist', {
    method: 'POST',
    body: { norad_cat_id: noradCatId },
    timeoutMs: 10000,
  });
}

export function removeSentinelWatchlist(noradCatId: number): Promise<WatchlistResponse> {
  return apiFetchJson<WatchlistResponse>(`/api/sentinel/watchlist/${encodeURIComponent(String(noradCatId))}`, {
    method: 'DELETE',
    timeoutMs: 10000,
  });
}

export function triggerSentinelCatalogRefresh(force = false): Promise<CatalogRefreshStatusResponse> {
  return apiFetchJson<CatalogRefreshStatusResponse>(`/api/sentinel/catalog/refresh?force=${force ? 'true' : 'false'}`, {
    method: 'POST',
    timeoutMs: 60000,
  });
}

export function fetchTelegramStatus(signal?: AbortSignal): Promise<TelegramStatusResponse> {
  return apiFetchJson<TelegramStatusResponse>('/api/sentinel/telegram', { signal, timeoutMs: 10000 });
}

export function updateTelegramConfig(body: {
  enabled: boolean;
  alert_risk_levels: string[];
}): Promise<TelegramStatusResponse> {
  return apiFetchJson<TelegramStatusResponse>('/api/sentinel/telegram/config', {
    method: 'POST',
    body,
    timeoutMs: 10000,
  });
}

export function sendTelegramTest(): Promise<TelegramAlertRecord> {
  return apiFetchJson<TelegramAlertRecord>('/api/sentinel/telegram/test', {
    method: 'POST',
    timeoutMs: 20000,
  });
}

export function fetchSentinelAlerts(signal?: AbortSignal): Promise<TelegramAlertRecord[]> {
  return apiFetchJson<TelegramAlertRecord[]>('/api/sentinel/alerts?limit=25', { signal, timeoutMs: 10000 });
}

export function acknowledgeSentinelAlert(alertId: string): Promise<TelegramAlertRecord> {
  return apiFetchJson<TelegramAlertRecord>(`/api/sentinel/alerts/${encodeURIComponent(alertId)}/acknowledge`, {
    method: 'POST',
    timeoutMs: 10000,
  });
}

export function testSentinelManualManeuver(
  body: SentinelManualManeuverRequest,
): Promise<SentinelManualManeuverResponse> {
  return apiFetchJson<SentinelManualManeuverResponse>('/api/sentinel/maneuver/test', {
    method: 'POST',
    body,
    timeoutMs: 45000,
  });
}

import type { InternalDashboardAlert } from '@/types/api';

export function fetchInternalSentinelAlerts(signal?: AbortSignal): Promise<InternalDashboardAlert[]> {
  return apiFetchJson<InternalDashboardAlert[]>('/api/sentinel/internal-alerts?limit=25', {
    signal,
    timeoutMs: 10000,
  });
}

export function acknowledgeInternalSentinelAlert(alertId: string): Promise<InternalDashboardAlert> {
  return apiFetchJson<InternalDashboardAlert>(
    `/api/sentinel/internal-alerts/${encodeURIComponent(alertId)}/acknowledge`,
    { method: 'POST', timeoutMs: 10000 },
  );
}

export function importSentinelObject(id: number) {
  return apiFetchJson<SatelliteRecord>('/api/sentinel/imports/' + id, { method: 'POST', timeoutMs: 70000 });
}

export function removeSentinelImport(id: number) {
  return apiFetchJson<{ removed: number }>('/api/sentinel/imports/' + id, { method: 'DELETE', timeoutMs: 10000 });
}
