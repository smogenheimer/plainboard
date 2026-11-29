import { StrictMode, useCallback, useEffect, useState } from "react";
import { createRoot } from "react-dom/client";
import { useTranslation } from "react-i18next";
import type { Attachment, Decision } from "../api/types";
import { CompareVersions } from "../components/CompareVersions";
import { Badge, Button, Textarea } from "../components/ui";
import "@fontsource-variable/inter";
import "../i18n";
import "../index.css";
import "../designs/classic.css";
import "../designs/slop2gether.css";
import "../lib/theme";

/** The Telegram Mini App (#26): status and requests with full evidence, opened from the bot. Every call carries
 *  Telegram's signed initData; PlainBoard accepts only the linked admin's (services/telegram.app_user). */

type Request = { decision: Decision; project_id: number; project: string; task_id: number; task_number: number; task_title: string; attachments: Attachment[] };
type Overview = {
  user: string;
  alerts: { text: string; blocking: boolean }[];
  projects: { id: number; name: string; running: number; asked: number; later: number }[];
  requests: Request[];
  web_url: string;
};

const initData = (() => {
  const fromHash = new URLSearchParams(window.location.hash.slice(1)).get("tgWebAppData");
  try {
    if (fromHash) sessionStorage.setItem("pb.tgInit", fromHash);
    return fromHash ?? sessionStorage.getItem("pb.tgInit") ?? "";
  } catch {
    return fromHash ?? "";
  }
})();

async function call<T>(path: string, body?: unknown): Promise<T> {
  const resp = await fetch(`/api/telegram/app${path}`, {
    method: body === undefined ? "GET" : "POST",
    headers: { "X-Telegram-Init-Data": initData, ...(body === undefined ? {} : { "Content-Type": "application/json" }) },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  if (!resp.ok) throw new Error((await resp.json().catch(() => ({})))?.detail ?? `HTTP ${resp.status}`);
  return resp.json() as Promise<T>;
}

/** Pictures come with the header, not in the address: an <img> cannot send one, so they are fetched as blobs. */
const blobs = new Map<string, Promise<string>>();
function picture(id: number, w?: number): Promise<string> {
  const key = `${id}:${w ?? ""}`;
  if (!blobs.has(key)) {
    blobs.set(
      key,
      fetch(`/api/telegram/app/attachments/${id}${w ? `?w=${w}` : ""}`, { headers: { "X-Telegram-Init-Data": initData } })
        .then((r) => (r.ok ? r.blob() : Promise.reject(new Error(String(r.status)))))
        .then((b) => URL.createObjectURL(b)),
    );
  }
  return blobs.get(key)!;
}

function Picture({ id, w, alt, className }: { id: number; w?: number; alt: string; className?: string }) {
  const [src, setSrc] = useState<string>();
  useEffect(() => {
    let live = true;
    picture(id, w).then((url) => live && setSrc(url), () => {});
    return () => {
      live = false;
    };
  }, [id, w]);
  return src ? <img src={src} alt={alt} className={className} /> : <div className={className} />;
}

const isImage = (a: Attachment) => a.content_type.startsWith("image/") && !a.purged_at;

function RequestCard({ request, onDone }: { request: Request; onDone: () => void }) {
  const { t } = useTranslation();
  const { decision } = request;
  const [text, setText] = useState("");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [comparing, setComparing] = useState<{ older: Attachment; newer: Attachment } | null>(null);
  const [srcs, setSrcs] = useState<Record<number, string>>({});
  const byId = new Map(request.attachments.map((a) => [a.id, a]));
  const ids = [...decision.attachment_ids, ...decision.options.flatMap((o) => o.attachment_ids)];
  const shown = [...new Set(ids)].map((i) => byId.get(i)).filter((a): a is Attachment => !!a);
  const announced = decision.status === "announced";

  const send = async (option: number | null) => {
    setBusy(true);
    setError("");
    try {
      await call(`/decisions/${decision.id}/answer`, { option_index: option, text, attachment_ids: ids });
      onDone();
    } catch (err) {
      setError(String((err as Error).message));
    } finally {
      setBusy(false);
    }
  };
  const compare = async (newer: Attachment) => {
    const older = newer.replaces_id ? byId.get(newer.replaces_id) : undefined;
    if (!older) return;
    const [a, b] = await Promise.all([picture(older.id), picture(newer.id)]);
    setSrcs({ [older.id]: a, [newer.id]: b });
    setComparing({ older, newer });
  };

  return (
    <article className={announced ? "space-y-2 rounded-sm border border-dashed border-line p-3 text-fg-2" : "space-y-2 rounded-sm bg-you-bg p-3"}>
      <div className="text-fg-3">
        {request.project} · #{request.task_number} {request.task_title}
      </div>
      <div className="flex items-center gap-2">
        <Badge tone={announced ? "zinc" : "amber"}>{announced ? t("decision.announced") : t(`decision.titles.${decision.kind}`)}</Badge>
      </div>
      <h2 className="font-medium text-fg">{decision.question}</h2>
      {decision.details && <p className="whitespace-pre-wrap text-fg-2">{decision.details}</p>}
      {shown.length > 0 && (
        <div className="grid grid-cols-2 gap-2">
          {shown.map((a) => (
            <figure key={a.id} className="space-y-1">
              {isImage(a) && <Picture id={a.id} w={600} alt={a.filename} className="h-32 w-full rounded-sm object-cover ring-1 ring-line" />}
              <figcaption className="flex items-center justify-between text-fg-3">
                <span className="truncate">
                  {(a.version ?? 1) > 1 ? `v${a.version} · ` : ""}
                  {!isImage(a) && !a.purged_at ? (
                    <button type="button" className="underline" onClick={() => void picture(a.id).then((href) => {
                      const link = document.createElement("a");
                      link.href = href;
                      link.download = a.filename;
                      link.click();
                    }, (err) => setError(String(err)))}>{a.filename}</button>
                  ) : a.filename}
                </span>
                {isImage(a) && a.replaces_id && byId.has(a.replaces_id) && (
                  <button type="button" className="underline" onClick={() => void compare(a)}>
                    {t("ticket.compare")}
                  </button>
                )}
              </figcaption>
            </figure>
          ))}
        </div>
      )}
      {!announced && (
        <div className="space-y-2">
          {decision.kind === "action" ? (
            <Button disabled={busy} onClick={() => void send(null)}>
              {t("decision.done")}
            </Button>
          ) : (
            decision.options.map((o, i) => (
              <Button key={i} className="w-full" variant="secondary" disabled={busy} onClick={() => void send(i)}>
                {o.label}
              </Button>
            ))
          )}
          {decision.kind !== "action" && (
            <>
              <Textarea value={text} onChange={(e) => setText(e.target.value)} placeholder={t("decision.answerPlaceholder")} rows={2} />
              <Button disabled={busy || !text.trim()} onClick={() => void send(null)}>
                {t("decision.sendAnswer")}
              </Button>
            </>
          )}
          {error && <p className="text-you-fg">{error}</p>}
        </div>
      )}
      {comparing && <CompareVersions older={comparing.older} newer={comparing.newer} onClose={() => setComparing(null)} source={(a) => srcs[a.id] ?? ""} />}
    </article>
  );
}

function MiniApp() {
  const { t } = useTranslation();
  const [data, setData] = useState<Overview>();
  const [error, setError] = useState("");
  const load = useCallback(() => {
    call<Overview>("/overview").then(setData, (err: Error) => setError(err.message));
  }, []);
  useEffect(() => {
    load();
    const timer = setInterval(load, 30_000);
    return () => clearInterval(timer);
  }, [load]);

  if (error && !data) return <p className="p-4 text-fg-2">{t("tgApp.notSignedIn")}</p>;
  if (!data) return <p className="p-4 text-fg-3">…</p>;
  const open = data.requests.filter((r) => r.decision.status === "open");
  const later = data.requests.filter((r) => r.decision.status === "announced");
  return (
    <main className="mx-auto max-w-xl space-y-5 px-4 py-4">
      <header className="flex items-center justify-between">
        <h1 className="text-lg font-semibold">PlainBoard</h1>
        <Button size="sm" variant="ghost" onClick={load}>
          {t("tgApp.refresh")}
        </Button>
      </header>
      {data.alerts.length > 0 && (
        <section className="space-y-1">
          {data.alerts.map((a, n) => (
            <p key={n} className={a.blocking ? "text-you-fg" : "text-fg-2"}>
              {a.text}
            </p>
          ))}
        </section>
      )}
      <section className="space-y-1">
        {data.projects.map((p) => (
          <div key={p.id} className="flex justify-between border-b border-line py-1">
            <span>{p.name}</span>
            <span className="text-fg-3">{t("tgApp.counts", { running: p.running, asked: p.asked, later: p.later })}</span>
          </div>
        ))}
      </section>
      <section className="space-y-3">
        <h2 className="caps text-fg-2">{t("tgApp.forYou", { count: open.length })}</h2>
        {open.length === 0 && <p className="text-fg-3">{t("tgApp.nothing")}</p>}
        {open.map((r) => (
          <RequestCard key={r.decision.id} request={r} onDone={load} />
        ))}
      </section>
      {later.length > 0 && (
        <section className="space-y-3">
          <h2 className="caps text-fg-2">{t("tgApp.later", { count: later.length })}</h2>
          {later.map((r) => (
            <RequestCard key={r.decision.id} request={r} onDone={load} />
          ))}
        </section>
      )}
    </main>
  );
}

createRoot(document.getElementById("root")!).render(
  <StrictMode>
    <MiniApp />
  </StrictMode>,
);
