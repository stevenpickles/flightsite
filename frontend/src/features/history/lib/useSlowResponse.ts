/**
 * Pause a list's auto-refresh while its responses are slow (slice 110, #321).
 *
 * Some Sightings requests are inherently expensive: a text-column sort over
 * Since T0, or over a long window, orders every sighting in range by joined
 * metadata — seconds on a desktop over three years of history and tens of
 * seconds on a Pi 4. Polling such a page every 30 s would keep one of the
 * backend's five read connections busy for most of every minute, for a page
 * whose first rows barely change. So when the last response for what is on
 * screen took longer than {@link SLOW_RESPONSE_MS}, the page stops polling and
 * says so; a fast response (a manual refresh that came back quickly) or a
 * different request (sort, filter, window, page) resumes it.
 *
 * Two hooks because the page needs the answer *before* it creates its
 * queries (it decides their `refetchInterval`) but can only time a query
 * after creating it: {@link useSlowResponseFlag} holds the answer,
 * {@link useResponseTimer} measures each fetch and records into it.
 */

import { useCallback, useEffect, useRef, useState } from "react";

/** A response slower than this pauses auto-refresh. */
export const SLOW_RESPONSE_MS = 2_000;

export interface SlowResponseFlag {
  /** Whether the last response for the current request key was slow. */
  slow: boolean;
  /** Record the outcome of one timed fetch of `key`. */
  record: (key: string, slow: boolean) => void;
}

/** Whether the last response for `key` was slow. A different `key` reads as
 * not slow until its own response has been timed. */
export function useSlowResponseFlag(key: string): SlowResponseFlag {
  const [slowKey, setSlowKey] = useState<string | null>(null);
  const record = useCallback((timed: string, slow: boolean) => {
    setSlowKey(slow ? timed : null);
  }, []);
  return { slow: slowKey === key, record };
}

/** Wall-clock milliseconds: resolution enough for a two-second threshold. */
function wallClockNow(): number {
  return Date.now();
}

/** Time every fetch of `key` (an `isFetching` true → false transition) and
 * report whether it exceeded {@link SLOW_RESPONSE_MS}. */
export function useResponseTimer(
  isFetching: boolean,
  key: string,
  record: SlowResponseFlag["record"],
  now: () => number = wallClockNow,
): void {
  const started = useRef<{ key: string; at: number } | null>(null);
  useEffect(() => {
    if (isFetching) {
      // A new key while a fetch is in flight restarts the clock for it.
      if (started.current === null || started.current.key !== key) {
        started.current = { key, at: now() };
      }
      return;
    }
    const fetch = started.current;
    started.current = null;
    if (fetch !== null) {
      record(fetch.key, now() - fetch.at > SLOW_RESPONSE_MS);
    }
  }, [isFetching, key, record, now]);
}
