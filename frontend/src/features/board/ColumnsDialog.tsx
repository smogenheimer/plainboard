import { useQueryClient } from "@tanstack/react-query";
import { ArrowDown, ArrowUp, Plus, Trash2 } from "lucide-react";
import { useState } from "react";
import { useTranslation } from "react-i18next";
import { api } from "../../api/client";
import { qk, useStatusNames } from "../../api/queries";
import type { BoardColumn, StatusName, TaskStatus } from "../../api/types";
import { Button, ErrorText, IconButton, Input, Modal } from "../../components/ui";
import { useShell } from "../layout/shell-context";
import { STATUSES } from "./Board";

/** A project's own columns inside the five statuses (#26): add, rename, reorder, delete; and the board's names of the
 * statuses and their plain parts (#51). Its owners only. */
export function ColumnsDialog({ columns, onClose }: { columns: BoardColumn[]; onClose: () => void }) {
  const { t } = useTranslation();
  const { project } = useShell();
  const qc = useQueryClient();
  const [error, setError] = useState<unknown>(null);
  const names = useStatusNames(project.id);

  // True when the call went through; resolves once the columns are fetched again.
  const run = async (call: () => Promise<unknown>) => {
    setError(null);
    let ok = true;
    try {
      await call();
    } catch (e) {
      setError(e);
      ok = false;
    }
    qc.invalidateQueries({ queryKey: qk.tasks(project.id) });
    qc.invalidateQueries({ queryKey: qk.statusNames(project.id) });
    await qc.invalidateQueries({ queryKey: qk.columns(project.id) });
    return ok;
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
          const given = names.data?.find((n) => n.status === status);
          const rename = (body: Partial<Pick<StatusName, "name" | "plain_name">>) => run(() => api.put(`${base}/statuses/${status}`, body));
          return (
            <section key={status} data-part="columns-status" data-status={status} className="py-3">
              <h3 className="caps mb-2">{given?.name || t(`taskStatus.${status}`)}</h3>
              {/* The status itself (#51): its name on the board and that of its part outside the columns; empty = built-in. */}
              <div className="mb-2 grid gap-1 sm:grid-cols-2 sm:gap-2">
                <NameField
                  caption={t("board.columns.statusCaption")}
                  value={given?.name ?? ""}
                  placeholder={t(`taskStatus.${status}`)}
                  label={t("board.columns.statusName", { status: t(`taskStatus.${status}`) })}
                  onSave={(name) => rename({ name })}
                />
                <NameField
                  caption={t("board.columns.plainCaption")}
                  value={given?.plain_name ?? ""}
                  placeholder={t("board.columns.plain")}
                  label={t("board.columns.plainName", { status: t(`taskStatus.${status}`) })}
                  onSave={(plain_name) => rename({ plain_name })}
                />
              </div>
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
              <NewColumn shown={given?.name || t(`taskStatus.${status}`)} onAdd={(name) => run(() => api.post(base, { status, name }))} />
            </section>
          );
        })}
      </div>
    </Modal>
  );
}

function ColumnName({ column, onRename }: { column: BoardColumn; onRename: (name: string) => Promise<boolean> }) {
  const { t } = useTranslation();
  // Only an edit is kept here: untouched, the field follows the column (a rename elsewhere) and saves nothing.
  const [draft, setDraft] = useState<string | null>(null);
  const name = draft ?? column.name;
  const save = async () => {
    if (draft === null) return;
    const sent = draft;
    if (sent.trim() && sent.trim() !== column.name && !(await onRename(sent.trim()))) return; // a failed rename keeps the edit
    setDraft((d) => (d === sent ? null : d)); // typed on while it was saved: that edit stays
  };
  return (
    <Input
      className="min-w-0 flex-1"
      aria-label={t("board.columns.name")}
      maxLength={60}
      value={name}
      onChange={(e) => setDraft(e.target.value)}
      onBlur={() => void save()}
      onKeyDown={(e) => e.key === "Enter" && void save()}
    />
  );
}

/** A status's own name or its plain part's: saved on leaving the field; empty = the built-in name (the placeholder). */
function NameField({
  caption,
  value,
  placeholder,
  label,
  onSave,
}: {
  caption: string;
  value: string;
  placeholder: string;
  label: string;
  onSave: (name: string) => Promise<boolean>;
}) {
  const [draft, setDraft] = useState<string | null>(null);
  const save = async () => {
    if (draft === null) return;
    const sent = draft;
    if (sent.trim() !== value && !(await onSave(sent.trim()))) return;
    setDraft((d) => (d === sent ? null : d));
  };
  return (
    <label className="grid min-w-0 gap-0.5">
      <span className="text-fg-3">{caption}</span>
      <Input
        aria-label={label}
        title={label}
        placeholder={placeholder}
        maxLength={60}
        value={draft ?? value}
        onChange={(e) => setDraft(e.target.value)}
        onBlur={() => void save()}
        onKeyDown={(e) => e.key === "Enter" && void save()}
      />
    </label>
  );
}

function NewColumn({ shown, onAdd }: { shown: string; onAdd: (name: string) => Promise<boolean> }) {
  const { t } = useTranslation();
  const [name, setName] = useState("");
  const add = async () => {
    const sent = name;
    if (!sent.trim()) return;
    // A failed one stays in the field to correct, and so does a name typed while this one was added.
    if (await onAdd(sent.trim())) setName((n) => (n === sent ? "" : n));
  };
  return (
    <div className="mt-1 flex items-center gap-1">
      <Input
        className="min-w-0 flex-1"
        placeholder={t("board.columns.newPlaceholder", { status: shown })}
        aria-label={t("board.columns.newPlaceholder", { status: shown })}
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
