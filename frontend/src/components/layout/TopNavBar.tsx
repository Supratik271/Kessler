import { useEffect, useRef, useState } from 'react';
import { AnimatePresence, motion, useReducedMotion } from 'framer-motion';
import {
  Activity,
  BarChart3,
  Bell,
  Bot,
  Check,
  ChevronDown,
  ExternalLink,
  FileText,
  Film,
  Globe2,
  HelpCircle,
  Link2,
  Menu,
  MoreHorizontal,
  Orbit,
  Radio,
  Search,
  ShieldAlert,
  X,
} from 'lucide-react';
import { acknowledgeInternalSentinelAlert, fetchInternalSentinelAlerts } from '@/api/endpoints';
import { MOTION_EASE } from '@/components/ui/motion';
import { Badge, Button } from '@/components/ui/primitives';
import { DAYLIGHT } from '@/lib/airglow';
import { formatUtcTimestamp } from '@/lib/coordinates';
import { closeModalDialog, isDialogBackdropClick, openModalDialog } from '@/lib/dialog';
import { frontendEnv } from '@/lib/env';
import { cn } from '@/lib/utils';
import { type DashboardTab, useMissionControl } from '@/state/missionControlContext';
import type {
  AIStatusResponse,
  DataFreshness,
  DataSourceStatus,
  HealthResponse,
  InternalDashboardAlert,
  KnowledgeStatusResponse,
  ReadinessResponse,
  SatelliteSummaryResponse,
} from '@/types/api';

interface TopNavBarProps {
  health: HealthResponse | undefined;
  readiness?: ReadinessResponse | undefined;
  healthError: boolean;
  isFetchingHealth: boolean;
  offlineMode: boolean;
  dataSourceStatus: DataSourceStatus;
  freshness: DataFreshness;
  summary: SatelliteSummaryResponse | undefined;
  aiStatus?: AIStatusResponse | undefined;
  knowledgeStatus?: KnowledgeStatusResponse | undefined;
}

interface NavItemDef {
  id: DashboardTab;
  label: string;
  icon: typeof Globe2;
}

const PRIMARY_NAV_ITEMS: NavItemDef[] = [
  { id: 'earth-orbit', label: 'Orbital Picture', icon: Globe2 },
  { id: 'conjunctions', label: 'Conjunctions', icon: ShieldAlert },
  { id: 'maneuvers', label: 'Maneuvers', icon: Orbit },
  { id: 'flight-director', label: 'Flight Director', icon: Bot },
  { id: 'landing', label: 'Intro', icon: Film },
];

const MORE_NAV_ITEMS: NavItemDef[] = [
  { id: 'sentinel', label: 'Sentinel', icon: Radio },
  { id: 'simulation-lab', label: 'Simulation Lab', icon: Activity },
  { id: 'analytics', label: 'Analytics', icon: BarChart3 },
  { id: 'reports', label: 'Reports', icon: FileText },
];

export function TopNavBar({
  health,
  readiness,
  healthError,
  isFetchingHealth,
  offlineMode,
  dataSourceStatus,
  freshness,
  summary,
  aiStatus,
  knowledgeStatus,
}: TopNavBarProps) {
  const {
    activeTab,
    setActiveTab,
    simulationTimeMs,
    clockMode,
    latestScreening,
    setCommandPaletteOpen,
    getShareUrl,
    landingStillMode,
    setLandingStillMode,
  } = useMissionControl();

  const prefersReduced = useReducedMotion();
  const helpDialogRef = useRef<HTMLDialogElement | null>(null);
  const moreContainerRef = useRef<HTMLDivElement | null>(null);
  const alertsContainerRef = useRef<HTMLDivElement | null>(null);
  const [mobileMenuOpen, setMobileMenuOpen] = useState(false);
  const [moreOpen, setMoreOpen] = useState(false);
  const [alertsOpen, setAlertsOpen] = useState(false);
  const [copiedLink, setCopiedLink] = useState(false);
  const [internalAlerts, setInternalAlerts] = useState<InternalDashboardAlert[]>([]);
  const unackCount = internalAlerts.filter((a) => !a.acknowledged).length;

  useEffect(() => {
    let active = true;
    const loadAlerts = () => {
      void fetchInternalSentinelAlerts()
        .then((rows) => {
          if (active && Array.isArray(rows)) {
            setInternalAlerts(rows);
          }
        })
        .catch(() => {
          // Sentinel disabled or offline in isolated tests
        });
    };
    loadAlerts();
    const id = window.setInterval(loadAlerts, 20000);
    return () => {
      active = false;
      window.clearInterval(id);
    };
  }, []);

  useEffect(() => {
    const active = [...PRIMARY_NAV_ITEMS, ...MORE_NAV_ITEMS].find((n) => n.id === activeTab);
    document.title = active ? `${active.label} — Kessler` : 'Kessler — Orbital surveillance';
  }, [activeTab]);

  useEffect(() => {
    if (!moreOpen && !alertsOpen) return undefined;
    const onPointerDown = (e: MouseEvent) => {
      if (moreOpen && moreContainerRef.current && !moreContainerRef.current.contains(e.target as Node)) {
        setMoreOpen(false);
      }
      if (alertsOpen && alertsContainerRef.current && !alertsContainerRef.current.contains(e.target as Node)) {
        setAlertsOpen(false);
      }
    };
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === 'Escape') {
        setMoreOpen(false);
        setAlertsOpen(false);
      }
    };
    window.addEventListener('mousedown', onPointerDown);
    window.addEventListener('keydown', onKeyDown);
    return () => {
      window.removeEventListener('mousedown', onPointerDown);
      window.removeEventListener('keydown', onKeyDown);
    };
  }, [moreOpen]);

  const isBackendConnected = Boolean(health && health.status === 'operational' && !healthError);
  const detectedEvents = latestScreening?.summary.returned_events ?? 0;
  const moreActive = activeTab === 'analytics' || activeTab === 'reports';

  const handleSelectTab = (id: DashboardTab) => {
    setActiveTab(id);
    setMobileMenuOpen(false);
    setMoreOpen(false);
    window.scrollTo({ top: 0, behavior: prefersReduced ? 'auto' : 'smooth' });
  };

  const handleShareView = async () => {
    const url = getShareUrl();
    if (!url || typeof navigator === 'undefined' || !navigator.clipboard) return;
    try {
      await navigator.clipboard.writeText(url);
      setCopiedLink(true);
      window.setTimeout(() => setCopiedLink(false), 1800);
    } catch {
      // Clipboard permission declined cleanly
    }
  };

  const statusToneClass = isBackendConnected
    ? !offlineMode && dataSourceStatus === 'live'
      ? 'bg-[#0B7A5C]'
      : 'bg-[#946200]'
    : isFetchingHealth
      ? 'bg-[#946200]'
      : 'bg-[#C81E4B]';

  const statusLabel = isBackendConnected
    ? offlineMode
      ? 'Offline snapshot'
      : dataSourceStatus === 'live'
        ? 'Live feed'
        : dataSourceStatus === 'persisted'
          ? 'Cached catalog'
          : dataSourceStatus === 'stale'
            ? 'Stale cache'
            : dataSourceStatus === 'demonstration'
              ? 'Demo snapshot'
              : 'Connected (no feed)'
    : isFetchingHealth
      ? 'Syncing'
      : 'Offline';

  const openHelpDialog = () => {
    setMoreOpen(false);
    openModalDialog(helpDialogRef.current);
  };

  const closeHelpDialog = () => {
    closeModalDialog(helpDialogRef.current);
  };

  const apiDocsHref = `${frontendEnv.apiBaseUrl || 'http://127.0.0.1:8000'}/docs`;

  return (
    <>
    <header className="no-print sticky top-0 z-40 px-3 sm:px-5 pt-2.5 pb-1 pointer-events-none">
      <a
        href="#main-workspace"
        className="visually-hidden rounded-lg border border-[#0B1220] bg-[#FFFFFF] px-3 py-2 text-base font-medium text-[#0B1220] focus:fixed focus:top-2 focus:left-2 focus:z-50 pointer-events-auto"
      >
        Skip to main content
      </a>

      <div className="glass-nav pointer-events-auto mx-auto max-w-[1680px] rounded-2xl px-3 sm:px-4 py-1.5 flex items-center justify-between gap-3">
        {/* Left: Kessler Ink Brand Mark (opens Orbital Intro showcase) */}
        <button
          type="button"
          onClick={() => handleSelectTab('landing')}
          aria-label="Kessler orbital story and animation"
          className="min-h-14 flex items-center gap-3 px-1.5 shrink-0 cursor-pointer text-left group rounded-xl"
        >
          <div className="flex h-10 w-10 items-center justify-center rounded-xl border border-[#0B1220]/15 bg-[#0B1220] text-[#FFFFFF] group-hover:bg-[#1E293B] transition-colors">
            <svg viewBox="0 0 28 28" className="h-5 w-5" fill="none" aria-hidden="true">
              <circle cx="14" cy="14" r="5.2" stroke="currentColor" strokeWidth="1.6" />
              <ellipse
                cx="14"
                cy="14"
                rx="11.2"
                ry="4"
                transform="rotate(-24 14 14)"
                stroke="#FFFFFF"
                strokeWidth="1.4"
              />
              <circle cx="23" cy="10" r="2" fill={DAYLIGHT.gold} />
            </svg>
          </div>
          <div className="leading-tight">
            <span className="block font-display text-lg font-semibold tracking-tight text-[#0B1220]">
              Kessler
            </span>
            <span className="hidden xl:block text-sm text-[#3B4558]">
              Orbital surveillance
            </span>
          </div>
        </button>

        {/* Center: Primary navigation items (h >= 48px, shared active frosted glass pill) */}
        <nav
          aria-label="Primary"
          className="hidden lg:flex items-center gap-0.5 xl:gap-1.5 rounded-2xl bg-[#FFFFFF]/80 p-1 border border-[#0B1220]/12"
        >
          {PRIMARY_NAV_ITEMS.map((item) => {
            const active = activeTab === item.id;
            const Icon = item.icon;
            return (
              <button
                key={item.id}
                type="button"
                aria-current={active ? 'page' : undefined}
                onClick={() => handleSelectTab(item.id)}
                className={cn(
                  'glass-control-item relative min-h-14 h-14 inline-flex items-center gap-1.5 xl:gap-2 rounded-[14px] px-2.5 xl:px-4 text-sm xl:text-base whitespace-nowrap cursor-pointer',
                  active ? 'text-[#0B1220] font-semibold' : 'text-[#3B4558] hover:text-[#0B1220]',
                )}
              >
                {prefersReduced ? (
                  <AnimatePresence initial={false}>
                    {active ? (
                      <motion.span
                        key={item.id}
                        initial={{ opacity: 0 }}
                        animate={{ opacity: 1 }}
                        exit={{ opacity: 0 }}
                        transition={{ duration: 0.12 }}
                        className="glass-active-pill pointer-events-none absolute inset-0"
                      />
                    ) : null}
                  </AnimatePresence>
                ) : active ? (
                  <motion.span
                    layoutId="kessler-nav-indicator"
                    transition={{ duration: 0.4, ease: [0.2, 0, 0, 1] }}
                    className="glass-active-pill pointer-events-none absolute inset-0"
                  />
                ) : null}
                <Icon
                  className={cn('relative z-10 h-4 w-4', active ? 'text-[#0B1220]' : 'text-[#3B4558]')}
                  aria-hidden="true"
                />
                <span className="relative z-10">{item.label}</span>
                {item.id === 'conjunctions' && detectedEvents > 0 ? (
                  <span
                    className={cn(
                      'relative z-10 rounded-full px-2 py-0.5 text-sm font-semibold tabular-nums',
                      active
                        ? 'border border-[#946200]/25 bg-[#FEF7E6] text-[#7A5000]'
                        : 'bg-[#FEF7E6] text-[#7A5000]',
                    )}
                  >
                    {detectedEvents}
                  </span>
                ) : null}
              </button>
            );
          })}

          <div ref={moreContainerRef} className="relative">
            <button
              type="button"
              aria-expanded={moreOpen}
              aria-haspopup="dialog"
              data-active={moreActive ? 'true' : undefined}
              onClick={() => setMoreOpen((v) => !v)}
              className={cn(
                'glass-control-item relative min-h-14 h-14 inline-flex items-center gap-1.5 xl:gap-2 rounded-[14px] px-2.5 xl:px-4 text-sm xl:text-base whitespace-nowrap cursor-pointer',
                moreActive
                  ? 'glass-active-pill text-[#0B1220] font-semibold'
                  : moreOpen
                    ? 'bg-[#0B1220]/10 text-[#0B1220] font-medium'
                    : 'text-[#3B4558] hover:text-[#0B1220]',
              )}
            >
              <MoreHorizontal className="h-4 w-4" aria-hidden="true" />
              <span>More</span>
              <span className={cn('h-2 w-2 rounded-full', statusToneClass)} aria-hidden="true" />
              <ChevronDown
                className={cn('h-4 w-4 transition-transform duration-150', moreOpen && 'rotate-180')}
                aria-hidden="true"
              />
            </button>

            <AnimatePresence>
              {moreOpen ? (
                <motion.div
                  role="dialog"
                  aria-label="More pages and system status"
                  initial={prefersReduced ? false : { opacity: 0, y: -4, scale: 0.985 }}
                  animate={{ opacity: 1, y: 0, scale: 1 }}
                  exit={prefersReduced ? undefined : { opacity: 0, y: -4, scale: 0.985 }}
                  transition={{ duration: 0.18, ease: MOTION_EASE }}
                  className="glass-popover absolute right-0 mt-2.5 w-80 rounded-2xl p-3 z-50 space-y-3 text-base"
                >
                  <div className="space-y-1">
                    {MORE_NAV_ITEMS.map((item) => {
                      const active = activeTab === item.id;
                      const Icon = item.icon;
                      return (
                        <button
                          key={item.id}
                          type="button"
                          aria-current={active ? 'page' : undefined}
                          onClick={() => handleSelectTab(item.id)}
                          className={cn(
                            'glass-control-item min-h-12 flex w-full items-center gap-3 rounded-[14px] px-3.5 py-2.5 text-left text-base cursor-pointer',
                            active
                              ? 'glass-active-pill text-[#0B1220] font-semibold'
                              : 'text-[#0B1220] hover:bg-[#FFFFFF]',
                          )}
                        >
                          <Icon className="h-4 w-4" aria-hidden="true" />
                          <span>{item.label}</span>
                        </button>
                      );
                    })}
                    <button
                      type="button"
                      aria-pressed={landingStillMode}
                      onClick={() => setLandingStillMode(!landingStillMode)}
                      className={cn(
                        'glass-control-item min-h-12 flex w-full items-center justify-between gap-3 rounded-[14px] px-3.5 py-2.5 text-left text-base cursor-pointer',
                        landingStillMode
                          ? 'glass-active-pill text-[#0B1220] font-semibold'
                          : 'text-[#0B1220] hover:bg-[#FFFFFF]',
                      )}
                    >
                      <span className="inline-flex items-center gap-3">
                        <Orbit className="h-4 w-4" aria-hidden="true" />
                        <span>Landing: still version</span>
                      </span>
                      <span className="text-xs font-medium text-[#3B4558]">
                        {landingStillMode ? 'On' : 'Off'}
                      </span>
                    </button>
                  </div>

                  {/* Live telemetry status inside More menu */}
                  <div className="border-t border-[#0B1220]/12 pt-3 px-2 space-y-2 text-sm">
                    <div className="flex items-center justify-between">
                      <span className="inline-flex items-center gap-2 font-semibold text-[#0B1220]">
                        <Activity className="h-4 w-4 text-[#0B1220]" aria-hidden="true" />
                        <span>{statusLabel}</span>
                      </span>
                      <Badge tone={readiness?.status === 'ready' || isBackendConnected ? 'mint' : 'amber'}>
                        {readiness?.status ?? (isBackendConnected ? 'operational' : 'offline')}
                      </Badge>
                    </div>
                    <dl className="space-y-1.5 tabular-nums text-sm">
                      <div className="flex justify-between gap-2">
                        <dt className="text-[#3B4558]">Tracked objects</dt>
                        <dd className="font-semibold text-[#0B1220]">
                          {summary?.total_tracked ?? readiness?.total_tracked ?? '—'}
                        </dd>
                      </div>
                      <div className="flex justify-between gap-2">
                        <dt className="text-[#3B4558]">Feed</dt>
                        <dd className="text-[#0B1220]">
                          {dataSourceStatus} ({freshness})
                        </dd>
                      </div>
                      <div className="flex justify-between gap-2">
                        <dt className="text-[#3B4558]">Clock UTC</dt>
                        <dd className="text-[#0B1220] capitalize">
                          {clockMode} {formatUtcTimestamp(simulationTimeMs).slice(11, 20)}
                        </dd>
                      </div>
                      <div className="flex justify-between gap-2">
                        <dt className="text-[#3B4558]">Handbooks</dt>
                        <dd className="text-[#0B1220]">
                          {knowledgeStatus?.eligible_chunks_count ?? '—'} excerpts
                        </dd>
                      </div>
                      <div className="flex justify-between gap-2">
                        <dt className="text-[#3B4558]">AI assistant</dt>
                        <dd className="text-[#0B1220]">
                          {aiStatus?.llm.enabled
                            ? aiStatus.llm.model_id ?? aiStatus.llm.model ?? 'configured'
                            : 'Physics only'}
                        </dd>
                      </div>
                    </dl>
                  </div>

                  <div className="border-t border-[#0B1220]/12 pt-2 space-y-1">
                    <button
                      type="button"
                      onClick={() => void handleShareView()}
                      className="min-h-12 flex w-full items-center gap-3 rounded-xl px-3.5 py-2.5 text-left text-base text-[#0B1220] hover:bg-[#FFFFFF] cursor-pointer transition-colors"
                    >
                      {copiedLink ? <Check className="h-4 w-4 text-[#0B7A5C]" aria-hidden="true" /> : <Link2 className="h-4 w-4 text-[#0B1220]" aria-hidden="true" />}
                      <span>{copiedLink ? 'Link copied' : 'Share view link'}</span>
                    </button>
                    <button
                      type="button"
                      onClick={openHelpDialog}
                      className="min-h-12 flex w-full items-center gap-3 rounded-xl px-3.5 py-2.5 text-left text-base text-[#0B1220] hover:bg-[#FFFFFF] cursor-pointer transition-colors"
                    >
                      <HelpCircle className="h-4 w-4 text-[#0B1220]" aria-hidden="true" />
                      <span>Keyboard shortcuts</span>
                    </button>
                    <div className="border-t border-[#0B1220]/10 pt-1.5 mt-1 grid grid-cols-2 gap-1.5">
                      <a
                        href="https://celestrak.org/"
                        target="_blank"
                        rel="noreferrer"
                        className="min-h-12 inline-flex items-center justify-between gap-2 rounded-xl px-3 py-2 text-sm font-medium text-[#0B1220] hover:bg-[#FFFFFF] transition-colors"
                      >
                        <span>Sources</span>
                        <ExternalLink className="h-3.5 w-3.5 text-[#3B4558]" aria-hidden="true" />
                      </a>
                      <a
                        href={apiDocsHref}
                        target="_blank"
                        rel="noreferrer"
                        className="min-h-12 inline-flex items-center justify-between gap-2 rounded-xl px-3 py-2 text-sm font-medium text-[#0B1220] hover:bg-[#FFFFFF] transition-colors"
                      >
                        <span>API docs</span>
                        <ExternalLink className="h-3.5 w-3.5 text-[#3B4558]" aria-hidden="true" />
                      </a>
                    </div>
                    <p className="px-3 pt-1 text-xs text-[#3B4558]">
                      Credits: NASA&apos;s Scientific Visualization Studio (intro video).
                    </p>
                  </div>
                </motion.div>
              ) : null}
            </AnimatePresence>
          </div>
        </nav>

        {/* Right: Internal Alert Bell + Single Search Control (Ctrl+K) + Mobile Drawer Trigger */}
        <div className="flex items-center gap-2 shrink-0">
          <div ref={alertsContainerRef} className="relative">
            <Button
              size="md"
              variant="default"
              aria-label="Sentinel alerts"
              aria-expanded={alertsOpen}
              onClick={() => setAlertsOpen((v) => !v)}
              className="relative px-3"
            >
              <Bell className="h-4 w-4 text-[#0B1220]" aria-hidden="true" />
              {unackCount > 0 ? (
                <span className="inline-flex h-5 min-w-5 items-center justify-center rounded-full bg-[#C81E4B] px-1.5 font-mono text-[11px] font-semibold text-white">
                  {unackCount}
                </span>
              ) : null}
            </Button>
            {alertsOpen ? (
              <div
                role="dialog"
                aria-label="Sentinel internal alerts"
                className="absolute right-0 mt-2 w-80 sm:w-96 rounded-2xl border border-[#0B1220]/16 bg-[#FFFFFF] p-3 shadow-xl z-50"
              >
                <div className="flex items-center justify-between border-b border-[#0B1220]/10 pb-2">
                  <span className="text-xs font-semibold text-[#0B1220]">
                    Sentinel Alerts ({unackCount} unread)
                  </span>
                  <button
                    type="button"
                    onClick={() => {
                      setAlertsOpen(false);
                      handleSelectTab('sentinel');
                    }}
                    className="text-xs font-medium text-[#0B7A5C] hover:underline cursor-pointer"
                  >
                    Open Sentinel
                  </button>
                </div>
                <div className="mt-2 max-h-72 space-y-2 overflow-y-auto">
                  {internalAlerts.length === 0 ? (
                    <p className="py-4 text-center text-xs text-[#3B4558]">
                      No HIGH or CRITICAL alerts recorded.
                    </p>
                  ) : (
                    internalAlerts.slice(0, 10).map((al) => (
                      <div
                        key={al.alert_id}
                        className={cn(
                          'rounded-xl border p-2.5 text-xs',
                          al.acknowledged
                            ? 'border-[#0B1220]/10 bg-[#F3F5F9]/60'
                            : 'border-[#C81E4B]/30 bg-[#FFF1F4]/60',
                        )}
                      >
                        <div className="flex items-center justify-between gap-1.5">
                          <span className="font-semibold text-[#0B1220] truncate">
                            {al.primary_name} (NORAD {al.primary_norad_id}) vs {al.secondary_name} (NORAD {al.secondary_norad_id})
                          </span>
                          <Badge tone={al.risk_level === 'CRITICAL' ? 'rose' : 'coral'}>
                            {al.risk_level}
                          </Badge>
                        </div>
                        <div className="mt-1 flex flex-wrap items-center gap-1.5 font-mono text-[11px] text-[#3B4558]">
                          <span>{al.miss_distance_km.toFixed(3)} km</span>
                          <span>•</span>
                          <span>{formatUtcTimestamp(al.tca_utc)}</span>
                          <span>Data freshness {al.freshness}</span>
                          {al.is_archived_demo ? <Badge tone="amber">SIMULATED</Badge> : <Badge tone="neutral">LIVE</Badge>}
                        </div>
                        <div className="mt-2 flex items-center justify-between gap-2">
                          <button
                            type="button"
                            onClick={() => {
                              setAlertsOpen(false);
                              handleSelectTab('sentinel');
                            }}
                            className="text-[11px] font-medium text-[#0B7A5C] hover:underline cursor-pointer"
                          >
                            Inspect &amp; Maneuver
                          </button>
                          {!al.acknowledged ? (
                            <button
                              type="button"
                              onClick={() => {
                                void acknowledgeInternalSentinelAlert(al.alert_id).then((updated) =>
                                  setInternalAlerts((prev) =>
                                    prev.map((row) => (row.alert_id === updated.alert_id ? updated : row)),
                                  ),
                                );
                              }}
                              className="rounded-md border border-[#0B1220]/20 bg-white px-2 py-0.5 text-[11px] font-medium text-[#0B1220] hover:bg-[#F3F5F9] cursor-pointer"
                            >
                              Acknowledge
                            </button>
                          ) : (
                            <span className="text-[11px] text-[#3B4558]">Acknowledged</span>
                          )}
                        </div>
                      </div>
                    ))
                  )}
                </div>
              </div>
            ) : null}
          </div>

          <Button
            size="md"
            variant="default"
            onClick={() => setCommandPaletteOpen(true)}
            aria-label="Search objects and pages (Ctrl+K)"
            className="gap-2 px-3 xl:px-4"
          >
            <Search className="h-4 w-4 text-[#0B1220]" aria-hidden="true" />
            <span className="hidden sm:inline lg:hidden xl:inline">Search</span>
            <kbd className="hidden xl:inline rounded border border-[#0B1220]/20 bg-[#F3F5F9] px-1.5 py-0.5 text-sm text-[#3B4558] tabular-nums">
              Ctrl K
            </kbd>
          </Button>

          <Button
            size="md"
            variant="default"
            className="lg:hidden gap-2 px-3.5"
            aria-label={mobileMenuOpen ? 'Close navigation menu' : 'Open navigation menu'}
            aria-expanded={mobileMenuOpen}
            onClick={() => setMobileMenuOpen((v) => !v)}
          >
            {mobileMenuOpen ? <X className="h-4 w-4" aria-hidden="true" /> : <Menu className="h-4 w-4" aria-hidden="true" />}
            <span>{mobileMenuOpen ? 'Close' : 'Menu'}</span>
          </Button>
        </div>
      </div>

      {/* Tablet / Phone Navigation Drawer */}
      <AnimatePresence>
        {mobileMenuOpen ? (
          <motion.nav
            aria-label="Mobile"
            initial={prefersReduced ? false : { opacity: 0, y: -8 }}
            animate={{ opacity: 1, y: 0 }}
            exit={prefersReduced ? undefined : { opacity: 0, y: -6 }}
            transition={{ duration: 0.18, ease: MOTION_EASE }}
            className="lg:hidden glass-popover pointer-events-auto mx-auto mt-2 max-w-[1680px] rounded-2xl p-3 space-y-1.5"
          >
            {[...PRIMARY_NAV_ITEMS, ...MORE_NAV_ITEMS].map((item) => {
              const active = activeTab === item.id;
              return (
                <button
                  key={item.id}
                  type="button"
                  aria-current={active ? 'page' : undefined}
                  onClick={() => handleSelectTab(item.id)}
                  className={cn(
                    'glass-control-item min-h-14 flex w-full items-center justify-between rounded-[14px] px-4 py-3 text-left text-base cursor-pointer',
                    active ? 'glass-active-pill text-[#0B1220] font-semibold' : 'text-[#0B1220] hover:bg-[#FFFFFF]',
                  )}
                >
                  <span>{item.label}</span>
                  {item.id === 'conjunctions' && detectedEvents > 0 ? (
                    <span
                      className={cn(
                        'rounded-full px-2 py-0.5 text-sm font-semibold tabular-nums',
                        active
                          ? 'border border-[#946200]/25 bg-[#FEF7E6] text-[#7A5000]'
                          : 'bg-[#FEF7E6] text-[#7A5000]',
                      )}
                    >
                      {detectedEvents}
                    </span>
                  ) : null}
                </button>
              );
            })}
            <button
              type="button"
              aria-pressed={landingStillMode}
              onClick={() => setLandingStillMode(!landingStillMode)}
              className={cn(
                'glass-control-item min-h-12 flex w-full items-center justify-between gap-2.5 rounded-[14px] px-4 py-3 text-left text-base cursor-pointer',
                landingStillMode
                  ? 'glass-active-pill text-[#0B1220] font-semibold'
                  : 'text-[#0B1220] hover:bg-[#FFFFFF]',
              )}
            >
              <span className="inline-flex items-center gap-2.5">
                <Orbit className="h-4 w-4" aria-hidden="true" />
                <span>Landing: still version</span>
              </span>
              <span className="text-xs font-medium text-[#3B4558]">
                {landingStillMode ? 'On' : 'Off'}
              </span>
            </button>

            <div className="rounded-xl border border-[#0B1220]/12 bg-[#FFFFFF]/80 px-4 py-3 text-sm space-y-1 tabular-nums">
              <div className="flex items-center justify-between font-semibold text-[#0B1220]">
                <span className="inline-flex items-center gap-2">
                  <span className={cn('h-2 w-2 rounded-full', statusToneClass)} aria-hidden="true" />
                  <span>{statusLabel}</span>
                </span>
                <span>{summary?.total_tracked ?? '—'} tracked</span>
              </div>
              <div className="text-[#3B4558]">
                UTC {formatUtcTimestamp(simulationTimeMs).slice(11, 20)} ({clockMode})
              </div>
            </div>

            <div className="flex flex-wrap gap-2 pt-1">
              <Button size="sm" variant="default" className="flex-1" onClick={() => void handleShareView()}>
                {copiedLink ? 'Copied link' : 'Share view link'}
              </Button>
              <Button size="sm" variant="default" className="flex-1" onClick={openHelpDialog}>
                Keyboard shortcuts
              </Button>
            </div>
            <div className="grid grid-cols-2 gap-2">
              <a
                href="https://celestrak.org/"
                target="_blank"
                rel="noreferrer"
                className="min-h-12 inline-flex items-center justify-between gap-2 rounded-xl border border-[#0B1220]/16 bg-[#FFFFFF] px-3.5 py-2 text-sm font-medium text-[#0B1220] hover:border-[#0B1220]"
              >
                <span>Sources</span>
                <ExternalLink className="h-4 w-4 text-[#3B4558]" aria-hidden="true" />
              </a>
              <a
                href={apiDocsHref}
                target="_blank"
                rel="noreferrer"
                className="min-h-12 inline-flex items-center justify-between gap-2 rounded-xl border border-[#0B1220]/16 bg-[#FFFFFF] px-3.5 py-2 text-sm font-medium text-[#0B1220] hover:border-[#0B1220]"
              >
                <span>API docs</span>
                <ExternalLink className="h-4 w-4 text-[#3B4558]" aria-hidden="true" />
              </a>
            </div>
            <p className="px-1 pt-0.5 text-xs text-[#3B4558]">
              Credits: NASA&apos;s Scientific Visualization Studio (intro video).
            </p>
          </motion.nav>
        ) : null}
      </AnimatePresence>
    </header>

    <dialog
      ref={helpDialogRef}
      closedby="any"
      onClick={(e) => {
        if (isDialogBackdropClick(helpDialogRef.current, e)) closeHelpDialog();
      }}
      aria-labelledby="shortcuts-dialog-title"
      className="glass-popover pointer-events-auto m-auto max-w-md rounded-2xl p-6 text-[#0B1220] backdrop:bg-[#0B1220]/30"
    >
      <div className="space-y-4">
        <div className="flex items-center justify-between gap-2 border-b border-[#0B1220]/12 pb-3">
          <h1 id="shortcuts-dialog-title" className="font-display text-lg font-semibold text-[#0B1220]">
            Keyboard shortcuts
          </h1>
          <form
            method="dialog"
            onSubmit={(e) => {
              e.preventDefault();
              closeHelpDialog();
            }}
          >
            <Button
              type="submit"
              size="sm"
              variant="ghost"
              onClick={closeHelpDialog}
            >
              Close
            </Button>
          </form>
        </div>
        <dl className="grid grid-cols-[auto_1fr] gap-x-5 gap-y-3 text-sm items-center">
          <dt className="rounded border border-[#0B1220]/20 bg-[#FFFFFF] px-2.5 py-1 text-sm font-medium text-[#0B1220] text-center tabular-nums">
            0 – 6
          </dt>
          <dd className="text-[#3B4558]">Switch between Introduction (0) and pages (1–6)</dd>
          <dt className="rounded border border-[#0B1220]/20 bg-[#FFFFFF] px-2.5 py-1 text-sm font-medium text-[#0B1220] text-center">
            Ctrl K
          </dt>
          <dd className="text-[#3B4558]">Find object, switch page, or toggle layers</dd>
          <dt className="rounded border border-[#0B1220]/20 bg-[#FFFFFF] px-2.5 py-1 text-sm font-medium text-[#0B1220] text-center">
            /
          </dt>
          <dd className="text-[#3B4558]">Open object browser and focus search</dd>
          <dt className="rounded border border-[#0B1220]/20 bg-[#FFFFFF] px-2.5 py-1 text-sm font-medium text-[#0B1220] text-center">
            Space
          </dt>
          <dd className="text-[#3B4558]">Play or pause trajectory playback</dd>
          <dt className="rounded border border-[#0B1220]/20 bg-[#FFFFFF] px-2.5 py-1 text-sm font-medium text-[#0B1220] text-center">
            F / R
          </dt>
          <dd className="text-[#3B4558]">Focus selected object / Reset camera orientation</dd>
          <dt className="rounded border border-[#0B1220]/20 bg-[#FFFFFF] px-2.5 py-1 text-sm font-medium text-[#0B1220] text-center">
            Esc
          </dt>
          <dd className="text-[#3B4558]">Clear selected object or close menus</dd>
        </dl>
      </div>
    </dialog>
    </>
  );
}
