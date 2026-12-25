import type { TFunction } from "i18next";
import type { Task } from "../api/types";

/** The kinds of a ticket's open requests other than its action (that one shows as user_action); optional decisions show apart. */
export function questionKinds(task: Task): ("decision" | "review")[] {
  const kinds = (task.open_kinds ?? []).filter((kind) => kind !== "action");
  return kinds.length || task.user_action || task.open_decisions <= (task.open_optional_decisions ?? 0) ? kinds : ["decision"];
}

/** One line for a ticket in a "for you" list: the kind of request that waits (as on the board card) and, for an action, what to do. */
export function requestLine(task: Task, t: TFunction): { label: string; text: string } {
  if (task.user_action) return { label: t("decision.titles.action"), text: task.user_action };
  return { label: t(`decision.titles.${questionKinds(task)[0] ?? "decision"}`), text: "" };
}
