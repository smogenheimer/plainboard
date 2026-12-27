import clsx from "clsx";
import { Columns2, FileText, FileX, History, Trash2, Upload } from "lucide-react";
import { memo, useRef, useState, type DragEvent } from "react";
import { useTranslation } from "react-i18next";
import type { Attachment } from "../api/types";
import { chatTime, formatBytes, formatDateTime } from "../lib/format";
import { isMediaFile, isVideoFile, thumbSrc } from "../lib/media";
import { AttachmentLink } from "./AttachmentLink";
import { CompareVersions } from "./CompareVersions";
import { Badge, Button, IconButton } from "./ui";
import { VideoThumb } from "./VideoThumb";
import { dragsFiles, droppedFiles } from "../lib/drag";

const FIRST = 12; // more files are shown on request: a ticket with dozens of screenshots stays quick to open

const isImage = (a: Attachment) => isMediaFile(a) && !isVideoFile(a) && !a.purged_at;

/** Files of a ticket or an idea: thumbnails, upload by button or drop, removal. Media open via onView.
 *  Only current versions are shown (#21); a file a newer one replaced is under "Earlier versions". */
export const AttachmentGrid = memo(function AttachmentGrid({
  attachments,
  reviewIds,
  onUpload,
  onView,
  onRemove,
  canWrite,
}: {
  attachments: Attachment[];
  reviewIds?: Set<number>;
  onUpload: (files: FileList | File[]) => void;
  onView: (id: number) => void;
  onRemove: (attachment: Attachment) => void;
  canWrite: boolean;
}) {
  const { t } = useTranslation();
  const input = useRef<HTMLInputElement>(null);
  const [over, setOver] = useState(false);
  const [all, setAll] = useState(false);
  const [earlierOpen, setEarlierOpen] = useState(false);
  const [comparing, setComparing] = useState<{ older: Attachment; newer: Attachment } | null>(null);
  const current = attachments.filter((a) => !a.replaced_by);
  const earlier = attachments.filter((a) => a.replaced_by);
  const byId = new Map(attachments.map((a) => [a.id, a]));
  // Files added while it is open are shown too, not hidden behind the button.
  const [known] = useState(current.length);
  const shown = all ? current : [...current.slice(0, FIRST), ...current.slice(Math.max(FIRST, known))];
  const hidden = current.length - shown.length;

  const predecessor = (a: Attachment) => {
    const older = a.replaces_id ? byId.get(a.replaces_id) : undefined;
    return older && isImage(a) && isImage(older) ? older : undefined;
  };

  const onDrop = (e: DragEvent) => {
    setOver(false);
    if (!dragsFiles(e)) return;
    e.preventDefault();
    onUpload(droppedFiles(e));
  };

  const tile = (a: Attachment) => {
    const older = a.replaced_by ? undefined : predecessor(a);
    return (
      <div key={a.id} className="group relative overflow-hidden rounded-sm ring-1 ring-line">
        {a.purged_at ? (
          <div className="flex h-24 w-full flex-col items-center justify-center gap-1 bg-sunk px-2 text-center text-fg-3">
            <FileX className="size-7 text-line-2" />
            <span>{t("ticket.filePurged", { date: formatDateTime(a.purged_at), days: a.purged_after_days ?? 0 })}</span>
          </div>
        ) : isMediaFile(a) ? (
          <button type="button" onClick={() => onView(a.id)} className="block h-24 w-full cursor-zoom-in">
            {isVideoFile(a) ? <VideoThumb src={`/api/attachments/${a.id}`} /> : <img src={thumbSrc(a.id, 400)} alt={a.filename} loading="lazy" decoding="async" className="h-24 w-full object-cover" />}
          </button>
        ) : (
          <AttachmentLink file={a} className="flex h-24 w-full items-center justify-center bg-sunk">
            <FileText className="size-8 text-line-2" />
          </AttachmentLink>
        )}
        {a.purged_at ? (
          <span className="block w-full truncate px-2 py-1 text-fg-3" title={a.filename}>
            {a.filename} · {formatBytes(a.size)}
          </span>
        ) : (
          <AttachmentLink file={a} className="block w-full truncate px-2 py-1">
            {a.filename} <span className="text-fg-3" title={formatDateTime(a.created_at)}>
              · {formatBytes(a.size)} · {chatTime(a.created_at)}
            </span>
          </AttachmentLink>
        )}
        {(a.version ?? 1) > 1 && (
          <Badge className="absolute bottom-8 left-1">{t("ticket.version", { version: a.version })}</Badge>
        )}
        {older && (
          <IconButton label={t("ticket.compare")} onClick={() => setComparing({ older, newer: a })} className="absolute right-1 bottom-8 bg-bg">
            <Columns2 className="size-3.5" />
          </IconButton>
        )}
        {reviewIds?.has(a.id) && (
          <Badge tone="amber" className="absolute top-1 left-1">
            {t("ticket.forReview")}
          </Badge>
        )}
        {canWrite && (
          <IconButton label={t("common.delete")} onClick={() => onRemove(a)} className="absolute top-1 right-1 bg-bg opacity-0 group-hover:opacity-100 touch:opacity-100">
            <Trash2 className="size-3.5" />
          </IconButton>
        )}
      </div>
    );
  };

  return (
    <section>
      <div className="mb-2 flex items-center justify-between">
        <h3 className="caps text-fg-2">{t("ticket.attachments")}</h3>
        {canWrite && (
          <Button size="sm" variant="ghost" icon={<Upload className="size-3.5" />} onClick={() => input.current?.click()}>
            {t("ticket.upload")}
          </Button>
        )}
      </div>
      <input
        ref={input}
        type="file"
        multiple
        hidden
        onChange={(e) => {
          if (e.target.files) onUpload(e.target.files);
          e.target.value = "";
        }}
      />
      <div
        onDragOver={
          canWrite
            ? (e) => {
                if (!dragsFiles(e)) return;
                e.preventDefault();
                setOver(true);
              }
            : undefined
        }
        onDragLeave={canWrite ? () => setOver(false) : undefined}
        onDrop={canWrite ? onDrop : undefined}
        className={clsx("rounded-sm p-2 transition-colors", canWrite && "border border-dashed", over ? "border-fg bg-sunk" : "border-line")}
      >
        {current.length === 0 ? (
          <p className="py-3 text-center text-fg-3">{t(canWrite ? "ticket.dropFiles" : "ticket.noFiles")}</p>
        ) : (
          <div className="grid grid-cols-2 gap-2 sm:grid-cols-3">{shown.map((a) => tile(a))}</div>
        )}
        {(hidden > 0 || all) && current.length > FIRST && (
          <Button size="sm" variant="ghost" className="mt-2 w-full" onClick={() => setAll(!all)}>
            {all ? t("ticket.fewerFiles") : t("ticket.allFiles", { count: current.length })}
          </Button>
        )}
        {earlier.length > 0 && (
          <div className="mt-2 space-y-2">
            <Button size="sm" variant="ghost" icon={<History className="size-3.5" />} className="w-full" onClick={() => setEarlierOpen(!earlierOpen)}>
              {earlierOpen ? t("ticket.hideEarlier") : t("ticket.showEarlier", { count: earlier.length })}
            </Button>
            {earlierOpen && <div className="grid grid-cols-2 gap-2 opacity-75 sm:grid-cols-3">{earlier.map((a) => tile(a))}</div>}
          </div>
        )}
      </div>
      {comparing && <CompareVersions older={comparing.older} newer={comparing.newer} onClose={() => setComparing(null)} />}
    </section>
  );
});
