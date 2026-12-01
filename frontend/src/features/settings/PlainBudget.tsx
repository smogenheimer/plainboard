import { useEffect, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import type { LimitWindow } from "../../api/types";
import { Input } from "../../components/ui";
import { limitName } from "../chat/LimitsRing";

type Budgets = Record<string, number> | null | undefined;

// Without the float noise of the multiplication (0.07 * 100); save() keeps an untouched share exactly.
const toPercent = (share?: number) => (share != null && share > 0 && share < 1 ? String(Number((share * 100).toPrecision(12))) : "");

/** Plain Budget (#24): where a window's line is, the lowest of the budgets given (a subscription's, a project's); null: none. */
export function budgetOf(name: string, ...given: Budgets[]): number | null {
  const shares = given.map((budgets) => budgets?.[name]).filter((share): share is number => share != null && share > 0 && share < 1);
  return shares.length ? Math.min(...shares) : null;
}

/** One percent field per usage window the provider reported (and per window that has a budget), with how full it
 * is now. Empty or 100: no budget. Saved when a field is left. */
export function BudgetFields({ windows, budgets, onSave }: { windows: LimitWindow[]; budgets: Budgets; onSave: (budgets: Record<string, number>) => void }) {
  const { t } = useTranslation();
  const known = new Map(windows.map((w) => [w.name, w]));
  for (const name of Object.keys(budgets ?? {})) if (!known.has(name)) known.set(name, { name, utilization: -1, resets_at: null, status: null });
  const stored = JSON.stringify(budgets ?? {});
  const [draft, setDraft] = useState<Record<string, string>>({});
  const [invalid, setInvalid] = useState(false);
  const before = useRef<Record<string, number>>({});
  // New stored budgets (a save's answer, another person's change) refresh the fields nobody is changing; a field
  // with unsaved input keeps it.
  useEffect(() => {
    const current = JSON.parse(stored) as Record<string, number>;
    const previous = before.current;
    before.current = current;
    setDraft((draft) => {
      const next: Record<string, string> = {};
      for (const name of new Set([...Object.keys(draft), ...Object.keys(current)])) {
        const clean = (draft[name] ?? "") === toPercent(previous[name]);
        next[name] = clean ? toPercent(current[name]) : draft[name];
      }
      return next;
    });
  }, [stored]);

  const save = () => {
    const current = JSON.parse(stored) as Record<string, number>;
    const next: Record<string, number> = {};
    for (const [name, text] of Object.entries(draft)) {
      if (!text.trim()) continue;
      // An untouched field keeps its share exactly: the percentage shown may be rounded.
      if (current[name] > 0 && current[name] < 1 && text === toPercent(current[name])) {
        next[name] = current[name];
        continue;
      }
      const value = Number(text);
      if (!Number.isFinite(value) || value <= 0 || value > 100) return setInvalid(true);
      if (value < 100) next[name] = value / 100;
    }
    setInvalid(false);
    if (JSON.stringify(next) !== JSON.stringify(Object.fromEntries(Object.entries(current).filter(([, v]) => v < 1)))) onSave(next);
  };

  if (!known.size) return <p className="text-fg-3">{t("budget.noWindows")}</p>;
  return (
    <div className="space-y-1.5" data-part="plain-budget">
      {[...known.values()].map((window) => (
        <label key={window.name} className="grid grid-cols-[minmax(0,1fr)_auto_auto] items-center gap-x-3">
          <span className="break-words">{limitName(t, window)}</span>
          <span className="flex items-center gap-1">
            {/* The field's own w-full would win over a width here: the span sizes it. */}
            <span className="w-20">
            <Input
              type="number"
              min="1"
              max="100"
              step="any"
              aria-label={t("budget.field", { window: limitName(t, window) })}
              placeholder="100"
              value={draft[window.name] ?? ""}
              onChange={(e) => setDraft({ ...draft, [window.name]: e.target.value })}
              onBlur={save}
            />
            </span>
            %
          </span>
          <span className="min-w-16 text-right whitespace-nowrap text-fg-3">{window.utilization >= 0 ? t("budget.now", { percent: Math.round(window.utilization * 100) }) : ""}</span>
        </label>
      ))}
      {invalid && <p className="text-you-fg">{t("budget.invalid")}</p>}
    </div>
  );
}
