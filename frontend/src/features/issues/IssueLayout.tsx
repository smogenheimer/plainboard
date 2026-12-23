import clsx from "clsx";
import { ChevronLeft } from "lucide-react";
import type { ReactNode } from "react";
import { ChatPanelToggle } from "../../components/ui";

/** The list with one entry open next to it; phones show one of the two (`detail`). */
export function IssueLayout({ detail, back, onBack, list, children }: { detail: boolean; back: string; onBack: () => void; list: ReactNode; children: ReactNode }) {
  return (
    <div className="flex h-full">
      <aside data-part="issue-list" className={clsx("flex w-full shrink-0 flex-col border-line md:w-96 md:border-r", detail && "max-md:hidden")}>
        {list}
      </aside>
      <section className={clsx("relative min-w-0 flex-1 flex-col", detail ? "flex" : "max-md:hidden md:flex")}>
        <div className="absolute top-2.5 right-4 z-10 flex items-center">
          <ChatPanelToggle where="view" />
        </div>
        <button type="button" onClick={onBack} className="flex items-center gap-1 px-4 pt-3 text-fg-3 md:hidden">
          <ChevronLeft className="size-4" /> {back}
        </button>
        <div className="scroll-thin min-h-0 flex-1 overflow-y-auto">{children}</div>
      </section>
    </div>
  );
}
