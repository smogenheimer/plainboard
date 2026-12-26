import { useInfiniteQuery, useQuery, useQueryClient } from "@tanstack/react-query";
import clsx from "clsx";
import { Bot } from "lucide-react";
import { useMemo, useState } from "react";
import { useTranslation } from "react-i18next";
import { api } from "../../api/client";
import { qk, useMeta } from "../../api/queries";
import type { SupportAgent, SupportCheckStats, SupportRefused, SupportRefusedMessage, SupportRequest } from "../../api/types";
import { Tile } from "../../components/charts";
import { CheckControls, WriteOnlyKey, categoryLabel, thresholdOf, validThreshold } from "../../components/QuestionCheck";
import { SaveRow } from "../../components/SettingsLayout";
import { Badge, Button, ErrorText, Field, Segmented, Select, Spinner, Textarea } from "../../components/ui";
import { formatCost, formatDateTime } from "../../lib/format";
import { useShell } from "../layout/shell-context";
import { RequestFiles } from "./SupportFiles";
import type { Save } from "./SupportView";

const CATEGORIES = ["jailbreak", "data_extraction", "abuse", "hate", "sexual", "violence", "spam", "general_ai", "off_topic"];
const RANGES = [7, 30, 90];
const PAGE = 50;

/** Whether messages are checked before the agent sees them (#319). People only: the manager cannot change it. */
export function CheckForm({ agent, path, onSave }: { agent: SupportAgent; path: string; onSave: Save }) {
  const { t } = useTranslation();
  const { project } = useShell();
  const qc = useQueryClient();
  const meta = useMeta();
  const initial = useMemo(
    () => ({
      mode: agent.check_mode,
      model: agent.check_model,
      threshold: String(agent.check_threshold),
      failOpen: agent.check_fail_open,
      purpose: agent.check_purpose,
      refusal: agent.check_refusal,
    }),
    [agent],
  );
  const [form, setForm] = useState(initial);
  const set = (change: Partial<typeof form>) => setForm((f) => ({ ...f, ...change }));
  const body = (f: typeof form) => ({
    check_mode: f.mode,
    check_model: f.model,
    check_threshold: thresholdOf(f.threshold),
    check_fail_open: f.failOpen,
    check_purpose: f.purpose.trim(),
    check_refusal: f.refusal.trim(),
  });
  // Off hides the threshold: one that cannot be saved must not keep the check from being switched off.
  const next = form.mode || validThreshold(form.threshold) ? form : { ...form, threshold: initial.threshold };
  const dirty = JSON.stringify(body(next)) !== JSON.stringify(body(initial));
  return (
    <>
      <CheckControls
        value={form}
        onChange={set}
        provider={meta.data?.providers.find((p) => p.name === agent.provider)}
        warning={agent.check_warning}
        keySet={agent.check_key_set}
        failOpenHint={t("support.check.failOpenHint")}
        imagesHint={t("support.check.imagesHint")}
      />
      {form.mode && (
        <>
          <div role="note" data-part="support-check-bot" className="flex gap-2.5 rounded-sm p-3 text-fg-2 ring-1 ring-line-2 ring-inset">
            <Bot className="mt-0.5 size-4 shrink-0 text-fg-3" aria-hidden />
            <div className="min-w-0 space-y-1">
              <p className="font-semibold">{t("support.check.botTitle")}</p>
              <p>{t("support.check.bot")}</p>
            </div>
          </div>
          <Field
            label={t("support.check.purpose")}
            hint={
              <>
                {t("support.check.purposeHint")}
                {!form.purpose.trim() && <span className="block text-you-fg">{t("support.check.purposeMissing")}</span>}
              </>
            }
          >
            <Textarea rows={2} maxLength={1000} value={form.purpose} placeholder={t("support.check.purposePlaceholder")} onChange={(e) => set({ purpose: e.target.value })} />
          </Field>
          <Field label={t("support.check.refusal")} hint={t("support.check.refusalHint")}>
            <Textarea rows={2} maxLength={500} value={form.refusal} placeholder={t("support.check.refusalPlaceholder")} onChange={(e) => set({ refusal: e.target.value })} />
          </Field>
        </>
      )}
      <SaveRow dirty={dirty && validThreshold(next.threshold)} onSave={() => onSave(body(next))} />
      {form.mode === "jev" && (
        <WriteOnlyKey
          label={t("docs.assistant.jevKey")}
          hint={t("support.check.keyHint")}
          set={agent.check_key_set}
          onStore={async (key) => {
            const saved = await api.put<SupportAgent>(`${path}/check-key`, { key });
            qc.setQueryData<SupportAgent[]>(qk.supportAgents(project.id), (list) => list?.map((a) => (a.id === saved.id ? saved : a)));
          }}
        />
      )}
    </>
  );
}

/** What the check did: its numbers, and the messages it kept out, so that people find wrong refusals. */
export function CheckResults({ agent, path }: { agent: SupportAgent; path: string }) {
  const { t } = useTranslation();
  const { project } = useShell();
  const [days, setDays] = useState(30);
  const stats = useQuery({
    queryKey: [...qk.supportAgents(project.id), agent.id, "check-stats", days],
    queryFn: () => api.get<SupportCheckStats>(`${path}/check-stats?days=${days}`),
    placeholderData: (prev) => prev,
  });
  const data = stats.data;
  const categories = Object.entries(data?.categories ?? {});
  return (
    <>
      <div className="flex flex-wrap items-center justify-between gap-2">
        <p className="text-fg-3">{t("support.check.kept", { count: agent.keep_days })}</p>
        <Segmented value={days} onChange={setDays} options={RANGES.map((n) => ({ value: n, label: t("stats.lastDays", { count: n }) }))} />
      </div>
      {!agent.check_mode && <p className="text-fg-2">{t("support.check.off")}</p>}
      <ErrorText error={stats.error} />
      {data ? (
        <div data-part="support-check-stats" className="space-y-3">
          <div className="grid grid-cols-2 gap-x-6 rule-t sm:grid-cols-3">
            <Tile label={t("support.check.checked")} value={String(data.checked)} hint={t("support.check.checkedHint")} />
            <Tile label={t("support.check.refused")} value={String(data.refused)} hint={t("support.check.refusedHint")} />
            <Tile label={t("support.check.failed")} value={String(data.failed)} hint={t("support.check.failedHint")} />
            <Tile label={t("support.check.letThrough")} value={String(data.let_through)} hint={t("support.check.letThroughHint")} />
            <Tile label={t("support.check.cost")} value={formatCost(data.cost_usd)} hint={t("support.check.costHint")} />
          </div>
          {categories.length > 0 && (
            <p className="flex flex-wrap items-center gap-2" data-part="support-check-categories">
              <span className="text-fg-3">{t("support.check.byCategory")}</span>
              {categories.map(([category, count]) => (
                <Badge key={category}>
                  {categoryLabel(t, category)} {count}
                </Badge>
              ))}
            </p>
          )}
        </div>
      ) : (
        !stats.error && <Spinner />
      )}
      <Refused agent={agent} path={path} days={days} found={categories.map(([c]) => c)} />
    </>
  );
}

function Refused({ agent, path, days, found }: { agent: SupportAgent; path: string; days: number; found: string[] }) {
  const { t } = useTranslation();
  const { project } = useShell();
  const [status, setStatus] = useState("");
  const [category, setCategory] = useState("");
  const list = useInfiniteQuery({
    queryKey: [...qk.supportAgents(project.id), agent.id, "refused", days, status, category],
    queryFn: ({ pageParam }) => api.get<SupportRefused>(`${path}/refused?${new URLSearchParams({ days: String(days), status, category, limit: String(PAGE), offset: String(pageParam) })}`),
    initialPageParam: 0,
    getNextPageParam: (last, pages) => (last.items.length === PAGE && pages.length * PAGE < last.total ? pages.length * PAGE : undefined),
    placeholderData: (prev) => prev,
  });
  // A message that came in between two pages moves the others on: none is shown twice.
  const items = [...new Map(list.data?.pages.flatMap((p) => p.items).map((m) => [m.id, m])).values()];
  const total = list.data?.pages.at(-1)?.total ?? 0;
  return (
    <section className="space-y-3">
      <h3 className="caps rule-b pt-2 pb-1.5">{t("support.check.list")}</h3>
      <p className="text-fg-2">{t("support.check.listHint")}</p>
      <div className="grid gap-2 sm:grid-cols-2">
        <Select
          aria-label={t("support.check.status")}
          value={status}
          onChange={(e) => {
            setStatus(e.target.value);
            if (e.target.value === "check_failed") setCategory(""); // it has none
          }}
        >
          <option value="">{t("support.check.allStatuses")}</option>
          <option value="refused">{t("support.status.refused")}</option>
          <option value="check_failed">{t("support.status.check_failed")}</option>
        </Select>
        <Select aria-label={t("support.check.category")} value={category} disabled={status === "check_failed"} onChange={(e) => setCategory(e.target.value)}>
          <option value="">{t("support.check.allCategories")}</option>
          {[...new Set([...CATEGORIES, ...found])].map((c) => (
            <option key={c} value={c}>
              {categoryLabel(t, c)}
            </option>
          ))}
        </Select>
      </div>
      <ErrorText error={list.error} />
      {list.isLoading ? (
        <Spinner />
      ) : (
        list.data && (
          <>
            {items.length ? (
              <ul className="rule-t">
                {items.map((m) => (
                  <RefusedRow key={m.id} message={m} />
                ))}
              </ul>
            ) : (
              <p className="text-fg-3">{t(status || category ? "support.check.noMatch" : "support.check.none")}</p>
            )}
            {items.length > 0 && (
              <div className="flex items-center gap-3">
                {list.hasNextPage && (
                  <Button loading={list.isFetchingNextPage} onClick={() => list.fetchNextPage()}>
                    {t("docs.usage.more")}
                  </Button>
                )}
                <span className="text-fg-3">{t("docs.usage.of", { shown: items.length, total })}</span>
              </div>
            )}
          </>
        )
      )}
    </section>
  );
}

const sure = (confidence: number) => `${Math.round(confidence * 100)} %`;

/** Everything in it was written by strangers: plain text only. */
function RefusedRow({ message: m }: { message: SupportRefusedMessage }) {
  const { t } = useTranslation();
  const failed = m.status === "check_failed";
  const from = [m.author, m.conversation, m.message_id && t("support.check.messageId", { id: m.message_id })].filter(Boolean);
  return (
    <li data-part="support-refused" className="border-b border-line">
      <details className="group">
        <summary className="grid cursor-pointer list-none grid-cols-[9px_minmax(0,1fr)] gap-x-2.5 gap-y-1 py-2.5 hover:bg-sunk">
          <span className={clsx("mk mt-1.5", failed && "mk-you")} aria-hidden />
          <div className="min-w-0 space-y-1">
            {m.text && (
              <p dir="auto" className="line-clamp-3 font-medium wrap-anywhere whitespace-pre-wrap group-open:line-clamp-none">
                {m.text}
              </p>
            )}
            <RequestFiles files={m.files} />
            <p className="flex flex-wrap items-center gap-x-2 gap-y-1 text-fg-3">
              <Badge>{failed ? t("support.status.check_failed") : categoryLabel(t, m.category)}</Badge>
              {!failed && <span>{t("support.check.sure", { share: sure(m.confidence) })}</span>}
              <span>{t(m.asked ? "support.check.asked" : "support.check.readAlong")}</span>
              <span className="ml-auto whitespace-nowrap">{formatDateTime(m.at)}</span>
            </p>
            {failed && m.error && <p className="wrap-anywhere text-you-fg">{m.error}</p>}
          </div>
        </summary>
        <p className="pb-3 pl-[19px] wrap-anywhere text-fg-3">{from.length ? from.join(" · ") : t("support.check.single")}</p>
      </details>
    </li>
  );
}

/** What the check cost, for the facts under a request. */
export function useCheckCost() {
  const { t } = useTranslation();
  return (r: SupportRequest) => (r.checked ? t("support.check.costOf", { cost: [r.check_model !== r.model && r.check_model, formatCost(r.check_cost_usd)].filter(Boolean).join(" ") }) : "");
}

/** In the conversations: what the check found in a request, beside its answer. */
export function RequestCheck({ request: r }: { request: SupportRequest }) {
  const { t } = useTranslation();
  if (!r.checked) return null;
  return (
    <div data-part="support-request-check" className="space-y-1.5 pt-2 whitespace-normal text-fg-2 empty:hidden">
      {r.status === "refused" && (
        <p>{t("support.check.refusedAs", { category: categoryLabel(t, r.category), share: sure(r.confidence) })}</p>
      )}
      {r.status !== "refused" && r.status !== "check_failed" && r.confidence > 0 && <p>{t("support.check.passedAt", { share: sure(r.confidence) })}</p>}
      {r.checked === "failed" && (
        <p className="wrap-anywhere">
          {t(r.status === "check_failed" ? "support.check.failedWhy" : "support.check.partlyFailed")} <span className="text-you-fg">{r.check_error}</span>
        </p>
      )}
      {(r.check_note || r.checked === "partial") && <p className="wrap-anywhere">{r.check_note || t("support.check.partial")}</p>}
      {r.also_refused.length > 0 && (
        <div>
          <p className="font-medium">{t("support.check.also", { count: r.also_refused.length })}</p>
          <ul>
            {r.also_refused.map((a, i) => (
              <li key={i} className="flex flex-wrap items-baseline gap-x-2 gap-y-1 border-b border-line py-1.5 last:border-b-0">
                <Badge>{a.status === "refused" ? categoryLabel(t, a.category) : t("support.status.check_failed")}</Badge>
                {a.message_id && <span className="wrap-anywhere text-fg-3">{t("support.check.messageId", { id: a.message_id })}</span>}
                <span className="w-full wrap-anywhere">{t("support.check.told", { text: a.text })}</span>
              </li>
            ))}
          </ul>
        </div>
      )}
    </div>
  );
}
