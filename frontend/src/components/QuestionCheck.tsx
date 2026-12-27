import type { TFunction } from "i18next";
import { KeyRound, ShieldAlert } from "lucide-react";
import { useState } from "react";
import { useTranslation } from "react-i18next";
import type { ProviderInfo } from "../api/types";
import { Button, ErrorText, Field, Input, Segmented, Select, Toggle } from "./ui";

export type CheckMode = "" | "model" | "jev";

export interface CheckValues {
  mode: CheckMode;
  model: string;
  /** As typed. */
  threshold: string;
  failOpen: boolean;
}

export const thresholdOf = (typed: string) => (typed.trim() === "" ? NaN : Number(typed));
export const validThreshold = (typed: string) => thresholdOf(typed) > 0 && thresholdOf(typed) <= 1;

/** Why the check refused a question; a category this version does not know shows as it is. */
export const categoryLabel = (t: TFunction, category: string) => t(`docs.usage.categories.${category}`, { defaultValue: category });

/** How questions from outside are checked before a model answers them: a doc site's assistant (#226) and support agents (#319). */
export function CheckControls({
  value,
  onChange,
  provider,
  warning,
  keySet,
  failOpenHint,
  imagesHint,
}: {
  value: CheckValues;
  onChange: (change: Partial<CheckValues>) => void;
  provider?: ProviderInfo;
  /** What Jev AI gets to see. */
  warning: string;
  keySet: boolean;
  failOpenHint: string;
  /** With Jev AI an own model checks the images: what it says under its choice. None: there are no images. */
  imagesHint?: string;
}) {
  const { t } = useTranslation();
  const { mode, model, threshold, failOpen } = value;
  const models = provider?.models ?? [];
  const small = models.filter((m) => m.tier === "small");
  const fallback = small.find((m) => m.id.includes("haiku")) ?? small[0] ?? models[models.length - 1];
  const modelLabel = t(mode === "jev" ? "docs.assistant.checkImagesLabel" : "docs.assistant.checkModelLabel");
  return (
    <div data-part="assistant-check" className="space-y-3">
      <Segmented
        aria-label={t("docs.assistant.check")}
        value={mode}
        onChange={(m) => onChange({ mode: m })}
        options={[
          { value: "", label: t("docs.assistant.checkOff") },
          { value: "model", label: t("docs.assistant.checkModel") },
          { value: "jev", label: t("docs.assistant.checkJev") },
        ]}
      />
      {mode === "jev" && (
        <div role="note" data-part="assistant-check-warning" className="flex gap-2.5 rounded-sm bg-you-bg p-3 text-fg ring-1 ring-you ring-inset">
          <ShieldAlert className="mt-0.5 size-4 shrink-0 text-you-fg" aria-hidden />
          <div className="space-y-1">
            <p className="font-semibold">{t("docs.assistant.jevWarningTitle")}</p>
            <p>{warning}</p>
            {!keySet && <p className="text-you-fg">{t("docs.assistant.jevNoKey")}</p>}
          </div>
        </div>
      )}
      {(mode === "model" || (mode === "jev" && imagesHint)) && (
        <label className="block space-y-1">
          <span className="block text-fg-2">{modelLabel}</span>
          <Select aria-label={modelLabel} value={model} onChange={(e) => onChange({ model: e.target.value })}>
            <option value="">{t("projects.askModelSmall", { model: fallback?.label ?? "Claude Haiku" })}</option>
            {models.map((m) => (
              <option key={m.id} value={m.id}>
                {m.label}
              </option>
            ))}
            {model && !models.some((m) => m.id === model) && <option value={model}>{model}</option>}
          </Select>
          <span className="block text-fg-3">{mode === "jev" ? imagesHint : t("docs.assistant.checkModelHint")}</span>
        </label>
      )}
      {mode && (
        <div className="grid gap-3 sm:grid-cols-2">
          <label className="space-y-1">
            <span className="block text-fg-2">{t("docs.assistant.checkThreshold")}</span>
            <Input type="number" inputMode="decimal" min={0.05} max={1} step={0.05} value={threshold} onChange={(e) => onChange({ threshold: e.target.value })} />
            <span className="block text-fg-3">{t("docs.assistant.checkThresholdHint")}</span>
          </label>
          <div className="space-y-1">
            <Toggle checked={failOpen} onChange={(v) => onChange({ failOpen: v })} label={t("docs.assistant.checkFailOpen")} />
            <p className="text-fg-3">{failOpenHint}</p>
          </div>
        </div>
      )}
    </div>
  );
}

/** A key that is written once and never shown again. `onStore("")` removes it. */
export function WriteOnlyKey({ label, hint, set, canChange = true, onStore }: { label: string; hint: string; set: boolean; canChange?: boolean; onStore: (key: string) => Promise<unknown> }) {
  const { t } = useTranslation();
  const [value, setValue] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const store = async (key: string) => {
    setBusy(true);
    setError(null);
    try {
      await onStore(key);
      setValue("");
    } catch (e) {
      setError(e);
    } finally {
      setBusy(false);
    }
  };
  return (
    <div className="space-y-2 border-t border-line pt-4">
      <Field label={label} hint={hint} group>
        <p className="flex items-center gap-2">
          <KeyRound className="size-4 text-fg-3" />
          {set ? <span className="text-ok">{t("docs.settings.keySet")}</span> : <span className="text-fg-3">{t("docs.settings.keyNotSet")}</span>}
        </p>
        {canChange && (
          <div className="flex flex-wrap gap-2">
            <Input
              type="password"
              autoComplete="off"
              aria-label={label}
              value={value}
              onChange={(e) => setValue(e.target.value)}
              placeholder={t(set ? "docs.settings.keyReplace" : "docs.settings.keyEnter")}
              className="min-w-48 flex-1"
            />
            <Button variant="primary" disabled={!value.trim()} loading={busy} onClick={() => store(value.trim())}>
              {t("common.save")}
            </Button>
            {set && (
              <Button variant="danger" onClick={() => store("")} disabled={busy}>
                {t("common.remove")}
              </Button>
            )}
          </div>
        )}
      </Field>
      <ErrorText error={error} />
    </div>
  );
}
