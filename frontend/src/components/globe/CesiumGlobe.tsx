import { useEffect, useRef, useState } from 'react';
import {
  Billboard,
  BillboardCollection,
  buildModuleUrl,
  Cartesian2,
  Cartesian3,
  Color,
  Credit,
  EasingFunction,
  EllipsoidTerrainProvider,
  GridImageryProvider,
  HeadingPitchRange,
  HorizontalOrigin,
  ImageryLayer,
  JulianDate,
  Label,
  LabelCollection,
  LabelStyle,
  Material,
  Matrix3,
  Matrix4,
  Model,
  NearFarScalar,
  PointPrimitive,
  PointPrimitiveCollection,
  Polyline,
  PolylineCollection,
  Rectangle,
  ScreenSpaceEventHandler,
  ScreenSpaceEventType,
  SingleTileImageryProvider,
  TileMapServiceImageryProvider,
  Transforms,
  VerticalOrigin,
  Viewer,
} from 'cesium';
import { AlertTriangle, X } from 'lucide-react';
import { DAYLIGHT } from '@/lib/airglow';
import {
  createHybridSpacecraftAtlas,
  getModelSpecForCategory,
  LOD_MODEL_ENTER_METERS,
  LOD_MODEL_EXIT_METERS,
  MAX_SIMULTANEOUS_3D_MODELS,
  resolveLabelPixelOffset,
  resolveObjectLodTier,
  selectEligibleModelIds,
  type HybridIconKey,
  type LodRepresentationTier,
} from '@/lib/hybrid3d';
import { cn } from '@/lib/utils';

const SPACE_CATEGORY = {
  iss: { color: DAYLIGHT.gold },
  starlink: { color: DAYLIGHT.cobalt },
  payload: { color: DAYLIGHT.cobalt },
  debris: { color: DAYLIGHT.debris },
} as const;
import {
  formatCategoryLabel,
  gcrsKmToEcefMeters,
  interpolateTrajectorySample,
  resolveTrajectorySampleForClock,
  segmentTrajectoryForGlobe,
  toCesiumDegreesPoint,
} from '@/lib/coordinates';
import { useMissionControl } from '@/state/missionControlContext';
import type {
  CartesianPosition,
  ConjunctionEvent,
  ManeuverSimulationResult,
  OrbitPredictionResponse,
  OrbitalPosition,
  SatelliteCategory,
} from '@/types/api';

export type GlobeViewVariant = 'observatory' | 'encounter' | 'maneuver' | 'compact' | 'landing';

interface CesiumGlobeProps {
  positions?: readonly OrbitalPosition[];
  trajectory?: OrbitPredictionResponse | undefined;
  secondaryTrajectory?: OrbitPredictionResponse | undefined;
  encounterEvent?: ConjunctionEvent | undefined;
  encounterOffsetMinutes?: number;
  maneuverSimulation?: ManeuverSimulationResult | undefined;
  landingProgress?: number;
  viewVariant?: GlobeViewVariant;
  className?: string;
}

interface HoverReadout {
  name: string;
  noradId: number;
  category: SatelliteCategory;
  altitudeKm: number;
  x: number;
  y: number;
}

const DEFAULT_HOME_DESTINATION = Cartesian3.fromDegrees(15, 22, 16_200_000);

// Deterministic collision geometry illustration parameters for 10 Feb 2009 Iridium 33 / Cosmos 2251 over Siberia (72.5° N, 97.9° E, ~789 km)
const SIBERIA_COLLISION_LAT = 72.5;
const SIBERIA_COLLISION_LON = 97.9;
const COLLISION_ALT_M = 789_000;

function sampleInclinedArcThroughSiberia(
  azimuthDeg: number,
  tStart: number,
  tEnd: number,
  steps: number,
  altSpreadMeters = 0,
): Cartesian3[] {
  const pts: Cartesian3[] = [];
  const azRad = (azimuthDeg * Math.PI) / 180;
  for (let i = 0; i <= steps; i += 1) {
    const t = tStart + ((tEnd - tStart) * i) / steps;
    const lat = SIBERIA_COLLISION_LAT * Math.cos(t * 0.92) + Math.sin(t * 1.1) * Math.cos(azRad) * 18;
    const clampedLat = Math.max(-86, Math.min(86, lat));
    const lon = ((SIBERIA_COLLISION_LON + (t * 180 * Math.sin(azRad)) / Math.PI + 540) % 360) - 180;
    const alt = COLLISION_ALT_M + altSpreadMeters * Math.sin(t * 2.1);
    pts.push(Cartesian3.fromDegrees(lon, clampedLat, alt));
  }
  return pts;
}

const FRAGMENT_SEEDS = Array.from({ length: 28 }, (_, i) => {
  const angle = (i * 137.5 * Math.PI) / 180;
  return {
    az: ((i * 29) % 180) - 90,
    speed: 0.45 + ((i * 7) % 10) * 0.08,
    altOffset: Math.sin(angle) * 140_000,
    phase: (i % 5) * 0.14 - 0.28,
  };
});

function smoothstep(edge0: number, edge1: number, x: number): number {
  const t = Math.max(0, Math.min(1, (x - edge0) / (edge1 - edge0)));
  return t * t * (3 - 2 * t);
}

function catmullRomScalar(p0: number, p1: number, p2: number, p3: number, t: number): number {
  const t2 = t * t;
  const t3 = t2 * t;
  return 0.5 * (2 * p1 + (-p0 + p2) * t + (2 * p0 - 5 * p1 + 4 * p2 - p3) * t2 + (-p0 + 3 * p1 - 3 * p2 + p3) * t3);
}

function lerpCartesianArray(points: readonly Cartesian3[], fraction: number, out: Cartesian3): Cartesian3 {
  if (points.length === 0) return Cartesian3.clone(Cartesian3.ZERO, out);
  if (points.length === 1) return Cartesian3.clone(points[0]!, out);
  const clamped = Math.max(0, Math.min(1, fraction));
  const scaled = clamped * (points.length - 1);
  const idx0 = Math.min(points.length - 2, Math.floor(scaled));
  const localT = scaled - idx0;
  return Cartesian3.lerp(points[idx0]!, points[idx0 + 1]!, localT, out);
}

const LANDING_CAMERA_KNOTS = [0, 0.2, 0.45, 0.72, 1] as const;

interface CameraKeyVector {
  dir: Cartesian3;
  logRadius: number;
}

function makeCameraKey(lonDeg: number, latDeg: number, altMeters: number): CameraKeyVector {
  const pos = Cartesian3.fromDegrees(lonDeg, latDeg, altMeters);
  const radius = Cartesian3.magnitude(pos);
  return {
    dir: Cartesian3.normalize(pos, new Cartesian3()),
    logRadius: Math.log(radius),
  };
}

const BASE_LANDING_KEYS: readonly [CameraKeyVector, CameraKeyVector, CameraKeyVector, CameraKeyVector, CameraKeyVector] =
  [
    makeCameraKey(SIBERIA_COLLISION_LON - 10, 55, 6_800_000),
    makeCameraKey(SIBERIA_COLLISION_LON - 1.5, 69.5, 4_250_000),
    makeCameraKey(SIBERIA_COLLISION_LON - 28, 45, 10_600_000),
    makeCameraKey(12, 26, 13_800_000),
    makeCameraKey(15, 22, 16_200_000),
  ];

function makeOutlineMaterial(hex: string, alpha: number, outlineAlpha = 0.85) {
  return Material.fromType('PolylineOutline', {
    color: Color.fromCssColorString(hex).withAlpha(alpha),
    outlineColor: Color.fromCssColorString('#FFFFFF').withAlpha(outlineAlpha),
    outlineWidth: 1,
  });
}

function evaluateLandingCameraDestination(
  viewer: Viewer,
  s: number,
  targetCartesian: Cartesian3 | null,
  scratchDir: Cartesian3,
  out: Cartesian3,
): Cartesian3 {
  const clamped = Math.max(0, Math.min(1, s));

  let endKey = BASE_LANDING_KEYS[4];
  if (targetCartesian) {
    const targetDest = cameraDestinationAboveCartesian(viewer, targetCartesian, 7_600_000);
    if (targetDest) {
      const mag = Cartesian3.magnitude(targetDest);
      if (mag > 1_000_000) {
        endKey = {
          dir: Cartesian3.normalize(targetDest, new Cartesian3()),
          logRadius: Math.log(mag),
        };
      }
    }
  }

  const keys = [
    BASE_LANDING_KEYS[0],
    BASE_LANDING_KEYS[1],
    BASE_LANDING_KEYS[2],
    BASE_LANDING_KEYS[3],
    endKey,
  ];

  let seg = 3;
  for (let i = 0; i < 4; i += 1) {
    if (clamped <= LANDING_CAMERA_KNOTS[i + 1]!) {
      seg = i;
      break;
    }
  }
  const t0 = LANDING_CAMERA_KNOTS[seg]!;
  const t1 = LANDING_CAMERA_KNOTS[seg + 1]!;
  const u = Math.max(0, Math.min(1, (clamped - t0) / Math.max(0.0001, t1 - t0)));

  const k0 = keys[Math.max(0, seg - 1)]!;
  const k1 = keys[seg]!;
  const k2 = keys[Math.min(4, seg + 1)]!;
  const k3 = keys[Math.min(4, seg + 2)]!;

  scratchDir.x = catmullRomScalar(k0.dir.x, k1.dir.x, k2.dir.x, k3.dir.x, u);
  scratchDir.y = catmullRomScalar(k0.dir.y, k1.dir.y, k2.dir.y, k3.dir.y, u);
  scratchDir.z = catmullRomScalar(k0.dir.z, k1.dir.z, k2.dir.z, k3.dir.z, u);
  Cartesian3.normalize(scratchDir, scratchDir);

  const radius = Math.exp(catmullRomScalar(k0.logRadius, k1.logRadius, k2.logRadius, k3.logRadius, u));
  return Cartesian3.multiplyByScalar(scratchDir, radius, out);
}

function getPresetCameraDestination(preset: 'global' | 'terminator' | 'polar', simTimeMs: number): Cartesian3 {
  if (preset === 'polar') {
    return Cartesian3.fromDegrees(-35, 82, 18_500_000);
  }
  if (preset === 'terminator') {
    const dt = new Date(simTimeMs);
    const utcHours = dt.getUTCHours() + dt.getUTCMinutes() / 60;
    const subSolarLon = (12 - utcHours) * 15;
    const limbLon = ((subSolarLon + 84 + 540) % 360) - 180;
    return Cartesian3.fromDegrees(limbLon, 16, 17_800_000);
  }
  return DEFAULT_HOME_DESTINATION;
}

function detectWebGLSupport(): boolean {
  try {
    const canvas = document.createElement('canvas');
    return Boolean(canvas.getContext('webgl2') || canvas.getContext('webgl'));
  } catch {
    return false;
  }
}

function createCategoryMarkerDataUrl(
  shape: 'iss' | 'starlink' | 'debris' | 'selected' | 'partner',
): string {
  const size = 40;
  const canvas = document.createElement('canvas');
  canvas.width = size;
  canvas.height = size;
  const ctx = canvas.getContext('2d');
  if (!ctx) return '';

  const c = size / 2;
  ctx.clearRect(0, 0, size, size);

  if (shape === 'selected') {
    ctx.fillStyle = 'rgba(255, 255, 255, 0.94)';
    ctx.beginPath();
    ctx.arc(c, c, 14, 0, Math.PI * 2);
    ctx.fill();

    ctx.strokeStyle = DAYLIGHT.gold;
    ctx.lineWidth = 3.2;
    ctx.beginPath();
    ctx.arc(c, c, 12.2, 0, Math.PI * 2);
    ctx.stroke();

    ctx.fillStyle = DAYLIGHT.text;
    ctx.beginPath();
    ctx.arc(c, c, 4.8, 0, Math.PI * 2);
    ctx.fill();
    return canvas.toDataURL('image/png');
  }

  if (shape === 'partner') {
    ctx.fillStyle = 'rgba(255, 255, 255, 0.92)';
    ctx.beginPath();
    ctx.moveTo(c, c - 14);
    ctx.lineTo(c + 14, c);
    ctx.lineTo(c, c + 14);
    ctx.lineTo(c - 14, c);
    ctx.closePath();
    ctx.fill();

    ctx.strokeStyle = DAYLIGHT.critical;
    ctx.lineWidth = 2.8;
    ctx.beginPath();
    ctx.moveTo(c, c - 11.5);
    ctx.lineTo(c + 11.5, c);
    ctx.lineTo(c, c + 11.5);
    ctx.lineTo(c - 11.5, c);
    ctx.closePath();
    ctx.stroke();

    ctx.fillStyle = DAYLIGHT.text;
    ctx.beginPath();
    ctx.arc(c, c, 3.6, 0, Math.PI * 2);
    ctx.fill();
    return canvas.toDataURL('image/png');
  }

  if (shape === 'iss') {
    ctx.fillStyle = 'rgba(255, 255, 255, 0.9)';
    ctx.beginPath();
    ctx.arc(c, c, 13.5, 0, Math.PI * 2);
    ctx.fill();

    ctx.strokeStyle = SPACE_CATEGORY.iss.color;
    ctx.lineWidth = 2.6;
    ctx.beginPath();
    ctx.arc(c, c, 10, 0, Math.PI * 2);
    ctx.stroke();

    ctx.beginPath();
    ctx.moveTo(c - 15, c);
    ctx.lineTo(c - 6, c);
    ctx.moveTo(c + 6, c);
    ctx.lineTo(c + 15, c);
    ctx.moveTo(c, c - 15);
    ctx.lineTo(c, c - 6);
    ctx.moveTo(c, c + 6);
    ctx.lineTo(c, c + 15);
    ctx.stroke();

    ctx.fillStyle = SPACE_CATEGORY.iss.color;
    ctx.beginPath();
    ctx.arc(c, c, 3.4, 0, Math.PI * 2);
    ctx.fill();
    return canvas.toDataURL('image/png');
  }

  if (shape === 'starlink') {
    ctx.beginPath();
    ctx.moveTo(c, c - 10);
    ctx.lineTo(c + 9, c + 7.5);
    ctx.lineTo(c - 9, c + 7.5);
    ctx.closePath();
    ctx.strokeStyle = 'rgba(255, 255, 255, 0.9)';
    ctx.lineWidth = 4.2;
    ctx.stroke();

    ctx.fillStyle = 'rgba(47, 75, 192, 0.25)';
    ctx.strokeStyle = SPACE_CATEGORY.starlink.color;
    ctx.lineWidth = 2.2;
    ctx.fill();
    ctx.stroke();
    return canvas.toDataURL('image/png');
  }

  ctx.strokeStyle = 'rgba(255, 255, 255, 0.92)';
  ctx.lineWidth = 4.4;
  ctx.beginPath();
  ctx.moveTo(c - 7.5, c - 7.5);
  ctx.lineTo(c + 7.5, c + 7.5);
  ctx.moveTo(c + 7.5, c - 7.5);
  ctx.lineTo(c - 7.5, c + 7.5);
  ctx.stroke();

  ctx.strokeStyle = SPACE_CATEGORY.debris.color;
  ctx.lineWidth = 2.4;
  ctx.beginPath();
  ctx.moveTo(c - 7, c - 7);
  ctx.lineTo(c + 7, c + 7);
  ctx.moveTo(c + 7, c - 7);
  ctx.lineTo(c - 7, c + 7);
  ctx.stroke();
  return canvas.toDataURL('image/png');
}

function gcrsToFixedCartesian3(posKm: CartesianPosition, timestampUtc: string): Cartesian3 | null {
  if (!Number.isFinite(posKm.x_km) || !Number.isFinite(posKm.y_km) || !Number.isFinite(posKm.z_km)) {
    return null;
  }
  const ms = Date.parse(timestampUtc);
  if (Number.isFinite(ms)) {
    try {
      const jd = JulianDate.fromDate(new Date(ms));
      const icrfToFixed = Transforms.computeIcrfToFixedMatrix(jd);
      if (icrfToFixed) {
        const inertialMeters = new Cartesian3(posKm.x_km * 1000, posKm.y_km * 1000, posKm.z_km * 1000);
        return Matrix3.multiplyByVector(icrfToFixed, inertialMeters, new Cartesian3());
      }
    } catch {
      // Fallback to analytic GMST transform below
    }
  }
  const ecef = gcrsKmToEcefMeters(posKm, timestampUtc);
  return ecef ? new Cartesian3(ecef.x, ecef.y, ecef.z) : null;
}

function buildFixedOrbitSegments(coords: Cartesian3[]): Cartesian3[][] {
  const segments: Cartesian3[][] = [];
  let current: Cartesian3[] = [];
  for (const pt of coords) {
    if (current.length > 0) {
      const prev = current[current.length - 1]!;
      const dist = Cartesian3.distance(prev, pt);
      if (dist > 6_000_000) {
        if (current.length >= 2) segments.push(current);
        current = [];
      }
    }
    current.push(pt);
  }
  if (current.length >= 2) segments.push(current);
  return segments;
}

function cameraDestinationAboveCartesian(viewer: Viewer, point: Cartesian3, extraAltMeters: number): Cartesian3 | null {
  try {
    const carto = viewer.scene.globe.ellipsoid.cartesianToCartographic(point);
    if (!carto) return null;
    return Cartesian3.fromRadians(carto.longitude, carto.latitude, Math.max(carto.height, 400_000) + extraAltMeters);
  } catch {
    return null;
  }
}

const isStarStageVariant = (variant: GlobeViewVariant) =>
  variant === 'observatory' || variant === 'encounter' || variant === 'maneuver';

export function CesiumGlobe({
  positions = [],
  trajectory,
  secondaryTrajectory,
  encounterEvent,
  encounterOffsetMinutes = 0,
  maneuverSimulation,
  landingProgress = 0,
  viewVariant = 'observatory',
  className = '',
}: CesiumGlobeProps) {
  const containerRef = useRef<HTMLDivElement | null>(null);
  const creditRef = useRef<HTMLDivElement | null>(null);
  const viewerRef = useRef<Viewer | null>(null);
  const baseLayerRef = useRef<ImageryLayer | null>(null);
  const overlayLayerRef = useRef<ImageryLayer | null>(null);
  const nightLayerRef = useRef<ImageryLayer | null>(null);
  const gridLayerRef = useRef<ImageryLayer | null>(null);
  const billboardsRef = useRef<BillboardCollection | null>(null);
  const billboardMapRef = useRef<Map<number, Billboard>>(new Map());
  const billboardMetaRef = useRef<Array<{ bb: Billboard; baseAlpha: number }>>([]);
  const catalogPointsRef = useRef<PointPrimitiveCollection | null>(null);
  const catalogPointMapRef = useRef<Map<number, PointPrimitive>>(new Map());
  const catalogPointMetaRef = useRef<Array<{ pt: PointPrimitive; baseColor: Color; baseAlpha: number }>>([]);
  const hybridIconAtlasRef = useRef<Record<HybridIconKey, string> | null>(null);
  const modelEntriesRef = useRef<
    Map<
      number,
      {
        model: Model | null;
        loading: boolean;
        ready: boolean;
        failed: boolean;
        category: 'iss' | 'starlink';
        token: number;
      }
    >
  >(new Map());
  const modelTokenSeqRef = useRef<number>(0);
  const lodTierMapRef = useRef<Map<number, LodRepresentationTier>>(new Map());
  const activeLodObjectsRef = useRef<
    Array<{
      noradId: number;
      category: SatelliteCategory;
      isSelected: boolean;
      isSecondary: boolean;
      cart: Cartesian3;
    }>
  >([]);
  const refreshHybridLodRef = useRef<() => void>(() => {});
  const labelMapRef = useRef<Map<number, Label>>(new Map());
  const lodRafIdRef = useRef<number>(0);
  const scratchModelMatrixRef = useRef<Matrix4>(new Matrix4());
  const landingCatalogAlphaRef = useRef<number>(viewVariant === 'landing' ? 0 : 1);
  const landingTargetRef = useRef<number>(landingProgress);
  const landingSmoothedRef = useRef<number>(landingProgress);
  const wakeLandingLoopRef = useRef<() => void>(() => {});
  const markerAtlasRef = useRef<Record<SatelliteCategory | 'selected' | 'partner', string> | null>(
    null,
  );
  const specialPointsRef = useRef<PointPrimitiveCollection | null>(null);
  const nadirPointRef = useRef<PointPrimitive | null>(null);
  const labelsRef = useRef<LabelCollection | null>(null);
  const polylinesRef = useRef<PolylineCollection | null>(null);
  const nadirLinesRef = useRef<PolylineCollection | null>(null);
  const landingLinesRef = useRef<PolylineCollection | null>(null);
  const landingPointsRef = useRef<PointPrimitiveCollection | null>(null);
  const posByIdRef = useRef<Map<number, OrbitalPosition>>(new Map());
  const selectRef = useRef<(noradId: number | null) => void>(() => {});
  const selectedNoradRef = useRef<number | null>(null);
  const secondaryNoradRef = useRef<number | null>(null);
  const setSecondaryRef = useRef<(noradId: number | null) => void>(() => {});
  const viewVariantRef = useRef<GlobeViewVariant>(viewVariant);
  const prevVariantRef = useRef<GlobeViewVariant>(viewVariant);
  const selectedCartesianRef = useRef<Cartesian3 | null>(null);

  const [hovered, setHovered] = useState<HoverReadout | null>(null);
  const [webglError, setWebglError] = useState<string | null>(() =>
    detectWebGLSupport() ? null : 'WebGL is unavailable in this browser or graphics context.',
  );

  const {
    selectedNoradId,
    selectSatellite,
    secondaryNoradId,
    setSecondaryNoradId,
    conjunctionContext,
    categoryVisibility,
    showLabels,
    showTrajectory,
    showNadirTracks,
    globeLighting,
    globeStyle,
    trackSelected,
    flyToCounter,
    cameraResetCounter,
    cameraPreset,
    cameraPresetCounter,
    clockMode,
    isPlaying,
    simulationTimeMs,
    landingProgressRef,
    subscribeLandingProgress,
  } = useMissionControl();

  const effectivePlaybackTimeMs =
    clockMode === 'playback' || clockMode === 'realtime' ? simulationTimeMs : 0;
  const simulationTimeRef = useRef<number>(simulationTimeMs);
  simulationTimeRef.current = simulationTimeMs;

  selectRef.current = selectSatellite;
  selectedNoradRef.current = selectedNoradId;
  secondaryNoradRef.current = secondaryNoradId;
  setSecondaryRef.current = setSecondaryNoradId;
  viewVariantRef.current = viewVariant;

  useEffect(() => {
    const container = containerRef.current;
    if (!container || webglError) return undefined;

    let destroyed = false;
    let viewer: Viewer | null = null;
    let handler: ScreenSpaceEventHandler | null = null;
    let resizeObserver: ResizeObserver | null = null;
    let onCameraChanged: (() => void) | null = null;

    const onContextLost = (ev: Event) => {
      ev.preventDefault();
      setWebglError('WebGL graphics context was lost. Telemetry and catalog remain accessible.');
    };

    try {
      viewer = new Viewer(container, {
        baseLayer: false,
        terrainProvider: new EllipsoidTerrainProvider(),
        creditContainer: creditRef.current ?? undefined,
        animation: false,
        timeline: false,
        baseLayerPicker: false,
        geocoder: false,
        homeButton: false,
        infoBox: false,
        navigationHelpButton: false,
        sceneModePicker: false,
        selectionIndicator: false,
        fullscreenButton: false,
        vrButton: false,
        shouldAnimate: false,
        requestRenderMode: true,
        maximumRenderTimeChange: Number.POSITIVE_INFINITY,
      });

      if (destroyed) {
        viewer.destroy();
        return undefined;
      }

      // 4. Sharpen rendering: capped DPR & MSAA
      viewer.resolutionScale = Math.min(window.devicePixelRatio || 1, 2);

      const starStage = isStarStageVariant(viewVariant);
      const scene = viewer.scene;
      scene.backgroundColor = Color.fromCssColorString(starStage ? '#000000' : DAYLIGHT.bg);
      scene.globe.baseColor = Color.fromCssColorString(DAYLIGHT.earthOcean);
      scene.globe.enableLighting = globeLighting;
      scene.globe.atmosphereLightIntensity = starStage ? 10.0 : 9.0;
      scene.globe.depthTestAgainstTerrain = false;
      scene.globe.showGroundAtmosphere = true;

      if (scene.msaaSamples !== undefined) {
        scene.msaaSamples = 4;
      }

      // Black rounded space stage with stars only for globe workspaces (Orbital Picture, Conjunctions, Maneuvers)
      if (scene.skyBox) {
        scene.skyBox.show = starStage;
      }
      if (scene.sun) scene.sun.show = false;
      if (scene.moon) scene.moon.show = false;
      if (scene.fog) {
        scene.fog.enabled = true;
        scene.fog.density = 0.00004;
      }
      if (scene.skyAtmosphere) {
        scene.skyAtmosphere.show = true;
        scene.skyAtmosphere.hueShift = 0.0;
        scene.skyAtmosphere.saturationShift = starStage ? 0.0 : -0.15;
        scene.skyAtmosphere.brightnessShift = starStage ? 0.0 : 0.22;
      }

      // Disable bloom on light background so crisp ink outlines and text never wash out
      try {
        scene.highDynamicRange = false;
        if (scene.postProcessStages?.bloom) {
          scene.postProcessStages.bloom.enabled = false;
        }
      } catch {
        // Post-process stage optional
      }

      markerAtlasRef.current = {
        iss: createCategoryMarkerDataUrl('iss'),
        starlink: createCategoryMarkerDataUrl('starlink'),
        payload: createCategoryMarkerDataUrl('starlink'),
        debris: createCategoryMarkerDataUrl('debris'),
        selected: createCategoryMarkerDataUrl('selected'),
        partner: createCategoryMarkerDataUrl('partner'),
      };
      hybridIconAtlasRef.current = createHybridSpacecraftAtlas();

      const catalogPoints = scene.primitives.add(new PointPrimitiveCollection());
      const billboards = scene.primitives.add(new BillboardCollection());
      const specialPoints = scene.primitives.add(new PointPrimitiveCollection());
      const labels = scene.primitives.add(new LabelCollection());
      const polylines = scene.primitives.add(new PolylineCollection());
      const nadirLines = scene.primitives.add(new PolylineCollection());
      const landingLines = scene.primitives.add(new PolylineCollection());
      const landingPoints = scene.primitives.add(new PointPrimitiveCollection());

      viewerRef.current = viewer;
      catalogPointsRef.current = catalogPoints;
      catalogPointMapRef.current.clear();
      billboardsRef.current = billboards;
      specialPointsRef.current = specialPoints;
      labelsRef.current = labels;
      polylinesRef.current = polylines;
      nadirLinesRef.current = nadirLines;
      landingLinesRef.current = landingLines;
      landingPointsRef.current = landingPoints;
      billboardMapRef.current.clear();
      modelEntriesRef.current.clear();
      lodTierMapRef.current.clear();

      viewer.camera.percentageChanged = 0.08;
      onCameraChanged = () => {
        if (destroyed || !viewer || viewer.isDestroyed() || lodRafIdRef.current !== 0) return;
        lodRafIdRef.current = window.requestAnimationFrame(() => {
          lodRafIdRef.current = 0;
          if (!destroyed && !viewer?.isDestroyed()) {
            refreshHybridLodRef.current();
          }
        });
      };
      viewer.camera.changed.addEventListener(onCameraChanged);

      viewer.camera.setView({
        destination:
          viewVariant === 'landing'
            ? Cartesian3.fromDegrees(SIBERIA_COLLISION_LON - 10, 55, 6_800_000)
            : viewVariant === 'compact'
              ? Cartesian3.fromDegrees(10, 20, 17_500_000)
              : DEFAULT_HOME_DESTINATION,
      });
      scene.canvas.style.cursor = viewVariant === 'landing' ? 'default' : 'grab';

      TileMapServiceImageryProvider.fromUrl(buildModuleUrl('Assets/Textures/NaturalEarthII'))
        .then((provider) => {
          if (destroyed || !viewer || viewer.isDestroyed()) return;
          const base = viewer.imageryLayers.addImageryProvider(provider, 0);
          baseLayerRef.current = base;
          base.brightness = globeStyle === 'tactical' ? 1.24 : 1.08;
          base.contrast = globeStyle === 'tactical' ? 0.92 : 1.04;
          base.saturation = globeStyle === 'tactical' ? 0.2 : 0.92;
          base.gamma = 1.02;
          viewer.scene.requestRender();
        })
        .catch(() => {
          if (!destroyed && viewer && !viewer.isDestroyed()) {
            viewer.scene.requestRender();
          }
        });

      const gridProvider = new GridImageryProvider({
        cells: 6,
        color: Color.fromCssColorString(DAYLIGHT.cobalt).withAlpha(0.16),
        glowColor: Color.TRANSPARENT,
        backgroundColor: Color.TRANSPARENT,
        glowWidth: 0,
      });
      gridLayerRef.current = viewer.imageryLayers.addImageryProvider(gridProvider);

      handler = new ScreenSpaceEventHandler(scene.canvas);
      handler.setInputAction(() => {
        if (viewVariantRef.current === 'landing') return;
        scene.canvas.style.cursor = 'grabbing';
      }, ScreenSpaceEventType.LEFT_DOWN);
      handler.setInputAction(() => {
        scene.canvas.style.cursor = viewVariantRef.current === 'landing' ? 'default' : 'grab';
      }, ScreenSpaceEventType.LEFT_UP);

      handler.setInputAction((movement: { position: Cartesian2 }) => {
        if (!viewer || viewer.isDestroyed() || viewVariantRef.current === 'landing') return;
        const picked = viewer.scene.pick(movement.position);
        if (picked && typeof picked === 'object' && 'primitive' in picked) {
          const prim = (picked as { primitive?: { id?: unknown } }).primitive;
          if (prim && typeof prim.id === 'number') {
            if (viewVariantRef.current === 'observatory' && prim.id === selectedNoradRef.current) {
              selectRef.current(null);
            } else {
              selectRef.current(prim.id);
            }
            return;
          }
        }
        if (
          viewVariantRef.current === 'observatory' &&
          (selectedNoradRef.current !== null || secondaryNoradRef.current !== null)
        ) {
          selectRef.current(null);
          setSecondaryRef.current(null);
        }
      }, ScreenSpaceEventType.LEFT_CLICK);

      handler.setInputAction((movement: { endPosition: Cartesian2 }) => {
        if (!viewer || viewer.isDestroyed() || viewVariantRef.current === 'landing') {
          setHovered((prev) => (prev ? null : prev));
          return;
        }
        const picked = viewer.scene.pick(movement.endPosition);
        if (picked && typeof picked === 'object' && 'primitive' in picked) {
          const prim = (picked as { primitive?: { id?: unknown } }).primitive;
          if (prim && typeof prim.id === 'number') {
            const sat = posByIdRef.current.get(prim.id);
            if (sat) {
              scene.canvas.style.cursor = 'pointer';
              setHovered({
                name: sat.object_name,
                noradId: sat.norad_cat_id,
                category: sat.category,
                altitudeKm: sat.geographic.altitude_km,
                x: movement.endPosition.x,
                y: movement.endPosition.y,
              });
              return;
            }
          }
        }
        scene.canvas.style.cursor = 'grab';
        setHovered((prev) => (prev ? null : prev));
      }, ScreenSpaceEventType.MOUSE_MOVE);

      scene.canvas.addEventListener('webglcontextlost', onContextLost);

      resizeObserver = new ResizeObserver(() => {
        if (viewer && !viewer.isDestroyed()) {
          viewer.resize();
          viewer.scene.requestRender();
        }
      });
      resizeObserver.observe(container);
    } catch (err) {
      const msg = err instanceof Error ? err.message : 'Failed to initialize CesiumJS 3D globe.';
      setWebglError(msg);
      if (viewer && !viewer.isDestroyed()) {
        viewer.destroy();
      }
      return undefined;
    }

    return () => {
      destroyed = true;
      modelTokenSeqRef.current += 1;
      if (lodRafIdRef.current !== 0) {
        window.cancelAnimationFrame(lodRafIdRef.current);
        lodRafIdRef.current = 0;
      }
      resizeObserver?.disconnect();
      if (handler && !handler.isDestroyed()) {
        handler.destroy();
      }
      if (viewer && !viewer.isDestroyed()) {
        if (onCameraChanged) {
          viewer.camera.changed.removeEventListener(onCameraChanged);
        }
        viewer.scene.canvas.removeEventListener('webglcontextlost', onContextLost);
        for (const entry of modelEntriesRef.current.values()) {
          if (entry.model && !entry.model.isDestroyed()) {
            viewer.scene.primitives.remove(entry.model);
          }
        }
        viewer.destroy();
      }
      viewerRef.current = null;
      overlayLayerRef.current = null;
      nightLayerRef.current = null;
      gridLayerRef.current = null;
      catalogPointsRef.current = null;
      catalogPointMapRef.current.clear();
      catalogPointMetaRef.current = [];
      billboardsRef.current = null;
      billboardMapRef.current.clear();
      billboardMetaRef.current = [];
      markerAtlasRef.current = null;
      hybridIconAtlasRef.current = null;
      modelEntriesRef.current.clear();
      lodTierMapRef.current.clear();
      activeLodObjectsRef.current = [];
      specialPointsRef.current = null;
      nadirPointRef.current = null;
      labelsRef.current = null;
      polylinesRef.current = null;
      nadirLinesRef.current = null;
      landingLinesRef.current = null;
      landingPointsRef.current = null;
      baseLayerRef.current = null;
    };
  }, [webglError]);

  // Smooth transition when entering Orbital Picture from continuous Landing scene
  useEffect(() => {
    const viewer = viewerRef.current;
    const prev = prevVariantRef.current;
    prevVariantRef.current = viewVariant;
    if (!viewer || viewer.isDestroyed()) return;

    const controller = viewer.scene.screenSpaceCameraController;
    controller.enableInputs = viewVariant !== 'landing';

    const starStage = isStarStageVariant(viewVariant);
    viewer.scene.backgroundColor = Color.fromCssColorString(starStage ? '#000000' : DAYLIGHT.bg);
    if (viewer.scene.skyBox) {
      viewer.scene.skyBox.show = starStage;
    }
    viewer.scene.globe.atmosphereLightIntensity = starStage ? 10.0 : 9.0;
    if (viewer.scene.skyAtmosphere) {
      viewer.scene.skyAtmosphere.saturationShift = starStage ? 0.0 : -0.15;
      viewer.scene.skyAtmosphere.brightnessShift = starStage ? 0.0 : 0.22;
    }

    if (prev === 'landing' && viewVariant === 'observatory') {
      const wasNearEnd = landingSmoothedRef.current > 0.88;
      viewer.camera.lookAtTransform(Matrix4.IDENTITY);
      const target = selectedCartesianRef.current;
      const dest = target
        ? cameraDestinationAboveCartesian(viewer, target, 7_600_000) ?? DEFAULT_HOME_DESTINATION
        : DEFAULT_HOME_DESTINATION;
      viewer.camera.flyTo({
        destination: dest,
        duration: wasNearEnd ? 0.55 : 1.0,
        easingFunction: EasingFunction.QUADRATIC_IN_OUT,
      });
      viewer.scene.requestRender();
    }
  }, [viewVariant]);

  // 3. Local high-res Blue Marble (day) and Black Marble (night city lights) imagery layers
  useEffect(() => {
    const viewer = viewerRef.current;
    if (!viewer || viewer.isDestroyed()) return;

    let cancelled = false;

    if (overlayLayerRef.current) {
      viewer.imageryLayers.remove(overlayLayerRef.current, true);
      overlayLayerRef.current = null;
    }
    if (nightLayerRef.current) {
      viewer.imageryLayers.remove(nightLayerRef.current, true);
      nightLayerRef.current = null;
    }

    const applyLocalTextures = async () => {
      if (globeStyle === 'offline') {
        if (baseLayerRef.current) {
          baseLayerRef.current.brightness = 1.08;
          baseLayerRef.current.contrast = 1.04;
          baseLayerRef.current.saturation = 0.92;
          baseLayerRef.current.gamma = 1.02;
        }
        if (gridLayerRef.current) gridLayerRef.current.show = false;
        viewer.scene.requestRender();
        return;
      }

      if (baseLayerRef.current) {
        if (globeStyle === 'tactical') {
          baseLayerRef.current.brightness = 1.24;
          baseLayerRef.current.contrast = 0.92;
          baseLayerRef.current.saturation = 0.2;
          baseLayerRef.current.gamma = 1.1;
        } else {
          baseLayerRef.current.brightness = 1.08;
          baseLayerRef.current.contrast = 1.04;
          baseLayerRef.current.saturation = 0.94;
          baseLayerRef.current.gamma = 1.02;
        }
      }

      try {
        const dayProvider = await SingleTileImageryProvider.fromUrl('/earth/blue-marble.jpg', {
          rectangle: Rectangle.MAX_VALUE,
          credit: new Credit('NASA Earth Observatory'),
        });
        if (!cancelled && !viewer.isDestroyed()) {
          const dayLayer = viewer.imageryLayers.addImageryProvider(dayProvider, 1);
          dayLayer.brightness = globeStyle === 'tactical' ? 1.22 : 1.14;
          dayLayer.contrast = globeStyle === 'tactical' ? 0.9 : 1.04;
          dayLayer.saturation = globeStyle === 'tactical' ? 0.22 : 0.95;
          dayLayer.gamma = 1.04;
          dayLayer.dayAlpha = 1.0;
          dayLayer.nightAlpha = globeLighting ? 0.16 : 1.0;
          overlayLayerRef.current = dayLayer;
        }
      } catch {
        // Retain local NaturalEarthII base layer cleanly
      }

      if (globeLighting) {
        try {
          const nightProvider = await SingleTileImageryProvider.fromUrl('/earth/black-marble.jpg', {
            rectangle: Rectangle.MAX_VALUE,
            credit: new Credit('NASA Black Marble'),
          });
          if (!cancelled && !viewer.isDestroyed()) {
            const nightLayer = viewer.imageryLayers.addImageryProvider(nightProvider, 2);
            nightLayer.dayAlpha = 0.0;
            nightLayer.nightAlpha = 0.9;
            nightLayer.brightness = 1.2;
            nightLayer.contrast = 1.08;
            nightLayerRef.current = nightLayer;
          }
        } catch {
          // Night lights optional when absent
        }
      }

      if (gridLayerRef.current) {
        gridLayerRef.current.show = globeStyle === 'tactical';
      }
      if (!cancelled && !viewer.isDestroyed()) {
        viewer.scene.requestRender();
      }
    };

    void applyLocalTextures();

    return () => {
      cancelled = true;
    };
  }, [globeStyle, globeLighting]);

  // 2. Globe lighting & UTC clock sync
  useEffect(() => {
    const viewer = viewerRef.current;
    if (!viewer || viewer.isDestroyed()) return;
    viewer.scene.globe.enableLighting = globeLighting;
    viewer.scene.globe.showGroundAtmosphere = true;
    viewer.scene.maximumRenderTimeChange = isPlaying || trackSelected ? 0 : Number.POSITIVE_INFINITY;
    viewer.clock.currentTime = JulianDate.fromDate(new Date(simulationTimeMs));
    if (overlayLayerRef.current) {
      overlayLayerRef.current.nightAlpha = globeLighting ? 0.16 : 1.0;
    }
    if (nightLayerRef.current) {
      nightLayerRef.current.show = globeLighting;
      nightLayerRef.current.nightAlpha = globeLighting ? 0.9 : 0.0;
    }
    viewer.scene.requestRender();
  }, [globeLighting, simulationTimeMs, isPlaying, trackSelected]);

  // 7. Release camera lock cleanly when trackSelected turns off
  useEffect(() => {
    const viewer = viewerRef.current;
    if (!viewer || viewer.isDestroyed()) return;
    if (!trackSelected) {
      viewer.camera.lookAtTransform(Matrix4.IDENTITY);
      viewer.scene.requestRender();
    }
  }, [trackSelected]);

  useEffect(() => {
    const viewer = viewerRef.current;
    if (!viewer || viewer.isDestroyed() || cameraResetCounter === 0) return;
    viewer.camera.lookAtTransform(Matrix4.IDENTITY);
    viewer.camera.flyTo({
      destination: DEFAULT_HOME_DESTINATION,
      duration: 0.65,
    });
    viewer.scene.requestRender();
  }, [cameraResetCounter]);

  useEffect(() => {
    const viewer = viewerRef.current;
    if (!viewer || viewer.isDestroyed() || flyToCounter === 0 || viewVariantRef.current === 'landing') return;
    const target = selectedCartesianRef.current;
    if (!target) return;
    viewer.camera.lookAtTransform(Matrix4.IDENTITY);
    const dest = cameraDestinationAboveCartesian(viewer, target, 7_600_000);
    if (!dest) return;
    viewer.camera.flyTo({
      destination: dest,
      duration: 0.85,
    });
    viewer.scene.requestRender();
  }, [flyToCounter]);

  useEffect(() => {
    const viewer = viewerRef.current;
    if (!viewer || viewer.isDestroyed() || cameraPresetCounter === 0) return;
    viewer.camera.lookAtTransform(Matrix4.IDENTITY);
    viewer.camera.flyTo({
      destination: getPresetCameraDestination(cameraPreset, simulationTimeRef.current),
      duration: 0.9,
    });
    viewer.scene.requestRender();
  }, [cameraPreset, cameraPresetCounter]);

  // Landing 4-screen scroll-driven continuous Cesium scene:
  // Pre-allocated GPU primitives, C1 Catmull-Rom orbital spline, and frame-rate-independent damping loop
  useEffect(() => {
    const viewer = viewerRef.current;
    const landingLines = landingLinesRef.current;
    const landingPoints = landingPointsRef.current;
    const billboards = billboardsRef.current;
    if (!viewer || viewer.isDestroyed() || !landingLines || !landingPoints) return undefined;

    landingLines.removeAll();
    landingPoints.removeAll();

    if (viewVariant !== 'landing') {
      landingCatalogAlphaRef.current = 1;
      if (billboards) {
        billboards.show = true;
      }
      viewer.scene.requestRender();
      return undefined;
    }

    const IMPACT_T_MIN = -0.36;
    const IMPACT_T_MAX = 0.22;
    const IMPACT_FRAC = -IMPACT_T_MIN / (IMPACT_T_MAX - IMPACT_T_MIN);

    const iridiumArc = sampleInclinedArcThroughSiberia(86.4, IMPACT_T_MIN, IMPACT_T_MAX, 96);
    const cosmosArc = sampleInclinedArcThroughSiberia(-74.0, IMPACT_T_MIN, IMPACT_T_MAX, 96);
    const screenNominalArc = sampleInclinedArcThroughSiberia(48.0, -0.45, 0.55, 96, 15_000);
    const screenHazardArc = sampleInclinedArcThroughSiberia(-42.0, -0.45, 0.55, 96, 22_000);
    const maneuverAvoidArc = sampleInclinedArcThroughSiberia(54.5, -0.1, 0.55, 72, 165_000);

    const cobaltBase = Color.fromCssColorString(DAYLIGHT.cobalt);
    const debrisBase = Color.fromCssColorString(DAYLIGHT.debris);
    const goldBase = Color.fromCssColorString(DAYLIGHT.gold);
    const criticalBase = Color.fromCssColorString(DAYLIGHT.critical);
    const whiteOutline = Color.fromCssColorString('#FFFFFF');

    const iridiumLine: Polyline = landingLines.add({
      positions: iridiumArc,
      width: 2.5,
      material: makeOutlineMaterial(DAYLIGHT.cobalt, 0.92),
    });
    const cosmosLine: Polyline = landingLines.add({
      positions: cosmosArc,
      width: 2.5,
      material: makeOutlineMaterial(DAYLIGHT.debris, 0.92),
    });

    const screenNominalLine: Polyline = landingLines.add({
      positions: screenNominalArc,
      width: 2.4,
      show: false,
      material: makeOutlineMaterial(DAYLIGHT.text, 0.9),
    });
    const screenHazardLine: Polyline = landingLines.add({
      positions: screenHazardArc,
      width: 2.4,
      show: false,
      material: makeOutlineMaterial(DAYLIGHT.critical, 0.9),
    });
    const maneuverAvoidLine: Polyline = landingLines.add({
      positions: maneuverAvoidArc,
      width: 3.0,
      show: false,
      material: makeOutlineMaterial(DAYLIGHT.primaryAction, 0.95),
    });
    const burnNodePoint: PointPrimitive = landingPoints.add({
      position: maneuverAvoidArc[0]!,
      color: goldBase,
      outlineColor: whiteOutline,
      outlineWidth: 2,
      pixelSize: 10,
      show: false,
    });

    const iridiumPoint: PointPrimitive = landingPoints.add({
      position: iridiumArc[0]!,
      color: cobaltBase.withAlpha(0.95),
      pixelSize: 10,
      outlineWidth: 2,
      outlineColor: whiteOutline,
    });
    const cosmosPoint: PointPrimitive = landingPoints.add({
      position: cosmosArc[0]!,
      color: debrisBase.withAlpha(0.95),
      pixelSize: 10,
      outlineWidth: 2,
      outlineColor: whiteOutline,
    });
    const collisionHalo: PointPrimitive = landingPoints.add({
      position: Cartesian3.fromDegrees(SIBERIA_COLLISION_LON, SIBERIA_COLLISION_LAT, COLLISION_ALT_M),
      color: criticalBase.withAlpha(0),
      pixelSize: 12,
      show: false,
    });

    const fragmentRig = FRAGMENT_SEEDS.map((frag) => {
      const sign = frag.phase >= 0 ? 1 : -1;
      const arc = sampleInclinedArcThroughSiberia(frag.az, 0, sign * (0.28 + frag.speed * 0.36), 18, frag.altOffset);
      const line: Polyline = landingLines.add({
        positions: arc,
        width: 1.5,
        show: false,
        material: makeOutlineMaterial(DAYLIGHT.debris, 0, 0.5),
      });
      const point: PointPrimitive = landingPoints.add({
        position: arc[0]!,
        color: goldBase.withAlpha(0),
        outlineColor: whiteOutline,
        outlineWidth: 1,
        pixelSize: 6,
        show: false,
      });
      return { arc, line, point };
    });

    const scratchDir = new Cartesian3();
    const scratchCamDest = new Cartesian3();
    const scratchPos = new Cartesian3();
    const scratchColor = new Color();
    let lastAppliedCatalogAlpha = -1;

    const renderLandingFrame = (s: number) => {
      if (viewer.isDestroyed()) return;

      const dest = evaluateLandingCameraDestination(viewer, s, selectedCartesianRef.current, scratchDir, scratchCamDest);
      viewer.camera.setView({ destination: dest });

      // Moment 1 & 2 (0.00 -> 0.42): Historical 2009 collision & breakup dispersion
      const illustrationAlpha = 0.94 * (1 - smoothstep(0.32, 0.48, s));
      const lineVisible = illustrationAlpha > 0.01;
      iridiumLine.show = lineVisible;
      cosmosLine.show = lineVisible;
      const irCol = iridiumLine.material?.uniforms?.color as Color | undefined;
      if (irCol) irCol.alpha = illustrationAlpha;
      const coCol = cosmosLine.material?.uniforms?.color as Color | undefined;
      if (coCol) coCol.alpha = illustrationAlpha;

      const collideT = smoothstep(0, 0.16, s);
      const markerAlpha = illustrationAlpha * (1 - smoothstep(0.16, 0.24, s));
      const markerVisible = markerAlpha > 0.01;
      const approachFrac = 0.05 + (IMPACT_FRAC - 0.05) * collideT;

      iridiumPoint.show = markerVisible;
      cosmosPoint.show = markerVisible;
      if (markerVisible) {
        iridiumPoint.position = lerpCartesianArray(iridiumArc, approachFrac, scratchPos);
        iridiumPoint.color = Color.fromAlpha(cobaltBase, markerAlpha, scratchColor);
        cosmosPoint.position = lerpCartesianArray(cosmosArc, approachFrac, scratchPos);
        cosmosPoint.color = Color.fromAlpha(debrisBase, markerAlpha, scratchColor);
      }

      const glowAlpha = smoothstep(0.1, 0.17, s) * (1 - smoothstep(0.2, 0.34, s)) * 0.9;
      collisionHalo.show = glowAlpha > 0.01;
      if (collisionHalo.show) {
        collisionHalo.pixelSize = 8 + 16 * smoothstep(0.11, 0.18, s);
        collisionHalo.color = Color.fromAlpha(criticalBase, glowAlpha, scratchColor);
      }

      const spreadK = smoothstep(0.15, 0.4, s);
      const fragAlpha = smoothstep(0.15, 0.24, s) * (1 - smoothstep(0.36, 0.5, s)) * 0.9;
      const fragVisible = fragAlpha > 0.01;
      for (const frag of fragmentRig) {
        frag.line.show = fragVisible;
        frag.point.show = fragVisible;
        if (fragVisible) {
          const fc = frag.line.material?.uniforms?.color as Color | undefined;
          if (fc) fc.alpha = fragAlpha * 0.65;
          frag.point.position = lerpCartesianArray(frag.arc, spreadK, scratchPos);
          frag.point.color = Color.fromAlpha(goldBase, fragAlpha, scratchColor);
        }
      }

      // Moment 3 (0.34 -> 1.00): Real tracked API catalog appears over Daylight globe
      const catalogAlpha = smoothstep(0.32, 0.5, s);
      landingCatalogAlphaRef.current = catalogAlpha;
      const catPts = catalogPointsRef.current;
      if (catPts) {
        catPts.show = catalogAlpha > 0.01;
      }
      if (billboards) {
        billboards.show = catalogAlpha > 0.01;
        if (catalogAlpha > 0.01 && Math.abs(catalogAlpha - lastAppliedCatalogAlpha) > 0.002) {
          lastAppliedCatalogAlpha = catalogAlpha;
          for (const entry of billboardMetaRef.current) {
            entry.bb.color = Color.fromAlpha(Color.WHITE, entry.baseAlpha * catalogAlpha, scratchColor);
          }
          for (const pEntry of catalogPointMetaRef.current) {
            pEntry.pt.color = Color.fromAlpha(pEntry.baseColor, pEntry.baseAlpha * catalogAlpha, scratchColor);
          }
        }
      }

      // Moment 4-6 (0.50 -> 0.92): Predict close approaches, rank risk, and test hypothetical avoidance bend
      const screenWorkflowAlpha = smoothstep(0.5, 0.6, s) * (1 - smoothstep(0.88, 0.96, s));
      const workflowVisible = screenWorkflowAlpha > 0.01;
      screenNominalLine.show = workflowVisible;
      screenHazardLine.show = workflowVisible;
      const snCol = screenNominalLine.material?.uniforms?.color as Color | undefined;
      if (snCol) snCol.alpha = screenWorkflowAlpha * 0.9;
      const shCol = screenHazardLine.material?.uniforms?.color as Color | undefined;
      if (shCol) shCol.alpha = screenWorkflowAlpha * (0.45 + 0.5 * smoothstep(0.66, 0.74, s));

      const avoidAlpha = smoothstep(0.76, 0.84, s) * (1 - smoothstep(0.9, 0.98, s));
      maneuverAvoidLine.show = avoidAlpha > 0.01;
      burnNodePoint.show = avoidAlpha > 0.01;
      const avCol = maneuverAvoidLine.material?.uniforms?.color as Color | undefined;
      if (avCol) avCol.alpha = avoidAlpha * 0.95;
      burnNodePoint.color = Color.fromAlpha(goldBase, avoidAlpha, scratchColor);
    };

    const initialTarget = landingProgressRef.current;
    landingTargetRef.current = initialTarget;
    landingSmoothedRef.current = initialTarget;
    renderLandingFrame(initialTarget);
    viewer.scene.requestRender();

    let rafId = 0;
    let lastFrameMs = performance.now();

    const tick = (nowMs: number) => {
      rafId = 0;
      if (viewer.isDestroyed() || viewVariantRef.current !== 'landing') return;

      const dt = Math.min(0.05, Math.max(0.001, (nowMs - lastFrameMs) / 1000));
      lastFrameMs = nowMs;

      const target = landingTargetRef.current;
      const cur = landingSmoothedRef.current;
      const diff = target - cur;

      if (Math.abs(diff) <= 0.0002) {
        landingSmoothedRef.current = target;
        renderLandingFrame(target);
        viewer.scene.requestRender();
        return;
      }

      const next = cur + diff * (1 - Math.exp(-9.0 * dt));
      landingSmoothedRef.current = next;
      renderLandingFrame(next);
      viewer.scene.requestRender();
      rafId = window.requestAnimationFrame(tick);
    };

    const wakeLoop = () => {
      if (rafId !== 0 || viewer.isDestroyed() || viewVariantRef.current !== 'landing') return;
      lastFrameMs = performance.now();
      rafId = window.requestAnimationFrame(tick);
    };

    wakeLandingLoopRef.current = wakeLoop;
    const unsubscribe = subscribeLandingProgress((nextTarget) => {
      landingTargetRef.current = nextTarget;
      wakeLoop();
    });

    return () => {
      unsubscribe();
      wakeLandingLoopRef.current = () => {};
      if (rafId !== 0) {
        window.cancelAnimationFrame(rafId);
      }
      if (!viewer.isDestroyed()) {
        landingLines.removeAll();
        landingPoints.removeAll();
      }
    };
  }, [viewVariant, webglError, landingProgressRef, subscribeLandingProgress]);

  useEffect(() => {
    if (viewVariant !== 'landing') return;
    landingTargetRef.current = Math.min(1, Math.max(0, landingProgress));
    wakeLandingLoopRef.current();
  }, [viewVariant, landingProgress]);

  // 5. Hybrid 3-level LOD: Level 1 points (all/debris), Level 2 spacecraft icons (ISS/Starlink), Level 3 GLB models (max 2 selected/tracked)
  useEffect(() => {
    const viewer = viewerRef.current;
    const catalogPoints = catalogPointsRef.current;
    const billboards = billboardsRef.current;
    const hybridAtlas = hybridIconAtlasRef.current;
    const labels = labelsRef.current;
    const specialPoints = specialPointsRef.current;
    if (!viewer || viewer.isDestroyed() || !catalogPoints || !billboards || !hybridAtlas || !labels || !specialPoints) {
      return;
    }

    const ptMap = catalogPointMapRef.current;
    const bbMap = billboardMapRef.current;
    const modelEntries = modelEntriesRef.current;
    const tierMap = lodTierMapRef.current;
    const nextPointMeta: Array<{ pt: PointPrimitive; baseColor: Color; baseAlpha: number }> = [];
    const nextBbMeta: Array<{ bb: Billboard; baseAlpha: number }> = [];
    const nextPosById = new Map<number, OrbitalPosition>();
    const activeIds = new Set<number>();
    const activeBbIds = new Set<number>();
    const activeLodList: Array<{
      noradId: number;
      category: SatelliteCategory;
      isSelected: boolean;
      isSecondary: boolean;
      cart: Cartesian3;
    }> = [];

    const landingCatalogAlpha = viewVariant === 'landing' ? landingCatalogAlphaRef.current : 1;
    catalogPoints.show = landingCatalogAlpha > 0.01;
    billboards.show = viewVariant !== 'landing' && landingCatalogAlpha > 0.01;

    const playbackOverride = resolveTrajectorySampleForClock(
      trajectory,
      selectedNoradId,
      clockMode,
      effectivePlaybackTimeMs,
    );

    let selectedCartesian: Cartesian3 | null = null;
    let selectedGroundCartesian: Cartesian3 | null = null;
    labels.removeAll();
    const labelMap = labelMapRef.current;
    labelMap.clear();

    for (const item of positions) {
      nextPosById.set(item.norad_cat_id, item);

      const isSelected = item.norad_cat_id === selectedNoradId;
      const isSecondary = item.norad_cat_id === secondaryNoradId;
      if (viewVariant !== 'observatory' && viewVariant !== 'landing' && !isSelected && !isSecondary) continue;
      if (viewVariant === 'observatory' && !categoryVisibility[item.category] && !isSelected && !isSecondary) continue;

      const geo = isSelected && playbackOverride ? playbackOverride.geographic : item.geographic;
      const pt = toCesiumDegreesPoint(geo);
      if (!pt) continue;

      const cart = Cartesian3.fromDegrees(pt.longitudeDeg, pt.latitudeDeg, pt.altitudeMeters);
      activeIds.add(item.norad_cat_id);
      if (item.category !== 'debris' || isSelected || isSecondary) {
        activeLodList.push({
          noradId: item.norad_cat_id,
          category: item.category,
          isSelected,
          isSecondary,
          cart,
        });
      }

      if (isSelected) {
        selectedCartesian = cart;
        selectedGroundCartesian = Cartesian3.fromDegrees(pt.longitudeDeg, pt.latitudeDeg, 200);
      }

      const baseCss = isSelected
        ? DAYLIGHT.gold
        : isSecondary
          ? DAYLIGHT.critical
          : SPACE_CATEGORY[item.category].color;
      const baseColor = Color.fromCssColorString(baseCss);
      const baseAlpha = isSelected || isSecondary || item.category === 'iss' ? 1.0 : 0.72;
      const ptColor = Color.fromAlpha(baseColor, baseAlpha * landingCatalogAlpha);
      const pixelSize = isSelected ? 8.0 : isSecondary ? 7.0 : item.category === 'iss' ? 6.5 : 3.6;

      let existingPt = ptMap.get(item.norad_cat_id);
      if (!existingPt) {
        existingPt = catalogPoints.add({
          id: item.norad_cat_id,
          position: cart,
          color: ptColor,
          pixelSize,
          outlineColor: isSelected || isSecondary ? Color.WHITE : Color.TRANSPARENT,
          outlineWidth: isSelected || isSecondary ? 1.5 : 0,
        });
        ptMap.set(item.norad_cat_id, existingPt);
      } else {
        existingPt.position = cart;
        existingPt.color = ptColor;
        existingPt.pixelSize = pixelSize;
        existingPt.outlineColor = isSelected || isSecondary ? Color.WHITE : Color.TRANSPARENT;
        existingPt.outlineWidth = isSelected || isSecondary ? 1.5 : 0;
      }
      nextPointMeta.push({ pt: existingPt, baseColor, baseAlpha });

      // Level 2 billboards: only created for non-debris spacecraft or selected/secondary highlights
      if (item.category !== 'debris' || isSelected || isSecondary) {
        activeBbIds.add(item.norad_cat_id);
        const image = isSelected
          ? hybridAtlas.selected
          : isSecondary
            ? hybridAtlas.partner
            : item.category === 'iss'
              ? hybridAtlas.iss
              : hybridAtlas.starlink;
        const scale = isSelected ? 0.84 : isSecondary ? 0.78 : item.category === 'iss' ? 0.72 : 0.54;
        const bbColor = Color.WHITE.withAlpha(baseAlpha * landingCatalogAlpha);

        let existingBb = bbMap.get(item.norad_cat_id);
        if (!existingBb) {
          existingBb = billboards.add({
            id: item.norad_cat_id,
            position: cart,
            image,
            scale,
            color: bbColor,
            scaleByDistance: new NearFarScalar(600_000, 1.15, 18_000_000, 0.75),
          });
          bbMap.set(item.norad_cat_id, existingBb);
        } else {
          existingBb.position = cart;
          existingBb.image = image;
          existingBb.scale = scale;
          existingBb.color = bbColor;
        }
        nextBbMeta.push({ bb: existingBb, baseAlpha });
      }

      if (viewVariant !== 'landing' && showLabels && (isSelected || isSecondary || item.category === 'iss')) {
        const curTier = tierMap.get(item.norad_cat_id) ?? 'point';
        const lblOff = resolveLabelPixelOffset(curTier, item.category, isSelected, isSecondary);
        const lbl = labels.add({
          id: item.norad_cat_id,
          position: cart,
          text: isSecondary ? `Partner: ${item.object_name}` : `${item.object_name}`,
          font: isSelected || isSecondary ? '600 14px "Instrument Sans", sans-serif' : '500 14px "Instrument Sans", sans-serif',
          fillColor: isSecondary
            ? Color.fromCssColorString(DAYLIGHT.critical)
            : isSelected
              ? Color.fromCssColorString(DAYLIGHT.gold)
              : Color.fromCssColorString(DAYLIGHT.text),
          outlineColor: Color.fromCssColorString('#FFFFFF'),
          outlineWidth: 4,
          style: LabelStyle.FILL_AND_OUTLINE,
          horizontalOrigin: HorizontalOrigin.LEFT,
          verticalOrigin: VerticalOrigin.CENTER,
          pixelOffset: new Cartesian2(lblOff.x, lblOff.y),
          disableDepthTestDistance: 0,
        });
        labelMap.set(item.norad_cat_id, lbl);
      }
    }

    if (viewVariant !== 'landing' && showNadirTracks && selectedCartesian && selectedGroundCartesian) {
      if (!nadirPointRef.current) {
        nadirPointRef.current = specialPoints.add({
          position: selectedGroundCartesian,
          color: Color.fromCssColorString(DAYLIGHT.gold).withAlpha(0.95),
          pixelSize: 6.5,
          outlineWidth: 2,
          outlineColor: Color.fromCssColorString('#FFFFFF'),
        });
      } else {
        nadirPointRef.current.position = selectedGroundCartesian;
        nadirPointRef.current.show = true;
      }
    } else if (nadirPointRef.current) {
      nadirPointRef.current.show = false;
    }

    catalogPointMetaRef.current = nextPointMeta;
    billboardMetaRef.current = nextBbMeta;
    posByIdRef.current = nextPosById;
    selectedCartesianRef.current = selectedCartesian;
    activeLodObjectsRef.current = activeLodList;

    for (const [id, prim] of ptMap.entries()) {
      if (!activeIds.has(id)) {
        catalogPoints.remove(prim);
        ptMap.delete(id);
        tierMap.delete(id);
      }
    }
    for (const [id, prim] of bbMap.entries()) {
      if (!activeBbIds.has(id)) {
        billboards.remove(prim);
        bbMap.delete(id);
      }
    }

    const applyHybridLod = () => {
      if (viewer.isDestroyed()) return;
      const camPos = viewer.camera.positionWC;
      const curVariant = viewVariantRef.current;

      const modelCandidates = activeLodObjectsRef.current
        .filter((o) => o.isSelected || o.isSecondary)
        .map((o) => ({
          noradId: o.noradId,
          category: o.category,
          isSelected: o.isSelected,
          isSecondary: o.isSecondary,
          cameraDistanceMeters: Cartesian3.distance(camPos, o.cart),
        }));
      const eligibleModelSet = new Set(selectEligibleModelIds(modelCandidates, MAX_SIMULTANEOUS_3D_MODELS));

      // Remove and destroy any 3D models no longer in the eligible <=2 slots
      for (const [id, entry] of modelEntries.entries()) {
        if (!eligibleModelSet.has(id) || !activeIds.has(id)) {
          entry.token = ++modelTokenSeqRef.current;
          if (entry.model && !entry.model.isDestroyed()) {
            viewer.scene.primitives.remove(entry.model);
          }
          modelEntries.delete(id);
        }
      }

      for (const obj of activeLodObjectsRef.current) {
        const camDist = Cartesian3.distance(camPos, obj.cart);
        const prevTier = tierMap.get(obj.noradId);
        const modelAllowed = eligibleModelSet.has(obj.noradId);
        const spec = getModelSpecForCategory(obj.category);

        let mEntry = modelEntries.get(obj.noradId);
        const wantsModelRange =
          prevTier === 'model' ? camDist <= LOD_MODEL_EXIT_METERS : camDist <= LOD_MODEL_ENTER_METERS;
        if (modelAllowed && spec && wantsModelRange && curVariant !== 'landing') {
          if (!mEntry && (obj.category === 'iss' || obj.category === 'starlink')) {
            const token = ++modelTokenSeqRef.current;
            mEntry = {
              model: null,
              loading: true,
              ready: false,
              failed: false,
              category: obj.category,
              token,
            };
            modelEntries.set(obj.noradId, mEntry);
            const targetId = obj.noradId;
            const targetCart = obj.cart;
            Model.fromGltfAsync({
              url: spec.url,
              modelMatrix: Transforms.eastNorthUpToFixedFrame(targetCart),
              scale: spec.baseScale,
              minimumPixelSize: spec.minimumPixelSize,
              maximumScale: spec.maximumScale,
              id: targetId,
            })
              .then((loadedModel) => {
                const current = modelEntries.get(targetId);
                if (viewer.isDestroyed() || !current || current.token !== token) {
                  if (!loadedModel.isDestroyed()) {
                    loadedModel.destroy();
                  }
                  return;
                }
                loadedModel.show = false;
                viewer.scene.primitives.add(loadedModel);
                current.model = loadedModel;
                current.loading = false;
                current.ready = true;
                refreshHybridLodRef.current();
              })
              .catch(() => {
                const current = modelEntries.get(targetId);
                if (current && current.token === token) {
                  current.loading = false;
                  current.ready = false;
                  current.failed = true;
                  refreshHybridLodRef.current();
                }
              });
          } else if (mEntry?.ready && mEntry.model && !mEntry.model.isDestroyed()) {
            mEntry.model.modelMatrix = Transforms.eastNorthUpToFixedFrame(
              obj.cart,
              undefined,
              scratchModelMatrixRef.current,
            );
          }
        }

        const tier = resolveObjectLodTier({
          category: obj.category,
          isSelected: obj.isSelected,
          isSecondary: obj.isSecondary,
          cameraDistanceMeters: camDist,
          previousTier: prevTier,
          modelAllowed,
          modelReady: Boolean(mEntry?.ready && mEntry.model && !mEntry.model.isDestroyed()),
          modelFailed: Boolean(mEntry?.failed),
          viewVariant: curVariant,
        });

        if (prevTier !== tier) {
          tierMap.set(obj.noradId, tier);

          const ptPrim = ptMap.get(obj.noradId);
          if (ptPrim) ptPrim.show = tier === 'point';

          const bbPrim = bbMap.get(obj.noradId);
          if (bbPrim) bbPrim.show = tier === 'billboard';

          if (mEntry?.model && !mEntry.model.isDestroyed()) {
            mEntry.model.show = tier === 'model';
          }

          const lblPrim = labelMapRef.current.get(obj.noradId);
          if (lblPrim) {
            const off = resolveLabelPixelOffset(tier, obj.category, obj.isSelected, obj.isSecondary);
            lblPrim.pixelOffset = new Cartesian2(off.x, off.y);
          }
        }
      }

      viewer.scene.requestRender();
    };

    refreshHybridLodRef.current = applyHybridLod;
    applyHybridLod();

    if (viewVariant !== 'landing' && trackSelected && selectedCartesian) {
      viewer.camera.lookAt(selectedCartesian, new HeadingPitchRange(0, -0.58, 2_700_000));
    }

    viewer.scene.requestRender();
  }, [
    positions,
    categoryVisibility,
    selectedNoradId,
    secondaryNoradId,
    showLabels,
    showNadirTracks,
    trackSelected,
    clockMode,
    effectivePlaybackTimeMs,
    trajectory,
    viewVariant,
  ]);

  // 6. Orbits, ground tracks, conjunction scrubber, and maneuver divergence
  useEffect(() => {
    const viewer = viewerRef.current;
    const polylines = polylinesRef.current;
    const nadirLines = nadirLinesRef.current;
    const specialPoints = specialPointsRef.current;
    if (!viewer || viewer.isDestroyed() || !polylines || !nadirLines || !specialPoints) return;

    polylines.removeAll();
    nadirLines.removeAll();
    specialPoints.removeAll();
    nadirPointRef.current = null;

    if (viewVariant === 'landing') {
      viewer.scene.requestRender();
      return;
    }

    const addSgp4Arc = (traj: OrbitPredictionResponse | undefined, colorHex: string, alpha: number, width: number) => {
      if (!traj) return;
      const segments = segmentTrajectoryForGlobe(traj.trajectory, traj.step_seconds);
      for (const seg of segments) {
        const coords = seg.map((pt) => Cartesian3.fromDegrees(pt.longitudeDeg, pt.latitudeDeg, pt.altitudeMeters));
        polylines.add({
          positions: coords,
          width,
          material: makeOutlineMaterial(colorHex, alpha),
        });
      }
    };

    if (viewVariant === 'maneuver' && maneuverSimulation) {
      const convertSamples = (samples: { timestamps_utc: string[]; positions_gcrs_km: CartesianPosition[] }) => {
        const out: Cartesian3[] = [];
        for (let i = 0; i < samples.positions_gcrs_km.length; i += 1) {
          const ts = samples.timestamps_utc[i];
          const pos = samples.positions_gcrs_km[i];
          if (!ts || !pos) continue;
          const pt = gcrsToFixedCartesian3(pos, ts);
          if (pt) out.push(pt);
        }
        return out;
      };

      const baseCoords = convertSamples(maneuverSimulation.baseline_numerical_trajectory);
      const manCoords = convertSamples(maneuverSimulation.maneuvered_numerical_trajectory);

      for (const seg of buildFixedOrbitSegments(baseCoords)) {
        polylines.add({
          positions: seg,
          width: 2.2,
          material: makeOutlineMaterial(DAYLIGHT.text, 0.85),
        });
      }

      for (const seg of buildFixedOrbitSegments(manCoords)) {
        polylines.add({
          positions: seg,
          width: 3.2,
          material: makeOutlineMaterial(DAYLIGHT.primaryAction, 0.96),
        });
      }

      if (secondaryTrajectory) {
        addSgp4Arc(secondaryTrajectory, DAYLIGHT.critical, 0.88, 2.0);
      }

      const burnCart = gcrsToFixedCartesian3(
        maneuverSimulation.initial_post_maneuver_state.position_gcrs_km,
        maneuverSimulation.maneuver_time_utc,
      );
      if (burnCart) {
        specialPoints.add({
          position: burnCart,
          color: Color.fromCssColorString(DAYLIGHT.gold),
          pixelSize: 13,
          outlineWidth: 2,
          outlineColor: Color.fromCssColorString('#FFFFFF'),
        });
        const dest = cameraDestinationAboveCartesian(viewer, burnCart, 7_500_000);
        if (dest) {
          viewer.camera.flyTo({ destination: dest, duration: 0.75 });
        }
      }
      viewer.scene.requestRender();
      return;
    }

    if (viewVariant === 'encounter') {
      if (trajectory) addSgp4Arc(trajectory, DAYLIGHT.cobalt, 0.92, 2.5);
      if (secondaryTrajectory) addSgp4Arc(secondaryTrajectory, DAYLIGHT.critical, 0.9, 2.3);

      if (encounterEvent) {
        const tcaMs = Date.parse(encounterEvent.tca_utc);
        const scrubbedMs = Number.isFinite(tcaMs) ? tcaMs + encounterOffsetMinutes * 60_000 : null;

        const tcaPosA = gcrsToFixedCartesian3(encounterEvent.object_a.position_gcrs_km, encounterEvent.tca_utc);
        const tcaPosB = gcrsToFixedCartesian3(encounterEvent.object_b.position_gcrs_km, encounterEvent.tca_utc);

        let curPosA = tcaPosA;
        let curPosB = tcaPosB;

        if (scrubbedMs !== null && Math.abs(encounterOffsetMinutes) > 0.01) {
          const sampleA = trajectory
            ? interpolateTrajectorySample(trajectory.trajectory, scrubbedMs, trajectory.step_seconds)
            : null;
          const sampleB = secondaryTrajectory
            ? interpolateTrajectorySample(secondaryTrajectory.trajectory, scrubbedMs, secondaryTrajectory.step_seconds)
            : null;

          if (sampleA) {
            const ptA = toCesiumDegreesPoint(sampleA.geographic);
            if (ptA) curPosA = Cartesian3.fromDegrees(ptA.longitudeDeg, ptA.latitudeDeg, ptA.altitudeMeters);
          }
          if (sampleB) {
            const ptB = toCesiumDegreesPoint(sampleB.geographic);
            if (ptB) curPosB = Cartesian3.fromDegrees(ptB.longitudeDeg, ptB.latitudeDeg, ptB.altitudeMeters);
          }
        }

        if (tcaPosA && tcaPosB) {
          polylines.add({
            positions: [tcaPosA, tcaPosB],
            width: 3.2,
            material: makeOutlineMaterial(DAYLIGHT.gold, 0.98),
          });
        }

        if (curPosA) {
          specialPoints.add({
            position: curPosA,
            color: Color.fromCssColorString(DAYLIGHT.cobalt),
            pixelSize: 12,
            outlineWidth: 2,
            outlineColor: Color.fromCssColorString('#FFFFFF'),
          });
        }
        if (curPosB) {
          specialPoints.add({
            position: curPosB,
            color: Color.fromCssColorString(DAYLIGHT.critical),
            pixelSize: 12,
            outlineWidth: 2,
            outlineColor: Color.fromCssColorString('#FFFFFF'),
          });
        }

        if (Math.abs(encounterOffsetMinutes) < 0.05 && tcaPosA && tcaPosB) {
          const midpoint = Cartesian3.midpoint(tcaPosA, tcaPosB, new Cartesian3());
          const dest = cameraDestinationAboveCartesian(viewer, midpoint, 5_500_000);
          if (dest) {
            viewer.camera.flyTo({ destination: dest, duration: 0.7 });
          }
        }
      }
      viewer.scene.requestRender();
      return;
    }

    if (showTrajectory && trajectory && trajectory.norad_cat_id === selectedNoradId) {
      const pastSamples = trajectory.trajectory.filter((s) => Date.parse(s.timestamp_utc) <= simulationTimeMs);
      const futureSamples = trajectory.trajectory.filter((s) => Date.parse(s.timestamp_utc) >= simulationTimeMs);

      if (pastSamples.length >= 2) {
        for (const seg of segmentTrajectoryForGlobe(pastSamples, trajectory.step_seconds)) {
          polylines.add({
            positions: seg.map((pt) => Cartesian3.fromDegrees(pt.longitudeDeg, pt.latitudeDeg, pt.altitudeMeters)),
            width: 1.6,
            material: makeOutlineMaterial(DAYLIGHT.secondary, 0.55, 0.5),
          });
        }
      }
      if (futureSamples.length >= 2) {
        for (const seg of segmentTrajectoryForGlobe(futureSamples, trajectory.step_seconds)) {
          polylines.add({
            positions: seg.map((pt) => Cartesian3.fromDegrees(pt.longitudeDeg, pt.latitudeDeg, pt.altitudeMeters)),
            width: 2.8,
            material: makeOutlineMaterial(DAYLIGHT.text, 0.95, 0.85),
          });
        }
      }
    }

    if (showTrajectory && secondaryTrajectory && secondaryTrajectory.norad_cat_id === secondaryNoradId) {
      addSgp4Arc(secondaryTrajectory, DAYLIGHT.critical, 0.9, 2.2);
    }

    if (showNadirTracks && trajectory && trajectory.norad_cat_id === selectedNoradId) {
      for (const seg of segmentTrajectoryForGlobe(trajectory.trajectory, trajectory.step_seconds)) {
        nadirLines.add({
          positions: seg.map((pt) => Cartesian3.fromDegrees(pt.longitudeDeg, pt.latitudeDeg, 250)),
          width: 1.4,
          material: makeOutlineMaterial(DAYLIGHT.gold, 0.58, 0.5),
        });
      }
      const sel = selectedCartesianRef.current;
      if (sel) {
        const carto = viewer.scene.globe.ellipsoid.cartesianToCartographic(sel);
        if (carto) {
          const groundCart = Cartesian3.fromRadians(carto.longitude, carto.latitude, 200);
          nadirLines.add({
            positions: [sel, groundCart],
            width: 1.6,
            material: makeOutlineMaterial(DAYLIGHT.text, 0.65, 0.7),
          });
        }
      }
    }

    viewer.scene.requestRender();
  }, [
    trajectory,
    secondaryTrajectory,
    selectedNoradId,
    secondaryNoradId,
    showTrajectory,
    showNadirTracks,
    encounterEvent,
    encounterOffsetMinutes,
    maneuverSimulation,
    simulationTimeMs,
    viewVariant,
  ]);

  if (webglError) {
    return (
      <div
        role="alert"
        className={`flex flex-1 flex-col items-center justify-center bg-[#FFFFFF] p-8 text-center space-y-3 ${className}`}
      >
        <AlertTriangle className="h-7 w-7 text-[#946200]" aria-hidden="true" />
        <div className="max-w-md space-y-2">
          <h2 className="font-display text-xl font-semibold text-[#0B1220]">3D Earth view unavailable</h2>
          <p className="text-base text-[#3B4558]">{webglError}</p>
          <p className="text-sm text-[#3B4558]">
            Objects catalog, telemetry, conjunction screening, and maneuver modeling remain accessible.
          </p>
        </div>
      </div>
    );
  }

  const starStage = isStarStageVariant(viewVariant);

  return (
    <div
      className={cn(
        'relative flex-1 min-w-0 min-h-[300px]',
        starStage ? 'rounded-2xl overflow-hidden bg-[#000000] isolate' : 'bg-[#FFFFFF]',
        className,
      )}
    >
      <div ref={containerRef} className="absolute inset-0 h-full w-full" aria-label="Interactive 3D Earth visualization" />

      {viewVariant === 'observatory' && secondaryNoradId !== null ? (
        <div className="glass-popover absolute top-20 left-1/2 -translate-x-1/2 z-20 flex items-center gap-3 rounded-xl px-4 py-2 text-sm text-[#0B1220]">
          <span className="h-2.5 w-2.5 rounded-full bg-[#C81E4B]" aria-hidden="true" />
          <span className="tabular-nums">
            Conjunction pair: <strong>{selectedNoradId ?? '—'}</strong> and <strong>{secondaryNoradId}</strong>
            {conjunctionContext.eventId ? ` (${conjunctionContext.eventId.slice(0, 8)})` : ''}
          </span>
          <button
            type="button"
            onClick={() => setSecondaryNoradId(null)}
            aria-label="Clear secondary conjunction highlight"
            className="inline-flex items-center gap-1 rounded-lg border border-[#0B1220]/20 px-2.5 py-1 text-sm text-[#0B1220] hover:border-[#0B1220] cursor-pointer"
          >
            <X className="h-3.5 w-3.5" aria-hidden="true" />
            <span>Clear</span>
          </button>
        </div>
      ) : null}

      {viewVariant !== 'landing' && hovered ? (
        <div
          role="status"
          aria-live="off"
          style={{
            left: `${Math.min(hovered.x + 14, Math.max(12, (containerRef.current?.clientWidth ?? 400) - 270))}px`,
            top: `${Math.max(12, hovered.y - 60)}px`,
          }}
          className="glass-popover pointer-events-none absolute z-30 rounded-xl px-4 py-2.5 text-sm"
        >
          <div className="font-semibold text-[#0B1220]">{hovered.name}</div>
          <div className="mt-1 flex items-center gap-3 text-sm text-[#3B4558] tabular-nums">
            <span>{formatCategoryLabel(hovered.category)}</span>
            <span>NORAD {hovered.noradId}</span>
            <span>{hovered.altitudeKm.toFixed(1)} km</span>
          </div>
        </div>
      ) : null}

      {viewVariant === 'encounter' ? (
        <div className="glass-panel pointer-events-none absolute top-3 left-3 flex flex-wrap items-center gap-4 rounded-xl px-3.5 py-2 text-sm text-[#0B1220]">
          <span className="inline-flex items-center gap-1.5 font-medium">
            <span className="h-0.5 w-3.5 bg-[#2F4BC0]" aria-hidden="true" />
            Object A
          </span>
          <span className="inline-flex items-center gap-1.5 font-medium">
            <span className="h-0.5 w-3.5 bg-[#C81E4B]" aria-hidden="true" />
            Object B
          </span>
          <span className="inline-flex items-center gap-1.5 font-medium">
            <span className="h-0.5 w-3.5 bg-[#946200]" aria-hidden="true" />
            TCA miss chord
          </span>
        </div>
      ) : viewVariant === 'maneuver' ? (
        <div className="glass-panel pointer-events-none absolute top-3 left-3 flex flex-wrap items-center gap-4 rounded-xl px-3.5 py-2 text-sm text-[#0B1220]">
          <span className="inline-flex items-center gap-1.5 font-medium">
            <span className="h-0.5 w-3.5 bg-[#0B1220]" aria-hidden="true" />
            Baseline orbit
          </span>
          <span className="inline-flex items-center gap-1.5 font-medium">
            <span className="h-0.5 w-3.5 bg-[#0B7A5C]" aria-hidden="true" />
            Maneuvered DOP853
          </span>
          <span className="inline-flex items-center gap-1.5 font-medium">
            <span className="h-2.5 w-2.5 rounded-full bg-[#946200]" aria-hidden="true" />
            Burn point
          </span>
        </div>
      ) : null}

      <div
        ref={creditRef}
        className="kessler-cesium-credits pointer-events-auto absolute top-3 right-3 lg:top-auto lg:bottom-2 lg:right-3 z-10 max-w-[260px] truncate text-right"
      />
    </div>
  );
}
