import { useQuery } from "@tanstack/react-query";
import clsx from "clsx";
import { MessageCircleQuestion, Ticket, Unlink } from "lucide-react";
import { useEffect, useState, type ReactNode } from "react";
import { useTranslation } from "react-i18next";
import { api } from "../../api/client";
import { qk } from "../../api/queries";
import type { IssueQuestion, IssueQuestionDetail, IssueQuestionPage } from "../../api/types";
import { Markdown } from "../../components/Markdown";
import { Badge, Button, EmptyState, ErrorText, Segmented, Spinner } from "../../components/ui";
import { chatTime, formatDateTime, timeAgo } from "../../lib/format";
import { useShell } from "../layout/shell-context";
import { IssueLayout } from "./IssueLayout";

const PAGE = 50;
const DIRECTIONS = ["all", "asked", "received"] as const;
const FILTERS = ["open", "answered", "closed", "all"] as const;
type Direction = (typeof DIRECTIONS)[number];
type Filter = (typeof FILTERS)[number];

/** What the managers of this and its linked projects asked each other (#294), to read only. */
export function IssueQuestions({ tabs }: { tabs: ReactNode }) {
  const { t } = useTranslation();
  const { project } = useShell();
  const [direction, setDirection] = useState<Direction>("all");
  const [filter, setFilter] = useState<Filter>("all");
  const [limit, setLimit] = useState(PAGE);
  const [selected, setSelected] = useState<number | null>(null);
  const [detail, setDetail] = useState(false);
  const page = useQuery({
    queryKey: [...qk.issues(project.id), "questions", "list", direction, filter, limit],
    queryFn: () => api.get<IssueQuestionPage>(`/projects/${project.id}/issue-questions?direction=${direction}&filter=${filter}&limit=${limit}`),
    placeholderData: (previous) => previous,
  });
  const items = page.data?.items ?? [];
  // The counts are of the whole project: next to a chosen other filter they would promise more than the list shows.
  const count = (key: Direction | Filter, whole: boolean) =>
    whole && key !== "all" && !!page.data?.counts[key] && <span className="ml-1 tabular-nums opacity-70">{page.data.counts[key]}</span>;

  useEffect(() => {
    if (!page.data || detail) return;
    if (!page.data.items.some((q) => q.id === selected)) setSelected(page.data.items[0]?.id ?? null);
  }, [page.data, selected, detail]);

  return (
    <IssueLayout
      detail={detail}
      back={t("issueQuestions.title")}
      onBack={() => setDetail(false)}
      list={
        <>
          <div className="space-y-2 border-b border-line p-2.5">
            {tabs}
            <div className="scroll-thin -mx-2.5 overflow-x-auto px-2.5">
              <Segmented<Direction>
                aria-label={t("issueQuestions.direction")}
                value={direction}
                onChange={(d) => {
                  setDirection(d);
                  setLimit(PAGE);
                }}
                options={DIRECTIONS.map((d) => ({
                  value: d,
                  label: (
                    <>
                      {t(`issueQuestions.directions.${d}`)}
                      {count(d, filter === "all")}
                    </>
                  ),
                }))}
              />
            </div>
            <div className="scroll-thin -mx-2.5 overflow-x-auto px-2.5">
              <Segmented<Filter>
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
                      {t(`issueQuestions.filter.${f}`)}
                      {count(f, direction === "all")}
                    </>
                  ),
                }))}
              />
            </div>
          </div>
          <ul className="scroll-thin flex-1 overflow-y-auto">
            {items.map((q) => (
              <li key={q.id}>
                <button
                  type="button"
                  data-part="issue-question-row"
                  onClick={() => {
                    setSelected(q.id);
                    setDetail(true);
                  }}
                  className={clsx("w-full border-b border-line px-2.5 py-2 text-left", selected === q.id ? "bg-sunk" : "hover:bg-sunk")}
                >
                  <div className="flex items-center gap-1.5">
                    <span className="shrink-0 text-fg-3 tabular-nums">{q.number}</span>
                    <span className={clsx("min-w-0 flex-1 truncate", q.state === "closed" && "text-fg-3")}>{q.title}</span>
                    {q.task_number !== null && (
                      <span className="flex shrink-0 items-center gap-0.5 text-fg-2 tabular-nums" title={t(q.state === "open" ? "issueQuestions.waits" : "issueQuestions.waitedFor", { number: q.task_number })}>
                        <Ticket className="size-3.5" />#{q.task_number}
                      </span>
                    )}
                  </div>
                  <div className="flex items-center gap-1 text-fg-3">
                    <QuestionState question={q} />
                    <span className="min-w-0 truncate">· {t(q.asked ? "issueQuestions.toProject" : "issueQuestions.fromProject", { project: q.project_name })}</span>
                    {!q.linked && (
                      <span className="shrink-0" title={t("issueReports.gone")}>
                        <Unlink className="size-3" aria-hidden />
                        <span className="sr-only">{t("issueReports.gone")}</span>
                      </span>
                    )}
                    <span className="ml-auto shrink-0 pl-1">{timeAgo(q.updated_at)}</span>
                  </div>
                </button>
              </li>
            ))}
            {page.data && items.length === 0 && (
              <li className="px-2 py-6 text-center text-fg-3">{t(direction === "all" && filter === "all" ? "issueQuestions.none" : "issueQuestions.noneFiltered")}</li>
            )}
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
        <QuestionPane key={selected} id={selected} />
      ) : page.data ? (
        <EmptyState icon={<MessageCircleQuestion className="size-10" />} title={t("issueQuestions.title")}>
          <p>{t("issueQuestions.hint")}</p>
        </EmptyState>
      ) : null}
    </IssueLayout>
  );
}

function QuestionState({ question }: { question: IssueQuestion }) {
  const { t } = useTranslation();
  return <span className={clsx("shrink-0", question.state === "answered" && "text-ok")}>{t(`issueQuestions.state.${question.state}`)}</span>;
}

function QuestionPane({ id }: { id: number }) {
  const { t } = useTranslation();
  const { project, openTask } = useShell();
  const question = useQuery({
    queryKey: [...qk.issues(project.id), "questions", "one", id],
    queryFn: () => api.get<IssueQuestionDetail>(`/projects/${project.id}/issue-questions/${id}`),
  });
  const q = question.data;
  if (!q) {
    return question.error ? (
      <div className="p-4">
        <ErrorText error={question.error} />
      </div>
    ) : (
      <div className="flex justify-center py-10">
        <Spinner className="size-5" />
      </div>
    );
  }
  const own = t("issueQuestions.thisProject", { project: project.name });
  return (
    <article data-part="issue-question" className="mx-auto max-w-3xl space-y-4 px-4 py-4 md:px-6">
      <header className="space-y-2 pr-10">
        <h2 className="font-extrabold break-words">
          <span className="mr-1.5 font-normal text-fg-3">{q.number}</span>
          {q.title}
        </h2>
        <Badge>
          <QuestionState question={q} />
        </Badge>
        <dl className="grid grid-cols-[auto_1fr] gap-x-3 gap-y-0.5 text-fg-3">
          <dt>{t("issueQuestions.from")}</dt>
          <dd className="min-w-0 break-words">{q.asked ? own : q.project_name}</dd>
          <dt>{t("issueQuestions.to")}</dt>
          <dd className="min-w-0 break-words">{q.asked ? q.project_name : own}</dd>
          <dt>{t("issueQuestions.asked")}</dt>
          <dd className="min-w-0 break-words">{formatDateTime(q.created_at)}</dd>
          {q.answered_at && (
            <>
              <dt>{t("issueQuestions.answered")}</dt>
              <dd className="min-w-0 break-words">{formatDateTime(q.answered_at)}</dd>
            </>
          )}
        </dl>
      </header>
      {(q.state === "closed" || !q.linked) && (
        <p data-part="issue-link-gone" className="flex items-start gap-2 text-fg-2">
          <Unlink className="mt-0.5 size-4 shrink-0 text-fg-3" aria-hidden />
          {t(q.state === "closed" ? "issueQuestions.closedHint" : "issueQuestions.goneHint", { project: q.project_name })}
        </p>
      )}
      {q.task_id !== null && q.task_number !== null && (
        <div className="flex flex-wrap items-center gap-2">
          <Button icon={<Ticket className="size-4" />} onClick={() => openTask(q.task_id!)}>
            {t("issues.openTicket", { number: q.task_number })}
          </Button>
          <span className="text-fg-3">{t(q.state === "open" ? "issueQuestions.waiting" : "issueQuestions.waited")}</span>
        </div>
      )}
      {q.body && <Markdown foreign={!q.asked}>{q.body}</Markdown>}
      <section>
        <h3 className="caps border-b-2 border-fg pb-1">{t("issueQuestions.messages")}</h3>
        {q.messages.map((m) => (
          <div key={m.id} data-part="issue-question-message" className={clsx("space-y-1 border-b border-line px-2 py-2.5", m.own && "bg-sunk")}>
            <div className="flex items-baseline gap-2">
              <span className="min-w-0 truncate font-semibold">{m.own ? project.name : q.project_name}</span>
              <span className="shrink-0 text-fg-3">{t(`issueQuestions.kind.${m.kind}`)}</span>
              <span className="flex-1" />
              <time className="shrink-0 text-fg-3" dateTime={m.created_at} title={formatDateTime(m.created_at)}>
                {chatTime(m.created_at)}
              </time>
            </div>
            <Markdown foreign={!m.own}>{m.body}</Markdown>
          </div>
        ))}
        {q.state !== "answered" && <p className="border-b border-line px-2 py-2.5 text-fg-3">{t(q.state === "open" ? "issueQuestions.noAnswerYet" : "issueQuestions.noAnswer")}</p>}
        <p className="pt-3 text-fg-3">{t("issueQuestions.readOnly")}</p>
      </section>
    </article>
  );
}
