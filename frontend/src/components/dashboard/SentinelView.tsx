import React, { useEffect, useMemo, useRef, useState } from 'react';
import { useQueryClient } from '@tanstack/react-query';
import {
  Activity,
  AlertTriangle,
  Bell,
  CheckCircle2,
  Clock,
  Orbit,
  Play,
  Plus,
  Radio,
  RefreshCw,
  Search,
  Settings2,
  ShieldAlert,
  Square,
  Trash2,
} from 'lucide-react';
import {
  acknowledgeSentinelAlert,
  addSentinelWatchlist,
  importSentinelObject,
  removeSentinelImport,
  removeSentinelWatchlist,
  sendTelegramTest,
  startSentinelMonitoring,
  stopSentinelMonitoring,
  testSentinelManualManeuver,
  triggerSentinelCatalogRefresh,
  triggerSentinelScanNow,
  updateSentinelConfig,
  updateTelegramConfig,
} from '@/api/endpoints';
import {
  kesslerQueryKeys,
  useSentinelAlertsQuery,
  useSentinelStatusQuery,
  useSentinelTelegramQuery,
  useSentinelWatchlistQuery,
} from '@/api/queries';
import { Badge, Button, Input, Select } from '@/components/ui/primitives';
import { formatUtcTimestamp } from '@/lib/coordinates';
import { closeModalDialog, isDialogBackdropClick, openModalDialog } from '@/lib/dialog';
import { cn } from '@/lib/utils';
import type {
  SatelliteRecord,
  SentinelEncounterSummary,
  SentinelFrequencyPreset,
  SentinelManualManeuverResponse,
} from '@/types/api';

function Card({ className, children }: { className?: string; children: React.ReactNode }) {
  return (
    <div className={cn('rounded-2xl border border-[#0B1220]/14 bg-white shadow-xs', className)}>
      {children}
    </div>
  );
}

interface SentinelViewProps {
  satellites: SatelliteRecord[];
}

function formatRemaining(seconds: number): string {
  if (!Number.isFinite(seconds) || seconds <= 0) return '0m';
  const hrs = Math.floor(seconds / 3600);
  const mins = Math.floor((seconds % 3600) / 60);
  const secs = Math.floor(seconds % 60);
  if (hrs > 0) return `${hrs}h ${mins}m`;
  if (mins > 0) return `${mins}m ${secs}s`;
  return `${secs}s`;
}

function NextScanCountdown({
  nextScheduledIso,
  monitoringEnabled,
}: {
  nextScheduledIso: string | null | undefined;
  monitoringEnabled: boolean;
}) {
  const [nowMs, setNowMs] = useState(() => Date.now());

  useEffect(() => {
    if (!monitoringEnabled || !nextScheduledIso) return undefined;
    const id = window.setInterval(() => setNowMs(Date.now()), 1000);
    return () => window.clearInterval(id);
  }, [monitoringEnabled, nextScheduledIso]);

  if (!monitoringEnabled || !nextScheduledIso) {
    return <span className="font-mono text-sm text-[#3B4558]">—</span>;
  }
  const targetMs = Date.parse(nextScheduledIso);
  if (!Number.isFinite(targetMs)) {
    return <span className="font-mono text-sm text-[#3B4558]">—</span>;
  }
  const remSec = Math.max(0, Math.round((targetMs - nowMs) / 1000));
  return <span className="font-mono text-sm font-semibold tabular-nums text-[#0B1220]">{formatRemaining(remSec)}</span>;
}

function riskBadgeTone(level: string): 'rose' | 'coral' | 'amber' | 'blue' {
  switch (level.toUpperCase()) {
    case 'CRITICAL':
      return 'rose';
    case 'HIGH':
      return 'coral';
    case 'MODERATE':
      return 'amber';
    default:
      return 'blue';
  }
}

function workerBadgeTone(state: string): 'mint' | 'amber' | 'rose' | 'neutral' {
  switch (state) {
    case 'monitoring':
    case 'scanning':
      return 'mint';
    case 'degraded':
    case 'starting':
      return 'amber';
    case 'failed':
      return 'rose';
    default:
      return 'neutral';
  }
}

function formatWatchlistStatus(status: string): string {
  switch (status) {
    case 'ready':
      return 'Ready';
    case 'stale_orbital_data':
      return 'Stale orbital data';
    case 'missing_from_catalog':
      return 'Missing from catalog';
    case 'invalid_orbital_record':
      return 'Invalid orbital data';
    default:
      return status.replace(/_/g, ' ');
  }
}

function isProviderCooldownNotice(message: string | null | undefined): boolean {
  if (!message) return false;
  const lower = message.toLowerCase();
  return (
    lower.includes('403') ||
    lower.includes('429') ||
    lower.includes('cooldown') ||
    lower.includes('2-hour policy') ||
    lower.includes('returning stale cached')
  );
}

export function SentinelView({ satellites }: SentinelViewProps) {
  const queryClient = useQueryClient();
  const statusQ = useSentinelStatusQuery(true);
  const watchlistQ = useSentinelWatchlistQuery(true);
  const telegramQ = useSentinelTelegramQuery(true);
  const alertsQ = useSentinelAlertsQuery(true);

  const status = statusQ.data;
  const watchlist = watchlistQ.data;
  const telegram = telegramQ.data;
  const alerts = alertsQ.data ?? [];

  const [busyAction, setBusyAction] = useState<string | null>(null);
  const [actionError, setActionError] = useState<string | null>(null);
  const [searchQuery, setSearchQuery] = useState('');

  // Monitoring controls local draft
  const [preset, setPreset] = useState<SentinelFrequencyPreset>('5m');
  const [customSeconds, setCustomSeconds] = useState('120');
  const [horizonHours, setHorizonHours] = useState<number>(24);

  useEffect(() => {
    if (!status) return;
    setPreset(status.frequency_preset);
    if (status.frequency_preset === 'custom') {
      setCustomSeconds(String(status.scan_interval_seconds));
    }
    setHorizonHours(status.horizon_hours);
  }, [status?.frequency_preset, status?.scan_interval_seconds, status?.horizon_hours]);

  // Telegram modal state
  const telegramDialogRef = useRef<HTMLDialogElement | null>(null);
  const [tgEnabled, setTgEnabled] = useState(true);
  const [tgLevels, setTgLevels] = useState<string[]>(['HIGH', 'CRITICAL']);
  const [tgMessage, setTgMessage] = useState<string | null>(null);

  useEffect(() => {
    if (!telegram) return;
    setTgEnabled(telegram.enabled);
    setTgLevels(telegram.alert_risk_levels.length ? telegram.alert_risk_levels : ['HIGH', 'CRITICAL']);
  }, [telegram]);

  // Manual maneuver modal state
  const maneuverDialogRef = useRef<HTMLDialogElement | null>(null);
  const [selectedEnc, setSelectedEnc] = useState<SentinelEncounterSummary | null>(null);
  const [manTargetNorad, setManTargetNorad] = useState<number>(0);
  const [manLeadSec, setManLeadSec] = useState('1800');
  const [manDirection, setManDirection] = useState('along_track');
  const [manDvMag, setManDvMag] = useState('1.0');
  const [manSecondary, setManSecondary] = useState(true);
  const [manResult, setManResult] = useState<SentinelManualManeuverResponse | null>(null);
  const [manError, setManError] = useState<string | null>(null);

  const [importFeedback, setImportFeedback] = useState('');
  const input = searchQuery.trim();
  const numeric = /^[1-9]\d{0,8}$/.test(input);
  const missingId = numeric && !satellites.some(s => s.norad_cat_id === Number(input));
  const atCapacity = (status?.import_slots_used ?? 0) >= (status?.import_capacity ?? 10);
  const changeImport = (id: number, remove = false) => runAction('import', async () => {
    setImportFeedback('');
    try {
      if (remove) {
        await removeSentinelImport(id);
        setImportFeedback('Removed import #' + id);
      } else {
        const rec = await importSentinelObject(id);
        setImportFeedback('Imported ' + rec.object_name + ' #' + rec.norad_cat_id + ' | ' + rec.object_type + ' | ' + rec.freshness);
      }
      await Promise.all([
        queryClient.invalidateQueries({ queryKey: ['kessler', 'satellites'] }),
        queryClient.invalidateQueries({ queryKey: ['kessler', 'orbits', 'positions'] }),
      ]);
    } catch (err) {
      setImportFeedback(err instanceof Error ? err.message : 'Import request failed.');
    }
  });

  const filteredCatalog = useMemo(() => {
    const q = searchQuery.trim().toLowerCase();
    if (!q) return satellites.slice(0, 8);
    return satellites
      .filter(
        (s) =>
          s.object_name.toLowerCase().includes(q) ||
          String(s.norad_cat_id).includes(q),
      )
      .sort((a, b) => Number(b.norad_cat_id === Number(q)) - Number(a.norad_cat_id === Number(q)))
      .slice(0, 10);
  }, [satellites, searchQuery]);

  const watchlistedIds = useMemo(
    () => new Set((watchlist?.items ?? []).map((i) => i.norad_cat_id)),
    [watchlist],
  );

  const invalidateSentinel = async () => {
    await Promise.all([
      queryClient.invalidateQueries({ queryKey: kesslerQueryKeys.sentinelStatus }),
      queryClient.invalidateQueries({ queryKey: kesslerQueryKeys.sentinelWatchlist }),
      queryClient.invalidateQueries({ queryKey: kesslerQueryKeys.sentinelTelegram }),
      queryClient.invalidateQueries({ queryKey: kesslerQueryKeys.sentinelAlerts }),
    ]);
  };

  const runAction = async (label: string, fn: () => Promise<unknown>) => {
    setBusyAction(label);
    setActionError(null);
    try {
      await fn();
      await invalidateSentinel();
    } catch (err) {
      setActionError(err instanceof Error ? err.message : 'Operation failed.');
      if (label === 'config' && status) {
        setPreset(status.frequency_preset);
        setHorizonHours(status.horizon_hours);
        setCustomSeconds(String(status.scan_interval_seconds));
      }
    } finally {
      setBusyAction(null);
    }
  };

  const handleApplyConfig = (nextPreset: SentinelFrequencyPreset, nextCustom: string, nextHorizon: number) => {
    const parsedCustom = Number(nextCustom);
    if (nextPreset === 'custom' && (!Number.isFinite(parsedCustom) || parsedCustom < 1 || parsedCustom > 86400)) {
      setActionError('Enter an interval from 1 to 86,400 seconds.');
      return;
    }
    void runAction('config', () =>
      updateSentinelConfig({
        frequency_preset: nextPreset,
        custom_interval_seconds: nextPreset === 'custom' ? parsedCustom : null,
        horizon_hours: nextHorizon,
      }),
    );
  };

  const openManeuverModal = (enc: SentinelEncounterSummary) => {
    setSelectedEnc(enc);
    const defaultTarget = enc.primary_norad_id;
    setManTargetNorad(defaultTarget);
    setManLeadSec('1800');
    setManDirection('along_track');
    setManDvMag('1.0');
    setManSecondary(true);
    setManResult(null);
    setManError(null);
    openModalDialog(maneuverDialogRef.current);
  };

  const handleRunManeuver = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!selectedEnc) return;
    setBusyAction('maneuver');
    setManError(null);
    try {
      const res = await testSentinelManualManeuver({
        event_id: selectedEnc.event_id,
        dataset_id: selectedEnc.dataset_id,
        target_norad_id: manTargetNorad,
        lead_time_seconds: Number.parseFloat(manLeadSec),
        delta_v_magnitude_m_s: Number.parseFloat(manDvMag),
        direction: manDirection,
        run_secondary_screening: manSecondary,
      });
      setManResult(res);
    } catch (err) {
      setManError(err instanceof Error ? err.message : 'Maneuver calculation failed.');
    } finally {
      setBusyAction(null);
    }
  };

  const scanning = busyAction === 'scan' || status?.worker_state === 'scanning';
  const phase = statusQ.isError ? 'Unavailable' : scanning ? 'Scanning'
    : !status?.monitoring_enabled ? 'Stopped'
    : status.worker_health !== 'healthy' ? status.worker_health
    : !status.monitored_satellite_count ? 'Waiting for satellites'
    : status.next_scheduled_scan_at ? 'Waiting for next scan' : status.worker_state;
  const isDisabledError =
    statusQ.error instanceof Error && statusQ.error.message.includes('SENTINEL_ENABLED=0');

  if (isDisabledError) {
    return (
      <div className="mx-auto max-w-5xl p-6">
        <Card className="p-6">
          <div className="flex items-center gap-3">
            <Radio className="h-5 w-5 text-[#3B4558]" />
            <h1 className="text-xl font-semibold text-[#0B1220]">Kessler Sentinel</h1>
            <Badge tone="neutral">Disabled</Badge>
          </div>
          <p className="mt-2 text-sm text-[#3B4558]">
            Sentinel continuous monitoring is disabled on this server (SENTINEL_ENABLED=0).
          </p>
        </Card>
      </div>
    );
  }

  return (
    <div className="mx-auto flex w-full max-w-[1440px] flex-col gap-5 px-4 py-5 sm:px-6">
      {/* Header & Primary Controls */}
      <div className="flex flex-wrap items-center justify-between gap-4">
        <div className="flex items-center gap-3">
          <div className="flex h-10 w-10 items-center justify-center rounded-xl border border-[#0B1220]/15 bg-[#F3F5F9]">
            <Radio className="h-5 w-5 text-[#0B7A5C]" />
          </div>
          <div>
            <div className="flex items-center gap-2.5">
              <h1 className="text-xl font-semibold tracking-tight text-[#0B1220]">Sentinel</h1>
              <Badge tone={workerBadgeTone(status?.worker_state ?? 'stopped')}>
                {(statusQ.isError ? 'unavailable' : scanning ? 'scanning' : !status?.monitoring_enabled ? 'stopped' : status.worker_state).toUpperCase()}
              </Badge>
              {status?.monitoring_enabled && !statusQ.isError && status.worker_health === 'healthy' ? (
                <Badge tone="mint">Scheduling enabled</Badge>
              ) : (
                <Badge tone="neutral">{statusQ.isError ? 'Disconnected' : status?.monitoring_enabled ? 'Check health' : 'Standby'}</Badge>
              )}
            </div>
            <p className="text-xs text-[#3B4558]">
              Autonomous watchlist screening &amp; early-warning alerts
            </p>
          </div>
        </div>

        <div className="flex flex-wrap items-center gap-2">
          {status?.monitoring_enabled ? (
            <Button
              variant="danger"
              size="sm"
              disabled={busyAction !== null}
              onClick={() => void runAction('stop', stopSentinelMonitoring)}
            >
              <Square className="h-4 w-4" />
              Stop Monitoring
            </Button>
          ) : (
            <Button
              variant="primary"
              size="sm"
              disabled={busyAction !== null || !status || statusQ.isError}
              onClick={() => void runAction('start', startSentinelMonitoring)}
            >
              <Play className="h-4 w-4" />
              Start Monitoring
            </Button>
          )}
          <Button
            variant="default"
            size="sm"
            disabled={busyAction !== null || scanning || !status?.monitored_satellite_count}
            onClick={() => void runAction('scan', triggerSentinelScanNow)}
          >
            <RefreshCw className={`h-4 w-4 ${scanning ? 'animate-spin' : ''}`} />
            {scanning ? 'Scanning...' : 'Scan Now'}
          </Button>
        </div>
      </div>

      {/* Overview KPI Strip */}
      <div className="grid grid-cols-2 gap-3 md:grid-cols-6">
        <Card className="p-3.5">
          <div className="text-xs font-medium text-[#3B4558]">Monitoring</div>
          <div className="mt-1 text-base font-semibold capitalize text-[#0B1220]">
            {statusQ.isLoading ? 'Loading…' : phase}
          </div>
        </Card>
        <Card className="p-3.5">
          <div className="text-xs font-medium text-[#3B4558]">Watchlisted</div>
          <div className="mt-1 font-mono text-base font-semibold tabular-nums text-[#0B1220]">
            {watchlist?.count ?? 0} / {watchlist?.max_satellites ?? 5}
          </div>
        </Card>
        <Card className="p-3.5">
          <div className="text-xs font-medium text-[#3B4558]">Encounters</div>
          <div className="mt-1 font-mono text-base font-semibold tabular-nums text-[#0B1220]">
            {status?.encounters.length ?? 0}
          </div>
        </Card>
        <Card className="p-3.5">
          <div className="text-xs font-medium text-[#3B4558]">Last successful scan</div>
          <div className="mt-1 font-mono text-xs font-medium text-[#0B1220]">
            {status?.last_successful_scan_at ? formatUtcTimestamp(status.last_successful_scan_at) : 'None yet'}
          </div>
        </Card>
        <Card className="p-3.5">
          <div className="text-xs font-medium text-[#3B4558]">Next Scan</div>
          <div className="mt-1">
            <NextScanCountdown
              nextScheduledIso={status?.next_scheduled_scan_at}
              monitoringEnabled={Boolean(status?.monitoring_enabled)}
            />
          </div>
        </Card>
        <Card className="p-3.5">
          <div className="text-xs font-medium text-[#3B4558]">Worker Health</div>
          <div className="mt-1 flex items-center gap-1.5 text-sm font-semibold capitalize text-[#0B1220]">
            {status?.worker_health === 'healthy' ? (
              <CheckCircle2 className="h-4 w-4 text-[#0B7A5C]" />
            ) : (
              <Activity className="h-4 w-4 text-[#946200]" />
            )}
            {status?.worker_health ?? 'stopped'}
          </div>
        </Card>
      </div>

      {/* Critical Monitoring Failures & Performance Alerts */}
      {(() => {
        const criticalError =
          actionError ?? (statusQ.isError ? 'Monitoring status unavailable. Check the backend connection.' : null) ??
          (status?.worker_state === 'failed' || !isProviderCooldownNotice(status?.last_error)
            ? status?.last_error
            : null);
        return criticalError ? (
          <div
            role="alert"
            className="flex items-center gap-2.5 rounded-xl border border-[#C81E4B]/30 bg-[#FFF1F4] px-4 py-3 text-sm text-[#A8163D]"
          >
            <AlertTriangle className="h-4 w-4 shrink-0" />
            <span>{criticalError}</span>
          </div>
        ) : null;
      })()}

      {status?.interval_performance_warning ? (
        <div className="flex items-center gap-2.5 rounded-xl border border-[#946200]/30 bg-[#FEF7E6] px-4 py-2.5 text-xs text-[#7A5000]">
          <Clock className="h-4 w-4 shrink-0" />
          <span>{status.interval_performance_warning}</span>
        </div>
      ) : null}

      {/* Monitoring Controls & CelesTrak Freshness */}
      <Card className="p-4">
        <div className="flex flex-wrap items-end justify-between gap-4">
          <div className="flex flex-wrap items-end gap-3">
            <div>
              <label className="mb-1 block text-xs font-medium text-[#3B4558]">Scan Frequency</label>
              <div className="flex flex-wrap gap-1.5" role="group" aria-label="Scan frequency">
                {(
                  [
                    ['1m', '1 min'],
                    ['5m', '5 min'],
                    ['15m', '15 min'],
                    ['30m', '30 min'],
                    ['custom', 'Custom'],
                  ] as const
                ).map(([val, label]) => (
                  <button
                    key={val}
                    disabled={busyAction !== null}
                    type="button"
                    onClick={() => {
                      setPreset(val);
                      if (val !== 'custom') {
                        handleApplyConfig(val, customSeconds, horizonHours);
                      }
                    }}
                    className={`rounded-lg border px-3 py-2 text-xs font-medium transition-colors ${
                      preset === val
                        ? 'border-[#0B7A5C] bg-[#0B7A5C] text-white'
                        : 'border-[#0B1220]/20 bg-white text-[#0B1220] hover:bg-[#F3F5F9]'
                    }`}
                  >
                    {label}
                  </button>
                ))}
              </div>
            </div>

            {preset === 'custom' ? (
              <div className="flex items-end gap-2">
                <div>
                  <label htmlFor="sentinel-custom-sec" className="mb-1 block text-xs font-medium text-[#3B4558]">
                    Custom (sec ≥ 1)
                  </label>
                  <Input
                    id="sentinel-custom-sec"
                    type="number"
                    min={1}
                    max={86400}
                    step={1}
                    value={customSeconds}
                    onChange={(e) => setCustomSeconds(e.target.value)}
                    className="h-9 min-h-9 w-28 text-sm"
                  />
                </div>
                <Button
                  size="sm"
                  variant="default"
                  className="min-h-9 px-3 text-xs"
                  disabled={busyAction !== null}
                  onClick={() => handleApplyConfig('custom', customSeconds, horizonHours)}
                >
                  Apply
                </Button>
              </div>
            ) : null}

            <div>
              <label htmlFor="sentinel-horizon" className="mb-1 block text-xs font-medium text-[#3B4558]">
                Prediction horizon
              </label>
              <Select
                id="sentinel-horizon"
                disabled={busyAction !== null}
                value={String(horizonHours)}
                onChange={(e) => {
                  const h = Number(e.target.value);
                  handleApplyConfig(preset, customSeconds, h);
                }}
                className="h-9 min-h-9 rounded-lg border border-[#0B1220]/20 bg-white px-3 text-xs font-medium text-[#0B1220]"
              >
                <option value="24">24 hours</option>
                <option value="72">72 hours</option>
                <option value="168">168 hours (7d)</option>
              </Select>
            </div>
          </div>

          <div className="flex flex-wrap items-center gap-3">
            <div className="text-right text-xs">
              <div className="flex flex-wrap items-center justify-end gap-1.5">
                <span className="text-[#3B4558]">CelesTrak:</span>
                {status?.catalog_refresh.degraded || isProviderCooldownNotice(status?.catalog_refresh.last_error) ? (
                  <Badge tone="amber" title="Automatic refresh pending">
                    Cached data
                  </Badge>
                ) : null}
                <Badge
                  tone={
                    status?.catalog_refresh.data_freshness === 'fresh' && !status?.catalog_refresh.degraded
                      ? 'mint'
                      : 'amber'
                  }
                >
                  {status?.catalog_refresh.data_freshness === 'fresh'
                    ? 'Fresh'
                    : status?.catalog_refresh.data_freshness === 'stale'
                      ? 'Stale data'
                      : 'Unknown'}
                </Badge>
              </div>
              <div className="mt-0.5 font-mono text-[11px] text-[#3B4558]">
                {status?.catalog_refresh.last_successful_refresh_at
                  ? `Refreshed ${formatUtcTimestamp(status.catalog_refresh.last_successful_refresh_at)}`
                  : 'Persisted catalog'}
              </div>
              {status?.catalog_refresh.next_eligible_refresh_at ? (
                <div className="font-mono text-[11px] text-[#3B4558]">
                  Next refresh: {formatUtcTimestamp(status.catalog_refresh.next_eligible_refresh_at)}
                </div>
              ) : null}
            </div>
            <Button
              variant="default"
              size="sm"
              className="min-h-9 px-3 text-xs"
              disabled={busyAction !== null}
              onClick={() => void runAction('refresh', () => triggerSentinelCatalogRefresh(false))}
            >
              <RefreshCw className={`h-3.5 w-3.5 ${busyAction === 'refresh' ? 'animate-spin' : ''}`} />
              Check Refresh
            </Button>
          </div>
        </div>
      </Card>

      {/* Main Watchlist + Encounters Grid */}
      <div className="grid grid-cols-1 gap-5 lg:grid-cols-12">
        {/* Watchlist Panel */}
        <Card className="flex flex-col gap-3 p-4 lg:col-span-5">
          <div className="flex items-center justify-between">
            <h2 className="text-sm font-semibold text-[#0B1220]">Monitored Watchlist</h2>
            <Badge tone="neutral">
              {watchlist?.count ?? 0} / {watchlist?.max_satellites ?? 5}
            </Badge>
          </div>

          <div className="relative">
            <Search className="pointer-events-none absolute left-3 top-2.5 h-4 w-4 text-[#3B4558]" />
            <Input
              aria-label="Search satellites by name or NORAD ID"
              placeholder="Search name or NORAD ID…"
              value={searchQuery}
              onChange={(e) => { setImportFeedback(''); setSearchQuery(e.target.value); }}
              className="h-9 min-h-9 pl-9 text-sm"
            />
          </div>

          <div className="text-xs text-[#3B4558]">
            {status?.base_catalog_count ?? '\u2014'} base + {status?.imported_count ?? 0} additional | {status?.import_slots_used ?? 0}/{status?.import_capacity ?? 10} import slots used
          </div>
          {missingId && (
            <div className="flex flex-wrap items-center justify-between gap-2 rounded-lg bg-[#F3F5F9] p-2 text-xs">
              <span>Object not in local catalog</span>
              <Button size="sm" disabled={atCapacity || busyAction !== null} onClick={() => void changeImport(Number(input))}>
                {busyAction === 'import' ? 'Importing...' : atCapacity ? 'Import capacity reached' : 'Import from CelesTrak'}
              </Button>
            </div>
          )}
          {!numeric && /^[-+\d.]+$/.test(input) && <p className="text-xs">Enter a positive NORAD ID of up to nine digits.</p>}
          {importFeedback && <p role="status" className="text-xs">{importFeedback}</p>}
          {searchQuery.trim() && (!missingId || filteredCatalog.length > 0) ? (
            <div className="max-h-44 overflow-y-auto rounded-xl border border-[#0B1220]/12 bg-[#F3F5F9]/60 p-1.5">
              {filteredCatalog.length === 0 ? (
                <div className="p-2 text-xs text-[#3B4558]">No matching catalog objects.</div>
              ) : (
                filteredCatalog.map((sat) => {
                  const already = watchlistedIds.has(sat.norad_cat_id);
                  const canMonitor = sat.category !== 'debris' && (!sat.imported ||
                    (sat.freshness === 'fresh' && ['+', 'P', 'B', 'S', 'X'].includes(sat.operational_status ?? '')));
                  const full = (watchlist?.count ?? 0) >= (watchlist?.max_satellites ?? 5);
                  return (
                    <div
                      key={sat.norad_cat_id}
                      className="flex items-center justify-between gap-2 rounded-lg px-2.5 py-1.5 text-xs hover:bg-white"
                    >
                      <div className="min-w-0 truncate">
                        <span className="font-medium text-[#0B1220]">{sat.object_name}</span>{' '}
                        <span className="font-mono text-[#3B4558]">#{sat.norad_cat_id}</span>
                        <div>{sat.imported ? 'Imported | ' : ''}{sat.object_type ?? sat.category} | {sat.freshness}</div>
                      </div>
                      {sat.imported && <Button size="sm" variant="ghost" disabled={already || busyAction !== null}
                        onClick={() => void changeImport(sat.norad_cat_id, true)}>Remove import</Button>}
                      <Button
                        size="sm"
                        variant={already ? 'ghost' : 'primary'}
                        className="min-h-7 px-2.5 text-xs"
                        disabled={!canMonitor || already || full || busyAction !== null}
                        onClick={() => {
                          void runAction(`add-${sat.norad_cat_id}`, () => addSentinelWatchlist(sat.norad_cat_id));
                          setSearchQuery('');
                        }}
                      >
                        <Plus className="h-3.5 w-3.5" />
                        {already ? 'Added' : canMonitor ? 'Add' : 'Screen only'}
                      </Button>
                    </div>
                  );
                })
              )}
            </div>
          ) : null}

          <div className="flex flex-col divide-y divide-[#0B1220]/10">
            {watchlistQ.isLoading ? (
              <div className="py-6 text-center text-xs text-[#3B4558]">Loading watchlist…</div>
            ) : (watchlist?.items.length ?? 0) === 0 ? (
              <div className="rounded-xl border border-dashed border-[#0B1220]/20 p-5 text-center text-xs text-[#3B4558]">
                No satellites monitored yet. Search above to add up to {watchlist?.max_satellites ?? 5} satellites.
              </div>
            ) : (
              watchlist!.items.map((item) => (
                <div key={item.norad_cat_id} className="flex items-center justify-between gap-2 py-2.5">
                  <div className="min-w-0">
                    <div className="flex items-center gap-2">
                      <span className="truncate text-sm font-medium text-[#0B1220]">{item.object_name}</span>
                      <span className="font-mono text-xs text-[#3B4558]">#{item.norad_cat_id}</span>
                    </div>
                    <div className="mt-1 flex flex-wrap items-center gap-1.5">
                      <Badge tone={item.monitoring_status === 'ready' ? 'mint' : 'amber'}>
                        {formatWatchlistStatus(item.monitoring_status)}
                      </Badge>
                      <span className="text-[11px] uppercase text-[#3B4558]">{item.category}</span>
                    </div>
                  </div>
                  <Button
                    variant="ghost"
                    size="sm"
                    aria-label={`Remove ${item.object_name}`}
                    className="min-h-8 px-2 text-[#A8163D] hover:bg-[#FFF1F4]"
                    disabled={busyAction !== null}
                    onClick={() => void runAction(`rm-${item.norad_cat_id}`, () => removeSentinelWatchlist(item.norad_cat_id))}
                  >
                    <Trash2 className="h-4 w-4" />
                  </Button>
                </div>
              ))
            )}
          </div>
        </Card>

        {/* Upcoming Encounters Panel */}
        <Card className="flex flex-col gap-3 p-4 lg:col-span-7">
          <div className="flex items-center justify-between">
            <div className="flex items-center gap-2">
              <ShieldAlert className="h-4 w-4 text-[#0B1220]" />
              <h2 className="text-sm font-semibold text-[#0B1220]">Upcoming Encounters</h2>
            </div>
            <span
              title={status?.screening_coverage_note}
              className="cursor-help text-xs text-[#3B4558] underline decoration-dotted underline-offset-2"
            >
              {status?.monitored_satellite_count ?? 0} monitored / {status?.screened_object_count ?? 0} in screening catalog
            </span>
          </div>

          <p className="mb-2 text-xs text-[#3B4558]">The risk score is a heuristic. It does not measure collision probability.</p>
          {status?.catalog_refresh.data_freshness === 'stale' &&
            <p role="alert" className="text-xs text-[#A8163D]">Stale orbital data. Predictions may be incomplete.</p>}
          {statusQ.isError || scanning || status?.worker_state === 'failed' ? (
            <p role="status" className="p-3 text-xs">{statusQ.isError ? 'Current results unavailable.'
              : scanning ? 'Screening in progress...' : 'Scan failed. Coverage unknown.'}</p>
          ) : !status?.last_scan_at ? (
            <div className="rounded-xl border border-dashed border-[#0B1220]/20 p-6 text-center text-xs text-[#3B4558]">
              No Sentinel scan executed yet. Add satellites to the watchlist and click <strong>Scan Now</strong> or <strong>Start Monitoring</strong>.
            </div>
          ) : status.encounters.length === 0 && (!status.last_scan_complete || status.worker_health !== 'healthy' || status.last_error || !status.monitored_satellite_count || status.catalog_refresh.data_freshness === 'stale') ? (
            <div role="status" className="rounded-xl bg-[#FFF7E0] p-4 text-xs">
              {status.last_error || 'No complete current scan available. Check monitoring status and data freshness.'}
            </div>
          ) : status.encounters.length === 0 ? (
            <div className="rounded-xl border border-[#0B7A5C]/25 bg-[#ECFDF5]/60 p-6 text-center text-xs text-[#0B7A5C]">
              Scan completed ({formatUtcTimestamp(status.last_scan_at)}). No upcoming conjunctions detected within the screening threshold at that scan.
            </div>
          ) : (
            <div className="overflow-x-auto">
              <table className="w-full text-left text-xs">
                <thead>
                  <tr className="border-b border-[#0B1220]/12 text-[#3B4558]">
                    <th className="py-2 pr-3 font-medium">Pair</th>
                    <th className="py-2 pr-3 font-medium">Risk</th>
                    <th className="py-2 pr-3 font-medium">TCA (UTC)</th>
                    <th className="py-2 pr-3 font-medium">Miss</th>
                    <th className="py-2 pr-3 font-medium">Rel Speed</th>
                    <th className="py-2 text-right font-medium">Action</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-[#0B1220]/10">
                  {status.encounters.map((enc) => (
                    <tr key={enc.event_id} className="hover:bg-[#F3F5F9]/60">
                      <td className="py-2.5 pr-3">
                        <div className="font-medium text-[#0B1220]">
                          {enc.primary_name} vs {enc.secondary_name}
                        </div>
                        <div className="font-mono text-[11px] text-[#3B4558]">
                          #{enc.primary_norad_id} / #{enc.secondary_norad_id}
                        </div>
                      </td>
                      <td className="py-2.5 pr-3">
                        <Badge tone={riskBadgeTone(enc.risk_level)}>
                          {enc.is_archived_demo ? 'SIMULATED' : 'LIVE'} {enc.risk_level} ({enc.risk_score.toFixed(0)})
                        </Badge>
                      </td>
                      <td className="py-2.5 pr-3 font-mono text-[11px] text-[#0B1220]">
                        <div>{formatUtcTimestamp(enc.tca_utc)}</div>
                        <div className="text-[#3B4558]">T−{formatRemaining(enc.time_remaining_seconds)}</div>
                      </td>
                      <td className="py-2.5 pr-3 font-mono font-semibold text-[#0B1220]">
                        {enc.miss_distance_km.toFixed(3)} km
                      </td>
                      <td className="py-2.5 pr-3 font-mono text-[#0B1220]">
                        {enc.relative_velocity_km_s.toFixed(2)} km/s
                      </td>
                      <td className="py-2.5 text-right">
                        <Button
                          variant="default"
                          size="sm"
                          className="min-h-8 px-2.5 text-xs"
                          onClick={() => openManeuverModal(enc)}
                        >
                          <Orbit className="h-3.5 w-3.5" />
                          Test Maneuver
                        </Button>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </Card>
      </div>

      {/* Telegram Integration & Alert History */}
      <Card className="p-4">
        <div className="flex flex-wrap items-center justify-between gap-3">
          <div className="flex items-center gap-2.5">
            <Bell className="h-4 w-4 text-[#0B1220]" />
            <h2 className="text-sm font-semibold text-[#0B1220]">Telegram Early-Warning Alerts</h2>
            <Badge tone={telegram?.configured ? (telegram.verified ? 'mint' : 'amber') : 'neutral'}>
              {telegram?.configured ? (telegram.verified ? 'Verified' : 'Configured') : 'Not Configured'}
            </Badge>
            {telegram?.verified ? (
              <span className="font-mono text-xs text-[#3B4558]">
                Chat {telegram.chat_id} | Automatic alerts {telegram.enabled ? 'on' : 'off'}
              </span>
            ) : null}
          </div>

          <div className="flex items-center gap-2">
            <Button
              variant="default"
              size="sm"
              className="min-h-9 px-3 text-xs"
              disabled={!telegram?.configured || busyAction !== null}
              onClick={() => void runAction('tg-test', async () => {
                setTgMessage('Waiting for Telegram...');
                try {
                  const result = await sendTelegramTest();
                  setTgMessage(result.status === 'sent'
                    ? 'Test accepted by Telegram.'
                    : result.last_error || 'Test delivery unconfirmed.');
                } catch {
                  setTgMessage('Test delivery unconfirmed. Check delivery history.');
                }
              })}
            >
              Test Notification
            </Button>
            <Button
              variant="default"
              size="sm"
              className="min-h-9 px-3 text-xs"
              onClick={() => {
                setTgMessage(null);
                setTgEnabled(Boolean(telegram?.enabled));
                openModalDialog(telegramDialogRef.current);
              }}
            >
              <Settings2 className="h-3.5 w-3.5" />
              Configure
            </Button>
          </div>
        </div>

        {tgMessage && <p role="status" className="mt-2 text-xs">{tgMessage}</p>}
        {!telegram?.verified && <p className="mt-2 text-xs">
          {telegramQ.isError ? 'Telegram settings unavailable. Check backend access code and sign in.'
            : 'Pair a private chat from the backend with python -m app.services.telegram_service.'}
        </p>}
        {alerts.length > 0 ? (
          <div className="mt-3 divide-y divide-[#0B1220]/10 border-t border-[#0B1220]/10 pt-2">
            {alerts.slice(0, 6).map((al) => (
              <div key={al.alert_id} className="flex flex-wrap items-center justify-between gap-2 py-2 text-xs">
                <div className="flex items-center gap-2">
                  <Badge tone={al.status === 'sent' ? 'mint' : 'rose'}>{al.status}</Badge>
                  <Badge tone="neutral">{al.is_test ? 'TEST' : 'LIVE'}</Badge>
                  <span>{al.attempts} attempts {al.last_error}</span>
                  {!al.is_test && <>
                  <span className="font-medium text-[#0B1220]">
                    {al.primary_name} vs {al.secondary_name}
                  </span>
                  <span className="font-mono text-[#3B4558]">
                    {al.risk_level} | {al.miss_distance_km.toFixed(3)} km
                  </span></>}
                </div>
                <div className="flex items-center gap-2">
                  <span className="font-mono text-[11px] text-[#3B4558]">
                    {formatUtcTimestamp(al.created_at)}
                  </span>
                  {!al.acknowledged ? (
                    <Button
                      variant="ghost"
                      size="sm"
                      className="min-h-7 px-2 text-xs"
                      onClick={() => void runAction(`ack-${al.alert_id}`, () => acknowledgeSentinelAlert(al.alert_id))}
                    >
                      Acknowledge
                    </Button>
                  ) : (
                    <Badge tone="neutral">Ack</Badge>
                  )}
                </div>
              </div>
            ))}
          </div>
        ) : null}
      </Card>

      {/* Advanced Diagnostics (Compact Expandable) */}
      <details className="rounded-2xl border border-[#0B1220]/14 bg-[#F3F5F9]/70 px-4 py-3 text-xs text-[#3B4558]">
        <summary className="cursor-pointer font-semibold text-[#0B1220]">
          Advanced Worker &amp; Catalog Diagnostics
        </summary>
        <div className="mt-3 grid grid-cols-2 gap-3 sm:grid-cols-4">
          <div>
            <span className="block text-[11px] text-[#3B4558]">Catalog Version</span>
            <span className="font-mono font-semibold text-[#0B1220]">
              {status?.active_catalog_version || '—'}
            </span>
          </div>
          <div>
            <span className="block text-[11px] text-[#3B4558]">Screened Objects</span>
            <span className="font-mono font-semibold text-[#0B1220]">
              {status?.screened_object_count ?? 0}
            </span>
          </div>
          <div>
            <span className="block text-[11px] text-[#3B4558]">Last Scan Duration</span>
            <span className="font-mono font-semibold text-[#0B1220]">
              {status?.last_scan_duration_seconds != null
                ? `${status.last_scan_duration_seconds.toFixed(2)}s`
                : '—'}
            </span>
          </div>
          <div>
            <span className="block text-[11px] text-[#3B4558]">Requested / measured interval</span>
            <span className="font-mono font-semibold text-[#0B1220]">
              {status ? status.scan_interval_seconds + 's' : '\u2014'} / {status?.measured_interval_seconds != null
                ? status.measured_interval_seconds.toFixed(1) + 's' : 'pending'}
            </span>
          </div>
          <div>
            <span className="block text-[11px] text-[#3B4558]">Next Eligible Refresh</span>
            <span className="font-mono font-semibold text-[#0B1220]">
              {status?.catalog_refresh.next_eligible_refresh_at
                ? formatUtcTimestamp(status.catalog_refresh.next_eligible_refresh_at)
                : 'Eligible now'}
            </span>
          </div>
          <div>
            <span className="block text-[11px] text-[#3B4558]">Refresh Failures</span>
            <span className="font-mono font-semibold text-[#0B1220]">
              {status?.catalog_refresh.consecutive_failures ?? 0}
            </span>
          </div>
          <div className="col-span-2">
            <span className="block text-[11px] text-[#3B4558]">Provider &amp; Cooldown Details</span>
            <span className="block break-words font-mono text-[11px] text-[#0B1220]">
              {status?.catalog_refresh.last_error ?? status?.last_error ?? 'No provider errors'}
            </span>
          </div>
        </div>
      </details>

      {/* Telegram Configuration Dialog */}
      <dialog
        ref={telegramDialogRef}
        onClick={(e) => {
          if (isDialogBackdropClick(telegramDialogRef.current, e)) closeModalDialog(telegramDialogRef.current);
        }}
        className="m-auto w-full max-w-md rounded-2xl border border-[#0B1220]/20 bg-white p-6 text-[#0B1220] shadow-xl backdrop:bg-[#0B1220]/40"
      >
        <h3 className="text-base font-semibold">Configure Telegram Alerts</h3>
        <p className="mt-1 text-xs text-[#3B4558]">
          Bot tokens are stored server-side only and never returned unmasked.
        </p>
        <form
          className="mt-4 flex flex-col gap-3"
          onSubmit={(e) => {
            e.preventDefault();
            void runAction('tg-cfg', async () => {
              await updateTelegramConfig({
                enabled: tgEnabled,
                alert_risk_levels: tgLevels,
              });
              setTgMessage('Saved Telegram settings.');
              closeModalDialog(telegramDialogRef.current);
            });
          }}
        >
          <p className="text-xs">Automatic risk levels {tgLevels.join(', ')}</p>
          <p className="text-xs">Authorized private chat {telegram?.chat_id || 'requires local pairing'}</p>
          {actionError && <p role="alert">{actionError}</p>}
          <label className="flex items-center gap-2 text-xs font-medium text-[#0B1220]">
            <input
              type="checkbox"
              checked={tgEnabled}
              onChange={(e) => setTgEnabled(e.target.checked)}
            />
            Enable automatic conjunction alerts
          </label>
          <div className="mt-2 flex justify-end gap-2">
            <Button
              variant="default"
              size="sm"
              className="min-h-9 px-3 text-xs"
              onClick={() => closeModalDialog(telegramDialogRef.current)}
            >
              Cancel
            </Button>
            <Button
              type="submit"
              variant="primary"
              size="sm"
              className="min-h-9 px-4 text-xs"
              disabled={!telegram?.verified || busyAction !== null}
            >
              Save
            </Button>
          </div>
        </form>
      </dialog>

      {/* Interactive Manual Maneuver Dialog */}
      <dialog
        ref={maneuverDialogRef}
        onClick={(e) => {
          if (isDialogBackdropClick(maneuverDialogRef.current, e)) closeModalDialog(maneuverDialogRef.current);
        }}
        className="m-auto w-full max-w-xl rounded-2xl border border-[#0B1220]/20 bg-white p-6 text-[#0B1220] shadow-xl backdrop:bg-[#0B1220]/40"
      >
        {selectedEnc ? (
          <div>
            <div className="flex items-center justify-between gap-2">
              <h3 className="text-base font-semibold">Manual Avoidance Maneuver Test</h3>
              <Badge tone={riskBadgeTone(selectedEnc.risk_level)}>{selectedEnc.risk_level}</Badge>
            </div>
            <p className="mt-1 text-xs text-[#3B4558]">
              {selectedEnc.primary_name} vs {selectedEnc.secondary_name} — Original miss{' '}
              <strong className="font-mono">{selectedEnc.miss_distance_km.toFixed(3)} km</strong> at{' '}
              <span className="font-mono">{formatUtcTimestamp(selectedEnc.tca_utc)}</span>
            </p>

            <form onSubmit={(e) => void handleRunManeuver(e)} className="mt-4 grid grid-cols-2 gap-3">
              <div>
                <label className="mb-1 block text-xs font-medium text-[#3B4558]">Maneuvering Object</label>
                <Select
                  value={String(manTargetNorad)}
                  onChange={(e) => setManTargetNorad(Number(e.target.value))}
                  className="h-9 min-h-9 w-full rounded-lg border border-[#0B1220]/20 bg-white px-2.5 text-xs"
                >
                  <option value={selectedEnc.primary_norad_id}>
                    {selectedEnc.primary_name} (#{selectedEnc.primary_norad_id})
                  </option>
                  <option value={selectedEnc.secondary_norad_id}>
                    {selectedEnc.secondary_name} (#{selectedEnc.secondary_norad_id})
                  </option>
                </Select>
              </div>
              <div>
                <label className="mb-1 block text-xs font-medium text-[#3B4558]">Direction (RTN)</label>
                <Select
                  value={manDirection}
                  onChange={(e) => setManDirection(e.target.value)}
                  className="h-9 min-h-9 w-full rounded-lg border border-[#0B1220]/20 bg-white px-2.5 text-xs"
                >
                  <option value="along_track">Along-track (Prograde)</option>
                  <option value="retrograde">Retrograde</option>
                  <option value="radial_out">Radial Out</option>
                  <option value="radial_in">Radial In</option>
                  <option value="normal">Cross-track Normal</option>
                  <option value="anti_normal">Cross-track Anti-normal</option>
                </Select>
              </div>
              <div>
                <label className="mb-1 block text-xs font-medium text-[#3B4558]">Lead Time (seconds)</label>
                <Input
                  type="number"
                  min={10}
                  max={604800}
                  step={10}
                  value={manLeadSec}
                  onChange={(e) => setManLeadSec(e.target.value)}
                  className="h-9 min-h-9 text-xs"
                />
              </div>
              <div>
                <label className="mb-1 block text-xs font-medium text-[#3B4558]">Delta-V (m/s)</label>
                <Input
                  type="number"
                  min={0.01}
                  max={50}
                  step="any"
                  value={manDvMag}
                  onChange={(e) => setManDvMag(e.target.value)}
                  className="h-9 min-h-9 text-xs"
                />
              </div>
              <label className="col-span-2 flex items-center gap-2 text-xs text-[#0B1220]">
                <input
                  type="checkbox"
                  checked={manSecondary}
                  onChange={(e) => setManSecondary(e.target.checked)}
                />
                Run bounded secondary conjunction screening over modified trajectory
              </label>

              {manError ? (
                <div className="col-span-2 rounded-lg border border-[#C81E4B]/30 bg-[#FFF1F4] p-2.5 text-xs text-[#A8163D]">
                  {manError}
                </div>
              ) : null}

              {manResult ? (
                <div className="col-span-2 rounded-xl border border-[#0B1220]/14 bg-[#F3F5F9] p-3 text-xs">
                  <div className="grid grid-cols-3 gap-2">
                    <div>
                      <span className="text-[#3B4558]">Original Miss</span>
                      <div className="font-mono font-semibold">{manResult.original_miss_distance_km.toFixed(3)} km</div>
                    </div>
                    <div>
                      <span className="text-[#3B4558]">Modified Miss</span>
                      <div className="font-mono font-semibold text-[#0B7A5C]">
                        {manResult.modified_miss_distance_km.toFixed(3)} km
                      </div>
                    </div>
                    <div>
                      <span className="text-[#3B4558]">TCA Shift</span>
                      <div className="font-mono font-semibold">{manResult.tca_shift_seconds.toFixed(2)} s</div>
                    </div>
                  </div>
                  <div className="mt-2 font-medium text-[#0B1220]">{manResult.recommendation_note}</div>
                  <div className="mt-1 text-[11px] text-[#3B4558]">
                    Secondary screening: {manResult.secondary_screening_performed ? `${manResult.secondary_conjunctions_count} nearby object(s) (${manResult.secondary_screening_status})` : manResult.secondary_screening_status}
                  </div>
                  <div className="mt-1 text-[11px] text-[#3B4558]">{manResult.scientific_disclaimer}</div>
                </div>
              ) : null}

              <div className="col-span-2 mt-1 flex justify-end gap-2">
                <Button
                  variant="ghost"
                  size="sm"
                  className="min-h-9 px-3 text-xs"
                  onClick={() => {
                    setManLeadSec('1800');
                    setManDirection('along_track');
                    setManDvMag('1.0');
                    setManResult(null);
                    setManError(null);
                  }}
                >
                  Reset
                </Button>
                <Button
                  variant="default"
                  size="sm"
                  className="min-h-9 px-3 text-xs"
                  onClick={() => closeModalDialog(maneuverDialogRef.current)}
                >
                  Close
                </Button>
                <Button
                  type="submit"
                  variant="primary"
                  size="sm"
                  className="min-h-9 px-4 text-xs"
                  disabled={busyAction !== null}
                >
                  {busyAction === 'maneuver' ? 'Computing…' : 'Recalculate'}
                </Button>
              </div>
            </form>
          </div>
        ) : null}
      </dialog>
    </div>
  );
}
