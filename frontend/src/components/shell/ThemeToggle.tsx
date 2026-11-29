import { Monitor, Moon, Sun, type LucideIcon } from "lucide-react";

import { Button } from "@/components/ui/button";
import type { Theme } from "@/lib/theme";
import { useUiStore } from "@/store/useUiStore";

export interface ThemeToggleProps {
  /** When true, renders icon-only (used in the collapsed sidebar). */
  collapsed?: boolean;
}

/** Icon and label for each stored preference — `"system"` is what
 * roadmap slice 082 adds to the pre-existing dark/light pair. */
const THEME_PRESENTATION: Record<Theme, { icon: LucideIcon; label: string }> = {
  dark: { icon: Moon, label: "Dark theme" },
  light: { icon: Sun, label: "Light theme" },
  system: { icon: Monitor, label: "System theme" },
};

/** Appended to the state label so the name also says what clicking does. */
const ACTION_SUFFIX = "— click to change theme";

/**
 * A single button that cycles Dark -> Light -> System -> Dark
 * (`useUiStore.toggleTheme`). A three-way cycle rather than a three-option
 * control keeps the same one-control footprint the pre-082 dark/light
 * toggle had — important in the collapsed sidebar, where there is room for
 * exactly one icon button — while still making System reachable from
 * anywhere the toggle already lives.
 *
 * The accessible name always starts with the current state ("Dark theme")
 * and ends with what the button does (SPEC §80: state is carried by text,
 * not by the icon alone). Expanded, the visible label is part of the name and
 * a fixed `sr-only` suffix adds the action, so the name contains the visible
 * text (WCAG 2.5.3 Label in Name; axe 4.14 enforces it as
 * `label-content-name-mismatch`). Collapsed, there is no visible text, so an
 * `aria-label` carries the same name.
 */
export function ThemeToggle({ collapsed = false }: ThemeToggleProps) {
  const theme = useUiStore((state) => state.theme);
  const toggleTheme = useUiStore((state) => state.toggleTheme);
  const { icon: Icon, label } = THEME_PRESENTATION[theme];

  return (
    <Button
      type="button"
      variant="outline"
      size={collapsed ? "icon" : "default"}
      className={collapsed ? undefined : "w-full justify-start"}
      onClick={toggleTheme}
      aria-label={collapsed ? `${label} ${ACTION_SUFFIX}` : undefined}
    >
      <Icon className="size-4" aria-hidden="true" />
      {!collapsed && (
        <>
          <span>{label}</span> <span className="sr-only">{ACTION_SUFFIX}</span>
        </>
      )}
    </Button>
  );
}
