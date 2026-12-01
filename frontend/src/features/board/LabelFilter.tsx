import clsx from "clsx";
import { Check, ChevronDown, Tag, X } from "lucide-react";
import { useEffect, useId, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import { fieldLook } from "../../components/ui";
import { Label, TAG } from "./TaskCard";

/** The board's label filter (#38): pick labels from those on the board; a ticket shows if it carries any of them. */
export function LabelFilter({
  labels,
  colors,
  selected,
  onChange,
}: {
  labels: string[];
  colors: Record<string, string>;
  selected: string[];
  onChange: (labels: string[]) => void;
}) {
  const { t } = useTranslation();
  const [open, setOpen] = useState(false);
  const ref = useRef<HTMLDivElement>(null);
  const popup = useId();
  useEffect(() => {
    if (!open) return;
    const outside = (e: PointerEvent) =>
      !ref.current?.contains(e.target as Node) && setOpen(false);
    const escape = (e: globalThis.KeyboardEvent) =>
      e.key === "Escape" && setOpen(false);
    document.addEventListener("pointerdown", outside, true);
    document.addEventListener("keydown", escape);
    return () => {
      document.removeEventListener("pointerdown", outside, true);
      document.removeEventListener("keydown", escape);
    };
  }, [open]);
  const toggle = (label: string) =>
    onChange(
      selected.includes(label)
        ? selected.filter((l) => l !== label)
        : [...selected, label],
    );

  return (
    <div ref={ref} className="relative shrink-0">
      {/* Looks like the filter fields beside it (search, epics): a field with a chevron, the count as a tag. */}
      <button
        type="button"
        data-part="field"
        className={clsx(fieldLook, "flex h-8 cursor-pointer items-center gap-2 touch:h-11", open && "ring-2 ring-fg")}
        aria-label={t("board.labelFilter.title")}
        aria-expanded={open}
        aria-controls={open ? popup : undefined}
        onClick={() => setOpen(!open)}
      >
        <Tag className={clsx("size-4 shrink-0 text-fg-3", selected.length > 0 && "max-sm:hidden")} />
        <span className="@max-4xl:hidden">{t("board.labelFilter.title")}</span>
        {selected.length > 0 && (
          <span data-part="tag" className={clsx(TAG, "text-fg-2 tabular-nums ring-line")}>
            {selected.length}
          </span>
        )}
        <ChevronDown className={clsx("size-3.5 shrink-0 text-fg-3 transition-transform @max-4xl:hidden", open && "rotate-180")} />
      </button>
      {open && (
        // A disclosure of checkboxes: Tab moves between them, Space ticks one, Escape closes.
        <div
          id={popup}
          role="group"
          data-part="menu"
          aria-label={t("board.labelFilter.title")}
          className="scroll-thin absolute top-full left-0 z-40 mt-1 max-h-72 w-56 overflow-y-auto rounded-sm bg-bg p-1 text-fg shadow-lg ring-1 ring-line-2"
        >
          {labels.length === 0 && (
            <p className="px-2 py-1.5 text-fg-3">{t("board.labelFilter.none")}</p>
          )}
          {labels.map((label) => (
            <label
              key={label}
              className={clsx(
                "flex w-full cursor-pointer items-center gap-2 rounded-sm px-2 py-1.5 text-left hover:bg-sunk touch:py-3 has-[:focus-visible]:outline-2 has-[:focus-visible]:outline-fg has-[:focus-visible]:-outline-offset-2 has-[:focus-visible]:outline-solid",
                selected.includes(label) && "font-semibold",
              )}
            >
              <input
                type="checkbox"
                className="sr-only"
                checked={selected.includes(label)}
                onChange={() => toggle(label)}
              />
              <Label colors={colors} label={label} className="flex-1" />
              {selected.includes(label) && <Check className="size-3.5 shrink-0 text-fg" />}
            </label>
          ))}
        </div>
      )}
    </div>
  );
}

/** The selected labels as chips, each removable, and one button to clear them all. */
export function LabelChips({
  colors,
  selected,
  onChange,
}: {
  colors: Record<string, string>;
  selected: string[];
  onChange: (labels: string[]) => void;
}) {
  const { t } = useTranslation();
  if (selected.length === 0) return null;
  return (
    <div
      data-part="label-filter"
      className="flex flex-wrap items-center gap-1.5 px-4 pb-2"
    >
      {selected.map((label) => (
        <Label key={label} tag colors={colors} label={label} className={clsx(TAG, "pr-0.5! text-fg-2 ring-line")}>
          <button
            type="button"
            className="-mr-px rounded-sm p-0.5 opacity-70 hover:opacity-100"
            aria-label={t("board.labelFilter.remove", { label })}
            onClick={() => onChange(selected.filter((l) => l !== label))}
          >
            <X className="size-3" />
          </button>
        </Label>
      ))}
      <button
        type="button"
        className="px-1 text-fg-3 hover:text-fg"
        onClick={() => onChange([])}
      >
        {t("board.labelFilter.clear")}
      </button>
    </div>
  );
}
