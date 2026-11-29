import type { TFunction } from "i18next";
import type { Assignment, LimitWait } from "../api/types";

export function limitReason(t: TFunction, reason: string): string {
  if (reason === "overload" || reason === "limit") return t(`limitWait.reason.${reason}`);
  return t(`chat.limits.${reason}`, { defaultValue: reason.startsWith("seven_day_") ? t("limitWait.reason.model") : reason.replace(/_/g, " ") });
}

/** One line: "Waiting (Sub A · 5-hour limit): goes on around Sat 19:45 · retry 1 of 3". */
export function limitWaitText(t: TFunction, wait: LimitWait): string {
  const reason = wait.budget ? t("limitWait.reason.budget", { window: limitReason(t, wait.reason), percent: Math.round(wait.budget * 100) }) : limitReason(t, wait.reason);
  const who = wait.account ? `${wait.account} · ${reason}` : reason;
  const time = wait.until ? new Date(wait.until * 1000).toLocaleString(undefined, { weekday: "short", hour: "2-digit", minute: "2-digit" }) : null;
  const key = wait.reason === "overload" ? (time ? "overload" : "overloadNow") : time ? "limit" : "limitNow";
  const retry = wait.tries && wait.of ? t("limitWait.retry", { tries: wait.tries, of: wait.of }) : "";
  return t(`limitWait.${key}`, { who, time }) + retry;
}

/** The wait of an open assignment, while it lasts: gone once its turn goes on. */
export function waitOf(a: Assignment): LimitWait | null {
  const wait = a.limit_wait;
  return wait && !wait.resumed && (a.status === "queued" || a.status === "running") ? wait : null;
}
