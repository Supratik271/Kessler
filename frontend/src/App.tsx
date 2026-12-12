import { useEffect, useMemo, useRef, useState } from 'react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { AnimatePresence, MotionConfig, motion } from 'framer-motion';
import { setDemoAccessCode, subscribeDemoAuthRequired } from '@/api/client';
import {
  useAiStatusQuery,
  useCollisionSummaryQuery,
  useHealthQuery,
  useKnowledgeStatusQuery,
  useOrbitPositionsQuery,
  useOrbitTrajectoryQuery,
  useReadinessQuery,
  useSatelliteSummaryQuery,
  useSatellitesQuery,
  useSingleOrbitPositionQuery,
} from '@/api/queries';
import { AnalyticsView } from '@/components/dashboard/AnalyticsView';
import { ConjunctionsView } from '@/components/dashboard/ConjunctionsView';
import { FlightDirectorView } from '@/components/dashboard/FlightDirectorView';
import { ManeuversView } from '@/components/dashboard/ManeuversView';
import { OverviewShowcase } from '@/components/dashboard/OverviewShowcase';
import { ReportsView } from '@/components/dashboard/ReportsView';
import { SentinelView } from '@/components/dashboard/SentinelView';
import { SimulationLabView } from '@/components/dashboard/SimulationLabView';
import { CesiumGlobe } from '@/components/globe/CesiumGlobe';
import { GlobeErrorBoundary } from '@/components/globe/GlobeErrorBoundary';
import { LandingView } from '@/components/landing/LandingView';
import { CommandPalette } from '@/components/layout/CommandPalette';
import { Footer } from '@/components/layout/Footer';
import { TopNavBar } from '@/components/layout/TopNavBar';
import { useLowFpsGuard } from '@/components/ui/motion';
import { frontendEnv } from '@/lib/env';
import { isValidTimestampMs } from '@/lib/coordinates';
import { MissionControlProvider, useMissionControl } from '@/state/missionControlContext';
import type { OrbitalPosition, SatelliteRecord } from '@/types/api';

const getErrorMessage = (err: unknown): string | null => {
  if (!err) return null;
  if (err instanceof Error) return err.message;
  if (typeof err === 'string') return err;
  return 'Request failed';
};

const queryClient = new QueryClient({
  defaultOptions: {
    queries: {
      refetchOnWindowFocus: false,
      staleTime: 15000,
    },
  },
});

function DashboardShell() {
  useLowFpsGuard();
  const {
    activeTab,
    setActiveTab,
    selectedNoradId,
    secondaryNoradId,
    clearSelection,
    clockMode,
    isPlaying,
    setIsPlaying,
    playbackWindow,
    trajectoryDurationHours,
    syncBackendReferenceTime,
    setPlaybackWindow,
    backendReferenceTimeMs,
    realtimeAnchorMs,
    triggerCameraReset,
    triggerFlyTo,
    setLeftPanelOpen,
  } = useMissionControl();

  const searchInputRef = useRef<HTMLInputElement | null>(null);
  const [demoAuthRequired, setDemoAuthRequired] = useState(false);
  const [demoCodeInput, setDemoCodeInput] = useState('');

  useEffect(() => {
    return subscribeDemoAuthRequired(() => {
      setDemoAuthRequired(true);
    });
  }, []);

  const healthQ = useHealthQuery();
  const readinessQ = useReadinessQuery();
  const summaryQ = useSatelliteSummaryQuery();
  const satellitesQ = useSatellitesQuery();
  const aiStatusQ = useAiStatusQuery();
  const knowledgeStatusQ = useKnowledgeStatusQuery();
  const collisionSummaryQ = useCollisionSummaryQuery();

  const offlineMode = Boolean(summaryQ.data?.offline_mode);
  const serverFixedDemo =
    offlineMode || backendReferenceTimeMs !== null;
  const positionsAtParam =
    clockMode === 'realtime'
      ? realtimeAnchorMs !== null && serverFixedDemo
        ? new Date(realtimeAnchorMs).toISOString()
        : null
      : backendReferenceTimeMs !== null
        ? new Date(backendReferenceTimeMs).toISOString()
        : null;

  const positionsQ = useOrbitPositionsQuery({
    limit: frontendEnv.defaultPositionsLimit,
    at: positionsAtParam,
    realtimePoll: clockMode === 'realtime',
  });

  const singlePosQ = useSingleOrbitPositionQuery(
    selectedNoradId,
    positionsAtParam,
    clockMode === 'realtime',
  );
  const trajectoryQ = useOrbitTrajectoryQuery({
    noradId: selectedNoradId,
    startTime: positionsAtParam,
    durationHours: trajectoryDurationHours,
    stepSeconds: frontendEnv.defaultTrajectoryStepSeconds,
    enabled: selectedNoradId !== null,
  });

  const secondaryTrajectoryQ = useOrbitTrajectoryQuery({
    noradId: secondaryNoradId,
    startTime: positionsAtParam,
    durationHours: trajectoryDurationHours,
    stepSeconds: frontendEnv.defaultTrajectoryStepSeconds,
    enabled: secondaryNoradId !== null && activeTab === 'earth-orbit',
  });

  useEffect(() => {
    if (positionsQ.data) {
      syncBackendReferenceTime(
        positionsQ.data.calculation_timestamp_utc,
        positionsQ.data.reference_time_mode,
        positionsQ.data.offline_mode,
      );
    }
  }, [positionsQ.data, syncBackendReferenceTime]);

  useEffect(() => {
    const traj = trajectoryQ.data;
    if (!traj || traj.norad_cat_id !== selectedNoradId || traj.trajectory.length < 2) {
      setPlaybackWindow(null);
      return;
    }
    const startMs = isValidTimestampMs(traj.start_time_utc);
    const endMs = isValidTimestampMs(traj.end_time_utc);
    if (startMs !== null && endMs !== null && endMs > startMs) {
      setPlaybackWindow({ startMs, endMs, noradId: traj.norad_cat_id });
    } else {
      setPlaybackWindow(null);
    }
  }, [trajectoryQ.data, selectedNoradId, setPlaybackWindow]);

  useEffect(() => {
    const onKeyDown = (e: KeyboardEvent) => {
      const target = e.target as HTMLElement | null;
      const isEditable =
        target &&
        (target.tagName === 'INPUT' ||
          target.tagName === 'TEXTAREA' ||
          target.tagName === 'SELECT' ||
          target.isContentEditable);

      if (e.key === '/' && !isEditable && activeTab === 'earth-orbit') {
        e.preventDefault();
        setLeftPanelOpen(true);
        document.getElementById('live-workbench')?.scrollIntoView({ behavior: 'smooth' });
        window.requestAnimationFrame(() => searchInputRef.current?.focus());
        return;
      }
      if (isEditable || e.metaKey || e.ctrlKey || e.altKey) return;

      const hotkeyMap = {
        '0': 'landing',
        '1': 'earth-orbit',
        '2': 'conjunctions',
        '3': 'maneuvers',
        '4': 'flight-director',
        '5': 'reports',
        '6': 'analytics',
      } as const;
      if (e.key in hotkeyMap) {
        e.preventDefault();
        setActiveTab(hotkeyMap[e.key as keyof typeof hotkeyMap]);
        window.scrollTo({ top: 0, behavior: 'smooth' });
        return;
      }

      if (e.key === ' ' && activeTab === 'earth-orbit' && clockMode === 'playback' && playbackWindow) {
        e.preventDefault();
        setIsPlaying(!isPlaying);
      } else if ((e.key === 'r' || e.key === 'R') && activeTab === 'earth-orbit') {
        triggerCameraReset();
      } else if ((e.key === 'f' || e.key === 'F') && activeTab === 'earth-orbit' && selectedNoradId !== null) {
        triggerFlyTo();
      } else if (
        e.key === 'Escape' &&
        activeTab === 'earth-orbit' &&
        (selectedNoradId !== null || secondaryNoradId !== null)
      ) {
        clearSelection();
      }
    };

    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, [
    activeTab,
    setActiveTab,
    clockMode,
    isPlaying,
    playbackWindow,
    selectedNoradId,
    secondaryNoradId,
    clearSelection,
    setIsPlaying,
    setLeftPanelOpen,
    triggerCameraReset,
    triggerFlyTo,
  ]);

  const satellites = satellitesQ.data?.satellites ?? [];
  const positions = positionsQ.data?.positions ?? [];

  const satellitesByNorad = useMemo(() => {
    const map = new Map<number, SatelliteRecord>();
    for (const s of satellites) map.set(s.norad_cat_id, s);
    return map;
  }, [satellites]);

  const positionsByNorad = useMemo(() => {
    const map = new Map<number, OrbitalPosition>();
    for (const p of positions) map.set(p.norad_cat_id, p);
    return map;
  }, [positions]);

  const combinedWarnings = useMemo(() => {
    const set = new Set<string>();
    for (const w of summaryQ.data?.warnings ?? []) set.add(w);
    for (const w of satellitesQ.data?.warnings ?? []) set.add(w);
    for (const w of positionsQ.data?.warnings ?? []) set.add(w);
    return Array.from(set);
  }, [summaryQ.data?.warnings, satellitesQ.data?.warnings, positionsQ.data?.warnings]);

  const selectedRecord = selectedNoradId !== null ? satellitesByNorad.get(selectedNoradId) : undefined;
  const selectedBatchPos = selectedNoradId !== null ? positionsByNorad.get(selectedNoradId) : undefined;

  const dataSourceStatus =
    positionsQ.data?.data_source_status ?? summaryQ.data?.data_source_status ?? 'unavailable';
  const freshness = positionsQ.data?.cache_status ?? satellitesQ.data?.cache_status ?? 'unknown';

  const isLanding = activeTab === 'landing';
  const showSharedEarth = isLanding || activeTab === 'earth-orbit';

  return (
    <div
      className={
        activeTab === 'earth-orbit'
          ? 'airglow-canvas flex min-h-dvh lg:h-dvh lg:overflow-hidden flex-col text-[#0B1220]'
          : 'airglow-canvas flex min-h-screen flex-col text-[#0B1220]'
      }
    >
      <TopNavBar
        health={healthQ.data}
        readiness={readinessQ.data}
        healthError={healthQ.isError}
        isFetchingHealth={healthQ.isFetching}
        offlineMode={offlineMode}
        dataSourceStatus={dataSourceStatus}
        freshness={freshness}
        summary={summaryQ.data}
        aiStatus={aiStatusQ.data}
        knowledgeStatus={knowledgeStatusQ.data}
      />

      <CommandPalette satellites={satellites} />

      <div className="flex flex-1 min-h-0 flex-col min-w-0">
        <main className="flex flex-1 min-h-0 flex-col min-w-0">
          {/* Persistent single CesiumJS Earth shared seamlessly between Landing narrative and Orbital Picture */}
          {showSharedEarth ? (
            <div
              className={
                isLanding
                  ? 'fixed inset-x-0 bottom-0 top-[94px] z-0 pointer-events-none hidden md:flex md:flex-col'
                  : 'relative flex-1 min-h-0 flex flex-col lg:mx-5 lg:mb-4 lg:rounded-2xl lg:overflow-hidden lg:bg-[#000000] lg:isolate z-0'
              }
            >
              <GlobeErrorBoundary>
                <CesiumGlobe
                  viewVariant={isLanding ? 'landing' : 'observatory'}
                  positions={positions}
                  trajectory={trajectoryQ.data}
                  secondaryTrajectory={secondaryTrajectoryQ.data}
                  className={
                    isLanding
                      ? 'h-full w-full'
                      : 'mx-3 mt-1 rounded-2xl overflow-hidden bg-[#000000] flex-none h-[44dvh] min-h-[240px] lg:flex-1 lg:min-h-0 lg:m-0 lg:h-full'
                  }
                />
              </GlobeErrorBoundary>

              {activeTab === 'earth-orbit' ? (
                <motion.div
                  key="earth-orbit-panels"
                  initial={{ opacity: 0 }}
                  animate={{ opacity: 1 }}
                  transition={{ duration: 0.28 }}
                  className="relative z-10 flex flex-1 flex-col lg:absolute lg:inset-0 lg:pointer-events-none"
                >
                  <OverviewShowcase
                    renderGlobe={false}
                    summary={summaryQ.data}
                    satellites={satellites}
                    positions={positions}
                    positionsByNorad={positionsByNorad}
                    selectedLimitCount={positionsQ.data?.selected_count ?? 0}
                    totalAvailableForPropagation={positionsQ.data?.total_available ?? summaryQ.data?.total_tracked ?? 0}
                    successfulPropagationCount={positionsQ.data?.successful_count ?? 0}
                    failedPropagationCount={positionsQ.data?.failed_count ?? 0}
                    warnings={combinedWarnings}
                    searchInputRef={searchInputRef}
                    satellitesLoading={satellitesQ.isLoading}
                    satellitesError={satellitesQ.isError}
                    selectedRecord={selectedRecord}
                    selectedBatchPos={selectedBatchPos}
                    singlePosition={singlePosQ.data}
                    singlePositionError={getErrorMessage(singlePosQ.error)}
                    trajectory={trajectoryQ.data}
                    secondaryTrajectory={secondaryTrajectoryQ.data}
                    trajectoryLoading={trajectoryQ.isLoading}
                    trajectoryError={getErrorMessage(trajectoryQ.error)}
                    offlineMode={offlineMode}
                  />
                </motion.div>
              ) : null}
            </div>
          ) : null}

          {isLanding ? (
            <LandingView
              renderGlobe={false}
              summary={summaryQ.data}
              satellites={satellites}
              positions={positions}
              positionsByNorad={positionsByNorad}
              offlineMode={offlineMode}
            />
          ) : activeTab !== 'earth-orbit' ? (
            <AnimatePresence mode="wait">
              <motion.div
                key={activeTab}
                initial={{ opacity: 0 }}
                animate={{ opacity: 1 }}
                exit={{ opacity: 0 }}
                transition={{ duration: 0.18 }}
                className="flex flex-1 flex-col"
              >
                {activeTab === 'conjunctions' ? (
                  <ConjunctionsView satellites={satellites} />
                ) : activeTab === 'maneuvers' ? (
                  <ManeuversView />
                ) : activeTab === 'sentinel' ? (
                  <SentinelView satellites={satellites} />
                ) : activeTab === 'simulation-lab' ? (
                  <SimulationLabView />
                ) : activeTab === 'flight-director' ? (
                  <FlightDirectorView
                    aiStatus={aiStatusQ.data}
                    knowledgeStatus={knowledgeStatusQ.data}
                    readiness={readinessQ.data}
                    collisionSummary={collisionSummaryQ.data}
                    selectedRecord={selectedRecord}
                    selectedPosition={singlePosQ.data ?? selectedBatchPos}
                    trajectory={trajectoryQ.data}
                    positions={positions}
                    warnings={combinedWarnings}
                  />
                ) : activeTab === 'reports' ? (
                  <ReportsView summary={summaryQ.data} />
                ) : (
                  <AnalyticsView
                    summary={summaryQ.data}
                    satellites={satellites}
                    positions={positions}
                    positionsByNorad={positionsByNorad}
                  />
                )}
              </motion.div>
            </AnimatePresence>
          ) : null}
        </main>

        {!isLanding && activeTab !== 'earth-orbit' ? (
          <Footer version={healthQ.data?.version ?? readinessQ.data?.version} />
        ) : null}
      </div>

      {demoAuthRequired ? (
        <div
          role="dialog"
          aria-modal="true"
          aria-labelledby="demo-auth-title"
          className="fixed inset-0 z-50 flex items-center justify-center bg-slate-950/70 p-4 backdrop-blur-sm"
        >
          <form
            onSubmit={(e) => {
              e.preventDefault();
              if (!demoCodeInput.trim()) return;
              setDemoAccessCode(demoCodeInput);
              setDemoAuthRequired(false);
              setDemoCodeInput('');
              void queryClient.invalidateQueries();
            }}
            className="w-full max-w-md rounded-2xl border border-slate-700/80 bg-slate-900 p-6 text-slate-100 shadow-2xl"
          >
            <h2 id="demo-auth-title" className="text-lg font-semibold tracking-tight">
              Demo Access Code Required
            </h2>
            <p className="mt-1.5 text-sm text-slate-300">
              This public Kessler deployment requires a shared demo access code. The code is kept only in this browser tab&apos;s sessionStorage.
            </p>
            <label className="mt-4 block text-xs font-medium uppercase tracking-wider text-slate-400">
              Access Code
              <input
                type="password"
                autoFocus
                value={demoCodeInput}
                onChange={(e) => setDemoCodeInput(e.target.value)}
                placeholder="Enter demo access code"
                className="mt-1.5 w-full rounded-lg border border-slate-700 bg-slate-950 px-3 py-2 text-sm text-slate-100 outline-none focus:border-cyan-400"
              />
            </label>
            <div className="mt-5 flex justify-end gap-2">
              <button
                type="button"
                onClick={() => setDemoAuthRequired(false)}
                className="rounded-lg border border-slate-700 px-3.5 py-2 text-xs font-medium text-slate-300 hover:bg-slate-800"
              >
                Dismiss
              </button>
              <button
                type="submit"
                disabled={!demoCodeInput.trim()}
                className="rounded-lg bg-cyan-500 px-4 py-2 text-xs font-semibold text-slate-950 hover:bg-cyan-400 disabled:opacity-50"
              >
                Unlock Session
              </button>
            </div>
          </form>
        </div>
      ) : null}
    </div>
  );
}

export function App() {
  return (
    <MotionConfig reducedMotion="user">
      <QueryClientProvider client={queryClient}>
        <MissionControlProvider>
          <DashboardShell />
        </MissionControlProvider>
      </QueryClientProvider>
    </MotionConfig>
  );
}

export default App;
