import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { useTranslation } from "react-i18next";
import { api } from "../../api/client";
import { Button, ErrorText, Field, Input } from "../../components/ui";

type TelegramState = { has_token: boolean; bot: string; linked: { name: string; tg_name: string } | null; code_pending: boolean; web_url: string; public_url: string };

/** One address setting with its own Save. */
function AddressField({ label, hint, value, placeholder, onSave, busy }: { label: string; hint: string; value: string; placeholder: string; onSave: (v: string) => void; busy: boolean }) {
  const { t } = useTranslation();
  const [draft, setDraft] = useState<string | null>(null);
  const shown = draft ?? value;
  return (
    <Field label={label} hint={hint}>
      <div className="flex gap-2">
        <Input value={shown} onChange={(e) => setDraft(e.target.value)} placeholder={placeholder} />
        <Button disabled={busy || draft === null || draft === value} onClick={() => { onSave(shown.trim()); setDraft(null); }}>
          {t("common.save")}
        </Button>
      </div>
    </Field>
  );
}

/** Telegram (#23): the bot's token, the code that links the admin's account, the address links in messages lead to. */
export function TelegramEditor() {
  const { t } = useTranslation();
  const qc = useQueryClient();
  const queryKey = ["telegram"];
  const state = useQuery({ queryKey, queryFn: () => api.get<TelegramState>("/settings/telegram") });
  const [token, setToken] = useState("");
  const [code, setCode] = useState<string | null>(null);
  const [error, setError] = useState<unknown>(null);
  const [busy, setBusy] = useState(false);

  const run = async (action: () => Promise<unknown>) => {
    setError(null);
    setBusy(true);
    try {
      await action();
      await qc.invalidateQueries({ queryKey });
    } catch (err) {
      setError(err);
    } finally {
      setBusy(false);
    }
  };
  const data = state.data;
  if (!data) return <ErrorText error={state.error} />;

  return (
    <div className="space-y-6">
      <p className="text-fg-3">{t("telegram.intro")}</p>
      <ol className="list-decimal space-y-1 pl-5 text-fg-2">
        <li>{t("telegram.step1")}</li>
        <li>{t("telegram.step2")}</li>
        <li>{t("telegram.step3")}</li>
      </ol>
      <Field label={t("telegram.token")} hint={data.has_token ? t("telegram.tokenSet", { bot: data.bot }) : t("telegram.tokenHint")}>
        <div className="flex gap-2">
          <Input type="password" value={token} onChange={(e) => setToken(e.target.value)} placeholder={data.has_token ? "••••••••" : "123456:ABC…"} autoComplete="off" />
          <Button disabled={busy || !token.trim()} onClick={() => run(async () => { await api.put("/settings/telegram", { token: token.trim() }); setToken(""); })}>
            {t("common.save")}
          </Button>
          {data.has_token && (
            <Button variant="ghost" disabled={busy} onClick={() => confirm(t("telegram.confirmRemove")) && run(() => api.put("/settings/telegram", { token: "" }))}>
              {t("telegram.remove")}
            </Button>
          )}
        </div>
      </Field>
      {data.has_token && (
        <Field label={t("telegram.account")} hint={t("telegram.accountHint")}>
          {data.linked ? (
            <div className="flex items-center gap-2">
              <span>{t("telegram.linked", { name: data.linked.name, tg: data.linked.tg_name })}</span>
              <Button size="sm" variant="ghost" disabled={busy} onClick={() => run(async () => { await api.del("/settings/telegram/link"); setCode(null); })}>
                {t("telegram.unlink")}
              </Button>
            </div>
          ) : (
            <div className="space-y-2">
              <Button disabled={busy} onClick={() => run(async () => setCode((await api.post<{ code: string }>("/settings/telegram/code")).code))}>
                {t("telegram.newCode")}
              </Button>
              {code && (
                <p>
                  {t("telegram.sendCode", { bot: data.bot })} <code className="rounded-sm bg-sunk px-1.5 py-0.5 font-mono text-fg">{code}</code>
                </p>
              )}
            </div>
          )}
        </Field>
      )}
      <AddressField label={t("telegram.webUrl")} hint={t("telegram.webUrlHint")} value={data.web_url} placeholder="https://plainboard.example" busy={busy}
        onSave={(v) => run(() => api.put("/settings/telegram", { web_url: v }))} />
      <AddressField label={t("telegram.publicUrl")} hint={t("telegram.publicUrlHint")} value={data.public_url} placeholder="https://board.example.com" busy={busy}
        onSave={(v) => run(() => api.put("/settings/telegram", { public_url: v }))} />
      <ErrorText error={error} />
    </div>
  );
}
