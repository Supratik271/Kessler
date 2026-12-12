import { useQuery } from '@tanstack/react-query';
import { KesslerApiError } from '@/api/client';
import {
  fetchAiStatus,
  fetchCollisionSummary,
  fetchHealth,
  fetchInternalSentinelAlerts,
  fetchKnowledgeStatus,
  fetchOrbitPositions,
  fetchOrbitTrajectory,
  fetchReadiness,
  fetchSatelliteSummary,
  fetchSatellites,
  fetchSentinelAlerts,
  fetchSentinelStatus,
  fetchSentinelWatchlist,
  fetchSingleOrbitPosition,
  fetchTelegramStatus,
} from '@/api/endpoints';
import { frontendEnv } from '@/lib/env';
import type { SatelliteCategory } from '@/types/api';

export const kesslerQueryKeys = {
  health: ['kessler', 'health'] as const,
  summary: ['kessler', 'satellites', 'summary'] as const,
  satellites: (category?: SatelliteCategory, limit?: number) =>
    ['kessler', 'satellites', 'list', category ?? 'all', limit ?? 'all'] as const,
  positions: (category?: SatelliteCategory, limit?: number, at?: string | null) =>
    ['kessler', 'orbits', 'positions', category ?? 'all', limit ?? frontendEnv.defaultPositionsLimit, at ?? 'live'] as const,
  singlePosition: (noradId: number | null, at?: string | null) =>
    ['kessler', 'orbits', 'single', noradId ?? 'none', at ?? 'live'] as const,
  trajectory: (noradId: number | null, startTime: string | null, durationHours: number, stepSeconds: number) =>
    ['kessler', 'orbits', 'trajectory', noradId ?? 'none', startTime ?? 'live', durationHours, stepSeconds] as const,
  aiStatus: ['kessler', 'ai', 'status'] as const,
  knowledgeStatus: ['kessler', 'knowledge', 'status'] as const,
  readiness: ['kessler', 'readiness'] as const,
  collisionSummary: ['kessler', 'collisions', 'summary'] as const,
  sentinelStatus: ['kessler', 'sentinel', 'status'] as const,
  sentinelWatchlist: ['kessler', 'sentinel', 'watchlist'] as const,
  sentinelTelegram: ['kessler', 'sentinel', 'telegram'] as const,
  sentinelAlerts: ['kessler', 'sentinel', 'alerts'] as const,
  sentinelInternalAlerts: ['kessler', 'sentinel', 'internal-alerts'] as const,
};

function shouldRetry(failureCount: number, error: unknown): boolean {
  if (failureCount >= 1) return false;
  if (error instanceof KesslerApiError) {
    if (error.status === 404 || error.status === 422 || error.status === 429 || error.isMalformedResponse) {
      return false;
    }
  }
  return true;
}

export function useHealthQuery() {
  return useQuery({
    queryKey: kesslerQueryKeys.health,
    queryFn: ({ signal }) => fetchHealth(signal),
    retry: shouldRetry,
    refetchInterval: 30000,
    refetchIntervalInBackground: false,
    staleTime: 15000,
  });
}

export function useSatelliteSummaryQuery() {
  return useQuery({
    queryKey: kesslerQueryKeys.summary,
    queryFn: ({ signal }) => fetchSatelliteSummary(signal),
    retry: shouldRetry,
    refetchInterval: 60000,
    refetchIntervalInBackground: false,
    staleTime: 30000,
  });
}

export function useSatellitesQuery(params: { category?: SatelliteCategory; limit?: number } = {}) {
  return useQuery({
    queryKey: kesslerQueryKeys.satellites(params.category, params.limit),
    queryFn: ({ signal }) => fetchSatellites(params, signal),
    retry: shouldRetry,
    staleTime: 60000,
  });
}

export function useOrbitPositionsQuery(params: {
  category?: SatelliteCategory;
  limit?: number;
  at?: string | null;
  realtimePoll?: boolean;
}) {
  const limit = params.limit ?? frontendEnv.defaultPositionsLimit;
  return useQuery({
    queryKey: kesslerQueryKeys.positions(params.category, limit, params.at),
    queryFn: ({ signal }) => fetchOrbitPositions({ category: params.category, limit, at: params.at }, signal),
    retry: shouldRetry,
    refetchInterval: params.realtimePoll ? 30000 : false,
    refetchIntervalInBackground: false,
    staleTime: params.realtimePoll ? 5000 : 20000,
    placeholderData: (prev) => prev,
  });
}

export function useSingleOrbitPositionQuery(
  noradId: number | null,
  at?: string | null,
  realtimePoll = false,
) {
  return useQuery({
    queryKey: kesslerQueryKeys.singlePosition(noradId, at),
    queryFn: ({ signal }) => fetchSingleOrbitPosition(noradId as number, at, signal),
    enabled: noradId !== null,
    retry: shouldRetry,
    refetchInterval: realtimePoll ? 30000 : false,
    refetchIntervalInBackground: false,
    staleTime: realtimePoll ? 5000 : 15000,
    placeholderData: (prev) => prev,
  });
}

export function useOrbitTrajectoryQuery(params: {
  noradId: number | null;
  startTime: string | null;
  durationHours?: number;
  stepSeconds?: number;
  enabled?: boolean;
}) {
  const durationHours = params.durationHours ?? frontendEnv.defaultTrajectoryHours;
  const stepSeconds = params.stepSeconds ?? frontendEnv.defaultTrajectoryStepSeconds;
  return useQuery({
    queryKey: kesslerQueryKeys.trajectory(params.noradId, params.startTime, durationHours, stepSeconds),
    queryFn: ({ signal }) =>
      fetchOrbitTrajectory(
        {
          noradId: params.noradId as number,
          startTime: params.startTime,
          durationHours,
          stepSeconds,
        },
        signal,
      ),
    enabled: (params.enabled ?? true) && params.noradId !== null,
    retry: shouldRetry,
    staleTime: 60000,
  });
}

export function useAiStatusQuery() {
  return useQuery({
    queryKey: kesslerQueryKeys.aiStatus,
    queryFn: ({ signal }) => fetchAiStatus(signal),
    retry: false,
    staleTime: 60000,
  });
}

export function useKnowledgeStatusQuery() {
  return useQuery({
    queryKey: kesslerQueryKeys.knowledgeStatus,
    queryFn: ({ signal }) => fetchKnowledgeStatus(signal),
    retry: false,
    staleTime: 60000,
  });
}

export function useReadinessQuery() {
  return useQuery({
    queryKey: kesslerQueryKeys.readiness,
    queryFn: ({ signal }) => fetchReadiness(signal),
    retry: false,
    refetchInterval: 30000,
    refetchIntervalInBackground: false,
    staleTime: 15000,
  });
}

export function useCollisionSummaryQuery() {
  return useQuery({
    queryKey: kesslerQueryKeys.collisionSummary,
    queryFn: ({ signal }) => fetchCollisionSummary(signal),
    retry: false,
    staleTime: 20000,
  });
}


export function useSentinelStatusQuery(enabled = true) {
  return useQuery({
    queryKey: kesslerQueryKeys.sentinelStatus,
    queryFn: ({ signal }) => fetchSentinelStatus(signal),
    enabled,
    retry: shouldRetry,
    refetchInterval: (query) => {
      const current = query.state.data;
      if (current?.worker_state === 'scanning') return 3000;
      return current?.monitoring_enabled ? Math.min(15000, Math.max(3000, current.scan_interval_seconds * 1000)) : false;
    },
  });
}

export function useSentinelWatchlistQuery(enabled = true) {
  return useQuery({
    queryKey: kesslerQueryKeys.sentinelWatchlist,
    queryFn: ({ signal }) => fetchSentinelWatchlist(signal),
    enabled,
    retry: shouldRetry,
  });
}

export function useSentinelTelegramQuery(enabled = true) {
  return useQuery({
    queryKey: kesslerQueryKeys.sentinelTelegram,
    queryFn: ({ signal }) => fetchTelegramStatus(signal),
    enabled,
    retry: shouldRetry,
  });
}

export function useSentinelAlertsQuery(enabled = true) {
  return useQuery({
    queryKey: kesslerQueryKeys.sentinelAlerts,
    queryFn: ({ signal }) => fetchSentinelAlerts(signal),
    refetchInterval: 15000,
    enabled,
    retry: shouldRetry,
  });
}

export function useSentinelInternalAlertsQuery(enabled = true) {
  return useQuery({
    queryKey: kesslerQueryKeys.sentinelInternalAlerts,
    queryFn: ({ signal }) => fetchInternalSentinelAlerts(signal),
    enabled,
    retry: false,
    refetchInterval: 20000,
    refetchIntervalInBackground: false,
  });
}
