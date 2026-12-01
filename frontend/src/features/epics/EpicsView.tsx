import { closestCenter, DndContext, KeyboardSensor, MouseSensor, TouchSensor, useSensor, useSensors, type DragEndEvent } from "@dnd-kit/core";
import { arrayMove, SortableContext, sortableKeyboardCoordinates, useSortable, verticalListSortingStrategy } from "@dnd-kit/sortable";
import { CSS } from "@dnd-kit/utilities";
import { useQueryClient } from "@tanstack/react-query";
import clsx from "clsx";
import { Archive, ChevronDown, ChevronRight, Flag, GripVertical, Pencil, Plus, Trash2 } from "lucide-react";
import { useMemo, useState, type ReactNode } from "react";
import { useTranslation } from "react-i18next";
import { api } from "../../api/client";
import { qk, useArchivedEpics, useArchivedTasks, useEpics, useTasks } from "../../api/queries";
import type { Epic, Priority, Task, TaskStatus } from "../../api/types";
import { Markdown } from "../../components/Markdown";
import { Button, ChatPanelToggle, EmptyState, ErrorText, IconButton, Input, Modal, Segmented, Select, Spinner, Textarea } from "../../components/ui";
import { STATUSES } from "../board/Board";
import { EpicProgress } from "../board/Epics";
import { useStatusLabels } from "../board/statusNames";
import { Label, priorityStyle, TAG } from "../board/TaskCard";
import { useShell } from "../layout/shell-context";

const PRIORITIES: Priority[] = ["low", "medium", "high", "urgent"];
/** Handle, fold, reference, title, status, priority, progress, tickets; phones keep reference, title and progress.
 * The title takes all the room the compact status, priority and progress leave. */
const GRID = "grid grid-cols-[1.25rem_1.25rem_2.5rem_minmax(0,1fr)_7rem] md:grid-cols-[1.25rem_1.25rem_3rem_minmax(0,1fr)_7.5rem_5.5rem_8rem_3rem] items-center gap-x-2 pl-2 pr-4";
/** Unfolded content starts under the reference on phones and under the title from md (handle + fold + reference + gaps). */
const UNDER_TITLE = "pl-16 md:pl-[7.5rem]";

type Shown = "active" | "archived";
type Editing = { epic?: Epic } | null;

/** Epics (#47): a table of larger goals in their own order, with the statuses and priorities of tickets and their
 * progress; a row unfolds to show its description and its tickets by status. */
export function EpicsView() {
  const { t } = useTranslation();
  const { project, canWrite } = useShell();
  const qc = useQueryClient();
  const [shown, setShown] = useState<Shown>("active");
  const active = useEpics(project.id);
  const archived = useArchivedEpics(project.id, shown === "archived");
  const query = shown === "active" ? active : archived;
  const epics = query.data;
  const [open, setOpen] = useState<number[]>([]);
  const [editing, setEditing] = useState<Editing>(null);
  const [error, setError] = useState<unknown>(null);
  const sensors = useSensors(
    useSensor(MouseSensor, { activationConstraint: { distance: 6 } }),
    useSensor(TouchSensor, { activationConstraint: { delay: 250, tolerance: 8 } }),
    useSensor(KeyboardSensor, { coordinateGetter: sortableKeyboardCoordinates }),
  );
  const sortable = canWrite && shown === "active";

  const toggle = (id: number) => setOpen((o) => (o.includes(id) ? o.filter((x) => x !== id) : [...o, id]));
  const patch = async (epic: Epic, body: Partial<Pick<Epic, "status" | "priority" | "title" | "description">> & { archived?: boolean }) => {
    setError(null);
    try {
      await api.patch<Epic>(`/projects/${project.id}/epics/${epic.id}`, body);
    } catch (err) {
      setError(err);
    }
    qc.invalidateQueries({ queryKey: qk.epics(project.id) });
  };
  const onDragEnd = async (e: DragEndEvent) => {
    const list = active.data ?? [];
    const from = list.findIndex((x) => `e-${x.id}` === e.active.id);
    const to = list.findIndex((x) => `e-${x.id}` === e.over?.id);
    if (from < 0 || to < 0 || from === to) return;
    const moved = arrayMove(list, from, to);
    qc.setQueryData(qk.epics(project.id), moved);
    try {
      await api.put(`/projects/${project.id}/epics/order`, { ids: moved.map((x) => x.id) });
    } catch (err) {
      setError(err);
    }
    qc.invalidateQueries({ queryKey: qk.epics(project.id) });
  };

  return (
    <div className="flex h-full flex-col">
      <header className="flex h-12 shrink-0 items-center gap-2 border-b border-line px-4">
        <h1 className="mr-1 font-extrabold">{t("nav.epics")}</h1>
        <Segmented
          value={shown}
          onChange={setShown}
          options={[
            { value: "active", label: t("epics.active") },
            { value: "archived", label: t("epics.archivedTab") },
          ]}
        />
        <div className="flex-1" />
        {canWrite && (
          <Button variant="primary" className="max-sm:w-11 max-sm:px-0" icon={<Plus className="size-4" />} aria-label={t("epics.new")} onClick={() => setEditing({})}>
            <span className="label-line max-sm:hidden">{t("epics.new")}</span>
          </Button>
        )}
        <ChatPanelToggle where="view" divider />
      </header>
      <ErrorText error={error} />
      <div className="scroll-thin min-h-0 flex-1 overflow-y-auto">
        {!epics ? (
          query.isError ? (
            <div className="space-y-2 p-6">
              <ErrorText error={query.error} />
              <Button size="sm" loading={query.isFetching} onClick={() => void query.refetch()}>
                {t("common.retry")}
              </Button>
            </div>
          ) : (
            <div className="p-6"><Spinner /></div>
          )
        ) : epics.length === 0 ? (
          <EmptyState icon={<Flag className="size-10" />} title={t(shown === "active" ? "epics.empty" : "epics.emptyArchived")}>
            {t(shown === "active" ? "epics.hint" : "epics.hintArchived")}
          </EmptyState>
        ) : (
          <div role="table" aria-label={t("nav.epics")} data-part="epics-table" className="min-w-0">
            <div role="row" className={clsx(GRID, "sticky top-0 z-10 border-b border-line bg-bg py-1.5 text-fg-3")}>
              <span />
              <span />
              <span role="columnheader">{t("epics.ref")}</span>
              <span role="columnheader">{t("epics.title")}</span>
              <span role="columnheader" className="max-md:hidden">{t("ticket.status")}</span>
              <span role="columnheader" className="max-md:hidden">{t("ticket.priority")}</span>
              <span role="columnheader">{t("epics.progressHead")}</span>
              <span role="columnheader" className="text-right max-md:hidden">{t("epics.tickets")}</span>
            </div>
            <DndContext sensors={sensors} collisionDetection={closestCenter} onDragEnd={onDragEnd}>
              <SortableContext items={epics.map((x) => `e-${x.id}`)} strategy={verticalListSortingStrategy} disabled={!sortable}>
                {epics.map((epic) => (
                  <EpicRow
                    key={epic.id}
                    epic={epic}
                    open={open.includes(epic.id)}
                    sortable={sortable}
                    onToggle={() => toggle(epic.id)}
                    onPatch={(body) => patch(epic, body)}
                    onEdit={() => setEditing({ epic })}
                  />
                ))}
              </SortableContext>
            </DndContext>
          </div>
        )}
      </div>
      {editing && <EpicDialog epic={editing.epic} onClose={() => setEditing(null)} />}
    </div>
  );
}

function EpicRow({
  epic,
  open,
  sortable,
  onToggle,
  onPatch,
  onEdit,
}: {
  epic: Epic;
  open: boolean;
  sortable: boolean;
  onToggle: () => void;
  onPatch: (body: { status?: TaskStatus; priority?: Priority; archived?: boolean }) => void;
  onEdit: () => void;
}) {
  const { t } = useTranslation();
  const { project, canWrite } = useShell();
  const labels = useStatusLabels(project.id);
  const { attributes, listeners, setNodeRef, transform, transition, isDragging } = useSortable({ id: `e-${epic.id}`, disabled: !sortable });
  const choices = (wrap?: string) => (
    <>
      <ChipSelect
        className={wrap}
        label={t("ticket.status")}
        value={epic.status}
        onChange={(v) => onPatch({ status: v as TaskStatus })}
        options={STATUSES.map((s) => ({ value: s, label: labels.status(s) }))}
        chip={(s) => (
          <>
            <span data-part="status-dot" data-status={s} />
            <span className="truncate">{labels.status(s as TaskStatus)}</span>
          </>
        )}
        chipClass={() => "text-fg-2 ring-line"}
      />
      <ChipSelect
        className={wrap}
        label={t("ticket.priority")}
        value={epic.priority}
        onChange={(v) => onPatch({ priority: v as Priority })}
        options={PRIORITIES.map((p) => ({ value: p, label: t(`priority.${p}`) }))}
        chip={(p) => <span className="truncate">{t(`priority.${p}`)}</span>}
        chipClass={(p) => priorityStyle[p as Priority]}
        priority
      />
    </>
  );

  return (
    <div
      ref={setNodeRef}
      role="rowgroup"
      data-part="epic"
      style={{ transform: CSS.Translate.toString(transform), transition }}
      className={clsx("border-b border-line bg-bg", isDragging && "relative z-20 shadow-lg")}
    >
      <div role="row" className={clsx(GRID, "py-1.5", open ? "bg-sunk" : "hover:bg-sunk")}>
        {sortable ? (
          <button type="button" {...attributes} {...listeners} aria-label={t("epics.drag")} className="flex cursor-grab touch-none items-center justify-center self-stretch text-fg-3 hover:text-fg touch:-mx-1 touch:px-1">
            <GripVertical className="size-4" />
          </button>
        ) : (
          <span />
        )}
        <button type="button" onClick={onToggle} aria-expanded={open} aria-label={t(open ? "epics.fold" : "epics.unfold")} className="flex items-center justify-center self-stretch text-fg-3 hover:text-fg touch:-mx-1 touch:px-1">
          <ChevronRight className={clsx("size-4 transition-transform", open && "rotate-90")} />
        </button>
        <span role="cell" className="text-fg-3 tabular-nums">{epic.ref}</span>
        <button role="cell" type="button" onClick={onToggle} title={epic.title} className="min-w-0 text-left font-medium break-words max-md:line-clamp-2 md:truncate">
          {epic.title}
        </button>
        <div role="cell" className="contents max-md:hidden">{choices()}</div>
        <div role="cell" className="min-w-0">
          {epic.total ? <EpicProgress epic={epic} /> : <span className="text-fg-3">{t("epics.noTicketsShort")}</span>}
        </div>
        <span role="cell" className="text-right text-fg-3 tabular-nums max-md:hidden">
          {epic.total ? `${epic.done}/${epic.total}` : "–"}
        </span>
      </div>
      {open && (
        <div className={clsx("space-y-3 pt-2 pr-4 pb-4", UNDER_TITLE)}>
          <h2 className="font-semibold text-pretty break-words">{epic.title}</h2>
          <div className="flex flex-wrap gap-2 md:hidden">{choices("w-fit")}</div>
          {epic.description.trim() && <Markdown>{epic.description}</Markdown>}
          {canWrite && (
            <div className="flex flex-wrap gap-2">
              <Button icon={<Pencil className="size-3.5" />} onClick={onEdit}>
                {t("common.edit")}
              </Button>
              <Button icon={<Archive className="size-3.5" />} onClick={() => onPatch({ archived: !epic.archived_at })}>
                {t(epic.archived_at ? "epics.restore" : "epics.archive")}
              </Button>
            </div>
          )}
          <EpicTickets epic={epic} />
        </div>
      )}
    </div>
  );
}

/** Its tickets, grouped by status; done ones taken off the board are among the done. */
function EpicTickets({ epic }: { epic: Epic }) {
  const { t } = useTranslation();
  const { project, openTask } = useShell();
  const labels = useStatusLabels(project.id);
  const tasks = useTasks(project.id);
  const archived = useArchivedTasks(project.id);
  const groups = useMemo(() => {
    const mine = [...(tasks.data ?? []), ...(archived.data ?? []).filter((task) => task.status === "done")].filter((task) => task.epic_id === epic.id);
    return STATUSES.map((status) => ({ status, tasks: mine.filter((task) => task.status === status).sort((a, b) => a.number - b.number) })).filter((g) => g.tasks.length);
  }, [tasks.data, archived.data, epic.id]);

  if (!groups.length) return <p className="text-fg-3">{t("epics.noTickets")}</p>;
  return (
    <div className="space-y-3">
      {groups.map((g) => (
        <section key={g.status} data-part="epic-status">
          <h2 className="mb-1 font-semibold">
            {labels.status(g.status)} <span className="text-fg-3 tabular-nums">{g.tasks.length}</span>
          </h2>
          <ul className="border-t border-line">
            {g.tasks.map((task: Task) => (
              <li key={task.id}>
                <button type="button" onClick={() => openTask(task.id)} aria-haspopup="dialog" title={task.title} className="flex w-full items-center gap-2 border-b border-line px-1 py-1.5 text-left hover:bg-sunk">
                  <span className="shrink-0 text-fg-3 tabular-nums">#{task.number}</span>
                  <span className="min-w-0 flex-1 truncate">{task.title}</span>
                  {labels.where(task) !== labels.status(task.status) && <span className="max-w-[40%] shrink-0 truncate text-fg-3">{labels.where(task)}</span>}
                  {(task.priority !== "medium" || task.labels.length > 0) && (
                    <span className="flex max-w-[45%] shrink-0 items-center gap-1 overflow-hidden">
                      {task.priority !== "medium" && <span data-part="tag" data-priority={task.priority} className={clsx(TAG, "shrink-0", priorityStyle[task.priority])}>{t(`priority.${task.priority}`)}</span>}
                      {task.labels.map((label) => (
                        <Label key={label} tag colors={project.label_colors} label={label} className={clsx(TAG, "text-fg-2 ring-line max-md:hidden")} />
                      ))}
                    </span>
                  )}
                  {task.archived_at && <span className="shrink-0 text-fg-3">{t("epics.archived")}</span>}
                </button>
              </li>
            ))}
          </ul>
        </section>
      ))}
    </div>
  );
}

/** A status or priority shown as a small tag like on the board; a click opens its picker. */
function ChipSelect({
  label,
  value,
  onChange,
  options,
  chip,
  chipClass,
  className,
  priority,
}: {
  label: string;
  value: string;
  onChange: (value: string) => void;
  options: { value: string; label: string }[];
  chip: (value: string) => ReactNode;
  chipClass: (value: string) => string;
  className?: string;
  /** A priority tag: the designs colour it like the board's priority tags. */
  priority?: boolean;
}) {
  const { canWrite } = useShell();
  const tag = (
    <span data-part="tag" data-priority={priority ? value : undefined} className={clsx(TAG, "min-w-0", chipClass(value))}>
      {chip(value)}
      {canWrite && <ChevronDown className="size-3 shrink-0 text-fg-3" />}
    </span>
  );
  if (!canWrite)
    return (
      <div className={clsx("flex min-w-0", className)} aria-label={label}>
        {tag}
      </div>
    );
  return (
    <div className={clsx("min-w-0", className)}>
      <Select value={value} onChange={(e) => onChange(e.target.value)} aria-label={label} trigger={<span className="flex min-w-0">{tag}</span>}>
        {options.map((o) => (
          <option key={o.value} value={o.value}>
            {o.label}
          </option>
        ))}
      </Select>
    </div>
  );
}

/** A new epic, or an epic's title and description; deleting it leaves its tickets without one. */
function EpicDialog({ epic, onClose }: { epic?: Epic; onClose: () => void }) {
  const { t } = useTranslation();
  const { project } = useShell();
  const qc = useQueryClient();
  const [title, setTitle] = useState(epic?.title ?? "");
  const [description, setDescription] = useState(epic?.description ?? "");
  const [error, setError] = useState<unknown>(null);
  const done = () => {
    qc.invalidateQueries({ queryKey: qk.epics(project.id) });
    onClose();
  };
  const save = async () => {
    setError(null);
    try {
      const body = { title, description };
      if (epic) await api.patch<Epic>(`/projects/${project.id}/epics/${epic.id}`, body);
      else await api.post<Epic>(`/projects/${project.id}/epics`, body);
      done();
    } catch (err) {
      setError(err);
    }
  };
  const remove = async () => {
    if (!epic || !confirm(t("epics.confirmDelete"))) return;
    await api.del(`/projects/${project.id}/epics/${epic.id}`);
    done();
  };

  return (
    <Modal
      open
      onClose={onClose}
      title={epic ? `${epic.ref} ${epic.title}` : t("epics.new")}
      footer={
        <>
          {epic && <IconButton label={t("common.delete")} onClick={remove}><Trash2 className="size-4" /></IconButton>}
          <div className="flex-1" />
          <Button onClick={onClose}>{t("common.cancel")}</Button>
          <Button variant="primary" onClick={save} disabled={!title.trim()}>
            {t("common.save")}
          </Button>
        </>
      }
    >
      <div className="space-y-3">
        <Input autoFocus value={title} placeholder={t("epics.titlePlaceholder")} onChange={(e) => setTitle(e.target.value)} className="font-semibold" />
        <Textarea value={description} onChange={(e) => setDescription(e.target.value)} placeholder={t("epics.descriptionPlaceholder")} rows={10} />
        <ErrorText error={error} />
      </div>
    </Modal>
  );
}
