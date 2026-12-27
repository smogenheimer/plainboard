import { useQuery } from "@tanstack/react-query";
import clsx from "clsx";
import { CircleDot, MessageSquare, Paperclip, Ticket, Unlink } from "lucide-react";
import { useEffect, useState, type ReactNode } from "react";
import { useTranslation } from "react-i18next";
import { api } from "../../api/client";
import { qk } from "../../api/queries";
import type { IssueReport, IssueReportDetail, IssueReportFilter, IssueReportPage } from "../../api/types";
import { Markdown } from "../../components/Markdown";
import { Badge, Button, EmptyState, ErrorText, Segmented, Spinner } from "../../components/ui";
import { formatDateTime, timeAgo } from "../../lib/format";
import { useShell } from "../layout/shell-context";
import { IssueLayout } from "./IssueLayout";

const PAGE = 50;
const FILTERS: IssueReportFilter[] = ["open", "closed", "all"];

/** What this project reported to its linked projects (#293), to read only: the manager reports and answers. */
export function IssueReports({ tabs }: { tabs: ReactNode }) {
  const { t } = useTranslation();
  const { project } = useShell();
  const [filter, setFilter] = useState<IssueReportFilter>("open");
  const [limit, setLimit] = useState(PAGE);
  const [selected, setSelected] = useState<number | null>(null);
  const [detail, setDetail] = useState(false);
  const page = useQuery({
    queryKey: [...qk.issues(project.id), "reports", "list", filter, limit],
    queryFn: () => api.get<IssueReportPage>(`/projects/${project.id}/issue-reports?filter=${filter}&limit=${limit}`),
    placeholderData: (previous) => previous,
  });
  const items = page.data?.items ?? [];

  useEffect(() => {
    if (!page.data || detail) return;
    if (!page.data.items.some((r) => r.id === selected)) setSelected(page.data.items[0]?.id ?? null);
  }, [page.data, selected, detail]);

  return (
    <IssueLayout
      detail={detail}
      back={t("issueReports.title")}
      onBack={() => setDetail(false)}
      list={
        <>
          <div className="space-y-2 border-b border-line p-2.5">
            {tabs}
            <Segmented<IssueReportFilter>
              aria-label={t("issues.state")}
              value={filter}
              onChange={(f) => {
                setFilter(f);
                setLimit(PAGE);
              }}
              options={FILTERS.map((f) => ({
                value: f,
                label: (
                  <>
                    {t(`issueReports.filter.${f}`)}
                    {f !== "all" && !!page.data?.counts[f] && <span className="ml-1 tabular-nums opacity-70">{page.data.counts[f]}</span>}
                  </>
                ),
              }))}
            />
          </div>
          <ul className="scroll-thin flex-1 overflow-y-auto">
            {items.map((r) => (
              <li key={r.id}>
                <button
                  type="button"
                  data-part="issue-report-row"
                  onClick={() => {
                    setSelected(r.id);
                    setDetail(true);
                  }}
                  className={clsx("w-full border-b border-line px-2.5 py-2 text-left", selected === r.id ? "bg-sunk" : "hover:bg-sunk")}
                >
                  <div className="flex items-center gap-1.5">
                    <span className="shrink-0 text-fg-3 tabular-nums">{r.number}</span>
                    <span className={clsx("min-w-0 flex-1 truncate", closed(r) && "text-fg-3")}>{r.title}</span>
                    {r.task_number !== null && (
                      <span className="flex shrink-0 items-center gap-0.5 text-fg-2 tabular-nums" title={t("issueReports.waits", { number: r.task_number })}>
                        <Ticket className="size-3.5" />#{r.task_number}
                      </span>
                    )}
                  </div>
                  <div className="flex items-center gap-1 text-fg-3">
                    <ReportState report={r} />
                    <span className="min-w-0 truncate">· {r.project_name}</span>
                    {!r.linked && (
                      <span className="shrink-0" title={t("issueReports.gone")}>
                        <Unlink className="size-3" aria-hidden />
                        <span className="sr-only">{t("issueReports.gone")}</span>
                      </span>
                    )}
                    {r.comment_count > 0 && (
                      <span className="flex shrink-0 items-center gap-0.5 tabular-nums" aria-label={t("issues.comments", { count: r.comment_count })}>
                        <MessageSquare className="size-3" />
                        {r.comment_count}
                      </span>
                    )}
                    <span className="ml-auto shrink-0 pl-1">{timeAgo(r.updated_at)}</span>
                  </div>
                </button>
              </li>
            ))}
            {page.data && items.length === 0 && <li className="px-2 py-6 text-center text-fg-3">{t(`issueReports.empty.${filter}`)}</li>}
            {page.data && page.data.total > items.length && (
              <li className="p-2 text-center">
                <Button onClick={() => setLimit((n) => n + PAGE)}>{t("issues.more", { count: page.data.total - items.length })}</Button>
              </li>
            )}
            {!page.data && !page.error && (
              <li className="flex justify-center py-6">
                <Spinner className="size-5" />
              </li>
            )}
          </ul>
          <ErrorText error={page.error} />
        </>
      }
    >
      {selected !== null ? (
        <ReportPane key={selected} id={selected} />
      ) : page.data ? (
        <EmptyState icon={<CircleDot className="size-10" />} title={t("issueReports.title")}>
          <p>{t("issueReports.hint")}</p>
        </EmptyState>
      ) : null}
    </IssueLayout>
  );
}

const closed = (r: IssueReport) => r.state === "fixed" || r.state === "declined";

function ReportState({ report }: { report: IssueReport }) {
  const { t } = useTranslation();
  return <span className={clsx("shrink-0", report.state === "fixed" && "text-ok")}>{t(`issueReports.state.${report.state}`)}</span>;
}

function ReportPane({ id }: { id: number }) {
  const { t } = useTranslation();
  const { project, openTask } = useShell();
  const report = useQuery({ queryKey: [...qk.issues(project.id), "reports", "one", id], queryFn: () => api.get<IssueReportDetail>(`/projects/${project.id}/issue-reports/${id}`) });
  const r = report.data;
  if (!r) {
    return report.error ? (
      <div className="p-4">
        <ErrorText error={report.error} />
      </div>
    ) : (
      <div className="flex justify-center py-10">
        <Spinner className="size-5" />
      </div>
    );
  }
  return (
    <article data-part="issue-report" className="mx-auto max-w-3xl space-y-4 px-4 py-4 md:px-6">
      <header className="space-y-2 pr-10">
        <h2 className="font-extrabold break-words">
          <span className="mr-1.5 font-normal text-fg-3">{r.number}</span>
          {r.title}
        </h2>
        <Badge>
          <ReportState report={r} />
        </Badge>
        <dl className="grid grid-cols-[auto_1fr] gap-x-3 gap-y-0.5 text-fg-3">
          <dt>{t("issueReports.to")}</dt>
          <dd className="min-w-0 truncate">{r.project_name}</dd>
          <dt>{t("issueReports.by")}</dt>
          <dd className="min-w-0 break-words">{[r.author, formatDateTime(r.created_at)].filter(Boolean).join(" · ")}</dd>
          <dt>{t("issueReports.updated")}</dt>
          <dd className="min-w-0 truncate">{formatDateTime(r.updated_at)}</dd>
        </dl>
      </header>
      {!r.linked && (
        <p data-part="issue-link-gone" className="flex items-start gap-2 text-fg-2">
          <Unlink className="mt-0.5 size-4 shrink-0 text-fg-3" aria-hidden />
          {t("issueReports.goneHint", { project: r.project_name })}
        </p>
      )}
      {r.task_id !== null && r.task_number !== null && (
        <div className="flex flex-wrap items-center gap-2">
          <Button icon={<Ticket className="size-4" />} onClick={() => openTask(r.task_id!)}>
            {t("issues.openTicket", { number: r.task_number })}
          </Button>
          <span className="text-fg-3">{t(closed(r) ? "issueReports.waited" : "issueReports.waiting")}</span>
        </div>
      )}
      <Markdown>{r.body}</Markdown>
      <FileNames names={r.files} />
      <section>
        <h3 className="caps border-b-2 border-fg pb-1">{t("issues.comments", { count: r.comments.length })}</h3>
        {r.comments.length === 0 && <p className="border-b border-line py-2.5 text-fg-3">{t("issues.noComments")}</p>}
        {r.comments.map((c) => (
          <div key={c.id} data-part="issue-comment" className={clsx("space-y-1 border-b border-line px-2 py-2.5", c.own && "bg-sunk")}>
            <div className="flex items-baseline gap-2">
              <span className="min-w-0 truncate font-semibold">{c.author || (c.own ? project.name : r.project_name)}</span>
              {c.own && <span className="shrink-0 text-fg-3">{t("issueReports.own")}</span>}
              <span className="flex-1" />
              <time className="shrink-0 text-fg-3" dateTime={c.created_at} title={formatDateTime(c.created_at)}>
                {timeAgo(c.created_at)}
              </time>
            </div>
            <Markdown foreign={!c.own}>{c.body}</Markdown>
            <FileNames names={c.files} />
          </div>
        ))}
        <p className="pt-3 text-fg-3">{t("issueReports.readOnly")}</p>
      </section>
    </article>
  );
}

/** Only the names: the files themselves were sent to the other project. */
function FileNames({ names }: { names: string[] }) {
  const { t } = useTranslation();
  if (names.length === 0) return null;
  return (
    <ul aria-label={t("issueReports.files")} className="divide-y divide-line rounded-sm ring-1 ring-line">
      {names.map((name, i) => (
        <li key={i} className="flex items-center gap-2 px-3 py-2">
          <Paperclip className="size-3.5 shrink-0 text-fg-3" aria-hidden />
          <span className="min-w-0 flex-1 truncate">{name}</span>
        </li>
      ))}
    </ul>
  );
}
