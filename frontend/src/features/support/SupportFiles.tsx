import { FileText, FileX, Image, Plus, X } from "lucide-react";
import { useMemo, useState } from "react";
import { useTranslation } from "react-i18next";
import type { SupportAgent, SupportRequestFile } from "../../api/types";
import { SaveRow, SavedAtOnce } from "../../components/SettingsLayout";
import { Button, ErrorText, Field, IconButton, Input, Toggle } from "../../components/ui";
import { formatBytes } from "../../lib/format";
import type { Save } from "./SupportView";

const USUAL = [".txt", ".log", ".md", ".json", ".yml", ".yaml", ".toml", ".ini", ".cfg", ".conf", ".properties", ".xml", ".csv"];

/** Which files people may send with a question (#318). The server checks the endings and says why it refuses one. */
export function FilesForm({ agent, onSave }: { agent: SupportAgent; onSave: Save }) {
  const { t } = useTranslation();
  return (
    <>
      <div className="space-y-1 text-fg-2">
        <p>{t("support.files.strangers")}</p>
        <p>{t("support.files.usage")}</p>
      </div>
      <FileTypes types={agent.file_types} onSave={(file_types) => onSave({ file_types })} />
      <div className="space-y-1">
        <Toggle checked={agent.images} onChange={(images) => onSave({ images })} label={t("support.files.images")} />
        <p className="pl-11 text-fg-3">{t("support.files.imagesHint")}</p>
      </div>
      <SavedAtOnce />
      {(agent.file_types.length > 0 || agent.images) && <FileLimits agent={agent} onSave={onSave} />}
    </>
  );
}

function FileTypes({ types, onSave }: { types: string[]; onSave: (types: string[]) => Promise<void> }) {
  const { t } = useTranslation();
  const [draft, setDraft] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const missing = USUAL.filter((type) => !types.includes(type));
  const given = draft.split(/[\s,;]+/).filter(Boolean);
  const save = async (next: string[]) => {
    setBusy(true);
    setError(null);
    try {
      await onSave(next);
      return true;
    } catch (err) {
      setError(err);
      return false;
    } finally {
      setBusy(false);
    }
  };
  const add = async () => {
    if (given.length && !busy && (await save([...types, ...given]))) setDraft("");
  };
  return (
    <div className="space-y-2">
      <Field group label={t("support.files.types")} hint={t("support.files.typesHint")}>
        {types.length ? (
          <ul className="flex flex-wrap gap-1.5 py-1">
            {types.map((type) => (
              <li key={type} data-part="support-file-type" className="inline-flex items-center rounded-sm pl-2 ring-1 ring-line-2 ring-inset">
                <span className="font-mono">{type}</span>
                <IconButton label={t("support.files.removeType", { type })} disabled={busy} onClick={() => save(types.filter((x) => x !== type))}>
                  <X className="size-3.5" />
                </IconButton>
              </li>
            ))}
          </ul>
        ) : (
          <p className="py-1 text-fg-3">{t("support.files.typesNone")}</p>
        )}
        <form
          className="flex items-center gap-2"
          onSubmit={(e) => {
            e.preventDefault();
            void add();
          }}
        >
          <Input
            value={draft}
            aria-label={t("support.files.types")}
            aria-invalid={!!error}
            placeholder={t("support.files.typePlaceholder")}
            autoCapitalize="none"
            autoCorrect="off"
            spellCheck={false}
            onChange={(e) => {
              setDraft(e.target.value);
              setError(null);
            }}
            className="font-mono"
          />
          <Button type="submit" icon={<Plus className="size-3.5" />} disabled={!given.length || busy} className="shrink-0">
            {t("support.files.addType")}
          </Button>
        </form>
        <ErrorText error={error} />
      </Field>
      {missing.length > 0 && (
        <Button size="sm" disabled={busy} onClick={() => save([...types, ...missing])}>
          {t("support.files.addUsual")}
        </Button>
      )}
    </div>
  );
}

function FileLimits({ agent, onSave }: { agent: SupportAgent; onSave: Save }) {
  const { t } = useTranslation();
  const initial = useMemo(
    () => ({ max_file_mb: agent.max_file_mb, max_files: agent.max_files, files_storage_mb: agent.files_storage_mb }),
    [agent.max_file_mb, agent.max_files, agent.files_storage_mb],
  );
  const [form, setForm] = useState(initial);
  const set = (p: Partial<typeof form>) => setForm((f) => ({ ...f, ...p }));
  const within = (n: number, min: number, max: number) => Number.isInteger(n) && n >= min && n <= max;
  const valid = within(form.max_file_mb, 1, 20) && within(form.max_files, 1, 10) && within(form.files_storage_mb, 10, 2000);
  const dirty = JSON.stringify(form) !== JSON.stringify(initial);
  return (
    <>
      <h3 className="caps rule-b pt-2 pb-1.5">{t("support.files.limits")}</h3>
      <div className="grid gap-4 sm:grid-cols-3">
        <Field label={t("support.files.maxFile")} hint={t("support.files.maxFileHint")}>
          <Input type="number" min={1} max={20} value={form.max_file_mb} onChange={(e) => set({ max_file_mb: Number(e.target.value) })} />
        </Field>
        <Field label={t("support.files.maxFiles")} hint={t("support.files.maxFilesHint")}>
          <Input type="number" min={1} max={10} value={form.max_files} onChange={(e) => set({ max_files: Number(e.target.value) })} />
        </Field>
        <Field label={t("support.files.storage")} hint={t("support.files.storageHint")}>
          <Input type="number" min={10} max={2000} value={form.files_storage_mb} onChange={(e) => set({ files_storage_mb: Number(e.target.value) })} />
        </Field>
      </div>
      <SaveRow dirty={dirty && valid} onSave={() => onSave(form)} />
    </>
  );
}

const REASONS = ["type_not_allowed", "images_off", "too_large", "too_many", "empty", "not_text", "not_an_image", "image_too_large", "storage_full"] as const;

/** The files that came with a question: what they are, as plain text. Their names come from strangers and nobody opens them here. */
export function RequestFiles({ files }: { files: SupportRequestFile[] }) {
  const { t } = useTranslation();
  if (!files.length) return null;
  return (
    <span role="list" aria-label={t("support.files.came")} className="block py-0.5">
      {files.map((file, i) => {
        const Icon = file.refused ? FileX : file.kind === "image" ? Image : FileText;
        const reason = REASONS.find((r) => r === file.refused) ?? "other";
        return (
          <span role="listitem" key={i} data-part="support-request-file" className="flex items-start gap-1.5 text-fg-2">
            <Icon className="mt-[0.2em] size-3.5 shrink-0 text-fg-3" aria-hidden />
            <span className="min-w-0">
              <bdi className="wrap-anywhere">{file.name}</bdi>
              <span className="text-fg-3">
                {" · "}
                {formatBytes(file.size)}
                {" · "}
                {file.refused ? t("support.files.refused", { reason: t(`support.files.reason.${reason}`) }) : t(file.kind === "image" ? "support.files.kindImage" : "support.files.kindText")}
              </span>
            </span>
          </span>
        );
      })}
    </span>
  );
}
