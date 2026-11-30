import clsx from "clsx";
import { Check, Tag, X } from "lucide-react";
import { useEffect, useId, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import { Button } from "../../components/ui";
import { Label } from "./TaskCard";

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
      <Button
        variant="ghost"
        className="max-sm:w-11 max-sm:px-0"
        icon={<Tag className="size-4" />}
        aria-label={t("board.labelFilter.title")}
        aria-expanded={open}
        aria-controls={open ? popup : undefined}
        onClick={() => setOpen(!open)}
      >
        <span className="label-line max-sm:hidden">
          {t("board.labelFilter.title")}
          {selected.length > 0 && ` · ${selected.length}`}
        </span>
      </Button>
      {open && (
        // A disclosure of checkboxes: Tab moves between them, Space ticks one, Escape closes.
        <div
          id={popup}
          role="group"
          aria-label={t("board.labelFilter.title")}
          className="scroll-thin absolute top-full left-0 z-40 mt-1 max-h-80 w-56 overflow-y-auto rounded-sm bg-bg py-1 shadow-lg ring-1 ring-line-2"
        >
          {labels.length === 0 && (
            <p className="px-3 py-2 text-fg-3">{t("board.labelFilter.none")}</p>
          )}
          {labels.map((label) => (
            <label
              key={label}
              className="flex w-full cursor-pointer items-center gap-2 px-3 py-1.5 text-left hover:bg-sunk has-[:focus-visible]:outline-2 has-[:focus-visible]:outline-fg has-[:focus-visible]:-outline-offset-2 has-[:focus-visible]:outline-solid"
            >
              <input
                type="checkbox"
                className="sr-only"
                checked={selected.includes(label)}
                onChange={() => toggle(label)}
              />
              <Check
                className={clsx(
                  "size-4 shrink-0",
                  !selected.includes(label) && "invisible",
                )}
              />
              <Label colors={colors} label={label} />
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
        <span
          key={label}
          className="inline-flex h-6 min-w-0 items-center gap-1 rounded-sm pr-0.5 pl-2 ring-1 ring-line"
        >
          <Label colors={colors} label={label} />
          <button
            type="button"
            className="rounded-sm p-0.5 text-fg-3 hover:bg-sunk hover:text-fg"
            aria-label={t("board.labelFilter.remove", { label })}
            onClick={() => onChange(selected.filter((l) => l !== label))}
          >
            <X className="size-3.5" />
          </button>
        </span>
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
