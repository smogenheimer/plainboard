import { useCallback, useMemo } from "react";
import { useTranslation } from "react-i18next";
import { useColumns, useStatusNames } from "../../api/queries";
import type { TaskStatus } from "../../api/types";

/** How people read the statuses (#51): the project's own name of a status (else the built-in one), of its plain part,
 * and where a ticket is: "In Progress · Testing" when it sits in a custom column of its status (#26). */
export function useStatusLabels(pid: number) {
  const { t } = useTranslation();
  const names = useStatusNames(pid);
  const columns = useColumns(pid);
  const given = useMemo(() => new Map((names.data ?? []).map((n) => [n.status, n])), [names.data]);
  const status = useCallback((s: TaskStatus) => given.get(s)?.name || t(`taskStatus.${s}`), [given, t]);
  const plain = useCallback((s: TaskStatus) => given.get(s)?.plain_name || t("board.columns.plain"), [given, t]);
  const where = useCallback(
    (task: { status: TaskStatus; column_id?: number | null }) => {
      const column = task.column_id ? (columns.data ?? []).find((c) => c.id === task.column_id && c.status === task.status) : undefined;
      return column ? `${status(task.status)} · ${column.name}` : status(task.status);
    },
    [columns.data, status],
  );
  return { status, plain, where, columns: columns.data ?? [] };
}
