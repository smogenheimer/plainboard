import clsx from "clsx";
import { Flag } from "lucide-react";
import { createContext } from "react";
import { useTranslation } from "react-i18next";
import { useArchivedEpics, useEpics } from "../../api/queries";
import type { Epic } from "../../api/types";
import { Select } from "../../components/ui";
import { useShell } from "../layout/shell-context";

/** The epic the board is filtered to: a ticket added there goes into it. */
export const BoardEpicContext = createContext<number | null>(null);

/** The project's active epics, and a ticket's own epic when it is archived: archiving keeps its tickets in it. */
export function useEpicsWith(current: number | null | undefined): Epic[] {
  const { project } = useShell();
  const active = useEpics(project.id).data;
  const missing = current != null && !!active && !active.some((e) => e.id === current);
  const archived = useArchivedEpics(project.id, missing).data?.find((e) => e.id === current);
  return [...(active ?? []), ...(missing && archived ? [archived] : [])];
}

/** Picks a ticket's epic (#47): those not done yet, and the current one even when it is done or archived. */
export function EpicSelect({ value, onChange, className }: { value: number | null | undefined; onChange: (id: number | null) => void; className?: string }) {
  const { t } = useTranslation();
  const epics = useEpicsWith(value).filter((e) => e.status !== "done" || e.id === value);
  return (
    <Select value={value ?? ""} onChange={(e) => onChange(e.target.value ? Number(e.target.value) : null)} className={className} aria-label={t("epics.epic")}>
      <option value="">{t("epics.none")}</option>
      {epics.map((e) => (
        <option key={e.id} value={e.id}>
          {`${e.ref} ${e.title}`}
        </option>
      ))}
    </Select>
  );
}

/** The board's epic filter (#47), next to the label filter; it combines with that one and the search. */
export function EpicFilter({ value, onChange }: { value: number | null; onChange: (id: number | null) => void }) {
  const { t } = useTranslation();
  const { project } = useShell();
  const epics = useEpics(project.id).data ?? [];
  if (!epics.length && value === null) return null;
  return (
    // A wrapper sets the width: a width on the Select itself loses against the field's w-full.
    <div className="w-40 shrink-0 max-sm:w-auto max-sm:max-w-40 max-sm:min-w-0 max-sm:flex-1">
      <Select value={value ?? ""} onChange={(e) => onChange(e.target.value ? Number(e.target.value) : null)} aria-label={t("epics.filter")}>
        <option value="">{t("epics.all")}</option>
        {epics.map((e) => (
          <option key={e.id} value={e.id}>
            {`${e.ref} ${e.title}`}
          </option>
        ))}
      </Select>
    </div>
  );
}

/** A small tag on a board card: the epic's reference, its title on hover. */
export function EpicTag({ epicId, className }: { epicId: number; className?: string }) {
  const { project } = useShell();
  const epic = (useEpics(project.id).data ?? []).find((e) => e.id === epicId);
  if (!epic) return null;
  return (
    <span data-part="epic" title={epic.title} className={clsx("inline-flex items-center gap-1", className)}>
      <Flag className="size-3" />
      {epic.ref}
    </span>
  );
}

/** Its tickets done of all, as a bar. */
export function EpicProgress({ epic, className }: { epic: Epic; className?: string }) {
  const { t } = useTranslation();
  const share = epic.total ? epic.done / epic.total : 0;
  const percent = Math.round(share * 100);
  return (
    <div className={clsx("flex items-center gap-2", className)}>
      <div
        role="progressbar"
        aria-valuemin={0}
        aria-valuemax={epic.total}
        aria-valuenow={epic.done}
        aria-label={t("epics.progress", { done: epic.done, total: epic.total })}
        className="h-1.5 min-w-16 flex-1 overflow-hidden rounded-full bg-sunk ring-1 ring-line ring-inset"
      >
        <div className="h-full rounded-full bg-fg" style={{ width: `${percent}%` }} />
      </div>
      <span className="w-10 shrink-0 text-right font-medium tabular-nums" title={t("epics.progress", { done: epic.done, total: epic.total })}>
        {percent}%
      </span>
    </div>
  );
}
