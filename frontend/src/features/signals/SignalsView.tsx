import { useQuery, useQueryClient } from "@tanstack/react-query";
import clsx from "clsx";
import { ChevronLeft, Inbox, KeyRound, Paperclip, Search, Ticket, X } from "lucide-react";
import { useEffect, useState } from "react";
import { useTranslation } from "react-i18next";
import { api } from "../../api/client";
import { qk } from "../../api/queries";
import type { Signal, SignalDetail, SignalPage, Task } from "../../api/types";
import { AttachmentLink } from "../../components/AttachmentLink";
import { Markdown } from "../../components/Markdown";
import { Badge, Button, ChatPanelToggle, EmptyState, ErrorText, Input, Segmented, Select, Spinner } from "../../components/ui";
import { formatBytes, formatDateTime, timeAgo } from "../../lib/format";
import { useShell } from "../layout/shell-context";

const PAGE = 50;
type Severity = "" | Signal["severity"];

/** The project's inbox (#227): what scripts and services reported, until the manager makes a ticket of it or
 *  closes it. Quiet on purpose: reached from the "…" menu and the search. */
export function SignalsView() {
  const { t } = useTranslation();
  const { project, canWrite, openTask, openProjectSettings } = useShell();
  const qc = useQueryClient();
  const [severity, setSeverity] = useState<Severity>("");
  const [category, setCategory] = useState("");
  const [source, setSource] = useState("");
  const [query, setQuery] = useState("");
  const [limit, setLimit] = useState(PAGE);
  const [selected, setSelected] = useState<number | null>(null);
  const [detail, setDetail] = useState(false); // phones show the list or one signal

  const params = new URLSearchParams({ limit: String(limit) });
  if (severity) params.set("severity", severity);
  if (category) params.set("category", category);
  if (source) params.set("source", source);
  if (query.trim()) params.set("q", query.trim());
  const page = useQuery({
    queryKey: [...qk.signals(project.id), "list", params.toString()],
    queryFn: () => api.get<SignalPage>(`/projects/${project.id}/signals?${params}`),
    placeholderData: (previous) => previous,
  });
  const items = page.data?.items ?? [];
  const total = Object.values(page.data?.counts ?? {}).reduce((sum, n) => sum + (n ?? 0), 0);

  useEffect(() => {
    if (!page.data) return;
    if (selected === null || !page.data.items.some((s) => s.id === selected)) setSelected(page.data.items[0]?.id ?? null);
  }, [page.data, selected]);

  const open = (id: number) => {
    setSelected(id);
    setDetail(true);
  };
  const done = () => {
    setSelected(null);
    setDetail(false);
    void qc.invalidateQueries({ queryKey: qk.signals(project.id) });
  };

  return (
    <div className="flex h-full">
      <aside className={clsx("flex w-full shrink-0 flex-col border-line md:w-96 md:border-r", detail && "max-md:hidden")}>
        <div className="space-y-2 border-b border-line p-2.5">
          <div className="relative">
            <Search className="pointer-events-none absolute top-1/2 left-2.5 size-4 -translate-y-1/2 text-fg-3" aria-hidden />
            <Input className="pl-8" placeholder={t("signals.search")} aria-label={t("signals.search")} value={query} onChange={(e) => setQuery(e.target.value)} />
          </div>
          <Segmented<Severity>
            aria-label={t("signals.severity")}
            value={severity}
            onChange={setSeverity}
            options={[
              { value: "", label: t("signals.all") },
              { value: "error", label: t("signals.severities.error") },
              { value: "warn", label: t("signals.severities.warn") },
              { value: "info", label: t("signals.severities.info") },
            ]}
          />
          {((page.data?.categories.length ?? 0) > 0 || (page.data?.sources.length ?? 0) > 1) && (
            <div className="flex gap-2">
              <Select aria-label={t("signals.category")} value={category} onChange={(e) => setCategory(e.target.value)} className="min-w-0 flex-1">
                <option value="">{t("signals.allCategories")}</option>
                {page.data!.categories.map((c) => (
                  <option key={c} value={c}>
                    {c}
                  </option>
                ))}
              </Select>
              <Select aria-label={t("signals.source")} value={source} onChange={(e) => setSource(e.target.value)} className="min-w-0 flex-1">
                <option value="">{t("signals.allSources")}</option>
                {page.data!.sources.map((s) => (
                  <option key={s} value={s}>
                    {s}
                  </option>
                ))}
              </Select>
            </div>
          )}
        </div>
        <ul className="scroll-thin flex-1 overflow-y-auto">
          {items.map((s) => (
            <li key={s.id}>
              <button
                type="button"
                onClick={() => open(s.id)}
                className={clsx("w-full border-b border-line px-2.5 py-2 text-left", selected === s.id ? "bg-sunk" : "hover:bg-sunk")}
              >
                <div className="flex items-center gap-1.5">
                  <SeverityBadge severity={s.severity} />
                  <span className={clsx("min-w-0 flex-1 truncate", s.status === "new" && "font-semibold")}>{s.title}</span>
                  {s.count > 1 && <span className="shrink-0 text-fg-3 tabular-nums">×{s.count}</span>}
                </div>
                <div className="flex items-center gap-1 truncate text-fg-3">
                  <span className="truncate">{[s.source, s.category].filter(Boolean).join(" · ")}</span>
                  {s.files > 0 && <Paperclip className="size-3 shrink-0" aria-label={t("signals.files", { count: s.files })} />}
                  <span className="ml-auto shrink-0">{timeAgo(s.last_at)}</span>
                </div>
              </button>
            </li>
          ))}
          {page.data && items.length === 0 && <li className="px-2 py-6 text-center text-fg-3">{total ? t("signals.noMatch") : t("signals.empty")}</li>}
          {page.data && page.data.total > items.length && (
            <li className="p-2 text-center">
              <Button onClick={() => setLimit((n) => n + PAGE)}>{t("signals.more", { count: page.data.total - items.length })}</Button>
            </li>
          )}
        </ul>
        <ErrorText error={page.error} />
      </aside>
      <section className={clsx("relative min-w-0 flex-1 flex-col", detail ? "flex" : "max-md:hidden md:flex")}>
        <div className="absolute top-2.5 right-4 z-10 flex items-center">
          <ChatPanelToggle where="view" />
        </div>
        <button type="button" onClick={() => setDetail(false)} className="flex items-center gap-1 px-4 pt-3 text-fg-3 md:hidden">
          <ChevronLeft className="size-4" /> {t("signals.back")}
        </button>
        <div className="scroll-thin min-h-0 flex-1 overflow-y-auto">
          {selected !== null ? (
            <SignalPane key={selected} id={selected} canWrite={canWrite} onDone={done} onTicket={(task) => openTask(task.id)} />
          ) : page.data ? (
            <EmptyState icon={<Inbox className="size-10" />} title={t("signals.title")}>
              <p className="mb-4">{t("signals.hint")}</p>
              <Button icon={<KeyRound className="size-4" />} onClick={() => openProjectSettings("signals")}>
                {t("signals.keys")}
              </Button>
            </EmptyState>
          ) : (
            <div className="flex justify-center py-10">
              <Spinner className="size-5" />
            </div>
          )}
        </div>
      </section>
    </div>
  );
}

function SeverityBadge({ severity }: { severity: Signal["severity"] }) {
  const { t } = useTranslation();
  return (
    <Badge tone={severity === "error" ? "amber" : "zinc"} className="shrink-0">
      {t(`signals.severities.${severity}`)}
    </Badge>
  );
}

function SignalPane({ id, canWrite, onDone, onTicket }: { id: number; canWrite: boolean; onDone: () => void; onTicket: (task: Task) => void }) {
  const { t } = useTranslation();
  const { project } = useShell();
  const signal = useQuery({ queryKey: [...qk.signals(project.id), "one", id], queryFn: () => api.get<SignalDetail>(`/projects/${project.id}/signals/${id}`) });
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const act = async (run: () => Promise<void>) => {
    setBusy(true);
    setError(null);
    try {
      await run();
    } catch (err) {
      setError(err);
      setBusy(false);
    }
  };
  const s = signal.data;
  if (!s) return <ErrorText error={signal.error} />;
  return (
    <article className="mx-auto max-w-3xl space-y-4 px-4 py-4 md:px-6">
      <header className="space-y-2 pr-10">
        <h2 className="text-lg font-semibold break-words">{s.title}</h2>
        <div className="flex flex-wrap items-center gap-1.5 text-fg-3">
          <SeverityBadge severity={s.severity} />
          {s.category && <Badge>{s.category}</Badge>}
          <span>{t("signals.from", { source: s.source || "?" })}</span>
        </div>
        <dl className="grid grid-cols-[auto_1fr] gap-x-3 gap-y-0.5 text-fg-3">
          <dt>{t("signals.first")}</dt>
          <dd>{formatDateTime(s.created_at)}</dd>
          {s.count > 1 && (
            <>
              <dt>{t("signals.repeats")}</dt>
              <dd>{t("signals.repeatsValue", { count: s.count, when: formatDateTime(s.last_at) })}</dd>
            </>
          )}
          {s.dedupe_key && (
            <>
              <dt>{t("signals.dedupeKey")}</dt>
              <dd className="font-mono break-all">{s.dedupe_key}</dd>
            </>
          )}
        </dl>
      </header>
      {canWrite && (
        <div className="flex flex-wrap gap-2">
          <Button
            variant="primary"
            icon={<Ticket className="size-4" />}
            disabled={busy}
            onClick={() =>
              act(async () => {
                const task = await api.post<Task>(`/projects/${project.id}/signals/ticket`, { ids: [s.id] });
                onDone();
                onTicket(task);
              })
            }
          >
            {t("signals.toTicket")}
          </Button>
          <Button
            icon={<X className="size-4" />}
            disabled={busy}
            title={t("signals.closeHint")}
            onClick={() =>
              act(async () => {
                await api.post(`/projects/${project.id}/signals/close`, { ids: [s.id] });
                onDone();
              })
            }
          >
            {t("signals.close")}
          </Button>
        </div>
      )}
      <ErrorText error={error} />
      {s.body.trim() ? <Markdown>{s.body}</Markdown> : <p className="text-fg-3">{t("signals.noText")}</p>}
      {s.attachments.length > 0 && (
        <section className="space-y-1">
          <h3 className="font-semibold">{t("signals.attachments")}</h3>
          <ul className="divide-y divide-line rounded-sm ring-1 ring-line">
            {s.attachments.map((a) => (
              <li key={a.id} className="flex items-center gap-2 px-3 py-2">
                <Paperclip className="size-3.5 shrink-0 text-fg-3" />
                <AttachmentLink file={a} className="min-w-0 flex-1 truncate hover:underline">
                  {a.filename}
                </AttachmentLink>
                <span className="shrink-0 text-fg-3 tabular-nums">{formatBytes(a.size)}</span>
              </li>
            ))}
          </ul>
        </section>
      )}
    </article>
  );
}
