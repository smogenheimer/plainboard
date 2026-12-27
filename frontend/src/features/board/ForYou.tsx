import clsx from "clsx";
import { useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import { Lightbulb } from "lucide-react";
import { useIdeaQuestions, useTasks } from "../../api/queries";
import type { Task } from "../../api/types";
import { useDismiss, useInView } from "../../lib/hooks";
import { RequestLine } from "./TaskCard";
import { useShell } from "../layout/shell-context";
import { ticketsForUser, useDecideBy, waitsForUser } from "./forUser";

/** What a ticket with only optional decisions says in a list: that, and the time limit. */
export function OptionalNote({ task }: { task: Task }) {
  const { t } = useTranslation();
  return <>{[t("decision.optional"), useDecideBy(task.decide_by)].filter(Boolean).join(" · ")}</>;
}

/** The one vermilion element of a screen: how many tickets and questions about ideas wait for the user,
 * with the list behind it. Optional decisions come last; with nothing else the plate is only outlined.
 * Hidden while there is nothing. `side` fills the sidebar, `rail` is the count alone. */
export function ForYou({ variant = "plate" }: { variant?: "plate" | "side" | "rail" }) {
  const { t } = useTranslation();
  const { project, openTask, openIdea, canWrite } = useShell();
  const [open, setOpen] = useState(false);
  const ref = useRef<HTMLDivElement>(null);
  const { waiting, optional } = ticketsForUser(useTasks(project.id).data ?? []);
  // The AI's questions about ideas wait for whoever may answer them.
  const ideaQuestions = useIdeaQuestions(project.id, canWrite).data ?? [];
  const questions = canWrite ? ideaQuestions : [];
  const waits = waiting.length + questions.length > 0;
  const count = waiting.length + questions.length + optional.length;

  const [menuRef, inView] = useInView<HTMLDivElement>(open);
  useDismiss(ref, open, () => setOpen(false));

  if (!count) return null;
  const ticket = (task: Task) => (
    <button
      key={task.id}
      type="button"
      role="menuitem"
      onClick={() => {
        setOpen(false);
        openTask(task.id);
      }}
      className="flex w-full items-baseline gap-2 rounded-sm px-2 py-2 text-left hover:bg-sunk"
    >
      <span className="text-fg-3">#{task.number}</span>
      <span className="min-w-0 flex-1">
        <span className="block truncate font-medium">{task.title}</span>
        {waitsForUser(task) ? <RequestLine task={task} className="line-clamp-2 text-fg-2" /> : <span className="line-clamp-2 text-fg-2"><OptionalNote task={task} /></span>}
      </span>
    </button>
  );
  return (
    <div ref={ref} className={clsx("relative shrink-0", variant === "side" && "w-full")}>
      <button
        type="button"
        aria-haspopup="menu"
        aria-expanded={open}
        title={t("chat.openQuestions")}
        data-part="you"
        onClick={() => setOpen(!open)}
        className={clsx(
          "caps inline-flex h-8 items-center gap-2 rounded-sm font-extrabold whitespace-nowrap touch:h-11",
          waits ? "bg-you text-on-you" : "text-fg-2 ring-1 ring-line-2 ring-inset hover:bg-sunk",
          variant === "side" ? "w-full px-2" : variant === "rail" ? "mx-auto w-8 justify-center tabular-nums" : "px-2.5",
        )}
      >
        {variant !== "rail" && <span className={clsx("mk [transform:rotate(45deg)_scale(0.86)]", waits ? "bg-on-you" : "border-[1.5px] border-fg-2")} />}
        {variant === "rail" ? count : t("shell.forYou", { n: count })}
      </button>
      {open && (
        <div ref={menuRef} style={inView} role="menu" data-part="menu" className={clsx("absolute top-full z-40 mt-1 w-72 max-w-[calc(100vw-1rem)] rounded-sm bg-bg p-1 shadow-lg ring-1 ring-line-2", variant === "plate" ? "right-0" : "left-0")}>
          {waiting.map(ticket)}
          {questions.map((idea) => (
            <button
              key={`idea-${idea.id}`}
              type="button"
              role="menuitem"
              data-part="you-idea"
              onClick={() => {
                setOpen(false);
                openIdea(idea.id);
              }}
              className="flex w-full items-baseline gap-2 rounded-sm px-2 py-2 text-left hover:bg-sunk"
            >
              <Lightbulb aria-label={t("nav.ideas")} className="size-3.5 shrink-0 translate-y-[2px] text-fg-3" />
              <span className="min-w-0 flex-1">
                <span className="block truncate font-medium">{idea.title || idea.text}</span>
                <span className="line-clamp-2 text-fg-2">{idea.question}</span>
              </span>
            </button>
          ))}
          {optional.map(ticket)}
        </div>
      )}
    </div>
  );
}
