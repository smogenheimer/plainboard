import { useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { useTranslation } from "react-i18next";
import { patchProject, useLimits } from "../../api/queries";
import type { LimitWindow, Project } from "../../api/types";
import { ErrorText } from "../../components/ui";
import { BudgetFields } from "../settings/PlainBudget";
import { useUsableAccounts } from "./ProjectAccounts";

/** Plain Budget (#24) of the project: its own share of each window of the subscriptions it may use. It lowers
 * theirs, never raises it, so several projects can share one subscription. */
export function ProjectBudget({ project }: { project: Project }) {
  const { t } = useTranslation();
  const qc = useQueryClient();
  const limits = useLimits().data;
  const allowed = useUsableAccounts(project.id);
  const [error, setError] = useState<unknown>(null);
  const windows = new Map<string, LimitWindow>();
  for (const account of limits?.accounts ?? []) {
    if (!account.available || (allowed && !allowed.includes(account.account_id))) continue;
    for (const w of account.windows) if ((windows.get(w.name)?.utilization ?? -1) < w.utilization) windows.set(w.name, w); // the fullest one
  }
  const save = (budgets: Record<string, number>) => {
    setError(null);
    patchProject(qc, project.id, { budgets }).catch(setError);
  };
  return (
    <div className="space-y-1">
      <span className="block font-medium text-fg-2">{t("budget.project")}</span>
      <BudgetFields windows={[...windows.values()]} budgets={project.budgets} onSave={save} />
      <p className="text-fg-3">{t("budget.projectHint")}</p>
      <ErrorText error={error} />
    </div>
  );
}
