/**
 * The Aircraft page (roadmap slice 029, SPEC §56): every aircraft this
 * receiver has ever sighted, sorted and paginated server-side via
 * `GET /api/v1/aircraft`, with sort/page persisted in the URL. Rows open
 * the non-live aircraft detail route (`AircraftDetailPage`). Slice 083 adds
 * the filter box (`AircraftSearchBox`), whose `q` lives in the URL beside
 * sort and page.
 */

import { useCallback } from "react";

import { requireNavItem } from "@/components/shell/nav-items";
import { AircraftPaginationControls } from "@/features/aircraft-page/AircraftPaginationControls";
import { AircraftSearchBox } from "@/features/aircraft-page/AircraftSearchBox";
import { AircraftTable } from "@/features/aircraft-page/AircraftTable";
import { useAircraftTableState } from "@/features/aircraft-page/hooks/useAircraftTableState";
import { PAGE_SIZE } from "@/features/aircraft-page/lib/urlState";
import {
  QueryErrorBanner,
  QueryErrorState,
} from "@/features/history/components/QueryError";
import { EmptyResult } from "@/features/history/components/EmptyResult";
import { RefreshStatus } from "@/features/history/components/RefreshStatus";
import { TimezoneNote } from "@/features/history/components/TimezoneNote";
import { LIST_REFRESH_MS } from "@/features/history/lib/refresh";
import {
  useResponseTimer,
  useSlowResponseFlag,
} from "@/features/history/lib/useSlowResponse";
import { useAircraftListQuery, type AircraftSortKey } from "@/lib/api/aircraft";
import { isQueryBudgetExceeded } from "@/lib/api/queryBudget";
import { useReceiverQuery } from "@/lib/api/receiver";

const item = requireNavItem("/aircraft");

/** What to say when the server stopped the list at its read-statement budget
 * (`503 query_budget_exceeded`, slice 122). Chosen from the error's `code`,
 * never its message. This list has no time window, so the way out is the
 * sort or the search. */
const OVER_BUDGET_MESSAGE =
  "This sort is too slow to finish, so the server stopped it. Change the sort or narrow the search.";

export function AircraftPage() {
  const { state, setState } = useAircraftTableState();
  const receiverQuery = useReceiverQuery();
  // What is on screen: a different key is a different request, and resumes
  // auto-refresh until its own response has been timed (`useSlowResponse.ts`).
  const requestKey = JSON.stringify([
    state.sort,
    state.order,
    state.q,
    state.page,
  ]);
  const slowResponse = useSlowResponseFlag(requestKey);
  // Page 1 only: the list grows at the front, so polling a later page would
  // shuffle rows under the reader for no gain (`lib/refresh.ts`). Nor while
  // the last response was slow or stopped at the server's budget (slices 110
  // and 122): polling it would hold a read connection for nothing.
  const refetchInterval =
    state.page === 1 && !slowResponse.slow ? LIST_REFRESH_MS : false;
  // Nor on refocusing the tab while paused, which would re-run it too.
  const whilePaused = slowResponse.slow ? { refetchOnWindowFocus: false } : {};
  const listQuery = useAircraftListQuery(
    {
      limit: PAGE_SIZE,
      offset: (state.page - 1) * PAGE_SIZE,
      sort: state.sort,
      order: state.order,
      q: state.q,
    },
    { refetchInterval, ...whilePaused },
  );
  const overBudget = isQueryBudgetExceeded(listQuery.error);
  // A budget abort counts as slow however fast the 503 came back.
  useResponseTimer(listQuery.isFetching, requestKey, slowResponse.record, {
    overBudget,
  });
  const autoRefreshPaused = state.page === 1 && slowResponse.slow;
  const handleSearchChange = useCallback(
    (q: string | undefined) => setState({ q }),
    [setState],
  );

  const units = receiverQuery.data?.units ?? "aviation";
  const timezone = receiverQuery.data?.timezone ?? "UTC";

  function handleSortChange(key: AircraftSortKey) {
    if (key === state.sort) {
      setState({ order: state.order === "asc" ? "desc" : "asc" });
    } else {
      // A freshly-chosen column starts in the direction that shows the
      // most interesting rows first: newest/most/closest before
      // oldest/least/farthest.
      setState({ sort: key, order: "desc" });
    }
  }

  return (
    // `min-h-full`, not `h-full`: `<main>` is the scroll container, and a
    // column pinned to its height squeezes the table's `overflow-hidden`
    // wrapper to whatever is left instead of overflowing — which clipped the
    // table at about ten rows with nothing on the page able to scroll.
    <div className="flex min-h-full flex-col px-4 py-6 md:px-8">
      <header className="mb-4">
        <h1 className="text-2xl font-semibold tracking-tight">{item.label}</h1>
        <p className="text-sm text-muted-foreground">{item.description}</p>
        <TimezoneNote className="mt-1" timezone={timezone} />
        <RefreshStatus
          className="mt-1"
          updatedAt={listQuery.dataUpdatedAt}
          isFetching={listQuery.isFetching}
          onRefresh={() => void listQuery.refetch()}
          intervalMs={refetchInterval === false ? null : refetchInterval}
        />
        {autoRefreshPaused && (
          <p
            role="status"
            data-testid="auto-refresh-paused"
            className="mt-1 text-xs text-muted-foreground"
          >
            Auto-refresh paused: this sort is slow. Refresh by hand, or choose
            another sort.
          </p>
        )}
      </header>

      <AircraftSearchBox value={state.q} onChange={handleSearchChange} />

      {listQuery.isPending ? (
        <p role="status" className="text-sm text-muted-foreground">
          Loading aircraft…
        </p>
      ) : listQuery.data === undefined ? (
        // Nothing has ever loaded, so the failure *is* the page.
        <QueryErrorState
          message={
            overBudget
              ? OVER_BUDGET_MESSAGE
              : `Could not load the aircraft list: ${listQuery.error?.message ?? "the request failed"}`
          }
          onRetry={() => void listQuery.refetch()}
          isRetrying={listQuery.isFetching}
        />
      ) : (
        <>
          {/* A failed refetch behind rows that are already on screen: keep
           * them, keep the sort headers, keep the pagination, and say what
           * happened above them (review R2-04). */}
          {listQuery.isError && (
            <QueryErrorBanner
              message={
                overBudget
                  ? OVER_BUDGET_MESSAGE
                  : `Could not refresh the aircraft list: ${listQuery.error.message}.`
              }
              onRetry={() => void listQuery.refetch()}
              isRetrying={listQuery.isFetching}
            />
          )}
          {listQuery.data.items.length === 0 ? (
            <EmptyResult
              message={
                state.q === undefined
                  ? "This receiver hasn’t sighted any aircraft yet."
                  : `No aircraft match “${state.q}”. Try fewer characters, or clear the filter.`
              }
              page={state.page}
              onBackToFirstPage={() => setState({ page: 1 })}
            />
          ) : (
            <div className="overflow-hidden rounded-lg border border-border">
              <AircraftTable
                rows={listQuery.data.items}
                sort={state.sort}
                order={state.order}
                onSortChange={handleSortChange}
                units={units}
                timezone={timezone}
                refreshing={listQuery.isFetching && listQuery.isPlaceholderData}
              />
              <AircraftPaginationControls
                page={state.page}
                pageSize={PAGE_SIZE}
                rowCount={listQuery.data.items.length}
                total={listQuery.data.total}
                noun={{ singular: "aircraft", plural: "aircraft" }}
                onPageChange={(page) => setState({ page })}
              />
            </div>
          )}
        </>
      )}
    </div>
  );
}
