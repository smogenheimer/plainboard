import { useInfiniteQuery, useQuery, useQueryClient } from "@tanstack/react-query";
import { ArrowUp, FileText } from "lucide-react";
import { useEffect, useRef, useState, type KeyboardEvent } from "react";
import { useTranslation } from "react-i18next";
import { api } from "../../api/client";
import type { Attachment, Conversation, Message } from "../../api/types";
import { AttachmentLink } from "../../components/AttachmentLink";
import { Markdown } from "../../components/Markdown";
import { VideoThumb } from "../../components/VideoThumb";
import { Button, ErrorText, Field, Input, Spinner, Textarea } from "../../components/ui";
import { isMediaFile, isVideoFile, thumbSrc } from "../../lib/media";
import { MessageFiles } from "../chat/MessageItem";

type Supervisor = { agent_id: number; project_id: number; provider: string; model: string; effort: string | null; account_id: number | null; instructions: string };
type Proposal = { id: number; kind: string; project_id: number | null; run_id: number | null; summary: string; status: "open" | "working" | "done" | "declined" | "failed"; result: string; attachment_ids: number[]; attachments: Attachment[] };
type Sent = { run_id: number | null; plain: string };
const PROPOSAL_PAGE = 50;

/** One proposal of the supervisor: nothing happens until a button is pressed (#28). */
function ProposalCard({ proposal, onDone }: { proposal: Proposal; onDone: (sent?: Sent | null) => void }) {
  const { t } = useTranslation();
  const [changing, setChanging] = useState(false);
  const [text, setText] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const [head, ...rest] = proposal.summary.split("\n");

  const decide = async (action: "yes" | "no" | "change") => {
    setBusy(true);
    setError(null);
    try {
      const out = await api.post<{ proposal: Proposal; sent: Sent | null }>(`/supervisor/proposals/${proposal.id}`, {
        action,
        text,
        attachment_ids: proposal.attachment_ids,
      });
      onDone(out.sent);
    } catch (err) {
      setError(err);
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="rounded-md bg-sunk p-3 ring-1 ring-line-2">
      <div className="font-medium text-fg">{head}</div>
      {rest.length > 0 && <div className="mt-1 whitespace-pre-wrap text-fg-2">{rest.join("\n")}</div>}
      {proposal.attachments.length > 0 && (
        <div className="mt-2 flex flex-wrap gap-2">
          {proposal.attachments.map((a) =>
            isMediaFile(a) ? (
              <a key={a.id} href={`/api/attachments/${a.id}`} target="_blank" rel="noreferrer" title={a.filename} className="block size-20 overflow-hidden rounded-sm ring-1 ring-line">
                {isVideoFile(a) ? <VideoThumb src={`/api/attachments/${a.id}`} /> : <img src={thumbSrc(a.id, 200)} alt={a.filename} loading="lazy" decoding="async" className="size-full object-cover" />}
              </a>
            ) : (
              <AttachmentLink
                key={a.id}
                file={a}
                title={a.filename}
                className="flex size-20 flex-col items-center justify-center gap-1 overflow-hidden rounded-sm bg-sunk px-1 text-fg-3 ring-1 ring-line"
              >
                <FileText className="size-4 shrink-0" />
                <span className="w-full truncate text-center">{a.filename}</span>
              </AttachmentLink>
            ),
          )}
        </div>
      )}
      {changing ? (
        <div className="mt-2 flex gap-2">
          <Input autoFocus value={text} onChange={(e) => setText(e.target.value)} placeholder={t("supervisor.changePlaceholder")} onKeyDown={(e) => e.key === "Enter" && text.trim() && decide("change")} />
          <Button disabled={busy || !text.trim()} onClick={() => decide("change")}>
            {t("supervisor.sendChange")}
          </Button>
          <Button variant="ghost" disabled={busy} onClick={() => setChanging(false)}>
            {t("common.cancel")}
          </Button>
        </div>
      ) : (
        <div className="mt-2 flex flex-wrap gap-2">
          <Button disabled={busy} onClick={() => decide("yes")}>
            {t(`supervisor.yes.${proposal.kind}`, { defaultValue: t("supervisor.yes.default") })}
          </Button>
          <Button variant="ghost" disabled={busy} onClick={() => setChanging(true)}>
            {t("supervisor.change")}
          </Button>
          <Button variant="ghost" disabled={busy} onClick={() => decide("no")}>
            {t("supervisor.no")}
          </Button>
        </div>
      )}
      <ErrorText error={error} />
    </div>
  );
}

/** The supervisor (#27-#29): the same conversation as in Telegram, its proposals with buttons, and its model. */
export function SupervisorChat() {
  const { t } = useTranslation();
  const qc = useQueryClient();
  const me = useQuery({ queryKey: ["supervisor"], queryFn: () => api.get<Supervisor>("/supervisor") });
  const agentId = me.data?.agent_id;
  const [waiting, setWaiting] = useState<number | null>(null); // the id of the last message when ours was sent
  const conversation = useQuery({
    queryKey: ["supervisor", "conversation"],
    enabled: agentId !== undefined,
    queryFn: () => api.get<Conversation & { messages: Message[] }>(`/agents/${agentId}/conversation?limit=80`),
    refetchInterval: waiting !== null ? 1500 : 8000,
  });
  // What waits for a press, however many were decided since; and the last few decided ones, apart.
  const pending = useInfiniteQuery({
    queryKey: ["supervisor", "proposals", "open"],
    initialPageParam: 0,
    queryFn: ({ pageParam }) => api.get<Proposal[]>(`/supervisor/proposals?open=true&limit=${PROPOSAL_PAGE}${pageParam ? `&before_id=${pageParam}` : ""}`),
    getNextPageParam: (page) => page.length === PROPOSAL_PAGE ? page[page.length - 1]?.id : undefined,
    refetchInterval: waiting !== null ? 1500 : 8000,
  });
  const recent = useQuery({
    queryKey: ["supervisor", "proposals", "recent"],
    queryFn: () => api.get<Proposal[]>("/supervisor/proposals?decided=true&limit=3"),
    refetchInterval: waiting !== null ? 1500 : 8000,
  });
  const [text, setText] = useState("");
  const [error, setError] = useState<unknown>(null);
  const [model, setModel] = useState<string | null>(null);
  const bottom = useRef<HTMLDivElement>(null);

  // "files": what the supervisor showed with an answer (show_files, #51), e.g. the pictures a decision is about.
  const messages = (conversation.data?.messages ?? []).filter((m) => (m.kind === "text" && m.content.trim()) || m.kind === "error" || m.kind === "summary" || m.kind === "files");
  const last = messages[messages.length - 1];
  const newestOpenId = pending.data?.pages[0]?.[0]?.id;
  const open = pending.data?.pages.flat().reverse() ?? [];
  const decided = [...(recent.data ?? [])].reverse();

  useEffect(() => {
    // The answer is there once the newest message is the supervisor's and newer than what we sent after.
    if (waiting !== null && last && last.id > waiting && last.role === "assistant" && last.kind !== "files") setWaiting(null);
  }, [waiting, last]);
  useEffect(() => {
    bottom.current?.scrollIntoView({ block: "end" });
  }, [messages.length, newestOpenId]);

  const refresh = () => qc.invalidateQueries({ queryKey: ["supervisor"] });
  const sent = async (out?: Sent | null) => {
    if (out?.run_id) setWaiting(last?.id ?? 0);
    await refresh();
  };
  const send = async () => {
    const value = text.trim();
    if (!value) return;
    setError(null);
    setText("");
    try {
      await sent(await api.post<Sent>("/supervisor/messages", { text: value }));
    } catch (err) {
      setError(err);
      setText(value);
    }
  };
  const onKey = (e: KeyboardEvent<HTMLTextAreaElement>) => {
    if (e.key === "Enter" && !e.shiftKey) {
      e.preventDefault();
      void send();
    }
  };

  if (!me.data) return <ErrorText error={me.error} />;
  return (
    <div className="space-y-4">
      <p className="text-fg-3">{t("supervisor.intro")}</p>
      <div className="flex max-h-[26rem] min-h-40 flex-col gap-3 overflow-y-auto rounded-md p-3 ring-1 ring-line-2">
        {messages.length === 0 && <p className="text-fg-3">{t("supervisor.empty")}</p>}
        {messages.map((m) =>
          m.kind === "summary" ? (
            <div key={m.id} className="text-center text-sm text-fg-3">
              {t("supervisor.fresh")}
            </div>
          ) : m.kind === "files" ? (
            <div key={m.id} className="mr-8">
              <MessageFiles files={m.meta.attachments ?? []} />
            </div>
          ) : (
            <div key={m.id} className={m.role === "user" ? "ml-8 self-end rounded-md bg-sunk px-3 py-2 whitespace-pre-wrap" : m.kind === "error" ? "text-you-fg" : "mr-8"}>
              {m.role === "user" ? m.content : <Markdown>{m.content}</Markdown>}
            </div>
          ),
        )}
        {decided.map((p) => (
          <div key={`decided-${p.id}`} className="text-sm text-fg-3">
            {p.summary.split("\n")[0]} · {p.result || t(`supervisor.status.${p.status}`)}
          </div>
        ))}
        {pending.hasNextPage && (
          <Button className="self-start" variant="ghost" size="sm" disabled={pending.isFetching} onClick={() => void pending.fetchNextPage()}>
            {t("supervisor.loadOlderProposals")}
          </Button>
        )}
        <ErrorText error={pending.error} />
        {open.map((p) => (
          <ProposalCard key={p.id} proposal={p} onDone={sent} />
        ))}
        {waiting !== null && <Spinner />}
        <div ref={bottom} />
      </div>
      <div className="flex items-end gap-2">
        <Textarea rows={2} value={text} onChange={(e) => setText(e.target.value)} onKeyDown={onKey} placeholder={t("supervisor.placeholder")} />
        <Button disabled={!text.trim()} onClick={() => void send()} aria-label={t("supervisor.send")}>
          <ArrowUp className="size-4" />
        </Button>
      </div>
      <div className="flex justify-end">
        <Button
          variant="ghost"
          size="sm"
          onClick={async () => {
            await api.post("/supervisor/new");
            setWaiting(null);
            await refresh();
          }}
        >
          {t("supervisor.new")}
        </Button>
      </div>
      <ErrorText error={error} />
      <Field label={t("supervisor.model")} hint={t("supervisor.modelHint")}>
        <div className="flex gap-2">
          <Input value={model ?? me.data.model} onChange={(e) => setModel(e.target.value)} />
          <Button
            disabled={model === null || !model.trim() || model === me.data.model}
            onClick={async () => {
              try {
                await api.put("/supervisor", { model: model!.trim() });
                setModel(null);
                await refresh();
              } catch (err) {
                setError(err);
              }
            }}
          >
            {t("common.save")}
          </Button>
        </div>
      </Field>
    </div>
  );
}
