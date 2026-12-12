import React, { useMemo, useState } from 'react';
import { AlertCircle, ArrowUpDown, Search, X } from 'lucide-react';
import { Badge, Button, Input, Select } from '@/components/ui/primitives';
import { formatCategoryLabel } from '@/lib/coordinates';
import { cn } from '@/lib/utils';
import { useMissionControl } from '@/state/missionControlContext';
import type { OrbitalPosition, SatelliteCategory, SatelliteRecord, SatelliteSummaryResponse } from '@/types/api';

type CatalogSortMode = 'category' | 'name' | 'norad' | 'altitude_desc' | 'altitude_asc';

interface CatalogSidebarProps {
  summary: SatelliteSummaryResponse | undefined;
  satellites: readonly SatelliteRecord[];
  positionsByNorad: ReadonlyMap<number, OrbitalPosition>;
  selectedLimitCount: number;
  totalAvailableForPropagation: number;
  successfulPropagationCount: number;
  failedPropagationCount: number;
  warnings?: readonly string[];
  searchInputRef?: React.RefObject<HTMLInputElement | null>;
  isLoading: boolean;
  hasError: boolean;
  widthPx?: number;
  onWidthChange?: (next: number) => void;
  mobileSheetOpen?: boolean;
  onCloseMobileSheet?: () => void;
}

const CATEGORY_ORDER: Record<SatelliteCategory, number> = {
  iss: 0,
  starlink: 1,
  payload: 2,
  debris: 3,
};

const CATEGORY_GLYPH: Record<SatelliteCategory, { glyph: string; glyphClass: string }> = {
  iss: { glyph: '○', glyphClass: 'text-[#946200]' },
  starlink: { glyph: '△', glyphClass: 'text-[#2F4BC0]' },
  payload: { glyph: '+', glyphClass: 'text-[#0B7A5C]' },
  debris: { glyph: '×', glyphClass: 'text-[#C2410C]' },
};

export function CatalogSidebar({
  summary,
  satellites,
  positionsByNorad,
  successfulPropagationCount,
  failedPropagationCount,
  warnings = [],
  searchInputRef,
  isLoading,
  hasError,
  widthPx = 312,
  onWidthChange,
  mobileSheetOpen = false,
  onCloseMobileSheet,
}: CatalogSidebarProps) {
  const {
    leftPanelOpen,
    setLeftPanelOpen,
    selectedNoradId,
    secondaryNoradId,
    selectSatellite,
    clearSelection,
    searchQuery,
    setSearchQuery,
    categoryVisibility,
  } = useMissionControl();

  const [sortMode, setSortMode] = useState<CatalogSortMode>('category');
  const [visibleLimit, setVisibleLimit] = useState<number>(200);

  const filteredSatellites = useMemo(() => {
    const q = searchQuery.trim().toLowerCase();
    const list = satellites.filter((sat) => {
      if (!categoryVisibility[sat.category]) return false;
      if (!q) return true;
      return sat.object_name.toLowerCase().includes(q) || String(sat.norad_cat_id).includes(q);
    });
    const sorted = [...list];
    sorted.sort((a, b) => {
      if (sortMode === 'name') return a.object_name.localeCompare(b.object_name);
      if (sortMode === 'norad') return a.norad_cat_id - b.norad_cat_id;
      if (sortMode === 'altitude_desc' || sortMode === 'altitude_asc') {
        const altA = positionsByNorad.get(a.norad_cat_id)?.geographic.altitude_km ?? -1;
        const altB = positionsByNorad.get(b.norad_cat_id)?.geographic.altitude_km ?? -1;
        return sortMode === 'altitude_desc' ? altB - altA : altA - altB;
      }
      const catDiff = CATEGORY_ORDER[a.category] - CATEGORY_ORDER[b.category];
      if (catDiff !== 0) return catDiff;
      return a.norad_cat_id - b.norad_cat_id;
    });
    return sorted;
  }, [satellites, categoryVisibility, searchQuery, sortMode, positionsByNorad]);

  const invalidSkyfieldCount = useMemo(
    () => satellites.reduce((acc, s) => (s.skyfield_valid ? acc : acc + 1), 0),
    [satellites],
  );

  const startResize = (e: React.PointerEvent<HTMLDivElement>) => {
    if (!onWidthChange) return;
    e.preventDefault();
    const startX = e.clientX;
    const startW = widthPx;
    const onMove = (ev: PointerEvent) => {
      const clamped = Math.min(440, Math.max(280, startW + (ev.clientX - startX)));
      onWidthChange(clamped);
    };
    const onUp = () => {
      window.removeEventListener('pointermove', onMove);
      window.removeEventListener('pointerup', onUp);
    };
    window.addEventListener('pointermove', onMove);
    window.addEventListener('pointerup', onUp);
  };

  if (!leftPanelOpen && !mobileSheetOpen) {
    return null;
  }

  return (
    <aside
      aria-label="Tracked objects catalog"
      style={typeof window !== 'undefined' && window.innerWidth >= 1024 ? { width: `${widthPx}px` } : undefined}
      className={cn(
        'glass-panel-dense pointer-events-auto shrink-0 flex-col rounded-2xl z-30 min-h-0 overflow-hidden transition-transform duration-200',
        mobileSheetOpen
          ? 'fixed inset-x-3 bottom-16 max-h-[68vh] flex lg:hidden'
          : 'hidden lg:flex lg:absolute lg:top-20 lg:left-4 lg:h-[min(560px,calc(100%-96px))] lg:z-20',
      )}
    >
      <div className="flex items-center justify-between gap-2 border-b border-[#0B1220]/12 px-4 py-3">
        <div>
          <h2 className="text-lg font-semibold text-[#0B1220]">Objects</h2>
          <p className="text-sm text-[#3B4558] tabular-nums">
            {satellites.length > 0
              ? `${satellites.length} active`
              : summary
                ? `${summary.total_tracked} tracked`
                : 'Loading'}{' '}
            / {successfulPropagationCount} on globe
            {summary && satellites.length > 0 && summary.total_tracked > satellites.length
              ? ` (${summary.total_tracked} master)`
              : ''}
          </p>
        </div>
        <Button
          size="sm"
          variant="ghost"
          onClick={() => (onCloseMobileSheet && mobileSheetOpen ? onCloseMobileSheet() : setLeftPanelOpen(false))}
          aria-label="Close objects drawer"
          className="px-3"
        >
          <X className="h-4 w-4" aria-hidden="true" />
          <span>Close</span>
        </Button>
      </div>

      {warnings.length > 0 ? (
        <div
          role="status"
          className="flex items-start gap-2 border-b border-[#946200]/25 bg-[#FEF7E6] px-4 py-2.5 text-sm text-[#946200]"
        >
          <AlertCircle className="mt-0.5 h-4 w-4 shrink-0" aria-hidden="true" />
          <span className="line-clamp-2">{warnings[0]}</span>
        </div>
      ) : null}

      <div className="space-y-3 border-b border-[#0B1220]/12 px-4 py-3.5">
        <div role="search" aria-label="Tracked object filter" className="space-y-2.5">
          <div className="relative">
            <label htmlFor="catalog-search" className="visually-hidden">
              Search satellites by name or NORAD ID
            </label>
            <Search className="pointer-events-none absolute left-3 top-3.5 h-4 w-4 text-[#3B4558]" aria-hidden="true" />
            <Input
              id="catalog-search"
              ref={searchInputRef}
              value={searchQuery}
              onChange={(e) => setSearchQuery(e.target.value)}
              placeholder="Search name or NORAD..."
              className="pl-10 pr-16"
            />
            {searchQuery ? (
              <button
                type="button"
                onClick={() => setSearchQuery('')}
                aria-label="Clear search"
                className="inline-flex items-center gap-1 absolute right-3 top-3 text-sm font-medium text-[#3B4558] hover:text-[#0B1220] cursor-pointer"
              >
                <X className="h-4 w-4" aria-hidden="true" />
                <span>Clear</span>
              </button>
            ) : (
              <span className="pointer-events-none absolute right-3.5 top-3 text-sm text-[#3B4558]">/</span>
            )}
          </div>

          <div className="flex items-center gap-2">
            <ArrowUpDown className="h-4 w-4 shrink-0 text-[#3B4558]" aria-hidden="true" />
            <label htmlFor="catalog-sort" className="visually-hidden">
              Sort catalog objects
            </label>
            <Select
              id="catalog-sort"
              value={sortMode}
              onChange={(e) => setSortMode(e.target.value as CatalogSortMode)}
              className="w-full"
            >
              <option value="category">Sort: Category and NORAD</option>
              <option value="name">Sort: Name (A–Z)</option>
              <option value="norad">Sort: NORAD ID</option>
              <option value="altitude_desc">Sort: Altitude (High to low)</option>
              <option value="altitude_asc">Sort: Altitude (Low to high)</option>
            </Select>
          </div>
        </div>

        <div className="flex items-center justify-between gap-2 text-sm text-[#3B4558] tabular-nums">
          <span>Showing {filteredSatellites.length} objects</span>
          <div className="flex items-center gap-3 shrink-0">
            {selectedNoradId !== null || secondaryNoradId !== null ? (
              <button
                type="button"
                onClick={clearSelection}
                aria-label="Clear object selection"
                title="Unselect current object so nothing is selected"
                className="inline-flex items-center gap-1 font-medium text-[#0B1220] hover:underline cursor-pointer"
              >
                <X className="h-3.5 w-3.5" aria-hidden="true" />
                <span>Clear selection</span>
              </button>
            ) : null}
            {failedPropagationCount + invalidSkyfieldCount > 0 ? (
              <span className="font-medium text-[#946200]">{failedPropagationCount + invalidSkyfieldCount} skipped</span>
            ) : null}
          </div>
        </div>
      </div>

      <div
        className="scrollable-region flex-1 overflow-y-auto min-h-0 divide-y divide-[#0B1220]/10"
        role="region"
        aria-label="Tracked objects list"
        tabIndex={0}
      >
        {isLoading && satellites.length === 0 ? (
          <div className="p-5 text-base text-[#3B4558]">Loading orbital catalog...</div>
        ) : hasError && satellites.length === 0 ? (
          <div className="p-5 text-base text-[#C81E4B]">Catalog unavailable. Check backend connection and reload.</div>
        ) : filteredSatellites.length === 0 ? (
          <div className="p-5 text-base text-[#3B4558]">No objects match. Adjust search or enable categories inside View.</div>
        ) : (
          <>
            {filteredSatellites.slice(0, visibleLimit).map((sat) => {
            const isSelected = sat.norad_cat_id === selectedNoradId;
            const isSecondary = sat.norad_cat_id === secondaryNoradId;
            const pos = positionsByNorad.get(sat.norad_cat_id);
            const meta = CATEGORY_GLYPH[sat.category];
            return (
              <button
                key={sat.norad_cat_id}
                type="button"
                aria-pressed={isSelected}
                title={isSelected ? 'Click again to unselect this object' : `Select ${sat.object_name}`}
                onClick={() => {
                  selectSatellite(isSelected ? null : sat.norad_cat_id);
                  if (mobileSheetOpen && onCloseMobileSheet) onCloseMobileSheet();
                }}
                className={cn(
                  'catalog-row min-h-14 w-full text-left px-4 py-3 flex items-center justify-between gap-3 cursor-pointer border-l-4 transition-colors',
                  isSelected
                    ? 'bg-[#FFFFFF] border-l-[#0B1220]'
                    : isSecondary
                      ? 'bg-[#FFF1F4] border-l-[#C81E4B]'
                      : 'hover:bg-[#FFFFFF]/70 border-l-transparent',
                )}
              >
                <div className="min-w-0">
                  <div className="flex items-center gap-2">
                    <span className={cn('text-base leading-none shrink-0 font-bold', meta.glyphClass)} aria-hidden="true">
                      {meta.glyph}
                    </span>
                    <span className={cn('truncate text-base text-[#0B1220]', isSelected ? 'font-semibold' : 'font-medium')}>
                      {sat.object_name}
                    </span>
                    {isSelected ? <Badge tone="neutral">Selected</Badge> : null}
                    {!sat.skyfield_valid ? <Badge tone="amber">Invalid</Badge> : null}
                    {isSecondary ? <Badge tone="rose">Partner</Badge> : null}
                  </div>
                  <div className="mt-1 pl-5 flex items-center gap-4 text-sm text-[#3B4558] tabular-nums">
                    <span>NORAD {sat.norad_cat_id}</span>
                    {pos ? <span>{pos.geographic.altitude_km.toFixed(1)} km</span> : null}
                  </div>
                </div>
                <span className="text-sm font-medium text-[#3B4558] shrink-0">{formatCategoryLabel(sat.category)}</span>
              </button>
            );
          })}
            {filteredSatellites.length > visibleLimit ? (
              <div className="p-3 text-center">
                <button
                  type="button"
                  onClick={() => setVisibleLimit((prev) => prev + 200)}
                  className="rounded-lg border border-[#0B1220]/15 px-3 py-1.5 text-xs font-medium text-[#0B1220] hover:bg-[#0B1220]/5 cursor-pointer"
                >
                  Show more ({filteredSatellites.length - visibleLimit} remaining)
                </button>
              </div>
            ) : null}
          </>
        )}
      </div>

      {onWidthChange ? (
        <div
          role="separator"
          aria-orientation="vertical"
          aria-label="Resize objects panel"
          aria-valuenow={widthPx}
          aria-valuemin={280}
          aria-valuemax={440}
          tabIndex={0}
          onPointerDown={startResize}
          onKeyDown={(e) => {
            if (e.key === 'ArrowRight') onWidthChange(Math.min(440, widthPx + 16));
            if (e.key === 'ArrowLeft') onWidthChange(Math.max(280, widthPx - 16));
          }}
          className="hidden lg:block absolute top-0 right-0 bottom-0 w-1.5 cursor-col-resize hover:bg-[#0B1220]/25 transition-colors"
        />
      ) : null}
    </aside>
  );
}
