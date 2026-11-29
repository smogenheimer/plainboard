import { useQueryClient } from "@tanstack/react-query";
import { ArrowDown, ArrowUp, Plus, Trash2 } from "lucide-react";
import { useState } from "react";
import { useTranslation } from "react-i18next";
import { api } from "../../api/client";
import { qk } from "../../api/queries";
import type { BoardColumn, TaskStatus } from "../../api/types";
import { Button, ErrorText, IconButton, Input, Modal } from "../../components/ui";
import { useShell } from "../layout/shell-context";
import { STATUSES } from "./Board";

/** A project's own columns inside the five statuses (#26): add, rename, reorder, delete. Its owners only. */
export function ColumnsDialog({ columns, onClose }: { columns: BoardColumn[]; onClose: () => void }) {
  const { t } = useTranslation();
  const { project } = useShell();
  const qc = useQueryClient();
  const [error, setError] = useState<unknown>(null);

  const run = async (call: () => Promise<unknown>) => {
    setError(null);
    try {
      await call();
    } catch (e) {
      setError(e);
    } finally {
      qc.invalidateQueries({ queryKey: qk.columns(project.id) });
      qc.invalidateQueries({ queryKey: qk.tasks(project.id) });
    }
  };
  const base = `/projects/${project.id}/columns`;
  const move = (status: TaskStatus, list: BoardColumn[], index: number, by: number) => {
    const ids = list.map((c) => c.id);
    [ids[index], ids[index + by]] = [ids[index + by], ids[index]];
    return run(() => api.put(`${base}/order`, { status, ids }));
  };

  return (
    <Modal open onClose={onClose} title={t("board.columns.title")}>
      <p className="mb-3 text-fg-3">{t("board.columns.hint")}</p>
      <ErrorText error={error} />
      <div className="divide-y divide-line">
        {STATUSES.map((status) => {
          const list = columns.filter((c) => c.status === status).sort((a, b) => a.position - b.position || a.id - b.id);
          return (
            <section key={status} data-part="columns-status" data-status={status} className="py-3">
              <h3 className="caps mb-2">{t(`taskStatus.${status}`)}</h3>
              <ul className="space-y-1">
                {list.map((column, index) => (
                  <li key={column.id} className="flex items-center gap-1">
                    <ColumnName column={column} onRename={(name) => run(() => api.patch(`${base}/${column.id}`, { name }))} />
                    <IconButton label={t("board.columns.left")} disabled={index === 0} onClick={() => move(status, list, index, -1)}>
                      <ArrowUp className="size-4" />
                    </IconButton>
                    <IconButton label={t("board.columns.right")} disabled={index === list.length - 1} onClick={() => move(status, list, index, 1)}>
                      <ArrowDown className="size-4" />
                    </IconButton>
                    <IconButton
                      label={t("board.columns.delete")}
                      onClick={() => window.confirm(t("board.columns.deleteConfirm", { name: column.name })) && run(() => api.del(`${base}/${column.id}`))}
                    >
                      <Trash2 className="size-4" />
                    </IconButton>
                  </li>
                ))}
              </ul>
              <NewColumn status={status} onAdd={(name) => run(() => api.post(base, { status, name }))} />
            </section>
          );
        })}
      </div>
    </Modal>
  );
}

function ColumnName({ column, onRename }: { column: BoardColumn; onRename: (name: string) => void }) {
  const { t } = useTranslation();
  const [name, setName] = useState(column.name);
  const save = () => {
    if (name.trim() && name.trim() !== column.name) onRename(name.trim());
    else setName(column.name);
  };
  return (
    <Input
      className="min-w-0 flex-1"
      aria-label={t("board.columns.name")}
      maxLength={60}
      value={name}
      onChange={(e) => setName(e.target.value)}
      onBlur={save}
      onKeyDown={(e) => e.key === "Enter" && save()}
    />
  );
}

function NewColumn({ status, onAdd }: { status: TaskStatus; onAdd: (name: string) => Promise<unknown> }) {
  const { t } = useTranslation();
  const [name, setName] = useState("");
  const add = async () => {
    if (!name.trim()) return;
    await onAdd(name.trim());
    setName("");
  };
  return (
    <div className="mt-1 flex items-center gap-1">
      <Input
        className="min-w-0 flex-1"
        placeholder={t("board.columns.newPlaceholder", { status: t(`taskStatus.${status}`) })}
        aria-label={t("board.columns.newPlaceholder", { status: t(`taskStatus.${status}`) })}
        maxLength={60}
        value={name}
        onChange={(e) => setName(e.target.value)}
        onKeyDown={(e) => e.key === "Enter" && void add()}
      />
      <Button variant="ghost" icon={<Plus className="size-4" />} disabled={!name.trim()} onClick={() => void add()}>
        {t("board.columns.add")}
      </Button>
    </div>
  );
}
