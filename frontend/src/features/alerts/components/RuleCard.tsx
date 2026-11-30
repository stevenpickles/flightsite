import { useId, useState } from "react";

import { Button } from "@/components/ui/button";
import { RuleBuilderForm } from "@/features/alerts/components/RuleBuilderForm";
import { ConfirmDangerDialog } from "@/features/settings/components/ConfirmDangerDialog";
import { AlertSeverityBadge } from "@/features/sightings/components/AlertSeverityBadge";
import {
  useDeleteAlertRuleMutation,
  useUpdateAlertRuleMutation,
  type AlertRule,
  type AlertRuleWriteInput,
} from "@/lib/api/alertRules";
import { useWatchlistsQuery, type Watchlist } from "@/lib/api/watchlists";

function errorMessage(error: unknown): string | null {
  if (!error) {
    return null;
  }
  return error instanceof Error ? error.message : "Something went wrong.";
}

/**
 * Substitutes a watchlist's name for its bare id in the backend's own
 * `describes` prose (R4-09). The backend cannot do this itself —
 * `RuleConditions.describe()` has no join to the watchlists table, only the
 * id the condition stores — so this is client-side, matching the exact
 * phrase `RuleConditions.describe()` produces
 * (`backend/src/flightsite/alerts/model.py`: `f"on watchlist
 * {self.watchlist_id}"`) rather than a loose regex over every digit in the
 * list. A watchlist that no longer exists (deleted, or the query still
 * loading) falls back to the id, exactly what the backend already shows. */
function resolveWatchlistNames(
  rule: AlertRule,
  watchlists: readonly Watchlist[],
): string[] {
  const watchlistId = rule.conditions.watchlist_id;
  if (watchlistId === null || watchlistId === undefined) {
    return rule.describes;
  }
  const bare = `on watchlist ${watchlistId}`;
  const watchlist = watchlists.find((entry) => entry.id === watchlistId);
  if (watchlist === undefined) {
    return rule.describes;
  }
  return rule.describes.map((phrase) =>
    phrase === bare ? `on watchlist ${watchlist.name}` : phrase,
  );
}

/** The whole of a rule as a write body — what "toggle enabled" and "save an
 * edit" both send, because `PUT` is a full replace rather than a patch. A
 * partial update of an `AND` condition set would be ambiguous about whether
 * an omitted condition was meant to be removed. */
function writeBodyFor(
  rule: AlertRule,
  overrides: Partial<AlertRuleWriteInput> = {},
): AlertRuleWriteInput {
  return {
    name: rule.name,
    description: rule.description,
    severity: rule.severity,
    conditions: rule.conditions,
    enabled: rule.enabled,
    ...overrides,
  };
}

export interface RuleCardProps {
  rule: AlertRule;
  /** The shipped template this rule came from, by name; `null` for a
   * user-written rule, or for a `template_key` this build no longer ships. */
  templateName: string | null;
  /**
   * Show what this rule has actually caught (issue #98). Omitted where there
   * is no history to drill into — the card then simply does not offer the
   * control rather than offering one that goes nowhere.
   */
  onShowMatches?: (rule: AlertRule) => void;
}

/**
 * One alert rule: what it is called, how loudly it fires, where it came
 * from, what it actually asks, and whether it is on.
 *
 * Status is text first (SPEC §80, never colour alone): a disabled rule says
 * "Disabled", and severity is the badge's own word rather than a tint. The
 * conditions are rendered from the backend's `describes`, so this card and a
 * notification and the alert history all say the same thing about a rule
 * instead of three renderings that drift.
 */
export function RuleCard({ rule, templateName, onShowMatches }: RuleCardProps) {
  const [editing, setEditing] = useState(false);
  // R4-10: a native `window.confirm` guarded this delete — unstyled,
  // theme-ignoring, and some browsers let a user suppress it for the
  // session, after which the button becomes a one-click irreversible
  // delete that also removes every alert this rule has recorded.
  const [confirmingDelete, setConfirmingDelete] = useState(false);
  const headingId = useId();
  const editorId = useId();
  // The visible text and the accessible name derive from one variable so
  // they cannot drift (WCAG 2.5.3 Label in Name, issue #351).
  const editLabel = editing ? "Close" : "Edit";

  const updateMutation = useUpdateAlertRuleMutation();
  const deleteMutation = useDeleteAlertRuleMutation();
  // Already loaded by the rule builder whenever a watchlist condition is
  // being edited, so this is a cached read, not a second request.
  const watchlistsQuery = useWatchlistsQuery();
  const describedPhrases = resolveWatchlistNames(
    rule,
    watchlistsQuery.data?.watchlists ?? [],
  );

  const actionError =
    errorMessage(updateMutation.error) ?? errorMessage(deleteMutation.error);

  function toggleEnabled(): void {
    updateMutation.mutate({
      ruleId: rule.id,
      input: writeBodyFor(rule, { enabled: !rule.enabled }),
    });
  }

  function confirmDelete(): void {
    deleteMutation.mutate(rule.id, {
      onSuccess: () => {
        setConfirmingDelete(false);
      },
    });
  }

  function handleSave(input: AlertRuleWriteInput): void {
    updateMutation.mutate(
      { ruleId: rule.id, input },
      {
        onSuccess: () => {
          setEditing(false);
        },
      },
    );
  }

  return (
    <article
      aria-labelledby={headingId}
      className="flex flex-col gap-3 rounded-lg border border-border bg-card p-4"
    >
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div className="space-y-1">
          <h3 id={headingId} className="text-sm font-semibold text-foreground">
            {rule.name}
          </h3>
          <div className="flex flex-wrap items-center gap-2">
            <AlertSeverityBadge severity={rule.severity} />
            <span
              className={
                rule.enabled
                  ? "inline-flex items-center rounded-full border border-border px-2 py-0.5 text-xs font-semibold text-muted-foreground"
                  : "inline-flex items-center rounded-full border border-warning/60 px-2 py-0.5 text-xs font-semibold text-warning"
              }
            >
              {rule.enabled ? "Enabled" : "Disabled"}
            </span>
            {templateName !== null && (
              <span className="inline-flex items-center rounded-full border border-border px-2 py-0.5 text-xs text-muted-foreground">
                From template: {templateName}
              </span>
            )}
          </div>
          {rule.description !== null && (
            <p className="text-xs text-muted-foreground">{rule.description}</p>
          )}
        </div>

        <div className="flex gap-2">
          {onShowMatches && (
            <Button
              type="button"
              variant="ghost"
              size="sm"
              // Named per rule: several cards offer this control at once, and
              // "Show matches" alone would leave a screen-reader user with a
              // list of identically-labelled buttons.
              aria-label={`Show matches for ${rule.name}`}
              onClick={() => {
                onShowMatches(rule);
              }}
            >
              Show matches
            </Button>
          )}
          <Button
            type="button"
            variant="outline"
            size="sm"
            disabled={updateMutation.isPending}
            aria-label={`${rule.enabled ? "Disable" : "Enable"} ${rule.name}`}
            onClick={toggleEnabled}
          >
            {rule.enabled ? "Disable" : "Enable"}
          </Button>
          <Button
            type="button"
            variant="ghost"
            size="sm"
            aria-expanded={editing}
            aria-controls={editing ? editorId : undefined}
            aria-label={
              editing
                ? `${editLabel} ${rule.name} editor`
                : `${editLabel} ${rule.name}`
            }
            onClick={() => {
              setEditing((current) => !current);
            }}
          >
            {editLabel}
          </Button>
          <Button
            type="button"
            variant="destructive"
            size="sm"
            disabled={deleteMutation.isPending}
            aria-label={`Delete ${rule.name}`}
            onClick={() => {
              setConfirmingDelete(true);
            }}
          >
            Delete
          </Button>
        </div>
      </div>

      <div className="space-y-1">
        <h4 className="text-xs font-medium text-muted-foreground">
          Matches aircraft that are
        </h4>
        <ul className="flex flex-col gap-0.5 text-xs text-foreground">
          {describedPhrases.map((phrase) => (
            <li key={phrase}>{phrase}</li>
          ))}
        </ul>
        {rule.conditions.applies_on_ground === true && (
          <p className="text-xs text-muted-foreground">
            Includes aircraft on the ground.
          </p>
        )}
      </div>

      {actionError && (
        <p role="alert" className="text-xs text-destructive">
          {actionError}
        </p>
      )}

      {editing && (
        <div id={editorId}>
          <RuleBuilderForm
            rule={rule}
            submitLabel="Save changes"
            isPending={updateMutation.isPending}
            serverError={errorMessage(updateMutation.error)}
            onSubmit={handleSave}
            onCancel={() => {
              setEditing(false);
            }}
          />
        </div>
      )}

      <ConfirmDangerDialog
        open={confirmingDelete}
        onClose={() => {
          setConfirmingDelete(false);
        }}
        title={`Delete "${rule.name}"?`}
        confirmLabel="Delete"
        pendingLabel="Deleting…"
        isPending={deleteMutation.isPending}
        onConfirm={confirmDelete}
      >
        <p>The alerts it has already recorded are deleted with it.</p>
      </ConfirmDangerDialog>
    </article>
  );
}
