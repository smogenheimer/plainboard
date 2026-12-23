import { useQueryClient } from "@tanstack/react-query";
import { Archive, ArchiveRestore, Bot, ChevronDown, ChevronRight, CircleDashed, CircleDot, ExternalLink, Hourglass, Lightbulb, Pencil, Play, Send, Trash2, X } from "lucide-react";
import { useCallback, useEffect, useMemo, useRef, useState, type ClipboardEvent, type ReactNode } from "react";
import { useTranslation } from "react-i18next";
import { api, errorMessage } from "../../api/client";
import { qk, useMe, useMeta, useTask } from "../../api/queries";
import type { Assignment, Attachment, Comment, Priority, TaskDetail, TaskStatus } from "../../api/types";
import { AttachmentGrid } from "../../components/AttachmentGrid";
import { Lightbox } from "../../components/Lightbox";
import { isVideoFile } from "../../lib/media";
import { Markdown } from "../../components/Markdown";
import { useMentionPicker, useReadMentionsOf } from "../../components/Mentions";
import { AgentSquare, AgentDot, Badge, Button, ErrorText, IconButton, Input, Modal, Segmented, Select, Spinner, Textarea, Toggle } from "../../components/ui";
import { CompareVersions } from "../../components/CompareVersions";
import { PROOF_KINDS, proofPair } from "../../lib/proof";
import { formatDateTime, timeAgo } from "../../lib/format";
import { useDuration, useWorkSeconds } from "../../lib/time";
import { useDraft } from "../../lib/drafts";
import { limitWaitText, waitOf } from "../../lib/limitWait";
import { useShell } from "../layout/shell-context";
import { STATUSES } from "./Board";
import { Decisions, isMedia, reviewAttachmentIds } from "./Decisions";
import { FlowTicket } from "../flow/Integrations";
import { Label } from "./TaskCard";
import { PreferredMemberSelect } from "./PreferredMember";
import { EpicSelect, useEpicsWith } from "./Epics";
import { languageName } from "../projects/CustomerLanguages";

const PRIORITIES: Priority[] = ["low", "medium", "high", "urgent"];

export function TaskModal({ taskId, onClose }: { taskId: number; onClose: () => void }) {
  const { t } = useTranslation();
  const { project, canWrite, agentById, openIssue } = useShell();
  // A runnerless board has no manager to hand to.
  const canHandToManager = canWrite && !useMeta().data?.runnerless;
  const qc = useQueryClient();
  const task = useTask(taskId);
  const epics = useEpicsWith(task.data?.epic_id);
  const [error, setError] = useState<unknown>(null);
  const [viewing, setViewing] = useState<number | null>(null);

  const patch = async (body: Omit<Partial<TaskDetail>, "customer_texts"> & { archived?: boolean; customer_texts?: CustomerBody["customer_texts"] }) => {
    setError(null);
    try {
      await api.patch(`/tasks/${taskId}`, body);
      qc.invalidateQueries({ queryKey: qk.task(taskId) });
      qc.invalidateQueries({ queryKey: qk.tasks(project.id) });
      qc.invalidateQueries({ queryKey: qk.epics(project.id) }); // their progress and tickets (#47)
    } catch (err) {
      setError(err);
    }
  };

  // Stable, like the ticket's unchanged parts: the attachments are not drawn again on every update of the ticket.
  const upload = useCallback(
    async (files: FileList | File[]) => {
      if (!files.length) return;
      const form = new FormData();
      for (const file of Array.from(files)) form.append("files", file, file.name || "pasted.png");
      try {
        await api.post(`/tasks/${taskId}/attachments`, form);
        qc.invalidateQueries({ queryKey: qk.task(taskId) });
      } catch (err) {
        setError(err);
      }
    },
    [taskId, qc],
  );

  const removeAttachment = useCallback(
    async (a: Attachment) => {
      try {
        await api.del(`/attachments/${a.id}`);
        qc.invalidateQueries({ queryKey: qk.task(taskId) });
      } catch (err) {
        setError(err);
      }
    },
    [taskId, qc],
  );
  const decisions = task.data?.decisions;
  const reviewIds = useMemo(() => reviewAttachmentIds(decisions ?? []), [decisions]);

  const onPaste = (e: ClipboardEvent) => {
    const files = Array.from(e.clipboardData.files);
    if (files.length) {
      e.preventDefault();
      void upload(files);
    }
  };

  if (!task.data) {
    return (
      <Modal open onClose={onClose} title="">
        <div className="flex justify-center py-10">{task.error ? <ErrorText error={task.error} /> : <Spinner />}</div>
      </Modal>
    );
  }
  const data = task.data;
  const images = data.attachments.filter((a) => isMedia(a) && !a.purged_at);

  const handToManager = async () => {
    setError(null);
    try {
      await api.post(`/tasks/${taskId}/start`);
      qc.invalidateQueries({ queryKey: qk.task(taskId) });
    } catch (err) {
      setError(err);
    }
  };

  const toIdea = async () => {
    setError(null);
    try {
      await api.post(`/tasks/${taskId}/to-idea`);
      qc.invalidateQueries({ queryKey: qk.tasks(project.id) });
      qc.invalidateQueries({ queryKey: qk.ideas(project.id) });
      qc.invalidateQueries({ queryKey: qk.epics(project.id) });
      onClose();
    } catch (err) {
      setError(err);
    }
  };

  const remove = async () => {
    if (!confirm(t("ticket.confirmDelete", { number: data.number }))) return;
    await api.del(`/tasks/${taskId}`);
    qc.invalidateQueries({ queryKey: qk.tasks(project.id) });
    qc.invalidateQueries({ queryKey: qk.epics(project.id) });
    onClose();
  };

  return (
    <Modal
      open
      onClose={onClose}
      width="max-w-4xl"
      title={
        <div className="flex items-center gap-2">
          <span className="font-normal text-fg-3">#{data.number}</span>
          <TitleEditor value={data.title} onSave={(title) => patch({ title })} canWrite={canWrite} />
        </div>
      }
    >
      {data.archived_at && (
        <div className="mb-4 flex flex-wrap items-center gap-2 rounded-sm bg-sunk px-3 py-2 text-fg-2">
          <Archive className="size-4 shrink-0" />
          <span className="flex-1">{t("archive.archivedOn", { date: formatDateTime(data.archived_at) })}</span>
          {canWrite && (
            <Button size="sm" icon={<ArchiveRestore className="size-3.5" />} onClick={() => patch({ archived: false })}>
              {t("archive.restore")}
            </Button>
          )}
        </div>
      )}
      <div className="mb-6 empty:hidden">
        <Decisions decisions={data.decisions} attachments={data.attachments} onView={setViewing} />
      </div>
      <div className="grid grid-cols-1 gap-6 md:grid-cols-[minmax(0,1fr)_220px]" onPaste={canWrite ? onPaste : undefined}>
        <div className="min-w-0 space-y-6">
          <FlowTicket taskId={taskId} />
          <DescriptionEditor draftKey={`description:${taskId}`} value={data.description} onSave={(description) => patch({ description })} canWrite={canWrite} />
          {(canWrite || data.test_steps) && (
            <DescriptionEditor
              draftKey={`test-steps:${taskId}`}
              value={data.test_steps ?? ""}
              onSave={(test_steps) => patch({ test_steps })}
              canWrite={canWrite}
              title={t("ticket.testSteps")}
              placeholder={t("ticket.testStepsPlaceholder")}
              addLabel={t("ticket.testStepsAdd")}
            />
          )}
          {data.needs_visual_proof && <VisualProof attachments={data.attachments} onView={setViewing} />}
          <CustomerTexts task={data} languages={project.customer_languages?.length ? project.customer_languages : ["en"]} onSave={patch} canWrite={canWrite} />
          <AttachmentGrid
            attachments={data.attachments}
            reviewIds={reviewIds}
            onUpload={upload}
            onView={setViewing}
            onRemove={removeAttachment}
            canWrite={canWrite}
          />
          {data.state && (
            <section>
              <SectionTitle right={data.state_updated_at && <span className="text-fg-3">{timeAgo(data.state_updated_at)}</span>}>{t("ticket.state")}</SectionTitle>
              <div className="rounded-sm bg-sunk px-3 py-2" title={t("ticket.stateHint")}>
                <Markdown>{data.state}</Markdown>
              </div>
            </section>
          )}
          {!!data.commit_refs?.length && (
            <section>
              <SectionTitle>{t("ticket.commitReferences")}</SectionTitle>
              <ul className="divide-y divide-line">
                {data.commit_refs.map(({ repository, sha, url }) => (
                  <li key={`${repository} ${sha}`} className="flex flex-wrap items-baseline gap-x-2 py-2">
                    <span className="min-w-0 break-all">{repository}</span>
                    {url && /^https?:\/\//i.test(url) ? (
                      <a className="font-mono underline" href={url} target="_blank" rel="noopener noreferrer" title={sha}>
                        {sha.slice(0, 12)}
                      </a>
                    ) : <code title={sha}>{sha.slice(0, 12)}</code>}
                  </li>
                ))}
              </ul>
            </section>
          )}
          <Assignments assignments={data.assignments} canWrite={canWrite} />
          <Comments key={taskId} taskId={taskId} comments={data.comments} total={data.comment_count} canWrite={canWrite} />
        </div>
        <aside className="order-first min-w-0 space-y-4 md:order-none">
          {canHandToManager && (
            <>
              <Button variant="primary" className="w-full" icon={<Play className="size-3.5" />} onClick={handToManager} disabled={data.manager_active}>
                {data.manager_active ? t("ticket.withManager") : t("ticket.handToManager")}
              </Button>
              <p className="-mt-2 text-fg-3">{t("ticket.handToManagerHint")}</p>
            </>
          )}
          <SideField label={t("ticket.status")}>
            {canWrite ? (
              <Select value={data.status} onChange={(e) => patch({ status: e.target.value as TaskStatus })} aria-label={t("ticket.status")}>
                {STATUSES.map((s) => (
                  <option key={s} value={s}>
                    {t(`taskStatus.${s}`)}
                  </option>
                ))}
              </Select>
            ) : (
              <div>{t(`taskStatus.${data.status}`)}</div>
            )}
          </SideField>
          <SideField label={t("ticket.priority")}>
            {canWrite ? (
              <Select value={data.priority} onChange={(e) => patch({ priority: e.target.value as Priority })} aria-label={t("ticket.priority")}>
                {PRIORITIES.map((p) => (
                  <option key={p} value={p}>
                    {t(`priority.${p}`)}
                  </option>
                ))}
              </Select>
            ) : (
              <div>{t(`priority.${data.priority}`)}</div>
            )}
          </SideField>
          <SideField label={t("epics.epic")}>
            {canWrite ? (
              <EpicSelect value={data.epic_id} onChange={(id) => patch({ epic_id: id })} />
            ) : (
              <div className="break-words">{(data.epic_id && epics.find((e) => e.id === data.epic_id)?.title) || t("epics.none")}</div>
            )}
          </SideField>
          <SideField label={t("ticket.preferred")}>
            {canWrite ? (
              <PreferredMemberSelect value={data.preferred_agent_id} onChange={(id) => patch({ preferred_agent_id: id })} />
            ) : (
              <div>{(data.preferred_agent_id && agentById(data.preferred_agent_id)?.name) || t("ticket.preferredNone")}</div>
            )}
            <p className="text-fg-3">{t("ticket.preferredHint")}</p>
          </SideField>
          <SideField label={t("ticket.labels")}>
            <LabelsEditor value={data.labels} onSave={(labels) => patch({ labels })} canWrite={canWrite} />
          </SideField>
          {canWrite ? (
            <div title={t("ticket.visualProofHint")}>
              <Toggle checked={!!data.needs_visual_proof} onChange={(on) => patch({ needs_visual_proof: on })} label={t("ticket.visualProof")} />
            </div>
          ) : (
            data.needs_visual_proof && <div className="text-fg-2">{t("ticket.visualProof")}</div>
          )}
          {data.issue && (
            <SideField label={t("ticket.issue")}>
              <div data-part="ticket-issue" className="flex items-start gap-1">
                <button
                  type="button"
                  onClick={() => {
                    onClose();
                    openIssue(data.issue!.id);
                  }}
                  className="flex min-w-0 flex-1 items-start gap-1.5 text-left hover:underline"
                  title={t("ticket.issueOpen")}
                >
                  <CircleDot className="mt-0.5 size-4 shrink-0 text-fg-3" />
                  <span className="min-w-0 break-words">
                    {data.issue.number && <span className="text-fg-3">{data.issue.source_kind !== "project" && "#"}{data.issue.number} </span>}
                    {data.issue.title}
                    <span className="block text-fg-3">{data.issue.source_name}</span>
                  </span>
                </button>
                {data.issue.url && (
                  <a href={data.issue.url} target="_blank" rel="noreferrer" aria-label={t("ticket.issueExternal", { source: data.issue.source_name })} title={t("ticket.issueExternal", { source: data.issue.source_name })} className="inline-flex size-7 shrink-0 items-center justify-center rounded-sm text-fg-3 hover:bg-sunk hover:text-fg touch:size-11">
                    <ExternalLink className="size-4" />
                  </a>
                )}
              </div>
            </SideField>
          )}
          <div className="space-y-1 border-t border-line pt-3 text-fg-3">
            <div>{t("ticket.created", { when: timeAgo(data.created_at) })}</div>
            <div>{t("ticket.updated", { when: timeAgo(data.updated_at) })}</div>
            <WorkTime task={data} />
          </div>
          {canWrite && (
            <div className="flex flex-wrap gap-2">
              {data.status === "backlog" && !data.archived_at && (
                <Button size="sm" icon={<Lightbulb className="size-3.5" />} onClick={toIdea} title={t("ticket.toIdeaHint")}>
                  {t("ticket.toIdea")}
                </Button>
              )}
              <Button variant="danger" size="sm" icon={<Trash2 className="size-3.5" />} onClick={remove}>
                {t("common.delete")}
              </Button>
            </div>
          )}
          <ErrorText error={error} />
        </aside>
      </div>
      {viewing !== null && (
        <Lightbox
          images={images.map((a) => ({ src: `/api/attachments/${a.id}`, alt: a.filename, video: isVideoFile(a) }))}
          start={Math.max(
            images.findIndex((a) => a.id === viewing),
            0,
          )}
          onClose={() => setViewing(null)}
        />
      )}
    </Modal>
  );
}

function SideField({ label, children }: { label: string; children: ReactNode }) {
  return (
    <div className="space-y-1">
      <div className="font-medium text-fg-3">{label}</div>
      {children}
    </div>
  );
}

function SectionTitle({ children, right }: { children: ReactNode; right?: ReactNode }) {
  return (
    <div className="mb-2 flex items-center justify-between">
      <h3 className="caps text-fg-2">{children}</h3>
      {right}
    </div>
  );
}

function TitleEditor({ value, onSave, canWrite }: { value: string; onSave: (v: string) => void; canWrite: boolean }) {
  const [draft, setDraft] = useState(value);
  useEffect(() => setDraft(value), [value]);
  if (!canWrite) return <span className="min-w-0 flex-1 px-1 py-0.5">{value}</span>;
  return (
    <input
      value={draft}
      onChange={(e) => setDraft(e.target.value)}
      onBlur={() => draft.trim() && draft !== value && onSave(draft.trim())}
      onKeyDown={(e) => e.key === "Enter" && (e.target as HTMLInputElement).blur()}
      className="min-w-0 flex-1 rounded-sm bg-transparent px-1 py-0.5 outline-none hover:bg-sunk focus:bg-sunk"
    />
  );
}

export type CustomerBody = { customer_title?: string; customer_description?: string; customer_texts?: Record<string, { title?: string; description?: string }> };

type CustomerTextsOf = Pick<TaskDetail, "customer_title" | "customer_description"> & { customer_texts?: TaskDetail["customer_texts"] };

/** The public texts of a ticket (or an idea, #220), one tab per customer language of the project (the default
 * first). With one language there are no tabs. Tabs without a title are marked: customers get the default language there. */
export function CustomerTexts({
  task,
  languages,
  onSave,
  canWrite,
  hints = { hint: "ticket.customerHint", defaultHint: "ticket.customerDefaultHint" },
}: {
  task: CustomerTextsOf;
  languages: string[];
  onSave: (body: CustomerBody) => void;
  canWrite: boolean;
  hints?: { hint: string; defaultHint: string };
}) {
  const { t, i18n } = useTranslation();
  const name = (code: string) => languageName(code, i18n.language);
  const [lang, setLang] = useState(languages[0]);
  const active = languages.includes(lang) ? lang : languages[0];
  const textsOf = (code: string) => (code === languages[0] ? { title: task.customer_title, description: task.customer_description } : { title: task.customer_texts?.[code]?.title ?? "", description: task.customer_texts?.[code]?.description ?? "" });
  const missing = task.customer_title ? languages.filter((code) => !textsOf(code).title.trim()) : [];
  const save = (field: "title" | "description", value: string) =>
    onSave(active === languages[0] ? { [`customer_${field}`]: value } : { customer_texts: { [active]: { [field]: value } } });
  const { title, description } = textsOf(active);
  const written = languages.some((code) => textsOf(code).title || textsOf(code).description);
  const [expanded, setExpanded] = useState(written);
  const open = expanded || written;
  if (!canWrite && !written) return null;
  return (
    <section className="space-y-2" data-part="customer-texts">
      <SectionTitle
        right={
          (languages.length === 1 || !open) && (
            <span className="flex min-w-0 flex-wrap justify-end gap-1">
              {languages.map((code) => (
                <Badge key={code}>{name(code)}</Badge>
              ))}
            </span>
          )
        }
      >
        <button type="button" aria-expanded={open} disabled={written} onClick={() => setExpanded(!expanded)} className="caps inline-flex items-center gap-1 text-fg-2 hover:text-fg disabled:hover:text-fg-2">
          {!written && (open ? <ChevronDown className="size-3.5 text-fg-3" /> : <ChevronRight className="size-3.5 text-fg-3" />)}
          {t("ticket.customerSection")}
        </button>
      </SectionTitle>
      {open && languages.length > 1 && (
        <div className="scroll-thin -mx-1 overflow-x-auto px-1">
          <Segmented
            aria-label={t("ticket.customerLanguage")}
            value={active}
            onChange={setLang}
            options={languages.map((code) => ({
              value: code,
              label: (
                <span className="inline-flex items-center gap-1 whitespace-nowrap" title={missing.includes(code) ? t("ticket.customerMissingTab") : undefined}>
                  {name(code)}
                  {code === languages[0] && <span className="opacity-70">· {t("customerLanguages.default")}</span>}
                  {missing.includes(code) && <CircleDashed className="size-3" aria-label={t("ticket.customerMissingTab")} />}
                </span>
              ),
            }))}
          />
        </div>
      )}
      {open && <CustomerFields key={active} language={name(active)} title={title} description={description} onSave={save} canWrite={canWrite} />}
      {open && missing.length > 0 && languages.length > 1 && <p className="text-fg-3">{t("ticket.customerMissing", { languages: missing.map(name).join(", ") })}</p>}
      {open && canWrite && <p className="text-fg-3">{t(languages.length > 1 && active === languages[0] ? hints.defaultHint : hints.hint)}</p>}
    </section>
  );
}

function CustomerFields({ language, title, description, onSave, canWrite }: { language: string; title: string; description: string; onSave: (field: "title" | "description", value: string) => void; canWrite: boolean }) {
  const { t } = useTranslation();
  const [draftTitle, setDraftTitle] = useState(title);
  const [draftDescription, setDraftDescription] = useState(description);
  useEffect(() => setDraftTitle(title), [title]);
  useEffect(() => setDraftDescription(description), [description]);
  if (!canWrite) {
    return (
      <div className="space-y-1">
        {title && <p className="font-medium">{title}</p>}
        {description && <p className="whitespace-pre-wrap">{description}</p>}
      </div>
    );
  }
  return (
    <>
      <Input
        aria-label={t("ticket.customerTitle")}
        placeholder={t("ticket.customerTitleIn", { language })}
        maxLength={150}
        value={draftTitle}
        onChange={(e) => setDraftTitle(e.target.value)}
        onBlur={() => draftTitle !== title && onSave("title", draftTitle)}
      />
      <Textarea
        aria-label={t("ticket.customerDescription")}
        placeholder={t("ticket.customerDescriptionIn", { language })}
        rows={2}
        maxLength={400}
        value={draftDescription}
        onChange={(e) => setDraftDescription(e.target.value)}
        onBlur={() => draftDescription !== description && onSave("description", draftDescription)}
      />
    </>
  );
}

/** The description, and with ``addLabel`` the test steps (#32): those stay closed while empty, behind that button. */
function DescriptionEditor({
  draftKey,
  value,
  onSave,
  canWrite,
  title,
  placeholder,
  addLabel,
}: {
  draftKey: string;
  value: string;
  onSave: (v: string) => void;
  canWrite: boolean;
  title?: string;
  placeholder?: string;
  addLabel?: string;
}) {
  const { t } = useTranslation();
  const [draft, setDraft] = useDraft(canWrite ? draftKey : null, value);
  // A draft left from before opens the editor again.
  const [editing, setEditing] = useState((!value && !addLabel) || draft !== value);
  useEffect(() => {
    if (!editing) setDraft(value);
  }, [value, editing, setDraft]);

  return (
    <section>
      <SectionTitle
        right={
          !editing &&
          canWrite && (
            <Button size="sm" variant="ghost" onClick={() => setEditing(true)}>
              {!value && addLabel ? addLabel : t("common.edit")}
            </Button>
          )
        }
      >
        {title ?? t("ticket.description")}
      </SectionTitle>
      {editing && canWrite ? (
        <div className="space-y-2">
          <Textarea
            autoFocus={!!value || !!addLabel}
            rows={addLabel ? 5 : 8}
            value={draft}
            onChange={(e) => setDraft(e.target.value)}
            placeholder={placeholder ?? t("ticket.descriptionPlaceholder")}
            className="font-mono"
          />
          <div className="flex gap-2">
            <Button
              size="sm"
              variant="primary"
              onClick={() => {
                onSave(draft);
                setEditing(false);
              }}
            >
              {t("common.save")}
            </Button>
            <Button
              size="sm"
              onClick={() => {
                setDraft(value);
                setEditing(!value && !addLabel);
              }}
            >
              {t("common.cancel")}
            </Button>
          </div>
        </div>
      ) : (
        <div onDoubleClick={canWrite ? () => setEditing(true) : undefined} className="rounded-sm">
          <Markdown>{value}</Markdown>
        </div>
      )}
    </section>
  );
}

/** A ticket's before and after picture side by side (#34); Compare opens them in the version compare view (#21). */
function VisualProof({ attachments, onView }: { attachments: Attachment[]; onView: (id: number) => void }) {
  const { t } = useTranslation();
  const pair = proofPair(attachments);
  const [comparing, setComparing] = useState(false);
  const names = { before: t("ticket.proofBefore"), after: t("ticket.proofAfter") };
  return (
    <section data-part="visual-proof">
      <SectionTitle
        right={
          pair.before &&
          pair.after && (
            <Button size="sm" variant="ghost" onClick={() => setComparing(true)}>
              {t("ticket.proofCompare")}
            </Button>
          )
        }
      >
        {t("ticket.proofSection")}
      </SectionTitle>
      <div className="grid gap-3 sm:grid-cols-2">
        {PROOF_KINDS.map((kind) => {
          const a = pair[kind];
          return (
            <figure key={kind} className="space-y-1">
              {a ? (
                <button type="button" onClick={() => onView(a.id)} className="block w-full">
                  <img src={`/api/attachments/${a.id}`} alt={a.filename} className="max-h-64 w-full rounded-sm object-contain ring-1 ring-line" />
                </button>
              ) : (
                <div className="flex h-32 items-center justify-center rounded-sm bg-sunk px-3 text-center text-fg-3">{t("ticket.proofMissing", { kind })}</div>
              )}
              <figcaption className="text-fg-3">
                {names[kind]}
                {a && ` - ${a.filename}`}
              </figcaption>
            </figure>
          );
        })}
      </div>
      {comparing && pair.before && pair.after && (
        <CompareVersions
          older={pair.before}
          newer={pair.after}
          initialMode="side"
          names={{ title: t("ticket.proofTitle"), older: names.before, newer: names.after }}
          onClose={() => setComparing(false)}
        />
      )}
    </section>
  );
}

function LabelsEditor({ value, onSave, canWrite }: { value: string[]; onSave: (v: string[]) => void; canWrite: boolean }) {
  const { t } = useTranslation();
  const { project } = useShell();
  const [draft, setDraft] = useState("");
  const add = () => {
    const label = draft.trim();
    if (label && !value.includes(label)) onSave([...value, label]);
    setDraft("");
  };
  return (
    <div className="space-y-1.5">
      {value.length > 0 && (
        <div className="flex flex-wrap gap-1">
          {value.map((label) => (
            <span key={label} className="inline-flex items-center gap-1 rounded-sm py-px pr-0.5 pl-1.5 ring-1 ring-line-2 ring-inset">
              <Label colors={project.label_colors} label={label} className="text-fg" />
              {canWrite && (
                <button type="button" onClick={() => onSave(value.filter((l) => l !== label))} aria-label={t("common.remove")} className="rounded-sm p-0.5 text-fg-3 hover:bg-sunk hover:text-fg">
                  <X className="size-3.5" />
                </button>
              )}
            </span>
          ))}
        </div>
      )}
      {canWrite && <Input value={draft} placeholder={t("ticket.addLabel")} onChange={(e) => setDraft(e.target.value)} onKeyDown={(e) => e.key === "Enter" && add()} onBlur={add} />}
    </div>
  );
}

const assignmentTone = { queued: "amber", running: "indigo", done: "green", failed: "red", cancelled: "zinc" } as const;

/** The real work on the ticket, also once it is done. */
function WorkTime({ task }: { task: TaskDetail }) {
  const { t } = useTranslation();
  const duration = useDuration();
  const seconds = useWorkSeconds(task);
  if (seconds <= 0 && !task.working_since.length) return null;
  return <div title={t("ticket.workTimeHint")}>{t("ticket.workTime", { time: duration(seconds) })}</div>;
}

function Assignments({ assignments, canWrite }: { assignments: Assignment[]; canWrite: boolean }) {
  const { t } = useTranslation();
  const { agentById, openChat, chat } = useShell();
  const [open, setOpen] = useState<number | null>(null);
  if (!assignments.length) return null;
  return (
    <section>
      <SectionTitle>{t("ticket.assignments")}</SectionTitle>
      <ul className="divide-y divide-line rounded-sm ring-1 ring-line">
        {assignments.map((a) => {
          const agent = agentById(a.agent_id);
          const expanded = open === a.id;
          return (
            <li key={a.id}>
              <button onClick={() => setOpen(expanded ? null : a.id)} className="flex w-full items-center gap-2 px-3 py-2 text-left hover:bg-sunk">
                {expanded ? <ChevronDown className="size-3.5 text-fg-3" /> : <ChevronRight className="size-3.5 text-fg-3" />}
                {agent && <AgentDot color={agent.color} status={a.status === "running" ? "running" : undefined} />}
                <span className="font-medium">{agent?.name ?? "?"}</span>
                <span className="min-w-0 flex-1 truncate text-fg-2">{a.title}</span>
                {a.effort && (
                  <Badge tone="sky" className="hidden sm:inline-flex">
                    {t("ticket.effort", { effort: a.effort })}
                  </Badge>
                )}
                {waitOf(a) ? (
                  <Badge tone="amber">
                    {t("limitWait.badge")}
                  </Badge>
                ) : (
                  <Badge tone={assignmentTone[a.status]}>{t(`assignment.${a.status}`)}</Badge>
                )}
              </button>
              {waitOf(a) && (
                <div data-part="limit-wait" role="status" className="flex items-center gap-1.5 px-3 pb-2 pl-9 text-xs text-fg-3">
                  <Hourglass className="size-3.5 shrink-0" />
                  {limitWaitText(t, waitOf(a)!)}
                </div>
              )}
              {expanded && (
                <div className="space-y-3 border-t border-line bg-sunk px-4 py-3">
                  <div>
                    <div className="mb-1 font-medium text-fg-3">{t("ticket.instructions")}</div>
                    <Markdown>{a.instructions}</Markdown>
                  </div>
                  {a.result && (
                    <div>
                      <div className="mb-1 font-medium text-fg-3">{t("ticket.result")}</div>
                      <Markdown>{a.result}</Markdown>
                    </div>
                  )}
                  {a.scratchpad && (
                    <details>
                      <summary className="cursor-pointer text-xs text-fg-3">{t("ticket.scratchpad", { chars: a.scratchpad.length })}</summary>
                      <div className="mt-1 text-xs">
                        <Markdown>{a.scratchpad}</Markdown>
                      </div>
                    </details>
                  )}
                  <div className="flex gap-2">
                    {agent && chat && (
                      <Button size="sm" icon={<Bot className="size-3.5" />} onClick={() => openChat(agent.id)}>
                        {t("ticket.openAgentChat")}
                      </Button>
                    )}
                    {canWrite && (a.status === "queued" || a.status === "running") && (
                      <Button size="sm" variant="danger" onClick={() => api.post(`/assignments/${a.id}/cancel`)}>
                        {t("common.cancel")}
                      </Button>
                    )}
                  </div>
                </div>
              )}
            </li>
          );
        })}
      </ul>
    </section>
  );
}

const OLDER_PAGE = 50;

function mergeComments(a: Comment[], b: Comment[]) {
  const byId = new Map(a.map((c) => [c.id, c]));
  for (const c of b) byId.set(c.id, c);
  return [...byId.values()].sort((x, y) => x.id - y.id);
}

// Editing a comment in place: Save, Cancel or Escape (which leaves the ticket open).
function CommentEditor({
  taskId,
  comment,
  onSaving,
  onSaved,
  onCancel,
}: {
  taskId: number;
  comment: Comment;
  onSaving: (saving: boolean) => void;
  onSaved: (c: Comment, close: boolean) => void;
  onCancel: () => void;
}) {
  const { t } = useTranslation();
  const [text, setText] = useState(comment.body);
  const [saving, setSaving] = useState(false);
  const busy = useRef(false); // set at once: a second Ctrl+Enter before the next render sends nothing
  const [error, setError] = useState<string | null>(null);
  const field = useRef<HTMLTextAreaElement>(null);
  // False once this editor is closed: a save that answers later must not close an editor opened since.
  const open = useRef(true);
  useEffect(() => {
    open.current = true;
    return () => {
      open.current = false;
    };
  }, []);

  // The modal closes on Escape at the window: catch it before, while the editor is open.
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key !== "Escape" || !field.current?.contains(document.activeElement)) return;
      e.stopImmediatePropagation();
      onCancel();
    };
    window.addEventListener("keydown", onKey, true);
    return () => window.removeEventListener("keydown", onKey, true);
  }, [onCancel]);

  const save = async () => {
    if (busy.current || !text.trim()) return;
    if (text === comment.body) return onCancel();
    busy.current = true;
    setSaving(true);
    onSaving(true);
    setError(null);
    try {
      const saved = await api.patch<Comment>(`/tasks/${taskId}/comments/${comment.id}`, { body: text });
      onSaved(saved, open.current);
    } catch (err) {
      setError(errorMessage(err));
    } finally {
      busy.current = false;
      setSaving(false);
      onSaving(false);
    }
  };

  return (
    <div className="mt-1 space-y-1.5">
      <Textarea
        ref={field}
        autoFocus
        rows={3}
        aria-label={t("ticket.editComment")}
        readOnly={saving}
        value={text}
        onChange={(e) => setText(e.target.value)}
        onKeyDown={(e) => {
          if (e.key === "Enter" && (e.metaKey || e.ctrlKey)) void save();
        }}
      />
      <div className="flex items-center gap-2">
        <Button size="sm" variant="primary" loading={saving} disabled={!text.trim()} onClick={save}>
          {t("ticket.saveComment")}
        </Button>
        <Button size="sm" variant="ghost" onClick={onCancel}>
          {t("ticket.cancelEdit")}
        </Button>
        {error && <span className="text-you-fg">{error}</span>}
      </div>
    </div>
  );
}

// The ticket only carries the newest comments; older ones are paged in on demand.
function Comments({ taskId, comments, total, canWrite }: { taskId: number; comments: Comment[]; total: number; canWrite: boolean }) {
  const { t } = useTranslation();
  const { agentById, project, isOwner } = useShell();
  const me = useMe();
  const qc = useQueryClient();
  const [editing, setEditing] = useState<number | null>(null);
  // Comments with a save under way: no second editor opens on one, or an older save could land after a newer one.
  const [savingIds, setSavingIds] = useState<ReadonlySet<number>>(new Set());
  const markSaving = (id: number, on: boolean) =>
    setSavingIds((prev) => {
      const next = new Set(prev);
      if (on) next.add(id);
      else next.delete(id);
      return next;
    });
  const [body, setBody, clearBody] = useDraft(`comment:${taskId}`);
  const field = useRef<HTMLTextAreaElement>(null);
  const picker = useMentionPicker(project.id, body, setBody, field);
  useReadMentionsOf({ taskId });
  const [error, setError] = useState<string | null>(null);
  const [seen, setSeen] = useState<Comment[]>([]);
  const [loadingOlder, setLoadingOlder] = useState(false);
  const shown = mergeComments(seen, comments);
  const hidden = Math.max(0, total - shown.length);

  // Keep comments that slide out of the newest page while the ticket is open.
  useEffect(() => setSeen((prev) => mergeComments(prev, comments)), [comments]);

  const loadOlder = async () => {
    if (!shown.length) return;
    setLoadingOlder(true);
    try {
      const older = await api.get<Comment[]>(`/tasks/${taskId}/comments?before=${shown[0].id}&limit=${OLDER_PAGE}`);
      setSeen((prev) => mergeComments(prev, older));
    } catch (err) {
      setError(errorMessage(err));
    } finally {
      setLoadingOlder(false);
    }
  };

  const send = async () => {
    if (!body.trim()) return;
    try {
      await api.post(`/tasks/${taskId}/comments`, { body });
      clearBody();
      qc.invalidateQueries({ queryKey: qk.task(taskId) });
    } catch (err) {
      setError(errorMessage(err));
    }
  };

  // As board.may_edit_comment: its author, or an owner of the project (admins are owners of all).
  // One without a stored author only an owner: a name names no one.
  const mayEdit = (c: Comment) =>
    canWrite && (isOwner || (c.author_kind === "user" && !!me && c.author_user_id != null && c.author_user_id === me.id));

  const saved = (c: Comment, close: boolean) => {
    setSeen((prev) => mergeComments(prev, [c]));
    // The ticket's newest comments win over seen ones in shown: they carry the saved text too until the refetch.
    qc.setQueryData<TaskDetail>(qk.task(taskId), (old) => (old ? { ...old, comments: old.comments.map((o) => (o.id === c.id ? c : o)) } : old));
    if (close) setEditing(null); // not when its editor was closed meanwhile: one opened since stays open
    qc.invalidateQueries({ queryKey: qk.task(taskId) });
  };

  return (
    <section>
      <SectionTitle>{t("ticket.comments")}</SectionTitle>
      <div className="space-y-3">
        {hidden > 0 && (
          <Button size="sm" variant="ghost" className="w-full" loading={loadingOlder} onClick={loadOlder}>
            {t("ticket.olderComments", { count: Math.min(hidden, OLDER_PAGE), total: hidden })}
          </Button>
        )}
        {shown.map((c) => {
          const agent = agentById(c.author_agent_id);
          const author =
            c.author_kind === "agent"
              ? (agent?.name ?? t("ticket.agent"))
              : c.author_kind === "system"
                ? (c.author_name || t("ticket.system"))
                : c.author_name && c.author_name !== me?.name
                  ? c.author_name
                  : t("ticket.you");
          return (
            <div key={c.id} className="group flex gap-2.5">
              {agent ? (
                <AgentSquare agent={agent} className="mt-px" />
              ) : (
                <span className="mt-px inline-flex size-[18px] shrink-0 items-center justify-center rounded-sm text-[11.5px] leading-none font-extrabold ring-1 ring-line-2 ring-inset">
                  {author[0]?.toUpperCase()}
                </span>
              )}
              <div className="min-w-0 flex-1">
                <div className="flex items-center gap-1 text-fg-3">
                  <span>
                    <span className="font-medium text-fg">{author}</span> · {timeAgo(c.created_at)}
                    {c.edited_at && (
                      <span title={t("ticket.editedBy", { name: c.edited_by ?? "", when: formatDateTime(c.edited_at) })}> · {t("ticket.edited")}</span>
                    )}
                  </span>
                  {mayEdit(c) && editing !== c.id && !savingIds.has(c.id) && (
                    <IconButton label={t("ticket.editComment")} onClick={() => setEditing(c.id)} className="opacity-0 group-hover:opacity-100 focus-visible:opacity-100">
                      <Pencil className="size-3.5" />
                    </IconButton>
                  )}
                </div>
                {editing === c.id ? (
                  <CommentEditor
                    taskId={taskId}
                    comment={c}
                    onSaving={(on) => markSaving(c.id, on)}
                    onSaved={saved}
                    onCancel={() => setEditing(null)}
                  />
                ) : (
                  <Markdown>{c.body}</Markdown>
                )}
              </div>
            </div>
          );
        })}
        {canWrite ? (
        <div className="relative flex items-end gap-2">
          {picker.menu}
          <Textarea
            ref={field}
            rows={2}
            value={body}
            placeholder={t("ticket.commentPlaceholder")}
            onChange={(e) => {
              setBody(e.target.value);
              picker.track();
            }}
            onSelect={picker.track}
            onKeyDown={(e) => {
              if (picker.onKeyDown(e)) return;
              if (e.key === "Enter" && (e.metaKey || e.ctrlKey)) void send();
            }}
          />
          <IconButton label={t("ticket.sendComment")} onClick={send} className="mb-1">
            <Send className="size-4" />
          </IconButton>
        </div>
        ) : (
          <p className="text-fg-3">{t("members.readOnlyShort")}</p>
        )}
        {error && <p className="text-you-fg">{error}</p>}
      </div>
    </section>
  );
}
