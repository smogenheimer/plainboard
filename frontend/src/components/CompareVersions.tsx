import { useState } from "react";
import { useTranslation } from "react-i18next";
import type { Attachment } from "../api/types";
import { Modal, Segmented } from "./ui";

/** An image against the version it replaced (#21): one over the other with a slider, or side by side. ``names``:
 * a title and captions of their own, e.g. a ticket's before and after picture (#34). */
export function CompareVersions({
  older,
  newer,
  onClose,
  source,
  names,
  initialMode = "slider",
}: {
  older: Attachment;
  newer: Attachment;
  onClose: () => void;
  source?: (a: Attachment) => string;
  names?: { title: string; older: string; newer: string };
  initialMode?: "slider" | "side";
}) {
  const { t } = useTranslation();
  const [mode, setMode] = useState<"slider" | "side">(initialMode);
  const [at, setAt] = useState(50);
  const src = source ?? ((a: Attachment) => `/api/attachments/${a.id}`); // the Mini App gives its own (#26)
  const label = (a: Attachment) => (names ? `${a === older ? names.older : names.newer} - ${a.filename}` : t("ticket.versionLabel", { version: a.version ?? 1, name: a.filename }));
  return (
    <Modal open onClose={onClose} width="max-w-5xl" title={names?.title ?? t("ticket.compareTitle", { name: newer.filename })}>
      <div className="space-y-3">
        <Segmented
          aria-label={t("ticket.compareMode")}
          value={mode}
          onChange={setMode}
          options={[
            { value: "slider", label: t("ticket.compareSlider") },
            { value: "side", label: t("ticket.compareSide") },
          ]}
        />
        {mode === "side" ? (
          <div className="grid gap-3 sm:grid-cols-2">
            {[older, newer].map((a) => (
              <figure key={a.id} className="space-y-1">
                <img src={src(a)} alt={a.filename} className="w-full rounded-sm ring-1 ring-line" />
                <figcaption className="text-fg-3">{label(a)}</figcaption>
              </figure>
            ))}
          </div>
        ) : (
          <div className="space-y-2">
            <div className="relative overflow-hidden rounded-sm ring-1 ring-line">
              <img src={src(newer)} alt={newer.filename} className="block w-full" />
              <img
                src={src(older)}
                alt={older.filename}
                className="absolute inset-0 block h-full w-full object-contain object-top"
                style={{ clipPath: `inset(0 ${100 - at}% 0 0)` }}
              />
              <div className="pointer-events-none absolute inset-y-0 w-0.5 bg-fg" style={{ left: `${at}%` }} />
            </div>
            <input type="range" min={0} max={100} value={at} onChange={(e) => setAt(Number(e.target.value))} aria-label={t("ticket.compareSlider")} className="w-full" />
            <div className="flex justify-between text-fg-3">
              <span>{label(older)}</span>
              <span>{label(newer)}</span>
            </div>
          </div>
        )}
      </div>
    </Modal>
  );
}
