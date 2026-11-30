import { closestCenter, DndContext, KeyboardSensor, MouseSensor, TouchSensor, useSensor, useSensors, type DragEndEvent } from "@dnd-kit/core";
import { arrayMove, SortableContext, sortableKeyboardCoordinates, useSortable, verticalListSortingStrategy } from "@dnd-kit/sortable";
import { CSS } from "@dnd-kit/utilities";
import { useQueryClient } from "@tanstack/react-query";
import clsx from "clsx";
import { Archive, ChevronRight, Flag, GripVertical, Pencil, Plus, Trash2 } from "lucide-react";
import { useMemo, useState } from "react";
import { useTranslation } from "react-i18next";
import { api } from "../../api/client";
import { qk, useArchivedEpics, useArchivedTasks, useEpics, useTasks } from "../../api/queries";
import type { Epic, Priority, Task, TaskStatus } from "../../api/types";
import { Markdown } from "../../components/Markdown";
import { Button, ChatPanelToggle, EmptyState, ErrorText, IconButton, Input, Modal, Segmented, Select, Spinner, Textarea } from "../../components/ui";
import { STATUSES } from "../board/Board";
import { EpicProgress } from "../board/Epics";
import { priorityStyle } from "../board/TaskCard";
import { useShell } from "../layout/shell-context";

const PRIORITIES: Priority[] = ["low", "medium", "high", "urgent"];
/** Handle, fold, reference, title, status, priority, progress, tickets; phones keep reference, title and progress. */
const GRID = "grid grid-cols-[1.25rem_1.25rem_2.5rem_minmax(0,1fr)_7rem] md:grid-cols-[1.25rem_1.25rem_3rem_minmax(0,1fr)_9rem_7rem_11rem_4.5rem] items-center gap-x-2";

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
  const epics = (shown === "active" ? active : archived).data;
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
          <div className="p-6"><Spinner /></div>
        ) : epics.length === 0 ? (
          <EmptyState icon={<Flag className="size-10" />} title={t(shown === "active" ? "epics.empty" : "epics.emptyArchived")}>
            {shown === "active" && t("epics.hint")}
          </EmptyState>
        ) : (
          <div role="table" aria-label={t("nav.epics")} data-part="epics-table" className="min-w-0">
            <div role="row" className={clsx(GRID, "sticky top-0 z-10 border-b border-line bg-bg px-2 py-1.5 text-fg-3")}>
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
  const { canWrite } = useShell();
  const { attributes, listeners, setNodeRef, transform, transition, isDragging } = useSortable({ id: `e-${epic.id}`, disabled: !sortable });
  const choices = (
    <>
      <Select value={epic.status} onChange={(e) => onPatch({ status: e.target.value as TaskStatus })} disabled={!canWrite} aria-label={t("ticket.status")}>
        {STATUSES.map((s) => (
          <option key={s} value={s}>
            {t(`taskStatus.${s}`)}
          </option>
        ))}
      </Select>
      <Select value={epic.priority} onChange={(e) => onPatch({ priority: e.target.value as Priority })} disabled={!canWrite} aria-label={t("ticket.priority")}>
        {PRIORITIES.map((p) => (
          <option key={p} value={p}>
            {t(`priority.${p}`)}
          </option>
        ))}
      </Select>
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
      <div role="row" className={clsx(GRID, "px-2 py-1.5", open ? "bg-sunk" : "hover:bg-sunk")}>
        {sortable ? (
          <button type="button" {...attributes} {...listeners} aria-label={t("epics.drag")} className="cursor-grab touch-none text-fg-3 hover:text-fg">
            <GripVertical className="size-4" />
          </button>
        ) : (
          <span />
        )}
        <button type="button" onClick={onToggle} aria-expanded={open} aria-label={t(open ? "epics.fold" : "epics.unfold")} className="text-fg-3 hover:text-fg">
          <ChevronRight className={clsx("size-4 transition-transform", open && "rotate-90")} />
        </button>
        <span role="cell" className="text-fg-3 tabular-nums">{epic.ref}</span>
        <button role="cell" type="button" onClick={onToggle} className="min-w-0 truncate text-left font-medium">
          {epic.priority !== "medium" && <span className={clsx("mr-1.5 inline-flex h-5 items-center rounded-sm px-1.5 align-middle text-xs ring-1 ring-inset md:hidden", priorityStyle[epic.priority])}>{t(`priority.${epic.priority}`)}</span>}
          {epic.title}
        </button>
        <div role="cell" className="contents max-md:hidden">{choices}</div>
        <div role="cell">
          <EpicProgress epic={epic} />
        </div>
        <span role="cell" className="text-right text-fg-3 tabular-nums max-md:hidden">
          {epic.done}/{epic.total}
        </span>
      </div>
      {open && (
        <div className="space-y-3 px-4 pt-2 pb-4 md:pl-[4.5rem]">
          <div className="grid grid-cols-2 gap-2 md:hidden">{choices}</div>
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
            {t(`taskStatus.${g.status}`)} <span className="text-fg-3 tabular-nums">{g.tasks.length}</span>
          </h2>
          <ul className="border-t border-line">
            {g.tasks.map((task: Task) => (
              <li key={task.id}>
                <button type="button" onClick={() => openTask(task.id)} aria-haspopup="dialog" className="flex w-full items-baseline gap-2 border-b border-line px-1 py-1.5 text-left hover:bg-sunk">
                  <span className="shrink-0 text-fg-3 tabular-nums">#{task.number}</span>
                  <span className="min-w-0 flex-1 truncate">{task.title}</span>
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
