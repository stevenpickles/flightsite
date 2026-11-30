import { act, render, screen } from "@testing-library/react";
import { useEffect } from "react";
import {
  createMemoryRouter,
  Outlet,
  RouterProvider,
  useLocation,
  useNavigate,
} from "react-router-dom";
import { beforeEach, describe, expect, it } from "vitest";

import { useLiveMapUrlSync } from "@/features/filters/hooks/useLiveMapUrlSync";
import { useFilterStore } from "@/features/filters/store/useFilterStore";
import { useLiveAircraftStore } from "@/features/map/aircraft/store/useLiveAircraftStore";
import { DEFAULT_FILTERS } from "@/features/filters/types";
import {
  focusAircraftOnMap,
  useMapFocusRequestStore,
} from "@/features/map/store/useMapFocusRequestStore";
import { navigateTo, registerNavigator } from "@/lib/navigation";

// Mirrors AppShell: registers the router's navigate, skipping a same-path hop.
function Shell() {
  const navigate = useNavigate();
  const { pathname } = useLocation();
  useEffect(() => {
    registerNavigator((path) => {
      if (path !== pathname) {
        void navigate(path);
      }
    });
    return () => registerNavigator(null);
  }, [navigate, pathname]);
  return <Outlet />;
}

// Mirrors LiveMapPage's hook order.
function MapPage() {
  useLiveMapUrlSync();
  const { search } = useLocation();
  return <div data-testid="search">{search}</div>;
}

function renderApp() {
  const router = createMemoryRouter(
    [
      {
        element: <Shell />,
        children: [
          { path: "/", element: <MapPage /> },
          { path: "/analytics", element: <div>analytics</div> },
        ],
      },
    ],
    { initialEntries: ["/analytics"] },
  );
  render(<RouterProvider router={router} />);
  return router;
}

beforeEach(() => {
  useLiveAircraftStore.getState().reset();
  useFilterStore.setState({ filters: DEFAULT_FILTERS });
  useMapFocusRequestStore.getState().clearFocus();
});

describe("selection URL after a notification click from another route", () => {
  it("leaves ?selected=<icao> on the Live Map URL", async () => {
    const router = renderApp();
    // The dispatch.ts click path: navigate, then select + focus.
    await act(async () => {
      navigateTo("/");
      focusAircraftOnMap("abc123");
    });
    expect(router.state.location.pathname).toBe("/");
    expect(await screen.findByTestId("search")).toBeTruthy();
    expect(router.state.location.search).toBe("?selected=abc123");
  });
});
