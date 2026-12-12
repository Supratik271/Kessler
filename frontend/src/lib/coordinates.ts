import type {
  CartesianPosition,
  CartesianVelocity,
  GeographicPosition,
  OrbitPredictionResponse,
  TrajectorySample,
} from '@/types/api';

const EARTH_MU_KM3_S2 = 398600.4418;
const EARTH_EQUATORIAL_RADIUS_KM = 6378.137;

export interface EstimatedApsisKm {
  semiMajorAxisKm: number;
  perigeeAltitudeKm: number;
  apogeeAltitudeKm: number;
}

export interface CesiumDegreesPoint {
  longitudeDeg: number;
  latitudeDeg: number;
  altitudeMeters: number;
}

export interface InterpolatedGeographicState {
  geographic: GeographicPosition;
  speedKmS: number;
  timestampMs: number;
  isInterpolated: boolean;
}

export function isValidTimestampMs(iso: string | null | undefined): number | null {
  if (!iso) return null;
  const ms = Date.parse(iso);
  return Number.isFinite(ms) ? ms : null;
}

export function isValidGeographicPosition(geo: GeographicPosition | null | undefined): geo is GeographicPosition {
  if (!geo) return false;
  return (
    Number.isFinite(geo.latitude_deg) &&
    geo.latitude_deg >= -90 &&
    geo.latitude_deg <= 90 &&
    Number.isFinite(geo.longitude_deg) &&
    geo.longitude_deg >= -180 &&
    geo.longitude_deg <= 180 &&
    Number.isFinite(geo.altitude_km) &&
    geo.altitude_km >= -100 &&
    geo.altitude_km <= 200000
  );
}

function toMetersFromKm(km: number): number {
  return km * 1000;
}

export function toCesiumDegreesPoint(geo: GeographicPosition): CesiumDegreesPoint | null {
  if (!isValidGeographicPosition(geo)) return null;
  return {
    longitudeDeg: geo.longitude_deg,
    latitudeDeg: geo.latitude_deg,
    altitudeMeters: toMetersFromKm(geo.altitude_km),
  };
}

export function computeEstimatedApsisKm(
  meanMotionRevPerDay: number | null | undefined,
  eccentricity: number | null | undefined,
): EstimatedApsisKm | null {
  if (
    meanMotionRevPerDay === null ||
    meanMotionRevPerDay === undefined ||
    !Number.isFinite(meanMotionRevPerDay) ||
    meanMotionRevPerDay <= 0 ||
    eccentricity === null ||
    eccentricity === undefined ||
    !Number.isFinite(eccentricity) ||
    eccentricity < 0 ||
    eccentricity >= 1
  ) {
    return null;
  }
  const nRadPerSec = (meanMotionRevPerDay * 2 * Math.PI) / 86400;
  const semiMajorAxisKm = Math.cbrt(EARTH_MU_KM3_S2 / (nRadPerSec * nRadPerSec));
  const perigeeAltitudeKm = semiMajorAxisKm * (1 - eccentricity) - EARTH_EQUATORIAL_RADIUS_KM;
  const apogeeAltitudeKm = semiMajorAxisKm * (1 + eccentricity) - EARTH_EQUATORIAL_RADIUS_KM;
  if (!Number.isFinite(perigeeAltitudeKm) || !Number.isFinite(apogeeAltitudeKm)) {
    return null;
  }
  return {
    semiMajorAxisKm,
    perigeeAltitudeKm,
    apogeeAltitudeKm,
  };
}

export function segmentTrajectoryForGlobe(
  samples: readonly TrajectorySample[],
  stepSeconds: number,
): CesiumDegreesPoint[][] {
  const segments: CesiumDegreesPoint[][] = [];
  let current: CesiumDegreesPoint[] = [];
  let prevTimeMs: number | null = null;
  let prevLon: number | null = null;
  const maxGapMs = Math.max(stepSeconds, 1) * 1.5 * 1000;

  for (const sample of samples) {
    const tMs = isValidTimestampMs(sample.timestamp_utc);
    const pt = toCesiumDegreesPoint(sample.geographic);
    if (tMs === null || pt === null) {
      if (current.length >= 2) segments.push(current);
      current = [];
      prevTimeMs = null;
      prevLon = null;
      continue;
    }
    const hasTemporalGap = prevTimeMs !== null && (tMs - prevTimeMs > maxGapMs || tMs <= prevTimeMs);
    const crossesAntimeridian = prevLon !== null && Math.abs(pt.longitudeDeg - prevLon) > 180;
    if (hasTemporalGap || crossesAntimeridian) {
      if (current.length >= 2) segments.push(current);
      current = [];
    }
    current.push(pt);
    prevTimeMs = tMs;
    prevLon = pt.longitudeDeg;
  }

  if (current.length >= 2) {
    segments.push(current);
  }
  return segments;
}

export function interpolateTrajectorySample(
  samples: readonly TrajectorySample[],
  targetTimeMs: number,
  maxStepSeconds: number,
): InterpolatedGeographicState | null {
  if (!Number.isFinite(targetTimeMs) || samples.length === 0) return null;

  const valid: Array<{ sample: TrajectorySample; tMs: number }> = [];
  for (const s of samples) {
    const tMs = isValidTimestampMs(s.timestamp_utc);
    if (tMs !== null && isValidGeographicPosition(s.geographic)) {
      valid.push({ sample: s, tMs });
    }
  }
  if (valid.length === 0) return null;

  const first = valid[0];
  const last = valid[valid.length - 1];
  if (!first || !last) return null;
  if (targetTimeMs < first.tMs || targetTimeMs > last.tMs) {
    return null;
  }

  if (targetTimeMs === first.tMs) {
    return {
      geographic: first.sample.geographic,
      speedKmS: first.sample.velocity.speed_km_s,
      timestampMs: first.tMs,
      isInterpolated: false,
    };
  }

  const maxGapMs = Math.max(maxStepSeconds, 1) * 1.5 * 1000;
  for (let i = 0; i < valid.length - 1; i += 1) {
    const a = valid[i];
    const b = valid[i + 1];
    if (!a || !b) continue;
    if (targetTimeMs >= a.tMs && targetTimeMs <= b.tMs) {
      if (b.tMs - a.tMs > maxGapMs || b.tMs <= a.tMs) {
        return null;
      }
      if (targetTimeMs === a.tMs) {
        return {
          geographic: a.sample.geographic,
          speedKmS: a.sample.velocity.speed_km_s,
          timestampMs: a.tMs,
          isInterpolated: false,
        };
      }
      if (targetTimeMs === b.tMs) {
        return {
          geographic: b.sample.geographic,
          speedKmS: b.sample.velocity.speed_km_s,
          timestampMs: b.tMs,
          isInterpolated: false,
        };
      }
      const alpha = (targetTimeMs - a.tMs) / (b.tMs - a.tMs);
      let lonA = a.sample.geographic.longitude_deg;
      let lonB = b.sample.geographic.longitude_deg;
      if (Math.abs(lonB - lonA) > 180) {
        if (lonB > lonA) lonA += 360;
        else lonB += 360;
      }
      let lon = lonA + (lonB - lonA) * alpha;
      if (lon > 180) lon -= 360;
      if (lon < -180) lon += 360;
      const lat = a.sample.geographic.latitude_deg + (b.sample.geographic.latitude_deg - a.sample.geographic.latitude_deg) * alpha;
      const alt = a.sample.geographic.altitude_km + (b.sample.geographic.altitude_km - a.sample.geographic.altitude_km) * alpha;
      const spd = a.sample.velocity.speed_km_s + (b.sample.velocity.speed_km_s - a.sample.velocity.speed_km_s) * alpha;
      return {
        geographic: {
          latitude_deg: lat,
          longitude_deg: lon,
          altitude_km: alt,
        },
        speedKmS: spd,
        timestampMs: targetTimeMs,
        isInterpolated: true,
      };
    }
  }
  return null;
}

export function resolveTrajectorySampleForClock(
  trajectory: OrbitPredictionResponse | undefined,
  selectedNoradId: number | null,
  clockMode: 'realtime' | 'demonstration' | 'playback',
  simulationTimeMs: number,
): InterpolatedGeographicState | null {
  if (
    clockMode === 'demonstration' ||
    !trajectory ||
    selectedNoradId === null ||
    trajectory.norad_cat_id !== selectedNoradId
  ) {
    return null;
  }
  return interpolateTrajectorySample(trajectory.trajectory, simulationTimeMs, trajectory.step_seconds);
}

export function formatUtcTimestamp(isoOrMs: string | number | null | undefined): string {
  if (isoOrMs === null || isoOrMs === undefined) return 'Unavailable';
  const d = typeof isoOrMs === 'number' ? new Date(isoOrMs) : new Date(isoOrMs);
  if (!Number.isFinite(d.getTime())) return 'Invalid timestamp';
  return d.toISOString().replace('T', ' ').replace(/\.\d{3}Z$/, ' UTC');
}

export function gcrsKmToEcefMeters(
  posKm: CartesianPosition,
  timestampUtc: string,
): { x: number; y: number; z: number } | null {
  const ms = isValidTimestampMs(timestampUtc);
  if (
    ms === null ||
    !Number.isFinite(posKm.x_km) ||
    !Number.isFinite(posKm.y_km) ||
    !Number.isFinite(posKm.z_km)
  ) {
    return null;
  }
  const jdUt1 = ms / 86400000 + 2440587.5;
  const du = jdUt1 - 2451545.0;
  const theta = 2 * Math.PI * (0.7790572732640 + 1.00273781191135448 * du);
  const cosT = Math.cos(theta);
  const sinT = Math.sin(theta);
  const xM = posKm.x_km * 1000;
  const yM = posKm.y_km * 1000;
  const zM = posKm.z_km * 1000;
  return {
    x: cosT * xM + sinT * yM,
    y: -sinT * xM + cosT * yM,
    z: zM,
  };
}

export interface OsculatingElements {
  semiMajorAxisKm: number;
  eccentricity: number;
  inclinationDeg: number;
  periodMinutes: number;
  perigeeKm: number;
  apogeeKm: number;
  specificEnergyKm2S2: number;
}

export function computeOsculatingElementsFromGcrs(
  posKm: CartesianPosition,
  velKmS: CartesianVelocity,
): OsculatingElements | null {
  const r = Math.hypot(posKm.x_km, posKm.y_km, posKm.z_km);
  const v = Math.hypot(velKmS.vx_km_s, velKmS.vy_km_s, velKmS.vz_km_s);
  if (!Number.isFinite(r) || !Number.isFinite(v) || r <= 0) return null;

  const energy = (v * v) / 2 - EARTH_MU_KM3_S2 / r;
  if (!Number.isFinite(energy) || energy >= -1e-6) return null;

  const semiMajorAxisKm = -EARTH_MU_KM3_S2 / (2 * energy);
  const hx = posKm.y_km * velKmS.vz_km_s - posKm.z_km * velKmS.vy_km_s;
  const hy = posKm.z_km * velKmS.vx_km_s - posKm.x_km * velKmS.vz_km_s;
  const hz = posKm.x_km * velKmS.vy_km_s - posKm.y_km * velKmS.vx_km_s;
  const h = Math.hypot(hx, hy, hz);
  if (h <= 0) return null;

  const rDotV = posKm.x_km * velKmS.vx_km_s + posKm.y_km * velKmS.vy_km_s + posKm.z_km * velKmS.vz_km_s;
  const coeffA = (v * v - EARTH_MU_KM3_S2 / r) / EARTH_MU_KM3_S2;
  const coeffB = rDotV / EARTH_MU_KM3_S2;
  const ex = coeffA * posKm.x_km - coeffB * velKmS.vx_km_s;
  const ey = coeffA * posKm.y_km - coeffB * velKmS.vy_km_s;
  const ez = coeffA * posKm.z_km - coeffB * velKmS.vz_km_s;
  const eccentricity = Math.hypot(ex, ey, ez);

  const cosInc = Math.min(1, Math.max(-1, hz / h));
  const inclinationDeg = (Math.acos(cosInc) * 180) / Math.PI;
  const periodMinutes = (2 * Math.PI * Math.sqrt(Math.pow(semiMajorAxisKm, 3) / EARTH_MU_KM3_S2)) / 60;
  const perigeeKm = semiMajorAxisKm * (1 - eccentricity) - EARTH_EQUATORIAL_RADIUS_KM;
  const apogeeKm = semiMajorAxisKm * (1 + eccentricity) - EARTH_EQUATORIAL_RADIUS_KM;

  if (!Number.isFinite(semiMajorAxisKm) || !Number.isFinite(eccentricity)) return null;
  return {
    semiMajorAxisKm,
    eccentricity,
    inclinationDeg,
    periodMinutes,
    perigeeKm,
    apogeeKm,
    specificEnergyKm2S2: energy,
  };
}

export function formatCategoryLabel(category: string | null | undefined): string {
  if (category === 'iss') return 'ISS';
  if (category === 'starlink') return 'Starlink';
  if (category === 'payload') return 'Payload';
  if (category === 'debris') return 'Debris';
  return 'Object';
}

