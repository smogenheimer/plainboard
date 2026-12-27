import { useQueryClient } from "@tanstack/react-query";
import { Link2, Trash2 } from "lucide-react";
import { useState } from "react";
import { useTranslation } from "react-i18next";
import { api } from "../../api/client";
import { qk, useIssueLinks } from "../../api/queries";
import type { IssueLink } from "../../api/types";
import { SavedAtOnce } from "../../components/SettingsLayout";
import { Button, ErrorText, Field, IconButton, Input, Select } from "../../components/ui";
import { formatDateTime } from "../../lib/format";

const MAX_LIMIT = 100_000;

/** Stored when it is left; what is not a number goes back to the stored value. */
function DailyLimit({ link, disabled, onSave }: { link: IssueLink; disabled: boolean; onSave: (v: number) => void }) {
  const { t } = useTranslation();
  const [draft, setDraft] = useState<string | null>(null);
  const save = () => {
    const next = draft?.trim() ? Math.min(MAX_LIMIT, Math.max(0, Math.floor(Number(draft)))) : link.daily_limit;
    setDraft(null);
    if (next !== link.daily_limit) onSave(next);
  };
  return (
    <Field label={t("issueLinks.dailyLimit")} hint={t(link.can_change ? "issueLinks.dailyLimitHint" : "issueLinks.dailyLimitOwners")}>
      <Input
        type="number"
        inputMode="numeric"
        min={0}
        max={MAX_LIMIT}
        aria-label={t("issueLinks.dailyLimitFor", { name: link.name })}
        className="sm:w-40"
        disabled={disabled || !link.can_change}
        value={draft ?? String(link.daily_limit)}
        onChange={(e) => setDraft(e.target.value)}
        onBlur={save}
        onKeyDown={(e) => e.key === "Enter" && e.currentTarget.blur()}
      />
    </Field>
  );
}

/** The projects whose managers may pass bugs on to this one, and the other way round (#293). */
export function IssueLinksEditor({ projectId }: { projectId: number }) {
  const { t } = useTranslation();
  const qc = useQueryClient();
  const links = useIssueLinks(projectId);
  const [chosen, setChosen] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const base = `/projects/${projectId}/issue-links`;
  const change = async (run: () => Promise<unknown>) => {
    setBusy(true);
    setError(null);
    try {
      await run();
      await qc.invalidateQueries({ queryKey: qk.issues(projectId) });
    } catch (err) {
      setError(err);
    } finally {
      setBusy(false);
    }
  };
  const remove = (link: IssueLink) => {
    if (confirm(t("issueLinks.removeConfirm", { name: link.name }))) void change(() => api.del(`${base}/${link.project_id}`));
  };
  if (!links.data) return <ErrorText error={links.error} />;
  const { items, candidates } = links.data;
  const other = candidates.find((c) => String(c.project_id) === chosen) ?? candidates[0];

  return (
    <div className="space-y-6">
      {items.length > 0 ? (
        <div className="space-y-2">
          <ul className="divide-y divide-line rounded-sm ring-1 ring-line">
            {items.map((link) => (
              <li key={link.project_id} data-part="issue-link" className="flex items-start gap-2 px-3 py-2.5">
                <Link2 className="mt-0.5 size-4 shrink-0 text-fg-3" aria-hidden />
                <div className="min-w-0 flex-1 space-y-3">
                  <div>
                    <div className="truncate font-medium">{link.name}</div>
                    <div className="break-words text-fg-3">{t("issueLinks.made", { name: link.created_by, date: formatDateTime(link.created_at) })}</div>
                  </div>
                  <DailyLimit link={link} disabled={busy} onSave={(v) => void change(() => api.patch(`${base}/${link.project_id}`, { daily_limit: v }))} />
                </div>
                {link.can_change && (
                  <IconButton label={t("issueLinks.remove", { name: link.name })} disabled={busy} onClick={() => remove(link)}>
                    <Trash2 className="size-3.5" />
                  </IconButton>
                )}
              </li>
            ))}
          </ul>
          <SavedAtOnce />
        </div>
      ) : (
        <p className="text-fg-3">{t("issueLinks.none")}</p>
      )}
      <div className="space-y-3">
        <h3 className="caps border-b-2 border-fg pb-1">{t("issueLinks.add")}</h3>
        {other ? (
          <>
            <Field group label={t("issueLinks.project")} hint={t("issueLinks.projectHint")}>
              <Select aria-label={t("issueLinks.project")} value={other.project_id} onChange={(e) => setChosen(e.target.value)} className="w-full sm:w-80">
                {candidates.map((c) => (
                  <option key={c.project_id} value={c.project_id}>
                    {c.name}
                  </option>
                ))}
              </Select>
            </Field>
            <Button variant="primary" icon={<Link2 className="size-4" />} loading={busy} onClick={() => change(() => api.post(base, { project_id: other.project_id }))}>
              {t("issueLinks.addAction")}
            </Button>
          </>
        ) : (
          <p className="text-fg-3">{t("issueLinks.noCandidates")}</p>
        )}
        <ErrorText error={error} />
      </div>
    </div>
  );
}
