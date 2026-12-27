import { useQueryClient } from "@tanstack/react-query";
import clsx from "clsx";
import { useState } from "react";
import { useTranslation } from "react-i18next";
import { api } from "../../api/client";
import { qk, useBuilds } from "../../api/queries";
import type { Build } from "../../api/types";
import { Button, ErrorText } from "../../components/ui";
import { formatDateTime } from "../../lib/format";
import { useNow, useSince } from "../../lib/time";
import { clock, ms } from "../flow/flow";
import { Mark } from "../flow/parts";
import { useShell } from "../layout/shell-context";

/** The project's builds on build servers: running, waiting and recent ones. Nothing where there are none. */
export function BuildsList() {
  const { t } = useTranslation();
  const { project, canWrite } = useShell();
  const builds = useBuilds(project.id, canWrite); // not for viewers
  // A build that ends while pages load can come twice.
  const list = [...new Map((builds.data?.pages.flat() ?? []).map((b) => [b.id, b])).values()];
  if (!list.length) return null;
  return (
    <section className="px-4 pb-8" data-part="builds">
      <h2 className="caps rule-b flex min-h-9 items-center">{t("builds.title")}</h2>
      {list.map((b) => (
        <BuildRow key={b.id} build={b} />
      ))}
      {builds.hasNextPage && (
        <div className="pt-3">
          <Button onClick={() => builds.fetchNextPage()} disabled={builds.isFetchingNextPage}>
            {t("flow.more")}
          </Button>
        </div>
      )}
    </section>
  );
}

function BuildRow({ build: b }: { build: Build }) {
  const { t } = useTranslation();
  const qc = useQueryClient();
  const { project } = useShell();
  const [cancelling, setCancelling] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const active = b.status !== "done";
  const now = useNow(active ? 1000 : 3_600_000);
  const since = useSince();
  // Only a command that ended by itself says something about the code: everything else is no failure.
  const failed = b.status === "done" && b.end === "exited" && b.exit_code !== 0;
  const passed = b.status === "done" && b.end === "exited" && b.exit_code === 0;
  const state = active ? t(`builds.status.${b.status}`) : passed ? t("builds.passed") : failed ? t("builds.failed", { code: b.exit_code }) : t(`builds.end.${b.end ?? "stopped"}`);
  // No server and never started: it was on none yet, not on the project's runner.
  const server = b.server ?? (b.started_at || b.status === "preparing" ? t("builds.onRunner") : null);
  const why = b.end !== "stopped" && (b.reason || b.attempts > 1); // stopped: why it waited no longer matters
  const from = b.status === "queued" ? b.queued_at : b.started_at;
  const seconds = from ? ((active ? now : ms(b.finished_at)) - ms(from)) / 1000 : NaN;

  const cancel = async () => {
    if (!confirm(t("builds.cancelConfirm"))) return;
    setError(null);
    setCancelling(true);
    try {
      await api.post(`/projects/${project.id}/builds/${b.id}/cancel`);
      await qc.invalidateQueries({ queryKey: qk.builds(project.id) });
    } catch (err) {
      setError(err);
    } finally {
      setCancelling(false);
    }
  };

  return (
    <div className="grid grid-cols-[9px_minmax(0,1fr)_auto] gap-x-2 border-b border-line py-2" data-part="build-row">
      <span className="pt-[7px]">
        <Mark kind={failed ? "you" : passed ? "done" : b.status === "running" || b.status === "preparing" ? "run" : "plan"} />
      </span>
      <div className="min-w-0">
        <p className="line-clamp-2 font-mono break-words" title={b.command}>
          {b.command}
        </p>
        <p className="text-fg-2">
          <span className={clsx("font-semibold", failed ? "text-you-fg" : "text-fg")}>{state}</span>
          {[server, b.agent ?? t(`builds.kind.${b.kind}`), b.repository, b.ticket_number && `#${b.ticket_number}`].filter(Boolean).map((part, i) => (
            <span key={i}> · {part}</span>
          ))}
        </p>
        {why && (
          <p className="text-fg-3">
            {b.attempts > 1 && `${t("builds.again")} `}
            {b.reason}
          </p>
        )}
        <ErrorText error={error} />
      </div>
      <div className="flex flex-col items-end text-fg-3" title={formatDateTime(b.finished_at ?? b.queued_at)}>
        {!active && <span>{since(b.finished_at)}</span>}
        {Number.isFinite(seconds) && <span className={clsx(active && "font-semibold text-fg-2")}>{clock(seconds)}</span>}
        {active && (
          <Button size="sm" variant="ghost" loading={cancelling} onClick={cancel}>
            {t("common.cancel")}
          </Button>
        )}
      </div>
    </div>
  );
}
