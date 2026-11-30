import { useQueryClient } from "@tanstack/react-query";
import clsx from "clsx";
import { ChevronLeft, Flag, Plus, Trash2 } from "lucide-react";
import { useEffect, useMemo, useState } from "react";
import { useTranslation } from "react-i18next";
import { api } from "../../api/client";
import { qk, useArchivedTasks, useEpics, useTasks } from "../../api/queries";
import type { Epic, Task } from "../../api/types";
import { Markdown } from "../../components/Markdown";
import { Button, ChatPanelToggle, EmptyState, ErrorText, Input, Segmented, Textarea } from "../../components/ui";
import { STATUSES } from "../board/Board";
import { EpicProgress } from "../board/Epics";
import { useShell } from "../layout/shell-context";

type Shown = "open" | "done";

/** Epics (#47): larger goals that hold tickets, with their progress; each one's page shows its tickets by status. */
export function EpicsView() {
  const { t } = useTranslation();
  const { project, canWrite } = useShell();
  const qc = useQueryClient();
  const epics = useEpics(project.id);
  const [shown, setShown] = useState<Shown>("open");
  const [selected, setSelected] = useState<number | "new" | null>(null);
  // Phones show either the list or one epic.
  const [detail, setDetail] = useState(false);
  const open = (id: number | "new") => {
    setSelected(id);
    setDetail(true);
  };
  const list = (epics.data ?? []).filter((e) => e.status === shown);
  const current = typeof selected === "number" ? epics.data?.find((e) => e.id === selected) : undefined;

  useEffect(() => {
    if (selected === null && list.length) setSelected(list[0].id);
  }, [list, selected]);

  const saved = (epic: Epic) => {
    qc.invalidateQueries({ queryKey: qk.epics(project.id) });
    setShown(epic.status);
    setSelected(epic.id);
  };

  return (
    <div className="flex h-full">
      <aside className={clsx("flex w-full shrink-0 flex-col border-line md:w-80 md:border-r", detail && "max-md:hidden")}>
        <div className="flex h-12 shrink-0 items-center gap-2 border-b border-line px-2.5">
          <h1 className="mr-1 font-extrabold">{t("nav.epics")}</h1>
          <Segmented
            value={shown}
            onChange={(v) => {
              setShown(v);
              setSelected(null);
            }}
            options={[
              { value: "open", label: t("epics.open") },
              { value: "done", label: t("epics.done") },
            ]}
          />
          <div className="flex-1" />
          {canWrite && <Button variant="primary" size="md" icon={<Plus className="size-4" />} onClick={() => open("new")} aria-label={t("epics.new")} />}
        </div>
        <ul className="scroll-thin flex-1 overflow-y-auto">
          {list.map((e) => (
            <li key={e.id}>
              <button onClick={() => open(e.id)} className={clsx("w-full border-b border-line px-2.5 py-2 text-left", selected === e.id ? "bg-sunk" : "hover:bg-sunk")}>
                <div className="flex items-center gap-1.5 font-medium">
                  <span className="shrink-0 text-fg-3 tabular-nums">{e.ref}</span>
                  <span className="truncate">{e.title}</span>
                </div>
                <EpicProgress epic={e} className="mt-1" />
              </button>
            </li>
          ))}
          {epics.data && list.length === 0 && <li className="px-2 py-6 text-center text-fg-3">{t(shown === "open" ? "epics.emptyOpen" : "epics.emptyDone")}</li>}
        </ul>
      </aside>
      <section className={clsx("relative min-w-0 flex-1 flex-col", detail ? "flex" : "max-md:hidden md:flex")}>
        <div className="absolute top-2.5 right-4 z-10 flex items-center">
          <ChatPanelToggle where="view" />
        </div>
        <button onClick={() => setDetail(false)} className="flex items-center gap-1 px-4 pt-3 text-fg-3 md:hidden">
          <ChevronLeft className="size-4" /> {t("epics.back")}
        </button>
        <div className="min-h-0 flex-1">
          {selected === "new" ? (
            <EpicPage key="new" onSaved={saved} />
          ) : current ? (
            <EpicPage
              key={current.id}
              epic={current}
              onSaved={saved}
              onDeleted={() => {
                qc.invalidateQueries({ queryKey: qk.epics(project.id) });
                setSelected(null);
                setDetail(false);
              }}
            />
          ) : (
            <EmptyState icon={<Flag className="size-10" />} title={t("nav.epics")}>
              {t("epics.hint")}
            </EmptyState>
          )}
        </div>
      </section>
    </div>
  );
}

function EpicPage({ epic, onSaved, onDeleted }: { epic?: Epic; onSaved: (e: Epic) => void; onDeleted?: () => void }) {
  const { t } = useTranslation();
  const { project, canWrite } = useShell();
  const [editing, setEditing] = useState(!epic);
  const [title, setTitle] = useState(epic?.title ?? "");
  const [description, setDescription] = useState(epic?.description ?? "");
  const [error, setError] = useState<unknown>(null);

  const run = async (call: () => Promise<Epic>) => {
    setError(null);
    try {
      const saved = await call();
      setEditing(false);
      onSaved(saved);
    } catch (err) {
      setError(err);
    }
  };
  const save = () =>
    run(() =>
      epic ? api.patch<Epic>(`/projects/${project.id}/epics/${epic.id}`, { title, description }) : api.post<Epic>(`/projects/${project.id}/epics`, { title, description }),
    );
  const setStatus = (status: Epic["status"]) => epic && run(() => api.patch<Epic>(`/projects/${project.id}/epics/${epic.id}`, { status }));
  const remove = async () => {
    if (!epic || !confirm(t("epics.confirmDelete"))) return;
    await api.del(`/projects/${project.id}/epics/${epic.id}`);
    onDeleted?.();
  };

  return (
    <div className="scroll-thin h-full overflow-y-auto">
      <div className="max-w-3xl space-y-4 px-4 pb-6">
        <div className="flex min-h-12 items-center gap-3 border-b border-line md:pr-10">
          {editing ? (
            <Input autoFocus value={title} placeholder={t("epics.titlePlaceholder")} onChange={(e) => setTitle(e.target.value)} className="h-10 font-semibold" />
          ) : (
            <h1 className="min-w-0 flex-1 font-extrabold break-words">
              <span className="mr-2 text-fg-3">{epic?.ref}</span>
              {epic?.title}
            </h1>
          )}
        </div>
        {epic && <EpicProgress epic={epic} />}
        <div className="flex flex-wrap items-center gap-2">
          {epic && !editing && <span className="text-fg-3">{t(epic.status === "open" ? "epics.isOpen" : "epics.isDone")}</span>}
          <div className="flex-1" />
          {editing ? (
            <>
              {epic && <Button onClick={() => setEditing(false)}>{t("common.cancel")}</Button>}
              <Button variant="primary" onClick={save} disabled={!title.trim()}>
                {t("common.save")}
              </Button>
            </>
          ) : (
            canWrite &&
            epic && (
              <>
                <Button onClick={() => setStatus(epic.status === "open" ? "done" : "open")}>{t(epic.status === "open" ? "epics.markDone" : "epics.reopen")}</Button>
                <Button onClick={() => setEditing(true)}>{t("common.edit")}</Button>
                <Button variant="danger" icon={<Trash2 className="size-3.5" />} onClick={remove} aria-label={t("common.delete")} />
              </>
            )
          )}
        </div>
        <ErrorText error={error} />
        {editing ? (
          <Textarea value={description} onChange={(e) => setDescription(e.target.value)} placeholder={t("epics.descriptionPlaceholder")} rows={10} />
        ) : (
          epic?.description.trim() && <Markdown>{epic.description}</Markdown>
        )}
        {epic && <EpicTickets epic={epic} />}
      </div>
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
    <div className="space-y-4">
      {groups.map((g) => (
        <section key={g.status} data-part="epic-status">
          <h2 className="mb-1 font-semibold">
            {t(`taskStatus.${g.status}`)} <span className="text-fg-3 tabular-nums">{g.tasks.length}</span>
          </h2>
          <ul className="border-t border-line">
            {g.tasks.map((task: Task) => (
              <li key={task.id}>
                <button onClick={() => openTask(task.id)} className="flex w-full items-baseline gap-2 border-b border-line px-1 py-1.5 text-left hover:bg-sunk">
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
