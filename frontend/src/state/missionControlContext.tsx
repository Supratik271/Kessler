import React, { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState } from 'react';
import { frontendEnv } from '@/lib/env';
import type {
  CollisionScreenResponse,
  ConjunctionRiskAssessment,
  ConjunctionSelectionContext,
  DecisionSupportResponse,
  FinalManeuverAssessmentResponse,
  FlightDirectorContext,
  ManeuverContextLink,
  ManeuverSimulationResult,
  PublicManeuverOptimizeResponse,
  SatelliteCategory,
  SimulationAiLinkContext,
  SimulationAvoidanceResponse,
  SimulationContextLink,
  SimulationScenarioMetadata,
} from '@/types/api';

export type DashboardTab =
  | 'landing'
  | 'earth-orbit'
  | 'conjunctions'
  | 'maneuvers'
  | 'sentinel'
  | 'simulation-lab'
  | 'flight-director'
  | 'reports'
  | 'analytics';

export type SimulationClockMode = 'realtime' | 'demonstration' | 'playback';

export type PlaybackSpeed = 1 | 10 | 60 | 300;

export type TrajectoryDurationHours = 2 | 4 | 12 | 24;

export type GlobeImageryStyle = 'tactical' | 'satellite' | 'offline';

export type GlobeViewPreset = 'global' | 'terminator' | 'polar';

export interface PlaybackWindow {
  startMs: number;
  endMs: number;
  noradId: number;
}

export interface CategoryVisibility {
  iss: boolean;
  starlink: boolean;
  payload: boolean;
  debris: boolean;
}

export interface FlightDirectorTurnItem {
  id: string;
  query: string;
  response?: DecisionSupportResponse;
  error?: string;
  timestampUtc: string;
}

const VALID_TABS: readonly DashboardTab[] = [
  'landing',
  'earth-orbit',
  'conjunctions',
  'maneuvers',
  'sentinel',
  'simulation-lab',
  'flight-director',
  'reports',
  'analytics',
];

function readInitialUrlState(): { tab: DashboardTab; noradId: number | null } {
  if (typeof window === 'undefined') {
    return { tab: 'earth-orbit', noradId: null };
  }
  try {
    const params = new URLSearchParams(window.location.search);
    const rawTab = params.get('tab');
    const hasValidTab = VALID_TABS.includes(rawTab as DashboardTab);
    const tab: DashboardTab = hasValidTab ? (rawTab as DashboardTab) : 'earth-orbit';
    const rawNorad = params.get('norad');
    if (rawNorad === 'none') {
      return { tab, noradId: null };
    }
    if (rawNorad !== null) {
      const parsed = Number.parseInt(rawNorad, 10);
      if (Number.isFinite(parsed) && parsed > 0) {
        return { tab, noradId: parsed };
      }
    }
    return { tab, noradId: null };
  } catch {
    return { tab: 'earth-orbit', noradId: null };
  }
}

interface MissionControlContextValue {
  activeTab: DashboardTab;
  setActiveTab: (tab: DashboardTab) => void;
  landingProgressRef: React.MutableRefObject<number>;
  setLandingTargetProgress: (p: number) => void;
  subscribeLandingProgress: (cb: (p: number) => void) => () => void;
  landingStillMode: boolean;
  setLandingStillMode: (v: boolean) => void;
  selectedNoradId: number | null;
  selectSatellite: (noradId: number | null) => void;
  secondaryNoradId: number | null;
  setSecondaryNoradId: (noradId: number | null) => void;
  clearSelection: () => void;
  searchQuery: string;
  setSearchQuery: (q: string) => void;
  categoryVisibility: CategoryVisibility;
  toggleCategory: (cat: SatelliteCategory) => void;
  showLabels: boolean;
  setShowLabels: (v: boolean) => void;
  showTrajectory: boolean;
  setShowTrajectory: (v: boolean) => void;
  showNadirTracks: boolean;
  setShowNadirTracks: (v: boolean) => void;
  globeLighting: boolean;
  setGlobeLighting: (v: boolean) => void;
  globeStyle: GlobeImageryStyle;
  setGlobeStyle: (style: GlobeImageryStyle) => void;
  trajectoryDurationHours: TrajectoryDurationHours;
  setTrajectoryDurationHours: (h: TrajectoryDurationHours) => void;
  trackSelected: boolean;
  setTrackSelected: (v: boolean) => void;
  flyToCounter: number;
  triggerFlyTo: () => void;
  cameraResetCounter: number;
  triggerCameraReset: () => void;
  cameraPreset: GlobeViewPreset;
  cameraPresetCounter: number;
  selectCameraPreset: (preset: GlobeViewPreset) => void;
  clockMode: SimulationClockMode;
  setClockMode: (mode: SimulationClockMode) => void;
  backendReferenceTimeMs: number | null;
  realtimeAnchorMs: number | null;
  syncBackendReferenceTime: (iso: string | null, refMode: string | null, offlineMode: boolean) => void;
  simulationTimeMs: number;
  seekSimulationTime: (ms: number) => void;
  isPlaying: boolean;
  setIsPlaying: (v: boolean) => void;
  playbackSpeed: PlaybackSpeed;
  setPlaybackSpeed: (speed: PlaybackSpeed) => void;
  playbackWindow: PlaybackWindow | null;
  setPlaybackWindow: (win: PlaybackWindow | null) => void;
  resetClock: () => void;
  leftPanelOpen: boolean;
  setLeftPanelOpen: (v: boolean) => void;
  rightPanelOpen: boolean;
  setRightPanelOpen: (v: boolean) => void;
  commandPaletteOpen: boolean;
  setCommandPaletteOpen: (v: boolean) => void;
  getShareUrl: () => string;
  datasetIdentity: string | null;
  setDatasetIdentity: (id: string | null) => void;
  conjunctionContext: ConjunctionSelectionContext;
  setConjunctionContext: (ctx: ConjunctionSelectionContext) => void;
  maneuverLink: ManeuverContextLink;
  setManeuverLink: (link: ManeuverContextLink) => void;
  flightDirectorContext: FlightDirectorContext;
  setFlightDirectorContext: (ctx: FlightDirectorContext) => void;
  latestScreening: CollisionScreenResponse | null;
  setLatestScreening: (res: CollisionScreenResponse | null) => void;
  latestRiskByEventId: Record<string, ConjunctionRiskAssessment>;
  mergeRiskAssessments: (items: readonly ConjunctionRiskAssessment[]) => void;
  latestManeuverAssessment: FinalManeuverAssessmentResponse | null;
  setLatestManeuverAssessment: (res: FinalManeuverAssessmentResponse | null) => void;
  latestManeuverSimulation: ManeuverSimulationResult | null;
  setLatestManeuverSimulation: (res: ManeuverSimulationResult | null) => void;
  latestOptimization: PublicManeuverOptimizeResponse | null;
  setLatestOptimization: (res: PublicManeuverOptimizeResponse | null) => void;
  flightDirectorTurns: FlightDirectorTurnItem[];
  setFlightDirectorTurns: React.Dispatch<React.SetStateAction<FlightDirectorTurnItem[]>>;
  simulationSourceContext: SimulationContextLink | null;
  setSimulationSourceContext: (ctx: SimulationContextLink | null) => void;
  latestSimulationScenario: SimulationScenarioMetadata | null;
  setLatestSimulationScenario: (scenario: SimulationScenarioMetadata | null) => void;
  latestSimulationAvoidance: SimulationAvoidanceResponse | null;
  setLatestSimulationAvoidance: (avoidance: SimulationAvoidanceResponse | null) => void;
  simulationAiContext: SimulationAiLinkContext | null;
  setSimulationAiContext: (ctx: SimulationAiLinkContext | null) => void;
  latestSimulationAiResponse: DecisionSupportResponse | null;
  setLatestSimulationAiResponse: (res: DecisionSupportResponse | null) => void;
}

const MissionControlContext = createContext<MissionControlContextValue | null>(null);

const initialDuration = ((): TrajectoryDurationHours => {
  const d = frontendEnv.defaultTrajectoryHours;
  if (d === 2 || d === 4 || d === 12 || d === 24) return d;
  return 4;
})();

export function MissionControlProvider({ children }: { children: React.ReactNode }) {
  const [initialUrl] = useState(readInitialUrlState);
  const [activeTab, setActiveTabState] = useState<DashboardTab>(initialUrl.tab);
  const [selectedNoradId, setSelectedNoradId] = useState<number | null>(initialUrl.noradId);
  const [secondaryNoradId, setSecondaryNoradId] = useState<number | null>(null);
  const [searchQuery, setSearchQuery] = useState('');
  const [categoryVisibility, setCategoryVisibility] = useState<CategoryVisibility>({
    iss: true,
    starlink: true,
    payload: true,
    debris: true,
  });
  const [showLabels, setShowLabels] = useState(true);
  const [showTrajectory, setShowTrajectory] = useState(true);
  const [showNadirTracks, setShowNadirTracks] = useState(true);
  const [globeLighting, setGlobeLighting] = useState(false);
  const [globeStyle, setGlobeStyle] = useState<GlobeImageryStyle>('satellite');
  const [trajectoryDurationHours, setTrajectoryDurationHours] = useState<TrajectoryDurationHours>(initialDuration);
  const [trackSelected, setTrackSelected] = useState(false);
  const [flyToCounter, setFlyToCounter] = useState(0);
  const [cameraResetCounter, setCameraResetCounter] = useState(0);
  const [cameraPreset, setCameraPreset] = useState<GlobeViewPreset>('global');
  const [cameraPresetCounter, setCameraPresetCounter] = useState(0);

  const [clockMode, setClockModeState] = useState<SimulationClockMode>('realtime');
  const clockModeRef = useRef<SimulationClockMode>(clockMode);
  clockModeRef.current = clockMode;
  const userSelectedClockRef = useRef(false);
  const [backendReferenceTimeMs, setBackendReferenceTimeMs] = useState<number | null>(null);
  const backendReferenceTimeRef = useRef<number | null>(null);
  backendReferenceTimeRef.current = backendReferenceTimeMs;
  const [realtimeAnchorMs, setRealtimeAnchorMs] = useState<number | null>(null);
  const [simulationTimeMs, setSimulationTimeMs] = useState<number>(() => Date.now());
  const [isPlaying, setIsPlaying] = useState(false);
  const [playbackSpeed, setPlaybackSpeed] = useState<PlaybackSpeed>(60);
  const [playbackWindow, setPlaybackWindow] = useState<PlaybackWindow | null>(null);

  const [leftPanelOpen, setLeftPanelOpen] = useState(false);
  const [rightPanelOpen, setRightPanelOpen] = useState(true);
  const [commandPaletteOpen, setCommandPaletteOpen] = useState(false);
  const [landingStillMode, setLandingStillMode] = useState(false);

  const landingProgressRef = useRef<number>(0);
  const landingListenersRef = useRef<Set<(p: number) => void>>(new Set());

  const setLandingTargetProgress = useCallback((p: number) => {
    const clamped = Math.min(1, Math.max(0, Number.isFinite(p) ? p : 0));
    landingProgressRef.current = clamped;
    landingListenersRef.current.forEach((cb) => cb(clamped));
  }, []);

  const setActiveTab = useCallback(
    (tab: DashboardTab) => {
      if (tab === 'landing') {
        setLandingTargetProgress(0);
      }
      setActiveTabState(tab);
    },
    [setLandingTargetProgress],
  );

  const subscribeLandingProgress = useCallback((cb: (p: number) => void) => {
    landingListenersRef.current.add(cb);
    return () => {
      landingListenersRef.current.delete(cb);
    };
  }, []);

  const [datasetIdentity, setDatasetIdentity] = useState<string | null>(null);
  const [conjunctionContext, setConjunctionContext] = useState<ConjunctionSelectionContext>({
    eventId: null,
    primaryNoradId: null,
    secondaryNoradId: null,
    tcaUtc: null,
    datasetId: null,
  });
  const [maneuverLink, setManeuverLink] = useState<ManeuverContextLink>({
    resultId: null,
    conjunctionEventId: null,
    datasetId: null,
  });
  const [flightDirectorContext, setFlightDirectorContext] = useState<FlightDirectorContext>({
    sessionId: null,
    contextVersion: null,
  });
  const [latestScreening, setLatestScreening] = useState<CollisionScreenResponse | null>(null);
  const [latestRiskByEventId, setLatestRiskByEventId] = useState<Record<string, ConjunctionRiskAssessment>>({});
  const [latestManeuverAssessment, setLatestManeuverAssessment] = useState<FinalManeuverAssessmentResponse | null>(null);
  const [simulationSourceContext, setSimulationSourceContext] = useState<SimulationContextLink | null>(null);
  const [latestSimulationScenario, setLatestSimulationScenario] = useState<SimulationScenarioMetadata | null>(null);
  const [latestSimulationAvoidance, setLatestSimulationAvoidance] = useState<SimulationAvoidanceResponse | null>(null);
  const [simulationAiContext, setSimulationAiContext] = useState<SimulationAiLinkContext | null>(null);
  const [latestSimulationAiResponse, setLatestSimulationAiResponse] = useState<DecisionSupportResponse | null>(null);
  const [latestManeuverSimulation, setLatestManeuverSimulation] = useState<ManeuverSimulationResult | null>(null);
  const [latestOptimization, setLatestOptimization] = useState<PublicManeuverOptimizeResponse | null>(null);
  const [flightDirectorTurns, setFlightDirectorTurns] = useState<FlightDirectorTurnItem[]>([]);

  useEffect(() => {
    if (typeof window === 'undefined' || !window.history?.replaceState) return;
    try {
      const url = new URL(window.location.href);
      if (activeTab === 'landing') {
        url.searchParams.set('tab', 'landing');
        url.searchParams.delete('norad');
      } else {
        url.searchParams.set('tab', activeTab);
        if (selectedNoradId !== null) {
          url.searchParams.set('norad', String(selectedNoradId));
        } else {
          url.searchParams.set('norad', 'none');
        }
      }
      window.history.replaceState(null, '', url.pathname + url.search);
    } catch {
      // Safe no-op in non-browser harnesses
    }
  }, [activeTab, selectedNoradId]);

  const getShareUrl = useCallback(() => {
    if (typeof window === 'undefined') return '';
    try {
      const url = new URL(window.location.href);
      url.searchParams.set('tab', activeTab);
      url.searchParams.set('norad', selectedNoradId !== null ? String(selectedNoradId) : 'none');
      return url.toString();
    } catch {
      return '';
    }
  }, [activeTab, selectedNoradId]);

  const selectSatellite = useCallback((noradId: number | null) => {
    setSelectedNoradId(noradId);
    if (noradId === null) {
      setSecondaryNoradId(null);
      setRightPanelOpen(false);
      setTrackSelected(false);
      setIsPlaying(false);
      if (clockModeRef.current === 'playback') {
        const refMs = backendReferenceTimeRef.current;
        if (refMs !== null) {
          setClockModeState('demonstration');
          setSimulationTimeMs(refMs);
        } else {
          const now = Date.now();
          setClockModeState('realtime');
          setSimulationTimeMs(now);
          setRealtimeAnchorMs(now);
        }
      }
    } else {
      setRightPanelOpen(true);
      setTrackSelected(false);
      setFlyToCounter((c) => c + 1);
    }
  }, []);

  const clearSelection = useCallback(() => {
    selectSatellite(null);
  }, [selectSatellite]);

  const toggleCategory = useCallback((cat: SatelliteCategory) => {
    setCategoryVisibility((prev) => ({ ...prev, [cat]: !prev[cat] }));
  }, []);

  const triggerFlyTo = useCallback(() => {
    setTrackSelected(false);
    setFlyToCounter((c) => c + 1);
  }, []);

  const triggerCameraReset = useCallback(() => {
    setTrackSelected(false);
    setCameraPreset('global');
    setCameraResetCounter((c) => c + 1);
  }, []);

  const selectCameraPreset = useCallback((preset: GlobeViewPreset) => {
    setTrackSelected(false);
    setCameraPreset(preset);
    setCameraPresetCounter((c) => c + 1);
  }, []);

  const mergeRiskAssessments = useCallback((items: readonly ConjunctionRiskAssessment[]) => {
    setLatestRiskByEventId((prev) => {
      const next = { ...prev };
      for (const item of items) {
        next[item.event_id] = item;
      }
      return next;
    });
  }, []);

  const syncBackendReferenceTime = useCallback(
    (iso: string | null, refMode: string | null, offlineMode: boolean) => {
      const parsed = iso ? Date.parse(iso) : NaN;
      if (!Number.isFinite(parsed)) return;

      const isExplicitDemo = refMode === 'fixed_demo' || refMode === 'demonstration';
      const isFixedDemo = offlineMode || isExplicitDemo;
      const curMode = clockModeRef.current;

      if (isExplicitDemo || !offlineMode && curMode !== 'demonstration') {
        setBackendReferenceTimeMs(parsed);
      } else if (backendReferenceTimeRef.current === null) {
        setBackendReferenceTimeMs(parsed);
      }

      if (isFixedDemo && !userSelectedClockRef.current) {
        if (curMode === 'realtime') {
          setClockModeState('demonstration');
        }
        if (curMode !== 'playback') {
          setSimulationTimeMs(parsed);
        }
      }
    },
    [],
  );

  const setClockMode = useCallback(
    (mode: SimulationClockMode) => {
      userSelectedClockRef.current = true;
      setClockModeState(mode);
      if (mode === 'demonstration') {
        setIsPlaying(false);
        if (backendReferenceTimeMs !== null) {
          setSimulationTimeMs(backendReferenceTimeMs);
        }
      } else if (mode === 'realtime') {
        setIsPlaying(false);
        const now = Date.now();
        setSimulationTimeMs(now);
        setRealtimeAnchorMs(now);
      } else if (mode === 'playback') {
        if (playbackWindow) {
          setSimulationTimeMs((cur) =>
            cur >= playbackWindow.startMs && cur <= playbackWindow.endMs ? cur : playbackWindow.startMs,
          );
        }
      }
    },
    [backendReferenceTimeMs, playbackWindow],
  );

  const seekSimulationTime = useCallback(
    (ms: number) => {
      if (!Number.isFinite(ms)) return;
      userSelectedClockRef.current = true;
      setIsPlaying(false);
      setClockModeState((cur) => (cur === 'playback' ? cur : 'playback'));
      if (playbackWindow) {
        const clamped = Math.min(Math.max(ms, playbackWindow.startMs), playbackWindow.endMs);
        setSimulationTimeMs(clamped);
      } else {
        setSimulationTimeMs(ms);
      }
    },
    [playbackWindow],
  );

  const resetClock = useCallback(() => {
    setIsPlaying(false);
    if (clockMode === 'playback' && playbackWindow) {
      setSimulationTimeMs(playbackWindow.startMs);
    } else if (clockMode === 'realtime') {
      const now = Date.now();
      setSimulationTimeMs(now);
      setRealtimeAnchorMs(now);
    } else if (backendReferenceTimeMs !== null) {
      setSimulationTimeMs(backendReferenceTimeMs);
    } else {
      setSimulationTimeMs(Date.now());
    }
  }, [backendReferenceTimeMs, clockMode, playbackWindow]);

  useEffect(() => {
    if (clockMode !== 'realtime') return undefined;
    const interval = window.setInterval(() => {
      if (!document.hidden) {
        const now = Date.now();
        setSimulationTimeMs(now);
        setRealtimeAnchorMs((cur) => (cur === null || now - cur >= 30_000 ? now : cur));
      }
    }, 1000);
    return () => window.clearInterval(interval);
  }, [clockMode]);

  useEffect(() => {
    if (clockMode !== 'playback' || !isPlaying || !playbackWindow) {
      return undefined;
    }
    let lastTick = performance.now();
    const interval = window.setInterval(() => {
      if (document.hidden) {
        lastTick = performance.now();
        return;
      }
      const now = performance.now();
      const dtMs = now - lastTick;
      lastTick = now;
      setSimulationTimeMs((cur) => {
        const next = cur + dtMs * playbackSpeed;
        if (next >= playbackWindow.endMs) {
          setIsPlaying(false);
          return playbackWindow.endMs;
        }
        return next;
      });
    }, 100);
    return () => window.clearInterval(interval);
  }, [clockMode, isPlaying, playbackSpeed, playbackWindow]);

  const value = useMemo<MissionControlContextValue>(
    () => ({
      activeTab,
      setActiveTab,
      landingProgressRef,
      setLandingTargetProgress,
      subscribeLandingProgress,
      landingStillMode,
      setLandingStillMode,
      selectedNoradId,
      selectSatellite,
      secondaryNoradId,
      setSecondaryNoradId,
      clearSelection,
      searchQuery,
      setSearchQuery,
      categoryVisibility,
      toggleCategory,
      showLabels,
      setShowLabels,
      showTrajectory,
      setShowTrajectory,
      showNadirTracks,
      setShowNadirTracks,
      globeLighting,
      setGlobeLighting,
      globeStyle,
      setGlobeStyle,
      trajectoryDurationHours,
      setTrajectoryDurationHours,
      trackSelected,
      setTrackSelected,
      flyToCounter,
      triggerFlyTo,
      cameraResetCounter,
      triggerCameraReset,
      cameraPreset,
      cameraPresetCounter,
      selectCameraPreset,
      clockMode,
      setClockMode,
      backendReferenceTimeMs,
      realtimeAnchorMs,
      syncBackendReferenceTime,
      simulationTimeMs,
      seekSimulationTime,
      isPlaying,
      setIsPlaying,
      playbackSpeed,
      setPlaybackSpeed,
      playbackWindow,
      setPlaybackWindow,
      resetClock,
      leftPanelOpen,
      setLeftPanelOpen,
      rightPanelOpen,
      setRightPanelOpen,
      commandPaletteOpen,
      setCommandPaletteOpen,
      getShareUrl,
      datasetIdentity,
      setDatasetIdentity,
      conjunctionContext,
      setConjunctionContext,
      maneuverLink,
      setManeuverLink,
      flightDirectorContext,
      setFlightDirectorContext,
      latestScreening,
      setLatestScreening,
      latestRiskByEventId,
      mergeRiskAssessments,
      latestManeuverAssessment,
      setLatestManeuverAssessment,
      latestManeuverSimulation,
      setLatestManeuverSimulation,
      latestOptimization,
      setLatestOptimization,
      flightDirectorTurns,
      setFlightDirectorTurns,
      simulationSourceContext,
      setSimulationSourceContext,
      latestSimulationScenario,
      setLatestSimulationScenario,
      latestSimulationAvoidance,
      setLatestSimulationAvoidance,
      simulationAiContext,
      setSimulationAiContext,
      latestSimulationAiResponse,
      setLatestSimulationAiResponse,
    }),
    [
      activeTab,
      landingProgressRef,
      setLandingTargetProgress,
      subscribeLandingProgress,
      landingStillMode,
      selectedNoradId,
      selectSatellite,
      secondaryNoradId,
      clearSelection,
      searchQuery,
      categoryVisibility,
      toggleCategory,
      showLabels,
      showTrajectory,
      showNadirTracks,
      globeLighting,
      globeStyle,
      trajectoryDurationHours,
      trackSelected,
      flyToCounter,
      triggerFlyTo,
      cameraResetCounter,
      triggerCameraReset,
      cameraPreset,
      cameraPresetCounter,
      selectCameraPreset,
      clockMode,
      setClockMode,
      backendReferenceTimeMs,
      realtimeAnchorMs,
      syncBackendReferenceTime,
      simulationTimeMs,
      seekSimulationTime,
      isPlaying,
      playbackSpeed,
      playbackWindow,
      resetClock,
      leftPanelOpen,
      rightPanelOpen,
      commandPaletteOpen,
      getShareUrl,
      datasetIdentity,
      conjunctionContext,
      maneuverLink,
      flightDirectorContext,
      latestScreening,
      latestRiskByEventId,
      mergeRiskAssessments,
      latestManeuverAssessment,
      latestManeuverSimulation,
      latestOptimization,
      flightDirectorTurns,
      simulationSourceContext,
      latestSimulationScenario,
      latestSimulationAvoidance,
      simulationAiContext,
      latestSimulationAiResponse,
    ],
  );

  return <MissionControlContext.Provider value={value}>{children}</MissionControlContext.Provider>;
}

export function useMissionControl(): MissionControlContextValue {
  const ctx = useContext(MissionControlContext);
  if (!ctx) {
    throw new Error('useMissionControl must be used inside MissionControlProvider');
  }
  return ctx;
}
