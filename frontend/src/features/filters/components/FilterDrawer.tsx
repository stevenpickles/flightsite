/**
 * The live filter drawer (roadmap slice 017): a compact, keyboard-accessible
 * side panel covering every filter dimension in the roadmap's scope list.
 * Toggled by a floating button (mirrors `BasemapSwitcher`'s map-instrument
 * positioning), it edits `useFilterStore` directly — every control here is
 * a thin wrapper around one of that store's setters, so the drawer holds no
 * filter state of its own and can never drift from what the map is
 * actually drawing.
 *
 * Fields that can only match imported aircraft metadata — type, operator,
 * operator group, and the classification flags — stay fully interactive
 * rather than disabled, but carry an inline note whenever this install has
 * not imported any, because without it they match nothing. Once an import
 * has landed (`useMetadataAvailable`, slice 066) those notes disappear,
 * because the filters genuinely filter.
 *
 * Mission category is deliberately *not* in that set. The classification
 * engine infers a mission from the callsign's airline designator against a
 * bundled operator directory (`classification/engine.py`, `operators.py`),
 * so airline traffic carries a mission on a metadata-less install; metadata
 * only widens the coverage by adding type-code inference. Its note says
 * that, unconditionally, rather than claiming a prerequisite it does not
 * have. Classification flags are the opposite case and the note is right
 * there: "a callsign never sets a flag" is that engine's own rule.
 *
 * "Interesting only" was gated the same way until slice 038 started
 * populating `interesting` and slice 039 surfaced it.
 *
 * Emitter category (roadmap slice 086) is the half of SPEC §37's "aircraft
 * category/type" that needs no metadata: the aircraft's own ADS-B category,
 * offered as checkboxes for the categories actually in the live picture
 * (`lib/emitterCategoryOptions.ts`) rather than all 32 codes. "Emergency
 * only" matches the decoder's emergency state as well as the squawk.
 *
 * Registers `toggleFilterDrawer` and `focusLiveSearch` on
 * `lib/shortcuts/mapShortcutTargets` (roadmap slice 082) so the `F` and `/`
 * keyboard shortcuts — dispatched from `useKeyboardShortcuts`, mounted in
 * `AppShell` far from this component — can reach this drawer's own
 * open/closed state and its live-set query input.
 *
 * On a phone (`placement="docked"`, roadmap slice 084) the drawer has no
 * trigger of its own: the bottom toolbar's Filters button is the trigger,
 * the open flag is the toolbar's `usePhoneMapStore.openCard === "filters"`
 * rather than this component's state, and the panel flows full width in the
 * toolbar's sheet instead of sliding over the right edge of the map. The
 * shortcuts keep working unchanged, because they go through the same
 * `setIsOpen` either way.
 *
 * On desktop the trigger is the last item in `LiveMapPage`'s right-hand
 * control column, in flow below the Basemap and Layers cards (issue #245),
 * rather than at a fixed offset the Layers card could grow into. The open
 * panel is still absolutely positioned: the column is itself a full-height,
 * right-edge box, so `inset-y-0 right-0` against it is the map's right edge,
 * exactly where the panel always slid in. The column carries no z-index of
 * its own, so the panel's `z-20` still ranks against the page's other cards
 * as it did before.
 */

import { Filter, X } from "lucide-react";
import {
  useCallback,
  useEffect,
  useId,
  useRef,
  useState,
  type ReactNode,
  type SetStateAction,
} from "react";

import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { countActiveFilters } from "@/features/filters/lib/activeFilterCount";
import { useFilteredLiveAircraft } from "@/features/filters/hooks/useFilteredLiveAircraft";
import {
  emitterCategoryOptions,
  presentEmitterCategoriesKey,
} from "@/features/filters/lib/emitterCategoryOptions";
import { useFilterStore } from "@/features/filters/store/useFilterStore";
import type {
  ClassificationFlag,
  GroundTrafficMode,
} from "@/features/filters/types";
import { FILTERS_OVERLAY } from "@/features/map/aircraft/mapOverlays";
import { useLiveAircraftStore } from "@/features/map/aircraft/store/useLiveAircraftStore";
import type { MapCardPlacement } from "@/features/map/phone/placement";
import { usePhoneMapStore } from "@/features/map/phone/usePhoneMapStore";
import { useDialogFocus } from "@/lib/a11y/useDialogFocus";
import { useRovingFocus } from "@/lib/a11y/useRovingFocus";
import { useMetadataAvailable } from "@/lib/api/metadata";
import { formatEmitterCategory } from "@/lib/emitterCategory";
import { setMapShortcutTarget } from "@/lib/shortcuts/mapShortcutTargets";
import { cn } from "@/lib/utils";

const CLASSIFICATION_OPTIONS: { value: ClassificationFlag; label: string }[] = [
  { value: "military", label: "Military" },
  { value: "government", label: "Government" },
  { value: "law_enforcement", label: "Law enforcement" },
];

const GROUND_OPTIONS: { value: GroundTrafficMode; label: string }[] = [
  { value: "show", label: "Show" },
  { value: "dim", label: "Dim" },
  { value: "hide", label: "Hide" },
];

/** A short explanation under a field — what it does, or what it still
 * needs. The metadata-gated sections render one only while the install has
 * no metadata (see `MetadataImportNote`); the rest are unconditional. */
function PlumbingNote({ children }: { children: ReactNode }) {
  return <p className="text-[11px] text-muted-foreground">{children}</p>;
}

/** The one wording for "this filter has no data to match against yet",
 * rendered only when it is true. `children` adds any section-specific
 * caveat after the shared sentence. */
function MetadataImportNote({ children }: { children?: ReactNode }) {
  return (
    <PlumbingNote>
      Matches nothing until an aircraft-metadata import runs (Settings →
      Metadata).
      {children}
    </PlumbingNote>
  );
}

function FilterSection({
  title,
  children,
}: {
  title: string;
  children: ReactNode;
}) {
  return (
    <section className="flex flex-col gap-2 border-b border-border px-4 py-3 last:border-b-0">
      <h3 className="text-xs font-semibold uppercase tracking-wide text-muted-foreground">
        {title}
      </h3>
      {children}
    </section>
  );
}

function numberOrNull(value: string): number | null {
  if (value.trim().length === 0) {
    return null;
  }
  const parsed = Number(value);
  return Number.isFinite(parsed) ? parsed : null;
}

/**
 * "N of M aircraft" (R1-08): how many of the currently-live aircraft survive
 * every active filter, right beside the controls that did the narrowing —
 * `ConnectionStatusChip` reports the unfiltered total and never should, since
 * a filter that matches nothing is otherwise indistinguishable from a
 * receiver that has gone quiet.
 */
function FilterMatchCount({ shown, total }: { shown: number; total: number }) {
  if (shown === total) {
    return (
      <p
        data-testid="filter-match-count"
        className="border-b border-border px-4 py-2 text-xs text-muted-foreground"
      >
        Showing all {total.toLocaleString()} aircraft.
      </p>
    );
  }
  if (shown === 0) {
    return (
      <p
        data-testid="filter-match-count"
        className="border-b border-border px-4 py-2 text-xs font-medium text-destructive"
      >
        No aircraft match these filters.
      </p>
    );
  }
  return (
    <p
      data-testid="filter-match-count"
      className="border-b border-border px-4 py-2 text-xs text-muted-foreground"
    >
      Showing {shown.toLocaleString()} of {total.toLocaleString()} aircraft.
    </p>
  );
}

export function FilterDrawer({
  placement = "floating",
}: {
  placement?: MapCardPlacement;
}) {
  const docked = placement === "docked";
  const [floatingOpen, setFloatingOpen] = useState(false);
  const dockedOpen = usePhoneMapStore((state) => state.openCard === "filters");
  const isOpen = docked ? dockedOpen : floatingOpen;
  // One setter for both placements, with `useState`'s own signature, so the
  // shortcut registrations and the Escape handler below never need to know
  // which one they are driving. The docked branch reads the store at call
  // time rather than closing over `dockedOpen`, since the shortcut callbacks
  // are registered once and would otherwise toggle against a stale value.
  const setIsOpen = useCallback(
    (next: SetStateAction<boolean>) => {
      if (!docked) {
        setFloatingOpen(next);
        return;
      }
      const store = usePhoneMapStore.getState();
      const current = store.openCard === "filters";
      const value = typeof next === "function" ? next(current) : next;
      if (value !== current) {
        store.setOpenCard(value ? "filters" : null);
      }
    },
    [docked],
  );
  const metadataAvailable = useMetadataAvailable();
  const filters = useFilterStore((state) => state.filters);
  const total = useLiveAircraftStore(
    (state) => Object.keys(state.aircraft).length,
  );
  const { aircraft: shownAircraft } = useFilteredLiveAircraft();
  const shown = shownAircraft.length;
  const setAltitudeRange = useFilterStore((state) => state.setAltitudeRange);
  const setMaxDistanceNm = useFilterStore((state) => state.setMaxDistanceNm);
  const setCategoryText = useFilterStore((state) => state.setCategoryText);
  const toggleEmitterCategory = useFilterStore(
    (state) => state.toggleEmitterCategory,
  );
  // A string, not an array: re-render only when the set of categories in
  // the sky changes (`lib/emitterCategoryOptions.ts`).
  const presentEmitterCategories = useLiveAircraftStore((state) =>
    presentEmitterCategoriesKey(state.aircraft),
  );
  const emitterOptions = emitterCategoryOptions(
    presentEmitterCategories,
    filters.emitterCategories,
  );
  const setOperatorText = useFilterStore((state) => state.setOperatorText);
  const setOperatorGroupText = useFilterStore(
    (state) => state.setOperatorGroupText,
  );
  const toggleClassification = useFilterStore(
    (state) => state.toggleClassification,
  );
  const toggleMissionCategory = useFilterStore(
    (state) => state.toggleMissionCategory,
  );
  const setInterestingOnly = useFilterStore(
    (state) => state.setInterestingOnly,
  );
  const setEmergencyOnly = useFilterStore((state) => state.setEmergencyOnly);
  const setHideNonPositioned = useFilterStore(
    (state) => state.setHideNonPositioned,
  );
  const setGroundTraffic = useFilterStore((state) => state.setGroundTraffic);
  const setHideStale = useFilterStore((state) => state.setHideStale);
  const setLiveSetQuery = useFilterStore((state) => state.setLiveSetQuery);
  const clearAll = useFilterStore((state) => state.clearAll);

  const [missionDraft, setMissionDraft] = useState("");
  // Non-modal drawer: focus moves in on open and back to the trigger on
  // close, but Tab is deliberately NOT trapped — the map behind stays
  // interactive by design.
  const panelRef = useDialogFocus<HTMLDivElement>({ open: isOpen });
  const groundGroupRef = useRef<HTMLDivElement>(null);
  const onGroundKeyDown = useRovingFocus(groundGroupRef, {
    itemRole: "radio",
  });
  const headingId = useId();
  const activeCount = countActiveFilters(filters);

  // The `/` shortcut's target (roadmap slice 082): the live-set query input,
  // reachable even while the drawer starts closed. `focusLiveSearch` records
  // the intent in a ref (not state — a second render here would just refire
  // the focus effect below and steal focus right back off the input) and
  // opens the drawer; the focus effect reads and clears that ref once, on
  // the one commit the drawer actually opens.
  const liveQueryInputRef = useRef<HTMLInputElement>(null);
  const focusSearchOnOpenRef = useRef(false);

  useEffect(() => {
    setMapShortcutTarget("toggleFilterDrawer", () => {
      setIsOpen((open) => !open);
    });
    setMapShortcutTarget("focusLiveSearch", () => {
      focusSearchOnOpenRef.current = true;
      setIsOpen(true);
    });
    return () => {
      setMapShortcutTarget("toggleFilterDrawer", undefined);
      setMapShortcutTarget("focusLiveSearch", undefined);
    };
  }, [setIsOpen]);

  useEffect(() => {
    if (!isOpen) {
      return undefined;
    }
    function handleKeyDown(event: KeyboardEvent) {
      if (event.key === "Escape") {
        setIsOpen(false);
      }
    }
    window.addEventListener("keydown", handleKeyDown);
    return () => window.removeEventListener("keydown", handleKeyDown);
  }, [isOpen, setIsOpen]);

  useEffect(() => {
    if (!isOpen) {
      return;
    }
    if (focusSearchOnOpenRef.current) {
      focusSearchOnOpenRef.current = false;
      liveQueryInputRef.current?.focus();
    } else {
      panelRef.current?.focus();
    }
  }, [isOpen, panelRef]);

  function addMissionCategory() {
    const value = missionDraft.trim();
    if (value.length === 0) {
      return;
    }
    toggleMissionCategory(value);
    setMissionDraft("");
  }

  return (
    <>
      {!docked && (
        <button
          type="button"
          aria-expanded={isOpen}
          // Only while the panel is actually mounted: `aria-controls` pointing
          // at an id that is not in the document is an invalid reference.
          aria-controls={isOpen ? headingId : undefined}
          onClick={() => setIsOpen((open) => !open)}
          className={cn(
            // In flow, last in `LiveMapPage`'s right-hand control column,
            // below the Basemap and Layers cards (issue #245) — not at a
            // fixed offset, which is how it came to sit on the Layers card's
            // header once that card grew.
            "pointer-events-auto relative z-10 flex items-center gap-1.5 rounded-lg border border-border bg-card/95 px-2.5 py-1.5 text-xs font-medium shadow-md backdrop-blur-sm",
            "outline-none focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-ring",
            activeCount > 0
              ? "text-accent"
              : "text-foreground hover:bg-secondary",
          )}
        >
          <Filter className="size-3.5" aria-hidden="true" />
          Filters
          {activeCount > 0 && (
            <span
              data-testid="filter-active-count"
              className="inline-flex size-4 items-center justify-center rounded-full bg-accent text-[10px] font-semibold text-accent-foreground"
            >
              {activeCount}
            </span>
          )}
        </button>
      )}

      {isOpen && (
        <div
          ref={panelRef}
          id={headingId}
          role="dialog"
          aria-label="Live map filters"
          tabIndex={-1}
          data-testid="filter-drawer"
          data-map-overlay={docked ? undefined : FILTERS_OVERLAY}
          className={cn(
            docked
              ? "flex max-h-full w-full flex-col rounded-lg border"
              : "pointer-events-auto absolute inset-y-0 right-0 z-20 flex w-[320px] max-w-[90vw] flex-col border-l",
            "border-border bg-card text-card-foreground shadow-lg outline-none",
          )}
        >
          <header className="flex shrink-0 items-center justify-between gap-2 border-b border-border px-4 py-3">
            <h2 className="text-sm font-semibold">Filters</h2>
            <div className="flex items-center gap-1">
              <Button
                type="button"
                variant="ghost"
                size="sm"
                disabled={activeCount === 0}
                onClick={clearAll}
              >
                Clear all
              </Button>
              <button
                type="button"
                onClick={() => setIsOpen(false)}
                aria-label="Close filters"
                className="rounded-md p-1.5 text-muted-foreground outline-none transition-colors hover:bg-secondary hover:text-foreground focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-ring"
              >
                <X className="size-4" aria-hidden="true" />
              </button>
            </div>
          </header>

          <FilterMatchCount shown={shown} total={total} />

          <div className="overflow-y-auto">
            <FilterSection title="Live set">
              <Label htmlFor="filter-live-query">
                Callsign, registration, or ICAO
              </Label>
              <Input
                id="filter-live-query"
                ref={liveQueryInputRef}
                placeholder="e.g. BAW, N12345, a1b2c3"
                value={filters.liveSetQuery}
                onChange={(event) => setLiveSetQuery(event.target.value)}
              />
              <PlumbingNote>
                Narrows the live set only — not a global search.
              </PlumbingNote>
            </FilterSection>

            <FilterSection title="Altitude (ft)">
              <div className="flex gap-2">
                <Input
                  aria-label="Minimum altitude"
                  inputMode="numeric"
                  placeholder="Min"
                  value={filters.altitudeMinFt ?? ""}
                  onChange={(event) =>
                    setAltitudeRange(
                      numberOrNull(event.target.value),
                      filters.altitudeMaxFt,
                    )
                  }
                />
                <Input
                  aria-label="Maximum altitude"
                  inputMode="numeric"
                  placeholder="Max"
                  value={filters.altitudeMaxFt ?? ""}
                  onChange={(event) =>
                    setAltitudeRange(
                      filters.altitudeMinFt,
                      numberOrNull(event.target.value),
                    )
                  }
                />
              </div>
            </FilterSection>

            <FilterSection title="Distance (nm)">
              <Input
                aria-label="Maximum distance"
                inputMode="numeric"
                placeholder="Display radius default"
                value={filters.maxDistanceNm ?? ""}
                onChange={(event) =>
                  setMaxDistanceNm(numberOrNull(event.target.value))
                }
              />
              <PlumbingNote>
                Overrides the display-radius default either way — larger or
                smaller. Aircraft beyond the cap stay tracked; only the map
                stops drawing them.
              </PlumbingNote>
            </FilterSection>

            <FilterSection title="Category / operator">
              <div className="flex flex-col gap-2">
                <div className="flex flex-col gap-1">
                  <Label htmlFor="filter-category">Aircraft type</Label>
                  <Input
                    id="filter-category"
                    value={filters.categoryText}
                    onChange={(event) => setCategoryText(event.target.value)}
                  />
                </div>
                <div className="flex flex-col gap-1">
                  <Label htmlFor="filter-operator">Operator</Label>
                  <Input
                    id="filter-operator"
                    value={filters.operatorText}
                    onChange={(event) => setOperatorText(event.target.value)}
                  />
                </div>
                <div className="flex flex-col gap-1">
                  <Label htmlFor="filter-operator-group">Operator group</Label>
                  <Input
                    id="filter-operator-group"
                    value={filters.operatorGroupText}
                    onChange={(event) =>
                      setOperatorGroupText(event.target.value)
                    }
                  />
                </div>
              </div>
              {!metadataAvailable && <MetadataImportNote />}
            </FilterSection>

            <FilterSection title="Emitter category">
              {emitterOptions.length > 0 ? (
                <div className="flex flex-col gap-1.5">
                  {emitterOptions.map((category) => (
                    <label
                      key={category}
                      className="flex items-center gap-2 text-sm"
                    >
                      <input
                        type="checkbox"
                        checked={filters.emitterCategories.includes(category)}
                        onChange={() => toggleEmitterCategory(category)}
                      />
                      {formatEmitterCategory(category) ?? category}
                    </label>
                  ))}
                </div>
              ) : (
                <PlumbingNote>
                  No aircraft in the live picture has transmitted a category
                  yet.
                </PlumbingNote>
              )}
              <PlumbingNote>
                Transmitted by the aircraft itself, so it needs no metadata
                import. Aircraft that send no category are hidden while any is
                selected.
              </PlumbingNote>
            </FilterSection>

            <FilterSection title="Classification">
              <div className="flex flex-col gap-1.5">
                {CLASSIFICATION_OPTIONS.map((option) => (
                  <label
                    key={option.value}
                    className="flex items-center gap-2 text-sm"
                  >
                    <input
                      type="checkbox"
                      checked={filters.classifications.includes(option.value)}
                      onChange={() => toggleClassification(option.value)}
                    />
                    {option.label}
                  </label>
                ))}
              </div>
              {!metadataAvailable && (
                <MetadataImportNote>
                  {" "}
                  FlightSite never guesses a classification it hasn&apos;t
                  confirmed.
                </MetadataImportNote>
              )}
            </FilterSection>

            <FilterSection title="Mission category">
              <div className="flex gap-2">
                <Input
                  aria-label="Add mission category"
                  placeholder="e.g. medevac"
                  value={missionDraft}
                  onChange={(event) => setMissionDraft(event.target.value)}
                  onKeyDown={(event) => {
                    if (event.key === "Enter") {
                      event.preventDefault();
                      addMissionCategory();
                    }
                  }}
                />
                <Button type="button" size="sm" onClick={addMissionCategory}>
                  Add
                </Button>
              </div>
              {filters.missionCategories.length > 0 && (
                <ul className="flex flex-wrap gap-1.5">
                  {filters.missionCategories.map((mission) => (
                    <li key={mission}>
                      <button
                        type="button"
                        onClick={() => toggleMissionCategory(mission)}
                        className="rounded-full border border-border px-2 py-0.5 text-xs hover:bg-secondary"
                      >
                        {mission} ✕
                      </button>
                    </li>
                  ))}
                </ul>
              )}
              <PlumbingNote>
                Inferred from the callsign&apos;s airline designator; aircraft
                metadata widens coverage by adding type-based missions.
              </PlumbingNote>
            </FilterSection>

            <FilterSection title="Status">
              <label className="flex items-center gap-2 text-sm">
                <input
                  type="checkbox"
                  checked={filters.emergencyOnly}
                  onChange={(event) => setEmergencyOnly(event.target.checked)}
                />
                Emergency only
              </label>
              <label className="flex items-center gap-2 text-sm">
                <input
                  type="checkbox"
                  checked={filters.interestingOnly}
                  onChange={(event) => setInterestingOnly(event.target.checked)}
                />
                Interesting only
              </label>
            </FilterSection>

            <FilterSection title="Ground traffic">
              <div
                role="radiogroup"
                aria-label="Ground traffic"
                ref={groundGroupRef}
                onKeyDown={onGroundKeyDown}
                className="flex gap-1"
              >
                {GROUND_OPTIONS.map((option) => {
                  const selected = filters.groundTraffic === option.value;
                  return (
                    <button
                      key={option.value}
                      type="button"
                      role="radio"
                      aria-checked={selected}
                      tabIndex={selected ? 0 : -1}
                      onClick={() => setGroundTraffic(option.value)}
                      className={cn(
                        "flex-1 rounded-md px-2 py-1 text-xs outline-none transition-colors",
                        "focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-ring",
                        selected
                          ? "bg-accent text-accent-foreground"
                          : "border border-border text-foreground hover:bg-secondary",
                      )}
                    >
                      {option.label}
                    </button>
                  );
                })}
              </div>
            </FilterSection>

            <FilterSection title="Staleness">
              <label className="flex items-center gap-2 text-sm">
                <input
                  type="checkbox"
                  checked={filters.hideStale}
                  onChange={(event) => setHideStale(event.target.checked)}
                />
                Hide stale aircraft
              </label>
            </FilterSection>

            <FilterSection title="Non-positioned">
              <label className="flex items-center gap-2 text-sm">
                <input
                  type="checkbox"
                  checked={filters.hideNonPositioned}
                  onChange={(event) =>
                    setHideNonPositioned(event.target.checked)
                  }
                />
                Hide non-positioned aircraft
              </label>
            </FilterSection>
          </div>
        </div>
      )}
    </>
  );
}
