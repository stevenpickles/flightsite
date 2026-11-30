import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { beforeEach, describe, expect, it } from "vitest";

import { LiveMapJumpLink } from "@/features/aircraft-detail/components/LiveMapJumpLink";
import { useLiveAircraftStore } from "@/features/map/aircraft/store/useLiveAircraftStore";
import { useMapFocusRequestStore } from "@/features/map/store/useMapFocusRequestStore";

beforeEach(() => {
  useLiveAircraftStore.getState().reset();
  useMapFocusRequestStore.getState().clearFocus();
});

describe("LiveMapJumpLink", () => {
  it("selects the aircraft, asks the map to centre on it and goes to the Live Map (#358)", async () => {
    render(
      <MemoryRouter initialEntries={["/aircraft/acc31a"]}>
        <Routes>
          <Route path="/" element={<p>live map</p>} />
          <Route
            path="/aircraft/:icao"
            element={<LiveMapJumpLink icao="acc31a" />}
          />
        </Routes>
      </MemoryRouter>,
    );

    await userEvent.click(screen.getByRole("button", { name: /view on map/i }));

    expect(useLiveAircraftStore.getState().selectedIcao).toBe("acc31a");
    expect(useMapFocusRequestStore.getState().icao).toBe("acc31a");
    expect(screen.getByText("live map")).toBeInTheDocument();
  });
});
