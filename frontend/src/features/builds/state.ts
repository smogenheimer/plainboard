import type { TFunction } from "i18next";
import type { BuildServer } from "../../api/types";
import { timeAgo } from "../../lib/format";

/** Where a build server stands, in words. */
export function stateText(t: TFunction, s: BuildServer): string {
  if (s.state === "away") return s.last_seen_at ? t("buildServers.state.awaySince", { when: timeAgo(s.last_seen_at) }) : t("buildServers.state.never");
  if (s.state === "draining") return s.running ? t("buildServers.state.drainingBusy", { count: s.running }) : t("buildServers.state.drained");
  return t(`buildServers.state.${s.state}`);
}

/** Megabytes as gigabytes, without a needless decimal. */
export const gb = (mb: number) => Math.round((mb / 1024) * 10) / 10;
