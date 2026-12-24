import { useQueryClient } from "@tanstack/react-query";
import clsx from "clsx";
import { Check, EllipsisVertical, KeyRound, Pencil, Play, Plus, RotateCw, Server, Square, Trash2 } from "lucide-react";
import { useState } from "react";
import { createPortal } from "react-dom";
import { useTranslation } from "react-i18next";
import { api } from "../../api/client";
import { putSettings, qk, useBuildServers, useDirectory, useMe, useProjects, useSettings } from "../../api/queries";
import type { BuildServer, BuildServerCreated, BuildServerLimits, BuildServerShare } from "../../api/types";
import { SaveRow } from "../../components/SettingsLayout";
import { Button, ErrorText, Field, FieldRow, IconButton, Input, MenuButton, Modal, Segmented, Spinner } from "../../components/ui";
import { Code, Step } from "../settings/RunnersEditor";
import { gb, stateText } from "./state";

interface Draft {
  name: string;
  limits: BuildServerLimits;
  share: BuildServerShare;
  user_ids: number[];
  project_ids: number[];
}

const NEW: Draft = { name: "", limits: { cpus: null, memory_mb: null, disk_max_gb: 200, disk_free_gb: 20 }, share: "all", user_ids: [], project_ids: [] };
const SHARES: BuildServerShare[] = ["private", "people", "projects", "all"];
const complete = (d: Draft) => !!d.name.trim() && (d.share === "people" ? d.user_ids.length > 0 : d.share !== "projects" || d.project_ids.length > 0);

/** Whose server a form is about; null: the installation's. */
type Owner = Pick<BuildServer, "owner_id" | "owner_name" | "mine"> | null;
const ownerOf = (s: BuildServer): Owner => (s.owner_id === null ? null : s);

/** Servers that only build: the list with their state, and the guide that adds one like an external runner
 *  (it connects out with its key, which is shown once). An admin sees everyone's and adds the installation's,
 *  anyone else sees and adds their own. */
export function BuildServersEditor() {
  const { t } = useTranslation();
  const qc = useQueryClient();
  const me = useMe();
  const admin = !!me?.is_admin;
  const fresh: Draft = { ...NEW, share: admin ? "all" : "private" };
  const [created, setCreated] = useState<BuildServerCreated | null>(null);
  const servers = useBuildServers((list) => !!created && list.find((s) => s.id === created.server.id)?.state !== "connected");
  const [draft, setDraft] = useState<Draft>(fresh);
  const [editing, setEditing] = useState<{ id: number; owner: Owner; draft: Draft } | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<unknown>(null);

  const change = async (action: () => Promise<unknown>) => {
    setError(null);
    setBusy(true);
    try {
      await action();
      await qc.invalidateQueries({ queryKey: qk.buildServers });
      void qc.invalidateQueries({ queryKey: ["buildSettings"] });
    } catch (err) {
      setError(err);
    } finally {
      setBusy(false);
    }
  };
  const add = () =>
    change(async () => {
      setCreated(await api.post<BuildServerCreated>("/build-servers", { ...draft, name: draft.name.trim() }));
      setDraft(fresh);
    });
  const saveEdit = () =>
    editing &&
    change(async () => {
      await api.patch(`/build-servers/${editing.id}`, { ...editing.draft, name: editing.draft.name.trim() });
      setEditing(null);
    });
  const newKey = (s: BuildServer) =>
    confirm(t("buildServers.keyConfirm", { name: s.name })) && change(async () => setCreated(await api.post<BuildServerCreated>(`/build-servers/${s.id}/token`)));
  const remove = (s: BuildServer) =>
    confirm(t("buildServers.removeConfirm", { name: s.name })) &&
    change(async () => {
      await api.del(`/build-servers/${s.id}`);
      if (created?.server.id === s.id) setCreated(null);
    });

  const list = servers.data ?? [];
  const live = created ? list.find((s) => s.id === created.server.id) : undefined;
  const ready = !!live?.connected && live.state !== "testing" && live.state !== "paused";

  return (
    <div className="space-y-6">
      <p className="text-fg-2">{t("buildServers.intro")}</p>

      {list.length > 0 && (
        <ul className="divide-y divide-line rounded-sm ring-1 ring-line">
          {list.map((s) => (
            <ServerRow
              key={s.id}
              server={s}
              showOwner={admin}
              onEdit={() => {
                setError(null);
                setEditing({ id: s.id, owner: ownerOf(s), draft: { name: s.name, limits: s.limits, share: s.share, user_ids: s.user_ids, project_ids: s.project_ids } });
              }}
              onEnable={(enabled) => void change(() => api.patch(`/build-servers/${s.id}`, { enabled }))}
              onNewKey={() => newKey(s)}
              onRemove={() => remove(s)}
            />
          ))}
        </ul>
      )}

      <section className="space-y-4">
        <h3 className="caps border-b-2 border-fg pb-1">{t(created ? "buildServers.setUpTitle" : "buildServers.addTitle")}</h3>
        {created ? (
          <>
            <p className="text-fg-2">{t("buildServers.added", { name: created.server.name })}</p>
            <ol className="space-y-4">
              <Step n={1} title={t("runners.stepFile")} done={ready}>
                <Code text={created.compose} />
                <p className="text-you-fg">{t("runners.onceNote")}</p>
              </Step>
              <Step n={2} title={t("runners.stepUp")} done={ready}>
                <Code text="docker compose up -d" />
              </Step>
              <Step n={3} title={t("buildServers.stepWait")} done={ready}>
                {ready ? (
                  <p className="flex items-center gap-1.5 text-ok">
                    <Check className="size-4" />
                    {t("buildServers.nowReady", { name: created.server.name })}
                  </p>
                ) : live?.state === "paused" ? (
                  <p className="text-you-fg [overflow-wrap:anywhere]">{live.state_detail || t("buildServers.state.paused")}</p>
                ) : (
                  <div className="space-y-1">
                    <p className="flex items-center gap-2 text-fg-2" role="status">
                      <Spinner />
                      {t(live?.connected ? "buildServers.testing" : "runners.waiting")}
                    </p>
                    {!live?.connected && (
                      <p className="text-fg-3">
                        {t("runners.offlineHint")} <code>docker compose logs</code>
                      </p>
                    )}
                  </div>
                )}
              </Step>
              <Step n={4} title={t("buildServers.stepSwitch")} dim={!ready}>
                {ready && (
                  <p className="text-fg-2">
                    {t("buildServers.stepSwitchHint")}
                    {created.server.owner_id !== null && (live ?? created.server).share !== "private" && ` ${t("buildServers.stepSwitchOthers")}`}
                  </p>
                )}
              </Step>
            </ol>
            <Button size="md" onClick={() => setCreated(null)}>
              {t(ready ? "runners.addAnother" : "buildServers.closeGuide")}
            </Button>
          </>
        ) : (
          <>
            <p className="rounded-sm bg-sunk px-3 py-2 font-medium" data-part="build-server-warning">
              {t("buildServers.fullControl")}
            </p>
            <ServerFields draft={draft} owner={admin || !me ? null : { owner_id: me.id, owner_name: "", mine: true }} onChange={setDraft} />
            <Button size="md" variant="primary" onClick={add} loading={busy && !editing} disabled={!complete(draft)}>
              <Plus className="size-4" />
              {t("buildServers.add")}
            </Button>
          </>
        )}
        {!editing && <ErrorText error={error} />}
      </section>

      {admin && <RunnerSlots />}

      {createPortal(
        <Modal
          open={!!editing}
          onClose={() => setEditing(null)}
          width="max-w-lg"
          title={t("buildServers.editTitle")}
          footer={
            <>
              <Button variant="ghost" onClick={() => setEditing(null)}>
                {t("common.cancel")}
              </Button>
              <Button variant="primary" loading={busy} disabled={!editing || !complete(editing.draft)} onClick={saveEdit}>
                {t("common.save")}
              </Button>
            </>
          }
        >
          {editing && <ServerFields draft={editing.draft} owner={editing.owner} onChange={(d) => setEditing({ ...editing, draft: d })} />}
          <ErrorText error={error} />
        </Modal>,
        document.body,
      )}
    </div>
  );
}

function ServerRow({ server: s, showOwner, onEdit, onEnable, onNewKey, onRemove }: { server: BuildServer; showOwner: boolean; onEdit: () => void; onEnable: (on: boolean) => void; onNewKey: () => void; onRemove: () => void }) {
  const { t } = useTranslation();
  const people = useDirectory().data ?? [];
  const projects = useProjects().data ?? [];
  const names =
    s.share === "people"
      ? people.filter((p) => s.user_ids.includes(p.id)).map((p) => p.name || p.username)
      : projects.filter((p) => s.project_ids.includes(p.id)).map((p) => p.name);
  const shareText =
    s.share === "all"
      ? t(s.owner_id === null ? "buildServers.forAll" : "buildServers.forAllChosen")
      : s.share === "private"
        ? t(s.mine ? "buildServers.forMine" : "buildServers.forOwner", { name: s.owner_name })
        : t(`buildServers.${s.owner_id === null ? "for" : "alsoFor"}.${s.share}`, { names: names.join(", ") || "–" });
  const { limits } = s;
  const figures = [
    s.cpus > 0 && (limits.cpus ? t("buildServers.cpusOf", { used: limits.cpus, count: s.cpus }) : t("buildServers.cpus", { count: s.cpus })),
    s.memory_mb > 0 && (limits.memory_mb ? t("buildServers.memoryOf", { used: gb(limits.memory_mb), total: gb(s.memory_mb) }) : t("buildServers.memory", { total: gb(s.memory_mb) })),
    s.disk_total_gb > 0 &&
      (limits.disk_max_gb
        ? t("buildServers.diskOf", { used: Math.round(s.disk_used_gb), max: limits.disk_max_gb })
        : t("buildServers.diskFree", { used: Math.round(s.disk_used_gb), free: Math.round(s.disk_free_gb) })),
  ].filter(Boolean);
  return (
    <li className="flex items-start gap-2 px-3 py-2" data-part="build-server">
      <Server className={clsx("mt-0.5 size-4 shrink-0", s.state === "connected" ? "text-ok" : "text-fg-3")} />
      <div className="min-w-0 flex-1">
        <div className="truncate font-medium">{s.name}</div>
        <div className={clsx(s.state === "connected" ? "text-ok" : s.state === "paused" ? "text-you-fg" : "text-fg-2")}>
          {stateText(t, s)}
          {!s.enabled && s.state !== "draining" && ` · ${t("buildServers.state.drained")}`}
        </div>
        {s.state_detail && <div className="text-fg-2 [overflow-wrap:anywhere]">{s.state_detail}</div>}
        {figures.length > 0 && <div className="text-fg-3">{figures.join(" · ")}</div>}
        {(s.running > 0 || s.waiting > 0) && (
          <div className="text-fg-2">{[t("buildServers.running", { count: s.running }), s.waiting > 0 && t("buildServers.waiting", { count: s.waiting })].filter(Boolean).join(" · ")}</div>
        )}
        {showOwner && <div className="text-fg-3 [overflow-wrap:anywhere]">{s.owner_id === null ? t("buildServers.installation") : t("accounts.ownedBy", { name: s.owner_name })}</div>}
        <div className="text-fg-3 [overflow-wrap:anywhere]">{shareText}</div>
      </div>
      <IconButton label={t("common.edit")} onClick={onEdit}>
        <Pencil className="size-4" />
      </IconButton>
      <MenuButton
        label={t("buildServers.more")}
        icon={<EllipsisVertical className="size-4" />}
        items={[
          ...(s.state === "paused" ? [{ key: "retry", label: t("buildServers.retry"), icon: <RotateCw className="size-4" />, run: () => onEnable(true) }] : []),
          s.enabled
            ? { key: "drain", label: t("buildServers.drain"), icon: <Square className="size-4" />, run: () => onEnable(false) }
            : { key: "enable", label: t("buildServers.enable"), icon: <Play className="size-4" />, run: () => onEnable(true) },
          { key: "key", label: t("runners.newKey"), icon: <KeyRound className="size-4" />, run: onNewKey },
          { key: "remove", label: t("common.remove"), icon: <Trash2 className="size-4" />, run: onRemove, divided: true },
        ]}
      />
    </li>
  );
}

/** An empty number field means "no limit of its own". */
const number = (value: string) => (value === "" ? null : Math.max(0, Number(value) || 0));

function ServerFields({ draft, owner, onChange }: { draft: Draft; owner: Owner; onChange: (draft: Draft) => void }) {
  const { t } = useTranslation();
  const people = (useDirectory().data ?? []).filter((p) => p.id !== owner?.owner_id);
  // One's own server goes to projects one works in.
  const projects = (useProjects().data ?? []).filter((p) => !owner?.mine || p.role === "member" || p.role === "owner");
  const shares = owner ? SHARES : SHARES.filter((share) => share !== "private");
  const shareLabel = (share: BuildServerShare) => (share === "private" && !owner?.mine ? t("buildServers.shareOwner", { name: owner?.owner_name }) : t(`buildServers.share.${share}`));
  const shareHint = !owner
    ? t(`buildServers.shareHint.${draft.share}`)
    : t(`buildServers.ownShareHint.${draft.share === "private" && !owner.mine ? "privateOther" : draft.share}`, { name: owner.owner_name });
  const set = (patch: Partial<Draft>) => onChange({ ...draft, ...patch });
  const limit = (patch: Partial<BuildServerLimits>) => set({ limits: { ...draft.limits, ...patch } });
  const options = draft.share === "people" ? people.map((p) => ({ id: p.id, name: p.name || p.username })) : projects.map((p) => ({ id: p.id, name: p.name }));
  const key = draft.share === "people" ? "user_ids" : "project_ids";
  const toggle = (id: number) => set({ [key]: draft[key].includes(id) ? draft[key].filter((x) => x !== id) : [...draft[key], id] });
  return (
    <div className="space-y-4">
      <FieldRow>
        <Field label={t("runners.nameLabel")}>
          <Input value={draft.name} maxLength={100} placeholder={t("runners.namePlaceholder")} onChange={(e) => set({ name: e.target.value })} />
        </Field>
        <Field label={t("buildServers.diskMax")} hint={t("buildServers.diskMaxHint")}>
          <Input type="number" min={10} value={draft.limits.disk_max_gb ?? ""} onChange={(e) => limit({ disk_max_gb: number(e.target.value) || null })} />
        </Field>
      </FieldRow>
      <Field group label={t("accounts.share.label")} hint={shareHint}>
        <div className="space-y-1.5">
          <Segmented
            aria-label={t("accounts.share.label")}
            value={draft.share}
            onChange={(share) => set({ share })}
            options={shares.map((share) => ({ value: share, label: shareLabel(share) }))}
            className="max-w-full flex-wrap"
          />
          {draft.share === "people" && !people.length && <p className="text-fg-3">{t("accounts.share.nobody")}</p>}
          {(draft.share === "people" || draft.share === "projects") && options.length > 0 && (
            <ul className="flex flex-wrap gap-x-3 gap-y-0.5">
              {options.map((o) => (
                <li key={o.id}>
                  <label className="flex cursor-pointer items-center gap-1.5 py-0.5 touch:py-2">
                    <input type="checkbox" checked={draft[key].includes(o.id)} onChange={() => toggle(o.id)} />
                    <span className="truncate">{o.name}</span>
                  </label>
                </li>
              ))}
            </ul>
          )}
        </div>
      </Field>
      <details>
        <summary className="cursor-pointer text-fg-2 touch:py-2">{t("buildServers.advanced")}</summary>
        <div className="mt-3 space-y-4">
          <FieldRow>
            <Field label={t("buildServers.cpuLimit")} hint={t("buildServers.wholeMachine")}>
              <Input type="number" min={1} step={1} value={draft.limits.cpus ?? ""} onChange={(e) => limit({ cpus: number(e.target.value) || null })} />
            </Field>
            <Field label={t("buildServers.memoryLimit")} hint={t("buildServers.wholeMachine")}>
              <Input
                type="number"
                min={1}
                step={1}
                value={draft.limits.memory_mb ? gb(draft.limits.memory_mb) : ""}
                onChange={(e) => limit({ memory_mb: Math.round((number(e.target.value) ?? 0) * 1024) || null })}
              />
            </Field>
          </FieldRow>
          <Field label={t("buildServers.diskKeep")} hint={t("buildServers.diskKeepHint")}>
            <Input type="number" min={0} className="sm:w-40" value={draft.limits.disk_free_gb} onChange={(e) => limit({ disk_free_gb: number(e.target.value) ?? 0 })} />
          </Field>
        </div>
      </details>
    </div>
  );
}

/** How many builds a project's own runner takes at once while no build server can. */
function RunnerSlots() {
  const { t } = useTranslation();
  const qc = useQueryClient();
  const stored = Number(useSettings().data?.values.builds_on_runner ?? 2);
  const [value, setValue] = useState<number | null>(null);
  return (
    <section className="space-y-4">
      <h3 className="caps border-b-2 border-fg pb-1">{t("buildServers.noServerTitle")}</h3>
      <Field label={t("buildServers.slots")} hint={t("buildServers.slotsHint")}>
        <Input type="number" min={1} max={20} className="w-28" value={value ?? stored} onChange={(e) => setValue(Math.max(1, Math.min(20, Math.round(Number(e.target.value) || 1))))} />
      </Field>
      <SaveRow
        dirty={value !== null && value !== stored}
        onSave={async () => {
          await putSettings(qc, { builds_on_runner: value });
          setValue(null);
        }}
      />
    </section>
  );
}
