import { useQueryClient } from "@tanstack/react-query";
import clsx from "clsx";
import { Check, CircleCheck, CircleSlash, Clock, Eye, FileText, Hand, MessageCircle, UserRound } from "lucide-react";
import { memo, useCallback, useState } from "react";
import { useTranslation } from "react-i18next";
import { ApiError, api } from "../../api/client";
import { qk } from "../../api/queries";
import type { Attachment, Decision } from "../../api/types";
import { VideoThumb } from "../../components/VideoThumb";
import { isImageFile, isMediaFile, isVideoFile, thumbSrc } from "../../lib/media";
import { useDraft } from "../../lib/drafts";
import { exactTime } from "../../lib/format";
import { useNow } from "../../lib/time";
import { AttachmentLink } from "../../components/AttachmentLink";
import { Markdown, TicketText } from "../../components/Markdown";
import { Button, ErrorText, Textarea } from "../../components/ui";
import { useShell } from "../layout/shell-context";

export const isImage = isImageFile;
export const isMedia = isMediaFile;

/** Attachments of open decisions the team waits for: those still wait for the user's review. */
export function reviewAttachmentIds(decisions: Decision[]): Set<number> {
  return new Set(decisions.filter((d) => d.status === "open" && !d.optional).flatMap((d) => [...d.attachment_ids, ...d.options.flatMap((o) => o.attachment_ids)]));
}

function Thumbs({ ids, attachments, onView, small }: { ids: number[]; attachments: Attachment[]; onView: (id: number) => void; small?: boolean }) {
  const { t } = useTranslation();
  // Attachments can be deleted after the question was asked.
  const files = ids.map((id) => attachments.find((a) => a.id === id)).filter((a) => a !== undefined);
  if (!files.length) return null;
  const box = small ? "size-10" : "h-28 w-full";
  return (
    <div className={clsx("gap-1.5", small ? "flex flex-wrap" : "grid grid-cols-[repeat(auto-fit,minmax(6rem,1fr))]")}>
      {files.map((a) =>
        isMedia(a) ? (
          <button key={a.id} type="button" onClick={() => onView(a.id)} title={a.filename} className={clsx("relative cursor-zoom-in overflow-hidden rounded-sm ring-1 ring-line", box)}>
            {isVideoFile(a) ? <VideoThumb src={`/api/attachments/${a.id}`} /> : <img src={thumbSrc(a.id, small ? 200 : 400)} alt={a.filename} loading="lazy" decoding="async" className="size-full object-cover" />}
            {!small && a.replaced_by && <span className="absolute top-1 left-1 rounded-sm bg-bg px-1 text-fg-2">{t("ticket.replacedSince")}</span>}
          </button>
        ) : (
          <AttachmentLink
            key={a.id}
            file={a}
            title={a.filename}
            className={clsx("flex flex-col items-center justify-center gap-1 overflow-hidden rounded-sm bg-sunk px-1 text-fg-3 ring-1 ring-line", box)}
          >
            <FileText className="size-4 shrink-0" />
            {!small && <span className="w-full truncate text-center">{a.filename}</span>}
          </AttachmentLink>
        ),
      )}
    </div>
  );
}

/** What happens with an optional decision without an answer. */
function WithoutAnswer({ decideBy }: { decideBy: string | null | undefined }) {
  const { t } = useTranslation();
  const now = useNow();
  const text = !decideBy ? t("decision.noLimit") : Date.parse(decideBy) <= now ? t("decision.timeUp") : t("decision.withLimit", { when: exactTime(decideBy) });
  return <p className="text-fg-2">{text}</p>;
}

function OpenDecision({ decision, attachments, onView, onLate }: { decision: Decision; attachments: Attachment[]; onView: (id: number) => void; onLate: (id: number, note: string) => void }) {
  const { t } = useTranslation();
  const { project, agents, agentById, openChat, chat, canWrite } = useShell();
  const qc = useQueryClient();
  const [note, setNote, clearNote] = useDraft(`decision:${decision.id}`);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const asker = agentById(decision.requested_by_agent_id) ?? agents.find((a) => a.is_manager);
  const visual = decision.options.some((o) => o.attachment_ids.length > 0);
  const action = decision.kind === "action";
  const Icon = action ? UserRound : decision.kind === "review" ? Eye : Hand;

  const send = async (optionIndex: number | null) => {
    setBusy(true);
    setError(null);
    try {
      await api.post(`/decisions/${decision.id}/answer`, { option_index: optionIndex, text: note,
        attachment_ids: [...decision.attachment_ids, ...decision.options.flatMap((o) => o.attachment_ids)],
      });
      clearNote();
      qc.invalidateQueries({ queryKey: qk.task(decision.task_id) });
      qc.invalidateQueries({ queryKey: qk.tasks(project.id) });
    } catch (err) {
      if (err instanceof ApiError && err.status === 409) {
        // Someone was faster, e.g. the manager after the time limit: the closed decision shows the outcome.
        onLate(decision.id, note.trim());
        clearNote();
        qc.invalidateQueries({ queryKey: qk.tasks(project.id) });
        await qc.invalidateQueries({ queryKey: qk.task(decision.task_id) });
      } else setError(err);
    } finally {
      setBusy(false);
    }
  };

  return (
    <div data-part={decision.optional ? "decision-optional" : undefined} className={clsx("space-y-3 rounded-sm p-3 ring-1", decision.optional ? "bg-sunk ring-line-2" : "bg-you-bg ring-you")}>
      <div>
        <div className={clsx("flex flex-wrap items-center gap-x-2 font-semibold", decision.optional ? "text-fg-2" : "text-you-fg")}>
          <span className="flex items-center gap-1">
            <Icon className="size-3.5" />
            {decision.optional ? t("decision.optional") : t(`decision.titles.${decision.kind}`, { defaultValue: t("decision.title") })}
          </span>
          {asker && <span className="font-normal text-fg-3">{t("decision.requestedBy", { name: asker.name })}</span>}
        </div>
        {decision.optional && <WithoutAnswer decideBy={decision.decide_by} />}
        <p className="mt-1 font-medium text-fg"><TicketText text={decision.question} /></p>
        {decision.details && <Markdown className="mt-1">{decision.details}</Markdown>}
      </div>
      <Thumbs ids={decision.attachment_ids} attachments={attachments} onView={onView} />
      {decision.options.length > 0 && (
        <div className={clsx("grid gap-2", visual && "sm:grid-cols-2")}>
          {decision.options.map((option, index) => (
            <div key={index} className="flex flex-col gap-2 rounded-sm bg-bg p-2 ring-1 ring-line">
              <Thumbs ids={option.attachment_ids} attachments={attachments} onView={onView} />
              <div className={clsx("flex flex-1 gap-2", visual ? "flex-col" : "items-center")}>
                <div className="min-w-0 flex-1">
                  {index === decision.recommended_option && <div className="caps text-fg-3">{t("decision.recommended")}</div>}
                  <div className="font-medium">{option.label}</div>
                  {option.description && <Markdown className="text-fg-2">{option.description}</Markdown>}
                </div>
                {canWrite && (
                  <Button size="sm" className="shrink-0" disabled={busy} onClick={() => send(index)}>
                    {t("decision.choose")}
                  </Button>
                )}
              </div>
            </div>
          ))}
        </div>
      )}
      {!canWrite && <p className="text-fg-3">{t("members.readOnlyShort")}</p>}
      {canWrite && (
        <Textarea
          rows={2}
          value={note}
          disabled={busy}
          placeholder={t(action ? "decision.actionNote" : decision.options.length ? "decision.notePlaceholder" : "decision.answerPlaceholder")}
          onChange={(e) => setNote(e.target.value)}
        />
      )}
      {canWrite && <div className="flex flex-wrap items-center justify-end gap-2">
        {asker && chat && (
          <Button size="sm" variant="ghost" icon={<MessageCircle className="size-3.5" />} onClick={() => openChat(asker.id)}>
            {t("decision.askInChat", { name: asker.name })}
          </Button>
        )}
        {action ? (
          <Button size="sm" variant="primary" icon={<Check className="size-3.5" />} loading={busy} onClick={() => send(null)}>
            {t("decision.actionDone")}
          </Button>
        ) : (
          <Button size="sm" variant="primary" disabled={busy || !note.trim()} onClick={() => send(null)}>
            {t("decision.sendAnswer")}
          </Button>
        )}
      </div>}
      <ErrorText error={error} />
    </div>
  );
}

/** Said ahead of time (#18): what the agent will need later. Nothing to do yet, so no answer here. */
function AnnouncedDecision({ decision }: { decision: Decision }) {
  const { t } = useTranslation();
  const { agentById } = useShell();
  const by = agentById(decision.requested_by_agent_id);
  return (
    <div className="flex items-start gap-2 rounded-sm border border-dashed border-line px-3 py-2 text-fg-2">
      <Clock className="mt-px size-3.5 shrink-0 text-fg-3" />
      <div className="min-w-0 flex-1 space-y-1">
        <div className="caps text-fg-3">{t("decision.announced")}</div>
        <TicketText text={decision.question} />
        {decision.details && <Markdown>{decision.details}</Markdown>}
        <div className="text-fg-3">{by ? t("decision.announcedBy", { name: by.name }) : t("decision.announcedNote")}</div>
      </div>
    </div>
  );
}

function ClosedDecision({ decision, attachments, onView, late }: { decision: Decision; attachments: Attachment[]; onView: (id: number) => void; late?: string }) {
  const { t } = useTranslation();
  const { agentById } = useShell();
  const chosen = decision.answer_option === null ? undefined : decision.options[decision.answer_option];
  const byManager = decision.answered_by === "manager";
  // The manager's text next to an option is its reason.
  const reason = byManager && chosen ? decision.answer_text : "";
  const answer = [decision.kind === "action" ? t("decision.done") : chosen?.label, reason ? "" : decision.answer_text].filter(Boolean).join(" — ");
  const recorder = decision.answered_by === "agent" ? agentById(decision.requested_by_agent_id) : undefined;
  return (
    <div className="flex items-start gap-2 rounded-sm bg-sunk px-3 py-2 text-fg-3">
      {decision.status === "answered" ? <CircleCheck className="mt-px size-3.5 shrink-0 text-ok" /> : <CircleSlash className="mt-px size-3.5 shrink-0" />}
      <div className="min-w-0 flex-1 space-y-1">
        <div>
          <TicketText text={decision.question} />
        </div>
        {decision.status === "answered" ? (
          <div className="font-medium text-fg">
            {answer}
            {recorder && <span className="ml-1 font-normal text-fg-3">{t("decision.recordedBy", { name: recorder.name })}</span>}
          </div>
        ) : (
          <div>{t("decision.withdrawn")}</div>
        )}
        {decision.status === "answered" && byManager && (
          <div className="text-fg-2">
            <span className="font-semibold">{t("decision.decidedByManager")}</span>
            {reason && <>: <TicketText text={reason} /></>}
          </div>
        )}
        {late !== undefined && (
          <div role="status" className="text-fg-2">
            {t("decision.late")}
            {late && <span className="block whitespace-pre-wrap">{t("decision.lateNote", { text: late })}</span>}
          </div>
        )}
      </div>
      {chosen && <Thumbs small ids={chosen.attachment_ids} attachments={attachments} onView={onView} />}
    </div>
  );
}

export const Decisions = memo(function Decisions({ decisions, attachments, onView }: { decisions: Decision[]; attachments: Attachment[]; onView: (id: number) => void }) {
  // Answers that came after the decision was closed, with the note typed for them.
  const [late, setLate] = useState<Record<number, string>>({});
  const onLate = useCallback((id: number, note: string) => setLate((old) => ({ ...old, [id]: note })), []);
  if (!decisions.length) return null;
  const open = decisions.filter((d) => d.status === "open").sort((a, b) => Number(!!a.optional) - Number(!!b.optional));
  const announced = decisions.filter((d) => d.status === "announced");
  const closed = decisions.filter((d) => d.status === "answered" || d.status === "withdrawn");
  return (
    <section className="space-y-2">
      {open.map((d) => (
        <OpenDecision key={d.id} decision={d} attachments={attachments} onView={onView} onLate={onLate} />
      ))}
      {announced.map((d) => (
        <AnnouncedDecision key={d.id} decision={d} />
      ))}
      {closed.map((d) => (
        <ClosedDecision key={d.id} decision={d} attachments={attachments} onView={onView} late={late[d.id]} />
      ))}
    </section>
  );
});
