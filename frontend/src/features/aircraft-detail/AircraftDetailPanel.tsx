/**
 * Aircraft detail panel (roadmap slice 016).
 *
 * Opens whenever `useLiveAircraftStore.selectedIcao` is set — selection
 * itself is wired by `features/map/aircraft/useAircraftLayer.ts` (map
 * clicks) and is out of this slice's scope; this component only reads the
 * selection and the record it names. It is a persistent side panel, not a
 * modal: the map stays interactive and visible behind it (SPEC §50 asks for
 * "comprehensive detail" without saying the map should be hidden to show
 * it), so it renders as a right-side sheet on desktop and a bottom sheet on
 * small screens, and never covers the full viewport.
 *
 * A selected aircraft that has since departed the live picture (faded into
 * `departing`, or aged out of that fade entirely) still renders — the panel
 * shows its last known values rather than snapping shut, since a user who
 * opened it to watch an aircraft land or go stale still wants to see where
 * it ended up. Only an explicit close/Escape/re-click-elsewhere clears the
 * selection.
 *
 * Since roadmap slice 082, the header also carries `ShareControls` — Copy
 * link, `navigator.share`, and a QR popover — reading the current address
 * bar URL (`useCurrentUrl`), which already carries this selection as
 * `?selected=<icao>` via `useLiveMapUrlSync`.
 *
 * On a phone (`placement="docked"`, roadmap slice 084) the panel is a
 * draggable bottom sheet inside the Live Map's bottom dock rather than the
 * viewport-wide `fixed` sheet it used to be below `md`: it sits above the
 * bottom toolbar instead of over it, snaps between peek, half and full
 * (`lib/sheetSnap.ts`), and carries `BottomSheetHandle` — a grabber for
 * pointers plus Expand/Collapse buttons for keyboards and screen readers.
 * Escape and the close button deselect exactly as they do on desktop.
 *
 * A selected aircraft with no current position whose sighting has recorded
 * one (issue #358) gets a "Last known position" row with that position's
 * age, matching the dimmed "Last known" marker the map draws for it
 * (`features/map/aircraft/lastKnown.ts`).
 *
 * Since roadmap slice 086 the Live section also shows what the aircraft's own
 * transmitter says about it: the emitter category in words ("A7 ·
 * Rotorcraft", `lib/emitterCategory.ts`), the autopilot-selected altitude
 * beside the altitude, and — in the header — the decoder's emergency state as
 * a text badge whenever it says something the squawk badge does not.
 */

import { X } from "lucide-react";
import { useEffect, useState, type ReactNode } from "react";
import { Link } from "react-router-dom";

import { BottomSheetHandle } from "@/features/aircraft-detail/components/BottomSheetHandle";
import { DecoderEmergencyBadge } from "@/features/aircraft-detail/components/DecoderEmergencyBadge";
import {
  DetailSection,
  DetailSectionHeadingLevel,
} from "@/features/aircraft-detail/components/DetailSection";
import { EmergencySquawkBadge } from "@/features/aircraft-detail/components/EmergencySquawkBadge";
import { ExternalTrackerLinks } from "@/features/aircraft-detail/components/ExternalTrackerLinks";
import { FieldRow } from "@/features/aircraft-detail/components/FieldRow";
import { IdentityMetadataSection } from "@/features/aircraft-detail/components/IdentityMetadataSection";
import {
  inferredRouteEnd,
  inferredRouteEndValue,
} from "@/features/aircraft-detail/components/InferredRouteEndValue";
import { InterestingSection } from "@/features/aircraft-detail/components/InterestingSection";
import { PositionSourceBadge } from "@/features/aircraft-detail/components/PositionSourceBadge";
import { routeEndpointValue } from "@/features/aircraft-detail/components/RouteEndpointValue";
import { NearestAirportSection } from "@/features/aircraft-detail/components/NearestAirportSection";
import { TrackStats } from "@/features/aircraft-detail/components/TrackStats";
import { UnknownValue } from "@/features/aircraft-detail/components/UnknownValue";
import {
  formatAircraftAge,
  formatAltitude,
  formatDegreesWithCardinal,
  formatDistance,
  formatMessageCount,
  formatOnGround,
  formatReceiverLocalTime,
  formatRssi,
  formatSpeed,
  formatVerticalRate,
  isEmergencySquawk,
  verticalTrend,
} from "@/features/aircraft-detail/lib/format";
import type { SheetSnap } from "@/features/aircraft-detail/lib/sheetSnap";
import { useRelativeAge } from "@/features/aircraft-detail/lib/useRelativeAge";
import { useFilteredLiveAircraft } from "@/features/filters/hooks/useFilteredLiveAircraft";
import { lastKnownPosition } from "@/features/map/aircraft/lastKnown";
import { useLiveAircraftStore } from "@/features/map/aircraft/store/useLiveAircraftStore";
import type { MapCardPlacement } from "@/features/map/phone/placement";
import { TooltipProvider } from "@/components/ui/tooltip";
import { useDialogFocus } from "@/lib/a11y/useDialogFocus";
import type { UnitSystem } from "@/lib/api/config";
import type { LiveAircraft } from "@/lib/api/live";
import { decoderEmergencyAddsToSquawk } from "@/lib/emergency";
import { formatEmitterCategory } from "@/lib/emitterCategory";
import { ShareControls } from "@/lib/share/ShareControls";
import { useCurrentUrl } from "@/lib/share/useCurrentUrl";
import { cn } from "@/lib/utils";

/** Vertical-rate direction glyph. Text/symbol-first (▲/▼/—), not a bare
 * color change, per §80. */
const TREND_GLYPH: Record<"climb" | "descend" | "level", string> = {
  climb: "▲",
  descend: "▼",
  level: "—",
};

/** The docked sheet's resting height per snap. `h-44` is
 * `PEEK_HEIGHT_PX`; the fractions are of the dock, which the sheet shares
 * with the toolbar, so `h-full` shrinks (`shrink`, `min-h-0`) to what is
 * left rather than pushing the toolbar off screen. */
const SNAP_HEIGHT_CLASS: Record<SheetSnap, string> = {
  peek: "h-44",
  half: "h-1/2",
  full: "h-full",
};

export function AircraftDetailPanel({
  placement = "floating",
}: {
  placement?: MapCardPlacement;
}) {
  const docked = placement === "docked";
  const selectedIcao = useLiveAircraftStore((state) => state.selectedIcao);
  const record = useLiveAircraftStore((state) =>
    state.selectedIcao ? state.aircraft[state.selectedIcao] : undefined,
  );
  const departing = useLiveAircraftStore((state) =>
    state.selectedIcao ? state.departing[state.selectedIcao] : undefined,
  );
  const receiver = useLiveAircraftStore((state) => state.receiver);
  // `trackLive`, not `track`: the mini stats report what has been watched
  // arriving since selection, which the backfilled drawn track no longer is.
  const trackLive = useLiveAircraftStore((state) => state.trackLive);
  // The track's own point object, so this selector is stable between frames
  // that leave the track alone (`lastKnownPosition`).
  const lastKnown = useLiveAircraftStore(lastKnownPosition);
  // The map draws the last-known marker only for an aircraft the live filters
  // let through (`geojson.ts`), so the row says so only then — read from the
  // same filter result the map draws from.
  const { visibleIcaos } = useFilteredLiveAircraft();
  const lastKnownOnMap =
    selectedIcao !== null && visibleIcaos.has(selectedIcao);
  const selectAircraft = useLiveAircraftStore((state) => state.selectAircraft);
  // The URL already carries `?selected=<icao>` via `useLiveMapUrlSync`
  // (mounted once at `LiveMapPage`), so sharing this panel is just sharing
  // the address bar (roadmap slice 082).
  const shareUrl = useCurrentUrl();
  // Kept across selections: a height the user dragged to is a preference for
  // how much of the map to give up, not a property of one aircraft.
  const [snap, setSnap] = useState<SheetSnap>("half");
  const [dragHeight, setDragHeight] = useState<number | null>(null);

  const isOpen = selectedIcao !== null;
  // Non-modal (`aria-modal="false"`): the map behind stays interactive, so
  // Tab is not trapped — but closing still returns focus to whatever opened
  // the panel (e.g. the interesting-aircraft row that was activated).
  const panelRef = useDialogFocus<HTMLDivElement>({ open: isOpen });

  useEffect(() => {
    if (!isOpen) {
      return;
    }
    function handleKeyDown(event: KeyboardEvent) {
      if (event.key === "Escape") {
        selectAircraft(null);
      }
    }
    window.addEventListener("keydown", handleKeyDown);
    return () => window.removeEventListener("keydown", handleKeyDown);
  }, [isOpen, selectAircraft]);

  useEffect(() => {
    if (isOpen) {
      panelRef.current?.focus();
    }
  }, [isOpen, selectedIcao, panelRef]);

  const aircraft = record?.aircraft ?? departing?.aircraft ?? null;
  const units = receiver?.units ?? "aviation";
  const timezone = receiver?.timezone ?? "UTC";
  const relativeAge = useRelativeAge(aircraft?.last_seen ?? null);
  const lastKnownAge = useRelativeAge(
    lastKnown === null ? null : new Date(lastKnown.at).toISOString(),
  );

  if (!isOpen || selectedIcao === null) {
    return null;
  }

  const headingId = "aircraft-detail-heading";

  return (
    // The panel's own title is an `<h2>` (it is a labelled dialog), so its
    // sections are one level further down than a detail route's are — which
    // is what keeps this rendering exactly the `h3`s it always has while the
    // routes gain the `h2` the review found missing (R2-17).
    <DetailSectionHeadingLevel level={3}>
      <TooltipProvider delayDuration={200}>
        <div
          ref={panelRef}
          role="dialog"
          aria-modal="false"
          aria-labelledby={headingId}
          tabIndex={-1}
          data-testid="aircraft-detail-panel"
          data-map-overlay={docked ? undefined : "detail"}
          data-snap={docked ? snap : undefined}
          style={
            docked && dragHeight !== null ? { height: dragHeight } : undefined
          }
          className={
            docked
              ? cn(
                  "pointer-events-auto flex min-h-0 w-full shrink flex-col",
                  "rounded-t-xl border border-border bg-card text-card-foreground shadow-lg outline-none",
                  dragHeight === null && SNAP_HEIGHT_CLASS[snap],
                )
              : cn(
                  "fixed inset-x-0 bottom-0 z-20 flex max-h-[75vh] flex-col",
                  "rounded-t-xl border-t border-border bg-card text-card-foreground shadow-lg",
                  "md:inset-y-0 md:right-0 md:left-auto md:top-0 md:bottom-auto md:h-full md:max-h-none",
                  "md:w-[400px] md:rounded-t-none md:rounded-l-xl md:border-t-0 md:border-l",
                  "outline-none",
                )
          }
        >
          {docked && (
            <BottomSheetHandle
              sheetRef={panelRef}
              snap={snap}
              onSnapChange={setSnap}
              onDragHeight={setDragHeight}
              label="aircraft detail"
            />
          )}
          <header className="flex shrink-0 items-start justify-between gap-2 border-b border-border px-4 py-3">
            <div className="flex min-w-0 flex-col gap-1.5">
              <h2 id={headingId} className="truncate text-lg font-semibold">
                {aircraft?.callsign ?? selectedIcao.toUpperCase()}
              </h2>
              <p className="text-xs text-muted-foreground">
                ICAO {selectedIcao.toUpperCase()} · Registration{" "}
                {aircraft?.registration ?? <UnknownValue />}
              </p>
              <div className="flex flex-wrap items-center gap-1.5">
                {aircraft && (
                  <PositionSourceBadge source={aircraft.position_source} />
                )}
                {aircraft && isEmergencySquawk(aircraft.squawk) && (
                  <EmergencySquawkBadge squawk={aircraft.squawk} />
                )}
                {aircraft &&
                  decoderEmergencyAddsToSquawk(
                    aircraft.decoder_emergency,
                    aircraft.squawk,
                  ) && (
                    <DecoderEmergencyBadge kind={aircraft.decoder_emergency} />
                  )}
              </div>
              <ShareControls
                className="-ml-1.5"
                url={shareUrl}
                title={aircraft?.callsign ?? selectedIcao.toUpperCase()}
              />
            </div>
            <button
              type="button"
              onClick={() => selectAircraft(null)}
              aria-label="Close aircraft detail"
              className="shrink-0 rounded-md p-1.5 text-muted-foreground outline-none transition-colors hover:bg-secondary hover:text-foreground focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-ring"
            >
              <X className="size-4" aria-hidden="true" />
            </button>
          </header>

          <div className={cn("overflow-y-auto", docked && "min-h-0 flex-1")}>
            {aircraft === null ? (
              <p className="px-4 py-4 text-sm text-muted-foreground">
                No live data for this aircraft.
              </p>
            ) : (
              <>
                {/* First, above Live: an active match is the most important
                 * thing the panel can say about an aircraft, and it is why
                 * the user clicked the row or the ringed icon that opened
                 * this. Renders nothing at all when nothing is matching. */}
                <InterestingSection interesting={aircraft.interesting} />
                <DetailSection title="Live">
                  <FieldRow
                    label="Altitude"
                    value={altitudeWithSelected(aircraft, units)}
                    provenanceSource={
                      aircraft.provenance.altitude_ft ?? "decoder"
                    }
                  />
                  <FieldRow
                    label="Ground speed"
                    value={formatSpeed(aircraft.ground_speed_kt, units)}
                    provenanceSource={
                      aircraft.provenance.ground_speed_kt ?? "decoder"
                    }
                  />
                  <FieldRow
                    label="Track"
                    value={formatDegreesWithCardinal(aircraft.track_deg)}
                    provenanceSource={
                      aircraft.provenance.track_deg ?? "decoder"
                    }
                  />
                  <FieldRow
                    label="Vertical rate"
                    value={
                      aircraft.vertical_rate_fpm === null ? null : (
                        <span className="inline-flex items-center gap-1">
                          <span aria-hidden="true">
                            {
                              TREND_GLYPH[
                                verticalTrend(aircraft.vertical_rate_fpm) ??
                                  "level"
                              ]
                            }
                          </span>
                          {formatVerticalRate(
                            aircraft.vertical_rate_fpm,
                            units,
                          )}
                        </span>
                      )
                    }
                    provenanceSource={
                      aircraft.provenance.vertical_rate_fpm ?? "decoder"
                    }
                  />
                  <FieldRow
                    label="Distance"
                    value={formatDistance(aircraft.distance_nm, units)}
                    provenanceSource={
                      aircraft.provenance.distance_nm ?? "decoder"
                    }
                  />
                  <FieldRow
                    label="Bearing"
                    value={formatDegreesWithCardinal(aircraft.bearing_deg)}
                    provenanceSource={
                      aircraft.provenance.bearing_deg ?? "decoder"
                    }
                  />
                  {lastKnown !== null && (
                    <FieldRow
                      label="Last known position"
                      value={
                        <span data-testid="last-known-position">
                          {lastKnownAge} ·{" "}
                          {lastKnownOnMap
                            ? "shown dimmed on the map"
                            : "hidden by the current filters"}
                        </span>
                      }
                    />
                  )}
                  <FieldRow
                    label="Squawk"
                    value={
                      aircraft.squawk === null ? null : (
                        <span className="inline-flex items-center gap-1.5">
                          {aircraft.squawk}
                          {isEmergencySquawk(aircraft.squawk) && (
                            <EmergencySquawkBadge squawk={aircraft.squawk} />
                          )}
                        </span>
                      )
                    }
                  />
                  <FieldRow
                    label="Signal (RSSI)"
                    value={formatRssi(aircraft.rssi_db)}
                  />
                  <FieldRow
                    label="Message count"
                    value={formatMessageCount(aircraft.message_count)}
                  />
                  <FieldRow
                    label="Last seen"
                    value={
                      <span>
                        {relativeAge}{" "}
                        <span className="text-muted-foreground">
                          (
                          {formatReceiverLocalTime(
                            aircraft.last_seen,
                            timezone,
                          )}
                          )
                        </span>
                      </span>
                    }
                  />
                  <FieldRow
                    label="On ground"
                    value={formatOnGround(aircraft.on_ground)}
                  />
                  {/* Slice 086: what the aircraft's own transmitter says it
                   * is — distinct from the metadata type below, which is
                   * what a registry says. */}
                  <FieldRow
                    label="Emitter category"
                    value={formatEmitterCategory(aircraft.emitter_category)}
                  />
                </DetailSection>

                <IdentityMetadataSection aircraft={aircraft} />

                <DetailSection title="Manufacture">
                  <FieldRow
                    label="Manufacture year"
                    value={
                      // `?? null`: an older server (or a replayed fixture)
                      // omits the key rather than sending `null`.
                      (aircraft.manufacture_year ?? null) === null
                        ? null
                        : String(aircraft.manufacture_year)
                    }
                    provenanceSource={
                      aircraft.provenance.manufacture_year ?? "decoder"
                    }
                  />
                  {/* Computed, not served: attributed to `derived` exactly as
                   * the detail page does (SPEC §22). */}
                  <FieldRow
                    label="Age"
                    value={formatAircraftAge(aircraft.manufacture_year ?? null)}
                    provenanceSource="derived"
                  />
                </DetailSection>

                {/* Reported route first (§2.6), with a locally inferred end
                 * standing in only where no source answered — SPEC §28 as
                 * amended for slice 071. Both rows always render: an end
                 * neither a source nor the airport context can supply is
                 * `Unknown`, which is the same thing the panel says about
                 * every other optional field, and is what a stock install with
                 * enrichment switched off shows for every aircraft. */}
                <RouteSection aircraft={aircraft} />

                {/* Local inference only (SPEC §41), and deliberately not part of
                 * the Route section above: what somebody told FlightSite and
                 * what FlightSite guessed stay apart, in the payload and on the
                 * screen. */}
                <NearestAirportSection
                  airport={aircraft.nearest_airport}
                  provenanceSource={aircraft.provenance.nearest_airport}
                  units={units}
                />

                <DetailSection title="History">
                  <p className="py-1 text-sm">
                    <Link
                      to={`/aircraft/${selectedIcao}`}
                      className="font-medium text-accent hover:underline"
                    >
                      View lifetime records &amp; full metadata
                    </Link>
                  </p>
                </DetailSection>

                <DetailSection title="External trackers">
                  <ExternalTrackerLinks aircraft={aircraft} />
                </DetailSection>

                <div className="px-4 py-3">
                  <TrackStats points={trackLive} />
                </div>
              </>
            )}
          </div>
        </div>
      </TooltipProvider>
    </DetailSectionHeadingLevel>
  );
}

/**
 * The Altitude row's value: the barometric altitude, with the autopilot's
 * selected altitude beside it when the decoder reported one (slice 086) —
 * "where it is" and "where it is going" read together, which is why this is
 * one row rather than two. Both go through `formatAltitude`, so a metric
 * install reads metres for both. `null` (→ Unknown) only when neither is
 * known; an unknown current altitude with a known target still shows the
 * target, labelled, beside the Unknown.
 */
function altitudeWithSelected(
  aircraft: LiveAircraft,
  units: UnitSystem,
): ReactNode | null {
  const current = formatAltitude(aircraft.altitude_ft, units);
  const selected = formatAltitude(aircraft.selected_altitude_ft ?? null, units);
  if (selected === null) {
    return current;
  }
  return (
    <span className="inline-flex flex-col items-end">
      <span>{current ?? <UnknownValue />}</span>
      <span className="text-xs font-normal text-muted-foreground">
        Selected {selected}
      </span>
    </span>
  );
}

/**
 * The Route section: what a source reported, or — where nothing did — what
 * the slice-027 airport context can stand in for (SPEC §28 as amended for
 * slice 071).
 *
 * Split out of the panel body because each row now answers two questions
 * (is there a reported ident? is there an inference that may fill the gap?)
 * and the answers drive both the value *and* its provenance: a reported end
 * is attributed to whichever source filed it (`vrs` or `aerodatabox`), an
 * inferred one to the `heuristic` that produced the airport context. The two
 * never blur, because a reported ident always wins.
 */
function RouteSection({ aircraft }: { aircraft: LiveAircraft }) {
  const inferredOrigin = inferredRouteEnd(aircraft, "origin");
  const inferredDestination = inferredRouteEnd(aircraft, "destination");

  return (
    <DetailSection title="Route">
      <FieldRow
        label="Origin"
        value={
          inferredOrigin === null
            ? routeEndpointValue({
                ident: aircraft.route.origin,
                name: aircraft.route.origin_name,
              })
            : inferredRouteEndValue({ airport: inferredOrigin, end: "origin" })
        }
        provenanceSource={
          inferredOrigin === null
            ? aircraft.provenance.route
            : aircraft.provenance.nearest_airport
        }
      />
      <FieldRow
        label="Destination"
        value={
          inferredDestination === null
            ? routeEndpointValue({
                ident: aircraft.route.destination,
                name: aircraft.route.destination_name,
              })
            : inferredRouteEndValue({
                airport: inferredDestination,
                end: "destination",
              })
        }
        provenanceSource={
          inferredDestination === null
            ? aircraft.provenance.route
            : aircraft.provenance.nearest_airport
        }
      />
    </DetailSection>
  );
}
