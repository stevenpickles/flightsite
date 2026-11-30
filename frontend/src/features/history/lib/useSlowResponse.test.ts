import { act, renderHook } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import {
  SLOW_RESPONSE_MS,
  useResponseTimer,
  useSlowResponseFlag,
} from "@/features/history/lib/useSlowResponse";

interface Props {
  isFetching: boolean;
  requestKey: string;
  overBudget?: boolean;
}

/** Both hooks wired the way the Sightings page wires them, on a fake clock. */
function setup(initial: Props) {
  const clock = { now: 0 };
  const now = () => clock.now;
  const hook = renderHook(
    ({ isFetching, requestKey, overBudget }: Props) => {
      const flag = useSlowResponseFlag(requestKey);
      useResponseTimer(isFetching, requestKey, flag.record, {
        overBudget,
        now,
      });
      return flag.slow;
    },
    { initialProps: initial },
  );
  /** One fetch of `requestKey` that takes `ms`. */
  function fetchFor(requestKey: string, ms: number, overBudget = false) {
    hook.rerender({ isFetching: true, requestKey });
    act(() => {
      clock.now += ms;
    });
    hook.rerender({ isFetching: false, requestKey, overBudget });
  }
  function advance(ms: number) {
    act(() => {
      clock.now += ms;
    });
  }
  return { hook, fetchFor, advance };
}

describe("useSlowResponseFlag + useResponseTimer", () => {
  it("is not slow before anything has been timed", () => {
    const { hook } = setup({ isFetching: false, requestKey: "a" });
    expect(hook.result.current).toBe(false);
  });

  it("stays live after a fast response", () => {
    const { hook, fetchFor } = setup({ isFetching: false, requestKey: "a" });
    fetchFor("a", 150);
    expect(hook.result.current).toBe(false);
  });

  it("pauses after a response slower than the threshold", () => {
    const { hook, fetchFor } = setup({ isFetching: false, requestKey: "a" });
    fetchFor("a", SLOW_RESPONSE_MS + 1);
    expect(hook.result.current).toBe(true);
  });

  it("does not pause at exactly the threshold", () => {
    const { hook, fetchFor } = setup({ isFetching: false, requestKey: "a" });
    fetchFor("a", SLOW_RESPONSE_MS);
    expect(hook.result.current).toBe(false);
  });

  it("resumes when the same request next answers quickly", () => {
    const { hook, fetchFor } = setup({ isFetching: false, requestKey: "a" });
    fetchFor("a", 5_000);
    expect(hook.result.current).toBe(true);
    fetchFor("a", 100);
    expect(hook.result.current).toBe(false);
  });

  it("resumes at once when the request changes (sort, filter, window, page)", () => {
    const { hook, fetchFor } = setup({ isFetching: false, requestKey: "a" });
    fetchFor("a", 5_000);
    expect(hook.result.current).toBe(true);
    hook.rerender({ isFetching: false, requestKey: "b" });
    expect(hook.result.current).toBe(false);
  });

  it("times the new request, not the old one, when the key changes mid-flight", () => {
    const { hook, advance } = setup({ isFetching: false, requestKey: "a" });
    // "a" has been in flight for 5 s when the user re-sorts; "b" then answers
    // 100 ms later. Timed from "a"'s start it would read as slow.
    hook.rerender({ isFetching: true, requestKey: "a" });
    advance(5_000);
    hook.rerender({ isFetching: true, requestKey: "b" });
    advance(100);
    hook.rerender({ isFetching: false, requestKey: "b" });
    expect(hook.result.current).toBe(false);
  });

  it("a slow response for an old request does not pause the new one", () => {
    const { hook, fetchFor } = setup({ isFetching: false, requestKey: "a" });
    fetchFor("a", 5_000);
    fetchFor("b", 100);
    expect(hook.result.current).toBe(false);
    // Going back to "a" reads as not slow until "a" has been timed again.
    hook.rerender({ isFetching: false, requestKey: "a" });
    expect(hook.result.current).toBe(false);
  });

  it("pauses after a budget abort however fast the 503 came back (slice 122)", () => {
    const { hook, fetchFor } = setup({ isFetching: false, requestKey: "a" });
    fetchFor("a", 50, true);
    expect(hook.result.current).toBe(true);
  });

  it("resumes after a budget abort once the same request answers in time", () => {
    const { hook, fetchFor } = setup({ isFetching: false, requestKey: "a" });
    fetchFor("a", 50, true);
    fetchFor("a", 100);
    expect(hook.result.current).toBe(false);
  });

  it("resumes after a budget abort when the request changes", () => {
    const { hook, fetchFor } = setup({ isFetching: false, requestKey: "a" });
    fetchFor("a", 50, true);
    hook.rerender({ isFetching: false, requestKey: "b" });
    expect(hook.result.current).toBe(false);
  });
});
