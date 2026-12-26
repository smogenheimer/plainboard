import {
  closestCorners,
  DndContext,
  DragOverlay,
  KeyboardSensor,
  MouseSensor,
  pointerWithin,
  TouchSensor,
  useDroppable,
  useSensor,
  useSensors,
  type CollisionDetection,
  type DragEndEvent,
  type DragStartEvent,
} from "@dnd-kit/core";
import { arrayMove, SortableContext, sortableKeyboardCoordinates, verticalListSortingStrategy } from "@dnd-kit/sortable";
import { useQueryClient } from "@tanstack/react-query";
import clsx from "clsx";
import { Archive, ArrowDownUp, Check, ChevronDown, Columns3, Plus, Search } from "lucide-react";
import { useCallback, useContext, useEffect, useMemo, useRef, useState, type KeyboardEvent } from "react";
import { useTranslation } from "react-i18next";
import { agentControls } from "../../lib/agentControls";
import { api } from "../../api/client";
import { qk, useColumns, useEpics, useMe, useMeta, useTasks } from "../../api/queries";
import type { BoardColumn, Task, TaskStatus } from "../../api/types";
import { Button, ChatPanelToggle, IconButton, Input, Select, Spinner } from "../../components/ui";
import { useAutoGrow, useMediaQuery, useSharedStored, useStored } from "../../lib/hooks";
import { useShell } from "../layout/shell-context";
import { ArchiveDialog } from "./ArchiveDialog";
import { ColumnsDialog } from "./ColumnsDialog";
import { LabelFilterContext, TaskCard } from "./TaskCard";
import { TicketRequestDialog } from "./TicketRequestDialog";
import { PreferredMemberSelect } from "./PreferredMember";
import { LabelChips, LabelFilter } from "./LabelFilter";
import { BoardEpicContext, EpicFilter, EpicSelect } from "./Epics";
import { useTicketFilter } from "./ticketFilter";

export const STATUSES: TaskStatus[] = ["backlog", "todo", "in_progress", "review", "done"];

/** How cards stand in a column: by their saved position, or the most recently changed first. */
type BoardOrder = "manual" | "updated";
const ORDERS: BoardOrder[] = ["manual", "updated"];

const taskKey = (id: number) => `t-${id}`;
/** In the "updated" order cards never shift aside while one is dragged: only a move to another column counts. */
const noSorting = () => null;
/** A drop target: the plain part of a status, or one of its custom columns (#26). */
const laneKey = (status: TaskStatus, column: BoardColumn | null) => (column ? `k-${column.id}` : `c-${status}`);

/** One part of a status on the board: its plain part (column null) or a custom column. */
interface Lane {
  key: string;
  status: TaskStatus;
  column: BoardColumn | null;
  tasks: Task[];
}

export function Board() {
  const { t } = useTranslation();
  const { project, canWrite, isOwner, agents } = useShell();
  const qc = useQueryClient();
  const tasks = useTasks(project.id);
  const customColumns = useColumns(project.id);
  const [columnsOpen, setColumnsOpen] = useState(false);
  const runnerless = useMeta().data?.runnerless;
  // With a manager, "Add ticket" hands a described wish to it; without one (or on a runnerless board), a title goes into the Backlog.
  const { manager } = agentControls(runnerless, agents);
  const [requesting, setRequesting] = useState(false);
  const [handedOver, setHandedOver] = useState(false);
  useEffect(() => {
    if (!handedOver) return;
    const timer = window.setTimeout(() => setHandedOver(false), 5000);
    return () => window.clearTimeout(timer);
  }, [handedOver]);
  // Side by side from here; below, the statuses stack and can be folded.
  const columnsLayout = useMediaQuery("(min-width: 768px)");
  const [shut, setShut] = useStored<TaskStatus[]>("plainboard.boardShut", ["backlog", "done"]);
  const me = useMe();
  const [order, setOrder] = useSharedStored<BoardOrder>(`plainboard.boardOrder.${me?.id ?? 0}.${project.id}`, "manual");
  const manual = order !== "updated";
  const [filter, setFilter] = useState("");
  // The label filter (#38), kept per project in this browser.
  const [labelFilter, setLabelFilter] = useStored<string[]>(`plainboard.boardLabels.${project.id}`, []);
  // The epic filter (#47), kept the same way; it combines with the labels and the search.
  const [epicFilter, setEpicFilter] = useStored<number | null>(`plainboard.boardEpic.${project.id}`, null);
  const epics = useEpics(project.id);
  const epicShown = epicFilter !== null && (epics.isLoading || (epics.data ?? []).some((e) => e.id === epicFilter)) ? epicFilter : null;
  const [activeId, setActiveId] = useState<number | null>(null);
  const [archiveOpen, setArchiveOpen] = useState(false);
  const [adding, setAdding] = useState<TaskStatus | null>(null);
  const sensors = useSensors(
    useSensor(MouseSensor, { activationConstraint: { distance: 6 } }),
    // Long-press to drag on touch screens, so swiping still scrolls the board.
    useSensor(TouchSensor, { activationConstraint: { delay: 250, tolerance: 8 } }),
    useSensor(KeyboardSensor, { coordinateGetter: sortableKeyboardCoordinates }),
  );

  const { matches } = useTicketFilter(project.id, filter, tasks.data);
  const boardLabels = useMemo(() => [...new Set([...(tasks.data ?? []).flatMap((task) => task.labels), ...labelFilter])].sort((a, b) => a.localeCompare(b)), [tasks.data, labelFilter]);
  const visible = useMemo(
    () =>
      matches.filter((task) => (!labelFilter.length || task.labels.some((l) => labelFilter.includes(l))) && (epicShown === null || task.epic_id === epicShown)),
    [matches, labelFilter, epicShown],
  );
  const addLabel = useCallback((label: string) => setLabelFilter((old) => (old.includes(label) ? old : [...old, label])), [setLabelFilter]);
  // A ticket in a column that is gone, or that belongs to another status, shows in the plain part.
  const columnOf = useCallback(
    (task: Task) => (customColumns.data ?? []).find((c) => c.id === task.column_id && c.status === task.status) ?? null,
    [customColumns.data],
  );
  const lanes = useMemo(() => {
    const byStatus = Object.fromEntries(
      STATUSES.map((s) => [
        s,
        [null, ...(customColumns.data ?? []).filter((c) => c.status === s).sort((a, b) => a.position - b.position || a.id - b.id)].map(
          (column): Lane => ({ key: laneKey(s, column), status: s, column, tasks: [] }),
        ),
      ]),
    ) as Record<TaskStatus, Lane[]>;
    for (const task of visible) {
      const key = laneKey(task.status, columnOf(task));
      byStatus[task.status]?.find((lane) => lane.key === key)?.tasks.push(task);
    }
    // Manual order: saved positions, but Done the most recently finished first. "updated": the most recently changed first.
    const finished = (task: Task) => Date.parse(task.done_at ?? task.updated_at) || 0;
    const updated = (a: Task, b: Task) => Date.parse(b.updated_at) - Date.parse(a.updated_at) || b.id - a.id;
    for (const s of STATUSES)
      for (const lane of byStatus[s])
        lane.tasks.sort(!manual ? updated : s === "done" ? (a, b) => finished(b) - finished(a) || b.id - a.id : (a, b) => a.position - b.position);
    return byStatus;
  }, [visible, customColumns.data, columnOf, manual]);

  const findTask = (key: string | number) => tasks.data?.find((task) => taskKey(task.id) === key);
  const findLane = (key: string) => STATUSES.flatMap((s) => lanes[s]).find((lane) => lane.key === key);

  // The part under the pointer wins (#26): closestCorners alone would pick a card of a neighbouring
  // part when the target part is empty. Inside the part, the nearest of its cards sets the place.
  const collision: CollisionDetection = (args) => {
    const hit = pointerWithin({ ...args, droppableContainers: args.droppableContainers.filter((c) => !String(c.id).startsWith("t-")) });
    const lane = hit.length ? findLane(String(hit[0].id)) : undefined;
    if (!lane) return closestCorners(args);
    const keys = new Set(lane.tasks.map((x) => taskKey(x.id)));
    const cards = args.droppableContainers.filter((c) => keys.has(String(c.id)));
    return cards.length ? closestCorners({ ...args, droppableContainers: cards }) : hit;
  };

  const onDragStart = (e: DragStartEvent) => setActiveId(findTask(e.active.id)?.id ?? null);

  const onDragEnd = async (e: DragEndEvent) => {
    if (!canWrite) return setActiveId(null);  // a viewer's card goes back where it was
    setActiveId(null);
    const task = findTask(e.active.id);
    if (!task || !e.over) return;
    const overKey = String(e.over.id);
    const overTask = findTask(overKey);
    const lane = findLane(overTask ? laneKey(overTask.status, columnOf(overTask)) : overKey);
    if (!lane) return;
    const { status } = lane;
    const column_id = lane.column?.id ?? null;
    const sameLane = lane.key === laneKey(task.status, columnOf(task));
    if (!manual) {
      // Only the column changes; the server puts the card at the end of the saved order there.
      if (sameLane) return;
      const now = new Date().toISOString();
      const done = status === "done" ? (task.status === "done" ? task.done_at : now) : null;
      qc.setQueryData<Task[]>(qk.tasks(project.id), (old) => old?.map((x) => (x.id === task.id ? { ...x, status, column_id, done_at: done, updated_at: now } : x)));
      try {
        await api.patch(`/tasks/${task.id}`, { status, column_id });
      } finally {
        qc.invalidateQueries({ queryKey: qk.tasks(project.id) });
      }
      return;
    }
    if (status === "done" && sameLane) return; // Done is ordered by finish date

    let list = lane.tasks.filter((x) => x.id !== task.id);
    let index = overTask ? list.findIndex((x) => x.id === overTask.id) : list.length;
    if (overTask && sameLane) {
      const ordered = arrayMove(lane.tasks, lane.tasks.indexOf(task), lane.tasks.indexOf(overTask));
      list = ordered.filter((x) => x.id !== task.id);
      index = ordered.indexOf(task);
    }
    if (index < 0) index = list.length;
    const prev = list[index - 1]?.position;
    const next = list[index]?.position;
    const position = prev === undefined && next === undefined ? 1024 : prev === undefined ? next! - 1024 : next === undefined ? prev + 1024 : (prev + next) / 2;
    if (sameLane && position === task.position) return;

    const doneAt = status === "done" ? (task.status === "done" ? task.done_at : new Date().toISOString()) : null;
    qc.setQueryData<Task[]>(qk.tasks(project.id), (old) => old?.map((x) => (x.id === task.id ? { ...x, status, position, column_id, done_at: doneAt } : x)));
    try {
      await api.patch(`/tasks/${task.id}`, { status, position, column_id });
    } finally {
      qc.invalidateQueries({ queryKey: qk.tasks(project.id) });
    }
  };

  if (tasks.isLoading) {
    return (
      <div className="flex h-full items-center justify-center">
        <Spinner />
      </div>
    );
  }

  const active = activeId !== null ? tasks.data?.find((x) => x.id === activeId) : undefined;
  const empty = (tasks.data ?? []).length === 0;
  // While filtering, or while dragging, every status stays open: nothing matching may hide.
  const folded = (status: TaskStatus) => !columnsLayout && !filter.trim() && labelFilter.length === 0 && epicShown === null && activeId === null && adding !== status && shut.includes(status);
  const toggle = (status: TaskStatus) => setShut(shut.includes(status) ? shut.filter((s) => s !== status) : [...shut, status]);

  return (
    <div className="flex h-full flex-col">
      <div className="@container flex h-12 shrink-0 items-center gap-2 px-4">
        <h1 className="mr-2 font-extrabold max-sm:hidden">{t("nav.board")}</h1>
        <div className="relative min-w-0 flex-1 max-sm:min-w-11 sm:max-w-56 sm:min-w-32">
          <Search className="pointer-events-none absolute top-1/2 left-2.5 size-4 -translate-y-1/2 text-fg-3" />
          <Input type="search" className="pl-8" placeholder={t("board.filter")} aria-label={t("board.filter")} value={filter} onChange={(e) => setFilter(e.target.value)} />
        </div>
        <LabelFilter labels={boardLabels} colors={project.label_colors} selected={labelFilter} onChange={setLabelFilter} />
        <EpicFilter value={epicShown} onChange={setEpicFilter} />
        <div className="hidden flex-1 sm:block" />
        <Select
          value={order}
          aria-label={t("board.order.label")}
          className="!w-auto shrink-0"
          onChange={(e) => setOrder(e.target.value as BoardOrder)}
          trigger={
            <span data-part="board-order" title={manual ? undefined : t("board.order.updatedHint")} className="flex h-8 items-center justify-center gap-1.5 rounded-sm px-3 font-medium text-fg-2 transition-colors hover:bg-sunk hover:text-fg @max-4xl:w-11 @max-4xl:px-0 touch:h-11">
              <ArrowDownUp className="size-4 shrink-0" />
              <span className="label-line @max-4xl:hidden">{t(`board.order.${order}`)}</span>
            </span>
          }
        >
          {ORDERS.map((o) => (
            <option key={o} value={o}>
              {t(`board.order.${o}`)}
            </option>
          ))}
        </Select>
        {isOwner && (
          <Button variant="ghost" className="@max-4xl:aspect-square @max-4xl:px-0" icon={<Columns3 className="size-4" />} aria-label={t("board.columns.title")} onClick={() => setColumnsOpen(true)}>
            <span className="label-line @max-4xl:hidden">{t("board.columns.title")}</span>
          </Button>
        )}
        <Button variant="ghost" className="@max-4xl:aspect-square @max-4xl:px-0" icon={<Archive className="size-4" />} aria-label={t("archive.title")} onClick={() => setArchiveOpen(true)}>
          <span className="label-line @max-4xl:hidden">{t("archive.title")}</span>
        </Button>
        {canWrite && (
          <Button variant="primary" className="max-sm:w-11 max-sm:px-0" icon={<Plus className="size-4" />} aria-label={t("board.addTicket")} onClick={() => (manager ? setRequesting(true) : setAdding("backlog"))}>
            <span className="label-line max-sm:hidden">{t("board.addTicket")}</span>
          </Button>
        )}
        <ChatPanelToggle where="view" divider />
      </div>
      <LabelChips colors={project.label_colors} selected={labelFilter} onChange={setLabelFilter} />
      {archiveOpen && <ArchiveDialog onClose={() => setArchiveOpen(false)} />}
      {columnsOpen && <ColumnsDialog columns={customColumns.data ?? []} onClose={() => setColumnsOpen(false)} />}
      {requesting && manager && (
        <TicketRequestDialog
          manager={manager}
          onClose={() => setRequesting(false)}
          onSent={() => {
            setRequesting(false);
            setHandedOver(true);
          }}
        />
      )}
      {handedOver && (
        <div role="status" data-part="ticket-request-sent" className="fixed inset-x-0 bottom-[max(1rem,env(safe-area-inset-bottom))] z-50 flex justify-center px-4 pointer-events-none">
          <div className="pointer-events-auto flex max-w-full items-center gap-2 rounded-sm bg-bg px-3 py-2 font-medium shadow-lg ring-1 ring-line-2">
            <Check className="size-4 shrink-0" />
            <span className="min-w-0">{t("board.request.sent", { name: manager?.name ?? "" })}</span>
          </div>
        </div>
      )}
      {empty && adding === null && !runnerless && <p className="mx-4 mb-3 max-w-prose text-fg-2">{t("board.hint")}</p>}
      <BoardEpicContext.Provider value={epicShown}>
      <LabelFilterContext.Provider value={addLabel}>
      <DndContext sensors={sensors} collisionDetection={collision} onDragStart={onDragStart} onDragEnd={onDragEnd} onDragCancel={() => setActiveId(null)}>
        <div data-part="board" className="scroll-thin min-h-0 flex-1 overflow-y-auto border-t border-line md:grid md:auto-cols-[minmax(172px,1fr)] md:grid-flow-col md:grid-rows-[minmax(0,1fr)] md:overflow-x-auto md:overflow-y-hidden md:border-t md:border-line">
          {STATUSES.map((status) => (
            <Column
              key={status}
              status={status}
              lanes={lanes[status]}
              folded={folded(status)}
              foldable={!columnsLayout}
              onToggle={() => toggle(status)}
              manual={manual}
              adding={adding === status}
              setAdding={(on) => setAdding(on ? status : null)}
            />
          ))}
        </div>
        <DragOverlay dropAnimation={null}>{active ? <TaskCard task={active} overlay /> : null}</DragOverlay>
      </DndContext>
      </LabelFilterContext.Provider>
      </BoardEpicContext.Provider>
    </div>
  );
}

function Column({
  status,
  lanes,
  folded,
  foldable,
  onToggle,
  manual,
  adding,
  setAdding,
}: {
  status: TaskStatus;
  lanes: Lane[];
  folded: boolean;
  foldable: boolean;
  onToggle: () => void;
  manual: boolean;
  adding: boolean;
  setAdding: (on: boolean) => void;
}) {
  const { t } = useTranslation();
  const { project, canWrite } = useShell();
  const count = lanes.reduce((n, lane) => n + lane.tasks.length, 0);
  const split = lanes.length > 1;
  const qc = useQueryClient();

  const archiveDone = async () => {
    await api.post(`/projects/${project.id}/tasks/archive`);
    qc.invalidateQueries({ queryKey: qk.tasks(project.id) });
  };

  return (
    <section
      data-part="column"
      data-status={status}
      // With custom columns (#26) the status spans one board column per part (side by side from md).
      style={split ? { gridColumn: `span ${lanes.length}` } : undefined}
      className="flex min-h-0 min-w-0 flex-col md:border-r md:border-line md:last:border-r-0"
    >
      {/* Title (folds on phones), then fixed cells from the right: add, count; archive sits before them. */}
      <header data-part="column-head" className="sticky top-0 z-10 flex h-11 shrink-0 items-center rule-b bg-bg pr-1 pl-4 md:static md:mx-2.5 md:h-[38px] md:px-0 md:touch:h-11">
        {foldable ? (
          <button type="button" onClick={onToggle} aria-expanded={!folded} className="flex h-full min-w-0 flex-1 items-center gap-1.5 text-left">
            <h2 className="caps truncate">{t(`taskStatus.${status}`)}</h2>
            <ChevronDown className={clsx("size-4 shrink-0 text-fg-3 transition-transform", folded && "-rotate-90")} />
          </button>
        ) : (
          <h2 className="caps min-w-0 flex-1 truncate">{t(`taskStatus.${status}`)}</h2>
        )}
        {canWrite && status === "done" && count > 0 && (
          <IconButton label={t("archive.archiveDone")} onClick={archiveDone}>
            <Archive className="size-4" />
          </IconButton>
        )}
        <span className="w-7 shrink-0 text-right text-fg-3">{count}</span>
        {canWrite && (
          <IconButton label={t("board.addTicket")} onClick={() => setAdding(true)} className="ml-1 md:-mr-1.5">
            <Plus className="size-4" />
          </IconButton>
        )}
      </header>
      {!folded &&
        (split ? (
          <div data-part="column-lanes" className="md:flex md:min-h-0 md:flex-1">
            {lanes.map((lane) => (
              <LaneBody key={lane.key} lane={lane} split manual={manual} adding={adding && lane.column === null} setAdding={setAdding} />
            ))}
          </div>
        ) : (
          <LaneBody lane={lanes[0]} split={false} manual={manual} adding={adding} setAdding={setAdding} />
        ))}
    </section>
  );
}

/** The cards of one part of a status; with custom columns, each part has a small head with its name and count. */
function LaneBody({ lane, split, manual, adding, setAdding }: { lane: Lane; split: boolean; manual: boolean; adding: boolean; setAdding: (on: boolean) => void }) {
  const { t } = useTranslation();
  const { setNodeRef, isOver } = useDroppable({ id: lane.key });
  const body = (
    <div
      ref={setNodeRef}
      data-part="column-body"
      data-column={lane.column?.id}
      data-over={isOver || undefined}
      className={clsx("min-h-6 md:scroll-thin md:min-h-0 md:flex-1 md:overflow-y-auto", isOver && "bg-sunk")}
    >
      {adding && <NewTicket status={lane.status} onDone={() => setAdding(false)} />}
      <SortableContext items={lane.tasks.map((x) => taskKey(x.id))} strategy={manual ? verticalListSortingStrategy : noSorting}>
        {lane.tasks.map((task) => (
          <TaskCard key={task.id} task={task} done={lane.status === "done"} />
        ))}
      </SortableContext>
    </div>
  );
  if (!split) return body;
  return (
    <div data-part="column-lane" className="flex min-w-0 flex-col md:min-h-0 md:flex-1 md:basis-0 md:border-l md:border-line md:first:border-l-0">
      <div data-part="lane-head" className="flex h-8 shrink-0 items-center gap-1.5 rule-b pr-4 pl-6 text-fg-2 md:mx-2.5 md:px-0">
        <span className="min-w-0 flex-1 truncate">{lane.column ? lane.column.name : t("board.columns.plain")}</span>
        <span className="w-7 shrink-0 text-right text-fg-3">{lane.tasks.length}</span>
      </div>
      {body}
    </div>
  );
}

function NewTicket({ status, onDone }: { status: TaskStatus; onDone: () => void }) {
  const { t } = useTranslation();
  const { project, openTask } = useShell();
  const qc = useQueryClient();
  const [title, setTitle] = useState("");
  const [preferred, setPreferred] = useState<number | null>(null);
  const [epic, setEpic] = useState<number | null>(useContext(BoardEpicContext));
  const field = useRef<HTMLTextAreaElement>(null);
  useAutoGrow(field, title);

  const create = async (open: boolean) => {
    if (!title.trim()) return onDone();
    const task = await api.post<Task>(`/projects/${project.id}/tasks`, { title: title.trim(), status, preferred_agent_id: preferred, epic_id: epic });
    qc.invalidateQueries({ queryKey: qk.tasks(project.id) });
    setTitle("");
    if (open) {
      onDone();
      openTask(task.id);
    }
  };

  const onKey = (e: KeyboardEvent<HTMLTextAreaElement>) => {
    if (e.key === "Enter" && !e.shiftKey) {
      e.preventDefault();
      void create(e.metaKey || e.ctrlKey);
    }
    if (e.key === "Escape") onDone();
  };

  return (
    <div
      data-part="new-ticket"
      // Closes when focus leaves the row with no title, not when it moves to the member picker.
      onBlur={(e) => !title.trim() && !e.currentTarget.contains(e.relatedTarget) && onDone()}
      className="border-b border-line bg-sunk px-4 py-2.5 ring-2 ring-fg ring-inset md:px-2.5">
      <textarea
        ref={field}
        autoFocus
        rows={2}
        value={title}
        onChange={(e) => setTitle(e.target.value)}
        onKeyDown={onKey}
        placeholder={t("board.newTicketPlaceholder")}
        aria-label={t("board.newTicketPlaceholder")}
        className="scroll-thin block max-h-48 w-full resize-none bg-transparent outline-none"
      />
      <div className="mt-1 flex flex-wrap items-center gap-2">
        <span className="text-fg-3">{t("ticket.preferred")}</span>
        <PreferredMemberSelect
          value={preferred}
          onChange={(id) => {
            setPreferred(id);
            field.current?.focus();
          }}
          className="w-40"
        />
        <span className="text-fg-3">{t("epics.epic")}</span>
        <EpicSelect
          value={epic}
          onChange={(id) => {
            setEpic(id);
            field.current?.focus();
          }}
          className="w-40"
        />
      </div>
      <p className="text-fg-3 touch:hidden">{t("board.newTicketKeys")}</p>
    </div>
  );
}
