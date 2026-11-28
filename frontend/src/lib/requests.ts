import type { TFunction } from "i18next";
import type { Task } from "../api/types";

/** The kinds of a ticket's open requests other than its action (that one shows as user_action). */
export function questionKinds(task: Task): ("decision" | "review")[] {
  const kinds = (task.open_kinds ?? []).filter((kind) => kind !== "action");
  return kinds.length || task.user_action || !task.open_decisions ? kinds : ["decision"];
}

/** One line for a ticket in a "for you" list: what to do, or which kind of request waits. */
export function requestLine(task: Task, t: TFunction): string {
  const kind = questionKinds(task)[0];
  return task.user_action || t(`decision.titles.${kind ?? "decision"}`);
}
