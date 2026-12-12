import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { useSatellitesQuery } from '@/api/queries';
import { SentinelView } from '@/components/dashboard/SentinelView';
import type { SatelliteRecord } from '@/types/api';

const SAMPLE_SATS: SatelliteRecord[] = [
  {
    norad_cat_id: 25544,
    object_name: 'ISS (ZARYA)',
    object_id: '1998-067A',
    category: 'iss',
    epoch: '2026-12-10T10:00:00Z',
    inclination: 51.64,
    eccentricity: 0.0005,
    ra_of_asc_node: 100,
    arg_of_pericenter: 50,
    mean_anomaly: 10,
    mean_motion: 15.5,
    bstar: 0.0001,
    retrieved_at: '2026-12-10T12:00:00Z',
    source_provider: 'CelesTrak',
    source_category: 'iss',
    freshness: 'fresh',
    skyfield_valid: true,
    raw_omm: {},
  },
  {
    norad_cat_id: 47385,
    object_name: 'STARLINK-2105',
    object_id: '2021-005A',
    category: 'starlink',
    epoch: '2026-12-10T10:00:00Z',
    inclination: 53.0,
    eccentricity: 0.0002,
    ra_of_asc_node: 120,
    arg_of_pericenter: 40,
    mean_anomaly: 20,
    mean_motion: 15.1,
    bstar: 0.0001,
    retrieved_at: '2026-12-10T12:00:00Z',
    source_provider: 'CelesTrak',
    source_category: 'starlink',
    freshness: 'fresh',
    skyfield_valid: true,
    raw_omm: {},
  },
];

function makeStatus(overrides: Record<string, unknown> = {}) {
  return {
    sentinel_enabled: true,
    worker_state: 'stopped',
    worker_health: 'stopped',
    monitoring_enabled: false,
    frequency_preset: '5m',
    scan_interval_seconds: 300,
    effective_interval_seconds: null,
    interval_performance_warning: null,
    horizon_hours: 24,
    last_scan_at: null,
    last_successful_scan_at: null,
    next_scheduled_scan_at: null,
    last_scan_duration_seconds: null,
    monitored_satellite_count: 1,
    screened_object_count: 2000,
    active_catalog_version: '62c7229f1e50b1c8',
    screening_coverage_note: 'Screens 1 watchlisted satellite(s) against 2000 active catalog objects.',
    encounters: [],
    last_error: null,
    catalog_refresh: {
      catalog_version: '62c7229f1e50b1c8',
      data_source: 'persisted',
      refresh_status: 'idle',
      data_freshness: 'fresh',
      degraded: false,
      last_refresh_attempt_at: null,
      last_successful_refresh_at: '2026-12-10T12:00:00Z',
      next_eligible_refresh_at: '2026-12-10T14:00:00Z',
      latest_orbital_epoch: '2026-12-10T10:00:00Z',
      last_successful_scan_at: null,
      consecutive_failures: 0,
      last_error: null,
      last_changed_count: 0,
      record_count: 2694,
      refresh_interval_seconds: 7200,
    },
    ...overrides,
  };
}

function renderSentinel() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <SentinelView satellites={SAMPLE_SATS} />
    </QueryClientProvider>,
  );
}

describe('SentinelView integration', () => {
  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  it('offers imports by exact ID and refreshes search after a provider failure and retry', async () => {
    let attempts = 0;
    const imported = { ...SAMPLE_SATS[0], norad_cat_id: 123456, object_name: 'Fixture payload',
      category: 'payload' as const, imported: true, operational_status: '+', object_type: 'payload' };
    const respond = (body: unknown, status = 200) => new Response(JSON.stringify(body), {
      status, headers: { 'Content-Type': 'application/json' },
    });
    vi.stubGlobal('fetch', vi.fn(async (path: RequestInfo | URL) => {
      const url = String(path);
      if (url.endsWith('/imports/123456')) {
        attempts += 1;
        return attempts === 1 ? respond({ detail: 'Provider unavailable' }, 503) : respond(imported);
      }
      if (url.endsWith('/satellites')) return respond({ total: attempts > 1 ? 3 : 2, satellites: attempts > 1 ? [...SAMPLE_SATS, imported] : SAMPLE_SATS });
      if (url.endsWith('/watchlist')) return respond({ items: [], count: 0, max_satellites: 5 });
      if (url.includes('/alerts')) return respond([]);
      if (url.endsWith('/telegram')) return respond({ enabled: false, alert_risk_levels: [] });
      return respond(makeStatus());
    }));
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    function Connected() {
      const { data } = useSatellitesQuery();
      return <SentinelView satellites={data?.satellites ?? []} />;
    }
    render(<QueryClientProvider client={qc}><Connected /></QueryClientProvider>);
    const input = await screen.findByLabelText(/Search satellites by name/i);
    fireEvent.change(input, { target: { value: '0' } });
    expect(screen.queryByText('Import from CelesTrak')).toBeNull();
    fireEvent.change(input, { target: { value: '123456' } });
    expect(screen.getByText('Object not in local catalog')).toBeInTheDocument();
    fireEvent.click(screen.getByText('Import from CelesTrak'));
    expect(await screen.findByText(/Provider unavailable/)).toBeInTheDocument();
    await waitFor(() => expect(screen.getByText('Import from CelesTrak')).toBeEnabled());
    fireEvent.click(screen.getByText('Import from CelesTrak'));
    expect(await screen.findByText(/Imported Fixture payload/)).toBeInTheDocument();
    await waitFor(() => expect(screen.getByRole('button', { name: 'Add' })).toBeEnabled());
    expect(screen.getByText('Remove import')).toBeInTheDocument();
  });

  it('starts, changes cadence and horizon, scans manually and stops', async () => {
    let state = makeStatus();
    const actions: string[] = [];
    vi.stubGlobal('fetch', vi.fn(async (path: RequestInfo | URL, init?: RequestInit) => {
      const url = String(path);
      const respond = (body: unknown) => new Response(JSON.stringify(body));
      if (url.endsWith('/watchlist')) return respond({ items: [], count: 0, max_satellites: 5 });
      if (url.includes('/alerts')) return respond([]);
      if (url.endsWith('/telegram')) return respond({ enabled: false, alert_risk_levels: [] });
      if (init?.method === 'POST') {
        actions.push(url.split('/').pop()!);
        if (url.endsWith('/start')) state = makeStatus({ monitoring_enabled: true, worker_state: 'monitoring', worker_health: 'healthy' });
        if (url.endsWith('/config')) {
          const body = JSON.parse(String(init.body));
          state = { ...state, ...body, scan_interval_seconds: body.custom_interval_seconds };
        }
        if (url.endsWith('/scan-now')) state = { ...state, worker_state: 'failed', worker_health: 'failed' };
        if (url.endsWith('/stop')) state = makeStatus();
      }
      return respond(state);
    }));
    renderSentinel();
    await waitFor(() => expect(screen.getByRole('button', { name: 'Start Monitoring' })).toBeEnabled());
    fireEvent.click(screen.getByRole('button', { name: 'Start Monitoring' }));
    await screen.findByText('MONITORING');
    fireEvent.click(screen.getByText('Custom'));
    fireEvent.change(screen.getByLabelText(/Custom \(sec/), { target: { value: '1' } });
    fireEvent.click(screen.getByText('Apply'));
    await screen.findByText('1s / pending');
    await waitFor(() => expect(screen.getByLabelText('Prediction horizon')).toBeEnabled());
    fireEvent.change(screen.getByLabelText('Prediction horizon'), { target: { value: '168' } });
    await waitFor(() => expect(screen.getByLabelText('Prediction horizon')).toHaveValue('168'));
    await waitFor(() => expect(screen.getByRole('button', { name: 'Scan Now' })).toBeEnabled());
    fireEvent.click(screen.getByRole('button', { name: 'Scan Now' }));
    await screen.findByText('Scan failed. Coverage unknown.');
    expect(screen.queryByText(/No upcoming conjunctions detected/)).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: 'Stop Monitoring' }));
    await screen.findByText('STOPPED');
    expect(actions).toEqual(['start', 'config', 'config', 'scan-now', 'stop']);
  });

  it('renders controls, 5 frequency presets, watchlist search/add, encounters, and manual maneuver test', async () => {
    let statusState = makeStatus({
      worker_state: 'monitoring',
      worker_health: 'healthy',
      monitoring_enabled: true,
      last_scan_at: '2026-12-10T12:05:00Z',
      next_scheduled_scan_at: '2099-12-10T12:10:00Z',
      encounters: [
        {
          event_id: 'evt_1',
          dataset_id: 'ds_1',
          primary_norad_id: 47385,
          primary_name: 'STARLINK-2105',
          secondary_norad_id: 48454,
          secondary_name: 'STARLINK-2654',
          tca_utc: '2026-12-10T18:00:00Z',
          time_remaining_seconds: 3600,
          miss_distance_km: 0.425,
          relative_velocity_km_s: 11.61,
          risk_level: 'CRITICAL',
          risk_score: 76.8,
          is_archived_demo: false,
        },
      ],
    });
    let watchlistState = {
      items: [
        {
          norad_cat_id: 47385,
          object_name: 'STARLINK-2105',
          category: 'starlink',
          added_at: '2026-12-10T12:00:00Z',
          in_catalog: true,
          orbital_epoch: '2026-12-10T10:00:00Z',
          data_freshness: 'fresh',
          monitoring_status: 'ready',
          status_detail: null,
        },
      ],
      count: 1,
      max_satellites: 5,
    };

    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.endsWith('/api/sentinel/status')) {
        return new Response(JSON.stringify(statusState), { status: 200 });
      }
      if (url.endsWith('/api/sentinel/watchlist') && (!init?.method || init.method === 'GET')) {
        return new Response(JSON.stringify(watchlistState), { status: 200 });
      }
      if (url.endsWith('/api/sentinel/watchlist') && init?.method === 'POST') {
        watchlistState = {
          ...watchlistState,
          count: 2,
          items: [
            ...watchlistState.items,
            {
              norad_cat_id: 25544,
              object_name: 'ISS (ZARYA)',
              category: 'iss',
              added_at: '2026-12-10T12:01:00Z',
              in_catalog: true,
              orbital_epoch: '2026-12-10T10:00:00Z',
              data_freshness: 'fresh',
              monitoring_status: 'ready',
              status_detail: null,
            },
          ],
        };
        return new Response(JSON.stringify(watchlistState), { status: 200 });
      }
      if (url.endsWith('/api/sentinel/telegram/test')) {
        return new Response(JSON.stringify({ status: 'failed', last_error: 'Rejected by Telegram (403).' }));
      }
      if (url.endsWith('/api/sentinel/telegram')) {
        return new Response(
          JSON.stringify({
            configured: true,
            enabled: true,
            verified: true,
            chat_id: '987654321',
            alert_risk_levels: ['HIGH', 'CRITICAL'],
            last_delivery_status: 'sent',
            last_delivery_at: '2026-12-10T12:05:00Z',
            last_error: null,
            total_alerts_sent: 1,
          }),
          { status: 200 },
        );
      }
      if (url.includes('/api/sentinel/alerts')) {
        return new Response(JSON.stringify([]), { status: 200 });
      }
      if (url.endsWith('/api/sentinel/maneuver/test')) {
        return new Response(
          JSON.stringify({
            event_id: 'evt_1',
            dataset_id: 'ds_1',
            target_norad_id: 47385,
            original_miss_distance_km: 0.425,
            modified_miss_distance_km: 3.346,
            miss_distance_delta_km: 2.921,
            original_tca_utc: '2026-12-10T18:00:00Z',
            modified_tca_utc: '2026-12-10T18:00:01Z',
            tca_shift_seconds: 1.0,
            delta_v_magnitude_m_s: 1.0,
            delta_v_rtn_m_s: [0, 1, 0],
            lead_time_seconds: 1800,
            secondary_screening_performed: true,
            secondary_conjunctions_count: 0,
            secondary_screening_status: 'bounded_window_checked_2000_objects',
            recommendation_note: 'Miss distance increased by 2.921 km (0.425 -> 3.346 km).',
            scientific_disclaimer: 'Hypothetical impulsive delta-v simulation.',
          }),
          { status: 200 },
        );
      }
      return new Response(JSON.stringify(statusState), { status: 200 });
    });
    vi.stubGlobal('fetch', fetchMock);

    renderSentinel();

    // Wait for status query to settle, then verify 5 frequency presets
    expect(await screen.findByText('MONITORING')).toBeInTheDocument();
    expect(screen.getByText('1 min')).toBeInTheDocument();
    expect(screen.getByText('5 min')).toBeInTheDocument();
    expect(screen.getByText('15 min')).toBeInTheDocument();
    expect(screen.getByText('30 min')).toBeInTheDocument();
    expect(screen.getByText('Custom')).toBeInTheDocument();
    expect(screen.queryByLabelText(/Custom \(sec/i)).not.toBeInTheDocument();

    fireEvent.click(screen.getByText('Custom'));
    expect(screen.getByLabelText(/Custom \(sec/i)).toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: 'Test Notification' }));
    expect(await screen.findByText('Rejected by Telegram (403).')).toBeInTheDocument();

    // Search and add ISS to watchlist
    const search = screen.getByLabelText(/Search satellites/i);
    fireEvent.change(search, { target: { value: '25544' } });
    fireEvent.click(await screen.findByRole('button', { name: /Add/i }));
    await waitFor(() => {
      expect(screen.getByText('ISS (ZARYA)')).toBeInTheDocument();
    });

    // Open Manual Maneuver dialog and recalculate
    fireEvent.click(screen.getByRole('button', { name: /Test Maneuver/i }));
    fireEvent.submit(screen.getByText('Recalculate').closest('form')!);
    expect(await screen.findByText(/Miss distance increased by 2\.921 km/)).toBeInTheDocument();
  });
});
