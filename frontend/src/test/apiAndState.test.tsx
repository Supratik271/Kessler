import { act, renderHook } from '@testing-library/react';
import type { ReactNode } from 'react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import {
  KesslerApiError,
  apiFetchJson,
  getDemoAccessCode,
  setDemoAccessCode,
  subscribeDemoAuthRequired,
} from '@/api/client';
import { assessConjunctionRisk, fetchCollisionScreen, fetchOrbitPositions, sendAiChat } from '@/api/endpoints';
import { MissionControlProvider, useMissionControl } from '@/state/missionControlContext';

describe('API client and mission control state', () => {
  afterEach(() => {
    vi.restoreAllMocks();
  });

  it('builds orbit positions query params and maps validated response', async () => {
    const payload = {
      calculation_timestamp_utc: '2026-11-28T06:30:00Z',
      coordinate_frame: 'GCRS',
      geographic_datum: 'WGS84',
      propagation_model: 'SGP4 (Skyfield)',
      total_available: 600,
      selected_count: 100,
      successful_count: 100,
      failed_count: 0,
      positions: [],
      cache_status: 'fresh',
      data_source_status: 'persisted',
      offline_mode: true,
      reference_time_mode: 'demonstration',
      warnings: [],
      propagation_failures: [],
    };
    const fetchMock = vi.fn().mockResolvedValue(
      new Response(JSON.stringify(payload), { status: 200, headers: { 'Content-Type': 'application/json' } }),
    );
    vi.stubGlobal('fetch', fetchMock);

    const res = await fetchOrbitPositions({ category: 'iss', limit: 100, at: '2026-11-28T06:30:00Z' });
    expect(res.total_available).toBe(600);
    expect(res.offline_mode).toBe(true);
    expect(fetchMock).toHaveBeenCalledWith(
      '/api/orbits/positions?category=iss&limit=100&at=2026-11-28T06%3A30%3A00Z',
      expect.objectContaining({ method: 'GET' }),
    );
  });

  it('surfaces HTTP validation errors and malformed JSON as KesslerApiError', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn().mockResolvedValue(new Response(JSON.stringify({ detail: 'Invalid timestamp' }), { status: 422 })),
    );
    await expect(apiFetchJson('/api/orbits/positions')).rejects.toMatchObject({
      name: 'KesslerApiError',
      status: 422,
      isValidationError: true,
      detail: 'Invalid timestamp',
    });

    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(new Response('not-json', { status: 200 })));
    await expect(apiFetchJson('/api/satellites/summary')).rejects.toBeInstanceOf(KesslerApiError);
  });

  it('enforces fixed demonstration reference time, allows switching to Real-time, and preserves snapshot timestamp', () => {
    const wrapper = ({ children }: { children: ReactNode }) => (
      <MissionControlProvider>{children}</MissionControlProvider>
    );
    const { result } = renderHook(() => useMissionControl(), { wrapper });

    act(() => {
      result.current.syncBackendReferenceTime('2026-11-28T06:30:00Z', 'fixed_demo', true);
    });
    expect(result.current.clockMode).toBe('demonstration');
    expect(result.current.simulationTimeMs).toBe(Date.parse('2026-11-28T06:30:00Z'));

    // Switching explicitly to Real-time sets live anchor and must not be snapped back by cached responses
    act(() => {
      result.current.setClockMode('realtime');
    });
    expect(result.current.clockMode).toBe('realtime');
    expect(result.current.realtimeAnchorMs).not.toBeNull();

    act(() => {
      result.current.syncBackendReferenceTime('2026-11-28T06:30:00Z', 'fixed_demo', true);
    });
    expect(result.current.clockMode).toBe('realtime');

    // Switching back to Fixed demo restores the preserved reference snapshot timestamp
    act(() => {
      result.current.setClockMode('demonstration');
    });
    expect(result.current.clockMode).toBe('demonstration');
    expect(result.current.simulationTimeMs).toBe(Date.parse('2026-11-28T06:30:00Z'));

    act(() => {
      result.current.toggleCategory('debris');
      result.current.selectSatellite(25544);
      result.current.setSecondaryNoradId(34001);
      result.current.setPlaybackWindow({
        startMs: Date.parse('2026-11-28T06:30:00Z'),
        endMs: Date.parse('2026-11-28T10:30:00Z'),
        noradId: 25544,
      });
      result.current.setClockMode('playback');
    });
    expect(result.current.selectedNoradId).toBe(25544);
    expect(result.current.secondaryNoradId).toBe(34001);
    expect(result.current.clockMode).toBe('playback');

    act(() => {
      result.current.clearSelection();
    });
    expect(result.current.categoryVisibility.debris).toBe(false);
    expect(result.current.selectedNoradId).toBeNull();
    expect(result.current.secondaryNoradId).toBeNull();
    expect(result.current.trackSelected).toBe(false);
    expect(result.current.isPlaying).toBe(false);
    expect(result.current.clockMode).toBe('demonstration');
  });

  it('omits target_norad_id unless screening mode is single_vs_all and serializes POST JSON', async () => {
    const fetchMock = vi.fn().mockImplementation(() =>
      Promise.resolve(
        new Response(JSON.stringify({ summary: { dataset_id: 'abc' }, events: [] }), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        }),
      ),
    );
    vi.stubGlobal('fetch', fetchMock);

    await fetchCollisionScreen({
      mode: 'satellites_vs_debris',
      horizonHours: 24,
      thresholdKm: 15,
      targetNoradId: 25544,
    });
    expect(fetchMock).toHaveBeenCalledWith(
      '/api/collisions/screen?mode=satellites_vs_debris&horizon_hours=24&threshold_km=15',
      expect.objectContaining({ method: 'GET' }),
    );

    await assessConjunctionRisk({ conjunctionEventIds: ['ev1'] });
    expect(fetchMock).toHaveBeenLastCalledWith(
      '/api/risk/assess',
      expect.objectContaining({
        method: 'POST',
        body: JSON.stringify({ conjunction_event_ids: ['ev1'] }),
      }),
    );

    await sendAiChat({ user_query: 'Status?', session_id: 'sess_1234567890123456' });
    expect(fetchMock).toHaveBeenLastCalledWith(
      '/api/ai/chat',
      expect.objectContaining({ method: 'POST' }),
    );
  });

  it('parses 429 Retry-After header and supports new globe/trajectory controls', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn().mockResolvedValue(
        new Response(JSON.stringify({ detail: 'Busy' }), {
          status: 429,
          headers: { 'Retry-After': '7' },
        }),
      ),
    );
    await expect(apiFetchJson('/api/collisions/screen')).rejects.toMatchObject({
      status: 429,
      isRateLimited: true,
      retryAfterSeconds: 7,
    });

    const wrapper = ({ children }: { children: ReactNode }) => (
      <MissionControlProvider>{children}</MissionControlProvider>
    );
    const { result } = renderHook(() => useMissionControl(), { wrapper });

    act(() => {
      result.current.setTrajectoryDurationHours(12);
      result.current.setGlobeLighting(false);
      result.current.triggerFlyTo();
    });
    expect(result.current.trajectoryDurationHours).toBe(12);
    expect(result.current.globeLighting).toBe(false);
    expect(result.current.flyToCounter).toBe(1);
    expect(result.current.trackSelected).toBe(false);
  });

  it('starts on earth-orbit with null selection by default and opens separate Intro page on ?tab=landing', () => {
    const wrapper = ({ children }: { children: ReactNode }) => (
      <MissionControlProvider>{children}</MissionControlProvider>
    );

    window.history.replaceState(null, '', '/');
    const defaultRender = renderHook(() => useMissionControl(), { wrapper });
    expect(defaultRender.result.current.activeTab).toBe('earth-orbit');
    expect(defaultRender.result.current.selectedNoradId).toBeNull();
    expect(defaultRender.result.current.globeLighting).toBe(false);
    defaultRender.unmount();

    window.history.replaceState(null, '', '/?tab=landing');
    const landingRender = renderHook(() => useMissionControl(), { wrapper });
    expect(landingRender.result.current.activeTab).toBe('landing');
    landingRender.unmount();

    window.history.replaceState(null, '', '/?norad=25544');
    const deepLinkRender = renderHook(() => useMissionControl(), { wrapper });
    expect(deepLinkRender.result.current.activeTab).toBe('earth-orbit');
    expect(deepLinkRender.result.current.selectedNoradId).toBe(25544);
    deepLinkRender.unmount();
    window.history.replaceState(null, '', '/');
  });

  it('attaches X-Kessler-Demo-Code from sessionStorage and notifies listeners on 401', async () => {
    setDemoAccessCode('judge-secret-123');
    expect(getDemoAccessCode()).toBe('judge-secret-123');

    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(
        new Response(JSON.stringify({ ok: true }), { status: 200, headers: { 'Content-Type': 'application/json' } }),
      )
      .mockResolvedValueOnce(
        new Response(JSON.stringify({ detail: 'Demo access code required.' }), {
          status: 401,
          headers: { 'Content-Type': 'application/json' },
        }),
      );
    vi.stubGlobal('fetch', fetchMock);

    const authListener = vi.fn();
    const unsub = subscribeDemoAuthRequired(authListener);

    await apiFetchJson<{ ok: boolean }>('/api/collisions/capabilities');
    const firstInit = fetchMock.mock.calls[0]?.[1] as RequestInit;
    expect((firstInit.headers as Record<string, string>)['X-Kessler-Demo-Code']).toBe('judge-secret-123');
    expect(authListener).not.toHaveBeenCalled();

    await expect(apiFetchJson('/api/collisions/capabilities')).rejects.toMatchObject({
      status: 401,
    });
    expect(authListener).toHaveBeenCalledTimes(1);

    unsub();
    setDemoAccessCode('');
  });
});
