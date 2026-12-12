import { useMemo, useState } from 'react';
import { useReducedMotion } from 'framer-motion';
import {
  Download,
  Search,
  ShieldAlert,
  X,
} from 'lucide-react';
import {
  Bar,
  BarChart,
  CartesianGrid,
  Cell,
  Legend,
  ResponsiveContainer,
  Scatter,
  ScatterChart,
  Tooltip,
  XAxis,
  YAxis,
  ZAxis,
} from 'recharts';
import { PageOrbitalBackdrop } from '@/components/ui/PageOrbitalBackdrop';
import { AnimatedCounter } from '@/components/ui/motion';
import { Badge, Button, Input, MetricReadout, Select } from '@/components/ui/primitives';
import { AIRGLOW_CATEGORY, DAYLIGHT } from '@/lib/airglow';
import {
  computeEstimatedApsisKm,
  formatCategoryLabel,
  isValidGeographicPosition,
} from '@/lib/coordinates';
import { cn } from '@/lib/utils';
import { useMissionControl } from '@/state/missionControlContext';
import type {
  OrbitalPosition,
  SatelliteCategory,
  SatelliteRecord,
  SatelliteSummaryResponse,
} from '@/types/api';

type RegimeFilter = 'all' | 'vleo' | 'core' | 'upper' | 'high';
type TableSort = 'altitude_desc' | 'altitude_asc' | 'inclination' | 'age' | 'norad';

interface EnrichedObject {
  record: SatelliteRecord;
  pos?: OrbitalPosition;
  altitudeKm: number | null;
  speedKmS: number | null;
  latitudeDeg: number | null;
  ageHours: number | null;
  perigeeKm: number | null;
  apogeeKm: number | null;
}

function matchesRegime(altKm: number | null, regime: RegimeFilter): boolean {
  if (regime === 'all') return true;
  if (altKm === null) return false;
  if (regime === 'vleo') return altKm < 450;
  if (regime === 'core') return altKm >= 450 && altKm < 650;
  if (regime === 'upper') return altKm >= 650 && altKm < 850;
  return altKm >= 850;
}

function matchesShellBin(altKm: number | null, binLabel: string | null): boolean {
  if (!binLabel) return true;
  if (altKm === null) return false;
  if (binLabel === '<350 km') return altKm < 350;
  if (binLabel === '350-450 km') return altKm >= 350 && altKm < 450;
  if (binLabel === '450-550 km') return altKm >= 450 && altKm < 550;
  if (binLabel === '550-650 km') return altKm >= 550 && altKm < 650;
  if (binLabel === '650-750 km') return altKm >= 650 && altKm < 750;
  if (binLabel === '750-850 km') return altKm >= 750 && altKm < 850;
  if (binLabel === '>850 km') return altKm >= 850;
  return true;
}

export function AnalyticsView({
  summary,
  satellites = [],
  positions = [],
  positionsByNorad,
}: {
  summary: SatelliteSummaryResponse | undefined;
  satellites: readonly SatelliteRecord[];
  positions: readonly OrbitalPosition[];
  positionsByNorad: ReadonlyMap<number, OrbitalPosition>;
}) {
  const {
    selectSatellite,
    setActiveTab,
    triggerFlyTo,
    latestScreening,
    latestRiskByEventId,
  } = useMissionControl();

  const [regimeFilter, setRegimeFilter] = useState<RegimeFilter>('all');
  const [categoryFilter, setCategoryFilter] = useState<'all' | SatelliteCategory>('all');
  const [selectedShellBin, setSelectedShellBin] = useState<string | null>(null);
  const [tableSearch, setTableSearch] = useState('');
  const [tableSort, setTableSort] = useState<TableSort>('altitude_desc');
  const prefersReduced = useReducedMotion();
  const animateCharts = !prefersReduced;

  const enriched = useMemo<EnrichedObject[]>(() => {
    return satellites.map((rec) => {
      const pos = positionsByNorad.get(rec.norad_cat_id);
      const geoValid = pos && isValidGeographicPosition(pos.geographic);
      const apsis = computeEstimatedApsisKm(rec.mean_motion, rec.eccentricity);
      return {
        record: rec,
        pos,
        altitudeKm: geoValid ? pos.geographic.altitude_km : null,
        speedKmS: pos?.velocity.speed_km_s ?? null,
        latitudeDeg: geoValid ? pos.geographic.latitude_deg : null,
        ageHours:
          pos?.orbital_element_age_seconds !== null && pos?.orbital_element_age_seconds !== undefined
            ? pos.orbital_element_age_seconds / 3600
            : null,
        perigeeKm: apsis?.perigeeAltitudeKm ?? null,
        apogeeKm: apsis?.apogeeAltitudeKm ?? null,
      };
    });
  }, [satellites, positionsByNorad]);

  const regimeCohort = useMemo(() => {
    return enriched.filter((item) => {
      if (categoryFilter !== 'all' && item.record.category !== categoryFilter) return false;
      return matchesRegime(item.altitudeKm, regimeFilter);
    });
  }, [enriched, categoryFilter, regimeFilter]);

  const cohort = useMemo(() => {
    if (!selectedShellBin) return regimeCohort;
    return regimeCohort.filter((item) => matchesShellBin(item.altitudeKm, selectedShellBin));
  }, [regimeCohort, selectedShellBin]);

  const stats = useMemo(() => {
    const alts = cohort.map((c) => c.altitudeKm).filter((v): v is number => v !== null).sort((a, b) => a - b);
    const speeds = cohort.map((c) => c.speedKmS).filter((v): v is number => v !== null);
    const ages = cohort.map((c) => c.ageHours).filter((v): v is number => v !== null).sort((a, b) => a - b);
    const validSgp4 = cohort.filter((c) => c.record.skyfield_valid).length;

    return {
      totalCohort: cohort.length,
      validSgp4,
      medianAlt: alts.length > 0 ? alts[Math.floor(alts.length / 2)]! : null,
      meanSpeed: speeds.length > 0 ? speeds.reduce((a, b) => a + b, 0) / speeds.length : null,
      medianAgeHours: ages.length > 0 ? ages[Math.floor(ages.length / 2)]! : null,
    };
  }, [cohort]);

  const shellHistogram = useMemo(() => {
    const bins = [
      { shell: '<350 km', iss: 0, starlink: 0, payload: 0, debris: 0 },
      { shell: '350-450 km', iss: 0, starlink: 0, payload: 0, debris: 0 },
      { shell: '450-550 km', iss: 0, starlink: 0, payload: 0, debris: 0 },
      { shell: '550-650 km', iss: 0, starlink: 0, payload: 0, debris: 0 },
      { shell: '650-750 km', iss: 0, starlink: 0, payload: 0, debris: 0 },
      { shell: '750-850 km', iss: 0, starlink: 0, payload: 0, debris: 0 },
      { shell: '>850 km', iss: 0, starlink: 0, payload: 0, debris: 0 },
    ];
    for (const item of regimeCohort) {
      if (item.altitudeKm === null) continue;
      const a = item.altitudeKm;
      const idx = a < 350 ? 0 : a < 450 ? 1 : a < 550 ? 2 : a < 650 ? 3 : a < 750 ? 4 : a < 850 ? 5 : 6;
      bins[idx]![item.record.category] += 1;
    }
    return bins;
  }, [regimeCohort]);

  const inclinationScatter = useMemo(() => {
    const iss: Array<{ noradId: number; name: string; altitudeKm: number; inclinationDeg: number }> = [];
    const starlink: typeof iss = [];
    const payload: typeof iss = [];
    const debris: typeof iss = [];
    for (const item of cohort) {
      const inc = item.record.inclination;
      if (item.altitudeKm === null || inc === null || inc === undefined || !Number.isFinite(inc)) continue;
      const pt = {
        noradId: item.record.norad_cat_id,
        name: item.record.object_name,
        altitudeKm: Number(item.altitudeKm.toFixed(1)),
        inclinationDeg: Number(inc.toFixed(2)),
      };
      if (item.record.category === 'iss') iss.push(pt);
      else if (item.record.category === 'starlink') starlink.push(pt);
      else if (item.record.category === 'payload') payload.push(pt);
      else debris.push(pt);
    }
    return { iss, starlink, payload, debris };
  }, [cohort]);

  const latSpeedScatter = useMemo(() => {
    return cohort
      .filter((c) => c.latitudeDeg !== null && c.speedKmS !== null)
      .map((c) => ({
        noradId: c.record.norad_cat_id,
        name: c.record.object_name,
        category: c.record.category,
        latitudeDeg: Number(c.latitudeDeg!.toFixed(2)),
        speedKmS: Number(c.speedKmS!.toFixed(3)),
        altitudeKm: Number((c.altitudeKm ?? 0).toFixed(1)),
      }));
  }, [cohort]);

  const ageDistribution = useMemo(() => {
    const buckets = [
      { label: '< 6h', count: 0 },
      { label: '6–24h', count: 0 },
      { label: '1–3d', count: 0 },
      { label: '3–7d', count: 0 },
      { label: '> 7d', count: 0 },
    ];
    for (const item of cohort) {
      if (item.ageHours === null) continue;
      const h = item.ageHours;
      const idx = h < 6 ? 0 : h < 24 ? 1 : h < 72 ? 2 : h < 168 ? 3 : 4;
      buckets[idx]!.count += 1;
    }
    return buckets;
  }, [cohort]);

  const filteredTableRows = useMemo(() => {
    const q = tableSearch.trim().toLowerCase();
    const list = cohort.filter((item) => {
      if (!q) return true;
      return item.record.object_name.toLowerCase().includes(q) || String(item.record.norad_cat_id).includes(q);
    });
    const sorted = [...list];
    sorted.sort((a, b) => {
      if (tableSort === 'altitude_desc') return (b.altitudeKm ?? -1) - (a.altitudeKm ?? -1);
      if (tableSort === 'altitude_asc') return (a.altitudeKm ?? 9e9) - (b.altitudeKm ?? 9e9);
      if (tableSort === 'inclination') return (b.record.inclination ?? -1) - (a.record.inclination ?? -1);
      if (tableSort === 'age') return (b.ageHours ?? -1) - (a.ageHours ?? -1);
      return a.record.norad_cat_id - b.record.norad_cat_id;
    });
    return sorted;
  }, [cohort, tableSearch, tableSort]);

  const screeningTiers = useMemo(() => {
    const evs = latestScreening?.events ?? [];
    if (evs.length === 0) return null;
    let critHigh = 0;
    for (const ev of evs) {
      const level = latestRiskByEventId[ev.event_id]?.risk_classification;
      if (level === 'CRITICAL' || level === 'HIGH') critHigh += 1;
    }
    return { total: evs.length, critHigh };
  }, [latestScreening, latestRiskByEventId]);

  const handleExportCsv = () => {
    const header = ['norad_cat_id', 'object_name', 'category', 'altitude_km', 'speed_km_s', 'inclination_deg', 'eccentricity', 'element_age_hours', 'epoch'];
    const lines = [
      header.join(','),
      ...filteredTableRows.map((item) =>
        [
          item.record.norad_cat_id,
          `"${item.record.object_name.replace(/"/g, '""')}"`,
          item.record.category,
          item.altitudeKm !== null ? item.altitudeKm.toFixed(3) : '',
          item.speedKmS !== null ? item.speedKmS.toFixed(4) : '',
          item.record.inclination !== null && item.record.inclination !== undefined ? item.record.inclination.toFixed(4) : '',
          item.record.eccentricity !== null && item.record.eccentricity !== undefined ? item.record.eccentricity.toFixed(6) : '',
          item.ageHours !== null ? item.ageHours.toFixed(2) : '',
          item.record.epoch ?? '',
        ].join(','),
      ),
    ];
    const blob = new Blob([lines.join('\n')], { type: 'text/csv;charset=utf-8;' });
    const url = URL.createObjectURL(blob);
    const link = document.createElement('a');
    link.href = url;
    link.download = `kessler-orbital-cohort-${regimeFilter}.csv`;
    link.click();
    URL.revokeObjectURL(url);
  };

  return (
    <div id="main-workspace" className="relative flex-1 airglow-canvas flex flex-col">
      <PageOrbitalBackdrop variant="analytics" />

      <div className="relative z-10 mx-auto flex w-full max-w-[1600px] flex-1 flex-col gap-6 px-4 py-6 md:px-8">
        {/* Frosted Analytics Command Bar */}
        <section className="glass-panel rounded-2xl overflow-hidden">
          <div className="px-6 py-6 grid grid-cols-1 lg:grid-cols-12 gap-6 items-end">
            <div className="lg:col-span-7 space-y-3.5">
              <div className="flex flex-wrap items-center gap-2.5">
                <h1 className="font-display text-2xl sm:text-3xl font-semibold tracking-tight text-[#0B1220]">
                  Orbital population atlas
                </h1>
                <Badge tone="neutral">{summary?.total_tracked ?? satellites.length} catalog records</Badge>
              </div>
              <p className="text-base leading-relaxed text-[#3B4558] max-w-2xl">
                Explore tracked objects across Low Earth Orbit altitude shells. Select any shell bar or orbital plot point to cross-filter distributions or inspect that object in 3D.
              </p>

              <div className="flex flex-wrap items-center gap-2.5 pt-1">
                <div role="group" aria-label="Altitude regime filter" className="inline-flex flex-wrap gap-1 rounded-2xl border border-[#0B1220]/16 bg-[#FFFFFF]/90 p-1">
                  {(
                    [
                      ['all', 'All LEO'],
                      ['vleo', '<450 km'],
                      ['core', '450–650 km'],
                      ['upper', '650–850 km'],
                      ['high', '>850 km'],
                    ] as Array<[RegimeFilter, string]>
                  ).map(([key, label]) => (
                    <button
                      key={key}
                      type="button"
                      aria-pressed={regimeFilter === key}
                      onClick={() => {
                        setRegimeFilter(key);
                        setSelectedShellBin(null);
                      }}
                      className={cn(
                        'glass-control-item min-h-12 px-3.5 py-2 text-base rounded-[14px] cursor-pointer',
                        regimeFilter === key ? 'glass-active-pill text-[#0B1220] font-semibold' : 'text-[#3B4558] hover:text-[#0B1220]',
                      )}
                    >
                      {label}
                    </button>
                  ))}
                </div>

                <div role="group" aria-label="Category breakdown filter" className="inline-flex flex-wrap gap-1 rounded-2xl border border-[#0B1220]/16 bg-[#FFFFFF]/90 p-1">
                  {(
                    [
                      ['all', 'All'],
                      ['iss', 'ISS'],
                      ['starlink', 'Starlink'],
                      ['payload', 'Payload'],
                      ['debris', 'Debris'],
                    ] as const
                  ).map(([key, label]) => (
                    <button
                      key={key}
                      type="button"
                      aria-pressed={categoryFilter === key}
                      onClick={() => setCategoryFilter(key)}
                      className={cn(
                        'glass-control-item min-h-12 px-3.5 py-2 text-base rounded-[14px] cursor-pointer',
                        categoryFilter === key ? 'glass-active-pill text-[#0B1220] font-semibold' : 'text-[#3B4558] hover:text-[#0B1220]',
                      )}
                    >
                      {label}
                    </button>
                  ))}
                </div>

                {selectedShellBin ? (
                  <Button variant="warning" onClick={() => setSelectedShellBin(null)}>
                    <span>Shell: {selectedShellBin}</span>
                    <X className="h-4 w-4" aria-hidden="true" />
                  </Button>
                ) : null}

                <Button
                  variant="primary"
                  size="md"
                  onClick={handleExportCsv}
                  disabled={filteredTableRows.length === 0}
                  title={filteredTableRows.length === 0 ? 'Adjust filters to include at least one object before exporting CSV' : 'Download filtered catalog rows as CSV'}
                >
                  <Download className="h-4 w-4" aria-hidden="true" />
                  <span>Export CSV</span>
                </Button>
              </div>
            </div>

            <div className="lg:col-span-5 grid grid-cols-2 gap-6 lg:border-l lg:border-[#0B1220]/12 lg:pl-7">
              <MetricReadout
                label="Cohort count"
                value={<AnimatedCounter value={stats.totalCohort} />}
                sublabel={`${stats.validSgp4} valid SGP4`}
                accent="default"
              />
              <MetricReadout
                label="Median altitude"
                value={stats.medianAlt !== null ? `${stats.medianAlt.toFixed(1)} km` : '—'}
                accent="amber"
              />
              <MetricReadout
                label="Mean velocity"
                value={stats.meanSpeed !== null ? `${stats.meanSpeed.toFixed(2)} km/s` : '—'}
                accent="periwinkle"
              />
              <MetricReadout
                label="Median epoch age"
                value={stats.medianAgeHours !== null ? `${stats.medianAgeHours.toFixed(1)} h` : '—'}
                accent="default"
              />
            </div>
          </div>
        </section>

        {/* Animated Linked Charts */}
        <div className="space-y-6">
          <div className="grid grid-cols-1 lg:grid-cols-12 gap-6">
            <section className="glass-panel rounded-2xl lg:col-span-5 p-6 space-y-3">
              <div>
                <h2 className="font-display text-lg font-semibold text-[#0B1220]">LEO altitude shells (km)</h2>
                <p className="text-base text-[#3B4558]">
                  Click any 100 km bar to cross-filter the regime scatter and catalog table.
                </p>
              </div>
              <div className="h-60 w-full">
                <ResponsiveContainer width="100%" height="100%">
                  <BarChart
                    data={shellHistogram}
                    margin={{ top: 8, right: 8, left: -10, bottom: 10 }}
                    onClick={(state) => {
                      const lbl = state?.activeLabel;
                      if (typeof lbl === 'string') {
                        setSelectedShellBin((cur) => (cur === lbl ? null : lbl));
                      }
                    }}
                    className="cursor-pointer"
                  >
                    <CartesianGrid stroke="rgba(11, 18, 32, 0.1)" strokeDasharray="3 3" vertical={false} />
                    <XAxis dataKey="shell" tick={{ fontSize: 14, fill: DAYLIGHT.secondary }} axisLine={false} tickLine={false} />
                    <YAxis tick={{ fontSize: 14, fill: DAYLIGHT.secondary }} axisLine={false} tickLine={false} />
                    <Tooltip
                      contentStyle={{
                        backgroundColor: DAYLIGHT.surface,
                        borderColor: 'rgba(11, 18, 32, 0.18)',
                        borderRadius: '10px',
                        color: DAYLIGHT.text,
                        fontSize: '14px',
                      }}
                    />
                    <Legend wrapperStyle={{ fontSize: '14px', color: DAYLIGHT.text }} />
                    <Bar dataKey="iss" name="ISS" stackId="a" fill={AIRGLOW_CATEGORY.iss.color} isAnimationActive={animateCharts} animationDuration={320} />
                    <Bar dataKey="starlink" name="Starlink" stackId="a" fill={AIRGLOW_CATEGORY.starlink.color} isAnimationActive={animateCharts} animationDuration={320} />
                    <Bar dataKey="payload" name="Payload" stackId="a" fill="#0B7A5C" isAnimationActive={false} />
                    <Bar dataKey="debris" name="Debris" stackId="a" fill={AIRGLOW_CATEGORY.debris.color} isAnimationActive={animateCharts} animationDuration={320} />
                  </BarChart>
                </ResponsiveContainer>
              </div>
            </section>

            <section className="glass-panel rounded-2xl lg:col-span-7 p-6 space-y-3">
              <div>
                <h2 className="font-display text-lg font-semibold text-[#0B1220]">
                  Inclination (deg) vs. altitude (km) — select a point to observe in 3D
                </h2>
                <p className="text-base text-[#3B4558]">
                  Maps orbital inclination against propagated SGP4 altitude across filtered cohort ({cohort.length} objects).
                </p>
              </div>
              <div className="h-60 w-full">
                <ResponsiveContainer width="100%" height="100%">
                  <ScatterChart margin={{ top: 8, right: 12, left: -8, bottom: 0 }}>
                    <CartesianGrid stroke="rgba(11, 18, 32, 0.1)" strokeDasharray="3 3" />
                    <XAxis type="number" dataKey="altitudeKm" unit=" km" tick={{ fontSize: 14, fill: DAYLIGHT.secondary }} axisLine={false} tickLine={false} />
                    <YAxis type="number" dataKey="inclinationDeg" unit="°" domain={[0, 110]} tick={{ fontSize: 14, fill: DAYLIGHT.secondary }} axisLine={false} tickLine={false} />
                    <ZAxis range={[36, 95]} />
                    <Tooltip
                      content={({ payload }) => {
                        const pt = payload?.[0]?.payload as { noradId: number; name: string; altitudeKm: number; inclinationDeg: number } | undefined;
                        if (!pt) return null;
                        return (
                          <div className="glass-popover rounded-xl px-3 py-2 text-sm text-[#0B1220]">
                            <div className="font-semibold">{pt.name}</div>
                            <div className="text-sm text-[#3B4558] flex gap-3 tabular-nums">
                              <span>#{pt.noradId}</span>
                              <span>{pt.altitudeKm} km</span>
                              <span>{pt.inclinationDeg}°</span>
                            </div>
                          </div>
                        );
                      }}
                    />
                    <Scatter
                      name="ISS"
                      data={inclinationScatter.iss}
                      fill={AIRGLOW_CATEGORY.iss.color}
                      isAnimationActive={false}
                      className="cursor-pointer"
                      onClick={(p) => {
                        const id = (p as unknown as { payload?: { noradId?: number } })?.payload?.noradId;
                        if (id) {
                          selectSatellite(id);
                          setActiveTab('earth-orbit');
                          triggerFlyTo();
                        }
                      }}
                    />
                    <Scatter
                      name="Starlink"
                      data={inclinationScatter.starlink}
                      fill={AIRGLOW_CATEGORY.starlink.color}
                      isAnimationActive={false}
                      className="cursor-pointer"
                      onClick={(p) => {
                        const id = (p as unknown as { payload?: { noradId?: number } })?.payload?.noradId;
                        if (id) {
                          selectSatellite(id);
                          setActiveTab('earth-orbit');
                          triggerFlyTo();
                        }
                      }}
                    />
                    <Scatter name="Payload" data={inclinationScatter.payload} fill="#0B7A5C" isAnimationActive={false} />
                    <Scatter
                      name="Debris"
                      data={inclinationScatter.debris}
                      fill={AIRGLOW_CATEGORY.debris.color}
                      isAnimationActive={false}
                      className="cursor-pointer"
                      onClick={(p) => {
                        const id = (p as unknown as { payload?: { noradId?: number } })?.payload?.noradId;
                        if (id) {
                          selectSatellite(id);
                          setActiveTab('earth-orbit');
                          triggerFlyTo();
                        }
                      }}
                    />
                  </ScatterChart>
                </ResponsiveContainer>
              </div>
            </section>
          </div>

          <div className="grid grid-cols-1 lg:grid-cols-12 gap-6">
            <section className="glass-panel rounded-2xl lg:col-span-6 p-6 space-y-3">
              <div>
                <h2 className="font-display text-lg font-semibold text-[#0B1220]">
                  Geographic latitude (deg) vs. orbital speed (km/s)
                </h2>
                <p className="text-base text-[#3B4558]">
                  Current WGS84 subpoint distribution across {positions.length} propagated state vectors.
                </p>
              </div>
              <div className="h-52 w-full">
                <ResponsiveContainer width="100%" height="100%">
                  <ScatterChart margin={{ top: 8, right: 16, left: 6, bottom: 0 }}>
                    <CartesianGrid stroke="rgba(11, 18, 32, 0.1)" strokeDasharray="3 3" />
                    <XAxis type="number" dataKey="latitudeDeg" domain={[-90, 90]} unit="°" tick={{ fontSize: 14, fill: DAYLIGHT.secondary }} axisLine={false} tickLine={false} />
                    <YAxis type="number" dataKey="speedKmS" domain={['auto', 'auto']} unit=" km/s" width={76} tick={{ fontSize: 14, fill: DAYLIGHT.secondary }} axisLine={false} tickLine={false} />
                    <Tooltip
                      content={({ payload }) => {
                        const pt = payload?.[0]?.payload as (typeof latSpeedScatter)[number] | undefined;
                        if (!pt) return null;
                        return (
                          <div className="glass-popover rounded-xl px-3 py-2 text-sm text-[#0B1220]">
                            <div className="font-semibold">{pt.name}</div>
                            <div className="text-sm text-[#3B4558] flex gap-3 tabular-nums">
                              <span>Lat {pt.latitudeDeg}°</span>
                              <span>{pt.speedKmS} km/s</span>
                              <span>{pt.altitudeKm} km</span>
                            </div>
                          </div>
                        );
                      }}
                    />
                    <Scatter data={latSpeedScatter} isAnimationActive={false}>
                      {latSpeedScatter.map((pt) => (
                        <Cell
                          key={pt.noradId}
                          fill={
                            pt.category === 'iss'
                              ? AIRGLOW_CATEGORY.iss.color
                              : pt.category === 'debris'
                                ? AIRGLOW_CATEGORY.debris.color
                                : AIRGLOW_CATEGORY.starlink.color
                          }
                        />
                      ))}
                    </Scatter>
                  </ScatterChart>
                </ResponsiveContainer>
              </div>
            </section>

            <section className="glass-panel rounded-2xl lg:col-span-6 p-6 space-y-4">
              <div className="flex flex-wrap items-start justify-between gap-3">
                <div>
                  <h2 className="font-display text-lg font-semibold text-[#0B1220]">
                    OMM element age &amp; catalog freshness (hours)
                  </h2>
                  <p className="text-base text-[#3B4558]">
                    Elapsed time between CelesTrak orbital epoch and propagation timestamp (objects count).
                  </p>
                </div>
                {screeningTiers ? (
                  <Badge tone={screeningTiers.critHigh > 0 ? 'rose' : 'mint'}>
                    Sweep: {screeningTiers.total} events ({screeningTiers.critHigh} H/C)
                  </Badge>
                ) : (
                  <Button variant="default" onClick={() => setActiveTab('conjunctions')}>
                    <ShieldAlert className="h-4 w-4 text-[#946200]" aria-hidden="true" />
                    <span>Open Conjunctions</span>
                  </Button>
                )}
              </div>

              <div className="h-48 w-full">
                <ResponsiveContainer width="100%" height="100%">
                  <BarChart data={ageDistribution} margin={{ top: 8, right: 12, left: -10, bottom: 0 }}>
                    <CartesianGrid stroke="rgba(11, 18, 32, 0.1)" strokeDasharray="3 3" vertical={false} />
                    <XAxis dataKey="label" tick={{ fontSize: 14, fill: DAYLIGHT.secondary }} axisLine={false} tickLine={false} />
                    <YAxis tick={{ fontSize: 14, fill: DAYLIGHT.secondary }} axisLine={false} tickLine={false} />
                    <Tooltip
                      contentStyle={{
                        backgroundColor: DAYLIGHT.surface,
                        borderColor: 'rgba(11, 18, 32, 0.18)',
                        borderRadius: '10px',
                        color: DAYLIGHT.text,
                        fontSize: '14px',
                      }}
                    />
                    <Bar dataKey="count" name="Objects" fill={DAYLIGHT.primaryAction} barSize={34} radius={[4, 4, 0, 0]} isAnimationActive={animateCharts} animationDuration={320} />
                  </BarChart>
                </ResponsiveContainer>
              </div>
            </section>
          </div>

          <section className="glass-panel-dense rounded-2xl p-6 space-y-4">
            <div className="flex flex-wrap items-center justify-between gap-3">
              <div>
                <h2 className="font-display text-lg font-semibold text-[#0B1220]">
                  Inspectable orbital parameters &amp; SGP4 ledger
                </h2>
                <p className="text-base text-[#3B4558]">
                  Showing {filteredTableRows.length} objects matching active cross-filters.
                </p>
              </div>

              <div className="flex flex-wrap items-center gap-3">
                <div className="relative w-72">
                  <Search className="pointer-events-none absolute left-3.5 top-4 h-4 w-4 text-[#3B4558]" aria-hidden="true" />
                  <Input
                    value={tableSearch}
                    onChange={(e) => setTableSearch(e.target.value)}
                    placeholder="Filter ledger by name or ID..."
                    aria-label="Filter analytics ledger"
                    className="pl-10"
                  />
                </div>
                <Select
                  aria-label="Sort analytics ledger"
                  value={tableSort}
                  onChange={(e) => setTableSort(e.target.value as TableSort)}
                >
                  <option value="altitude_desc">Sort: Altitude (High to low)</option>
                  <option value="altitude_asc">Sort: Altitude (Low to high)</option>
                  <option value="inclination">Sort: Inclination</option>
                  <option value="age">Sort: Oldest OMM element</option>
                  <option value="norad">Sort: NORAD ID</option>
                </Select>
              </div>
            </div>

            <div className="scrollable-region overflow-x-auto max-h-96 border-t border-[#0B1220]/12">
              <table className="w-full border-collapse text-left text-base">
                <thead className="sticky top-0 bg-[#F3F5F9] border-b border-[#0B1220]/16 text-sm text-[#3B4558]">
                  <tr>
                    <th scope="col" className="py-3 pr-4">Spacecraft / Object</th>
                    <th scope="col" className="px-4 py-3">Category</th>
                    <th scope="col" className="px-4 py-3">Altitude (km)</th>
                    <th scope="col" className="px-4 py-3">Speed (km/s)</th>
                    <th scope="col" className="px-4 py-3">Inclination (deg)</th>
                    <th scope="col" className="px-4 py-3">Perigee / Apogee (km)</th>
                    <th scope="col" className="px-4 py-3">Element age (h)</th>
                    <th scope="col" className="py-3 pl-4 text-right">Observe</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-[#0B1220]/12 text-base tabular-nums">
                  {filteredTableRows.slice(0, 120).map((row) => (
                    <tr key={row.record.norad_cat_id} className="telemetry-row">
                      <td className="py-3 pr-4">
                        <div className="font-semibold text-[#0B1220]">{row.record.object_name}</div>
                        <div className="text-sm text-[#3B4558]">#{row.record.norad_cat_id}</div>
                      </td>
                      <td className="px-4 py-3">
                        <Badge tone={row.record.category === 'iss' ? 'amber' : row.record.category === 'debris' ? 'coral' : 'periwinkle'}>
                          {formatCategoryLabel(row.record.category)}
                        </Badge>
                      </td>
                      <td className="px-4 py-3 text-[#0B1220] font-semibold">
                        {row.altitudeKm !== null ? row.altitudeKm.toFixed(1) : '—'}
                      </td>
                      <td className="px-4 py-3 text-[#0B1220]">
                        {row.speedKmS !== null ? row.speedKmS.toFixed(3) : '—'}
                      </td>
                      <td className="px-4 py-3 text-[#3B4558]">
                        {row.record.inclination !== null && row.record.inclination !== undefined
                          ? row.record.inclination.toFixed(2)
                          : '—'}
                      </td>
                      <td className="px-4 py-3 text-[#3B4558]">
                        {row.perigeeKm !== null && row.apogeeKm !== null
                          ? `${row.perigeeKm.toFixed(0)} / ${row.apogeeKm.toFixed(0)}`
                          : '—'}
                      </td>
                      <td className="px-4 py-3 text-[#3B4558]">
                        {row.ageHours !== null ? row.ageHours.toFixed(1) : '—'}
                      </td>
                      <td className="py-2 pl-4 text-right">
                        <Button
                          variant="ghost"
                          onClick={() => {
                            selectSatellite(row.record.norad_cat_id);
                            setActiveTab('earth-orbit');
                            triggerFlyTo();
                          }}
                        >
                          Observe in 3D
                        </Button>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </section>
        </div>
      </div>
    </div>
  );
}
