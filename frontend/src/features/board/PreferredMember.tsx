import { useTranslation } from "react-i18next";
import { Select } from "../../components/ui";
import { useShell } from "../layout/shell-context";

/** Picks a ticket's preferred member (#30): a wish for the manager, who hands the work out. */
export function PreferredMemberSelect({ value, onChange, className }: { value: number | null | undefined; onChange: (id: number | null) => void; className?: string }) {
  const { t } = useTranslation();
  const { agents } = useShell();
  const members = agents.filter((a) => !a.is_manager && !a.doc_site_id);
  return (
    <Select value={value ?? ""} onChange={(e) => onChange(e.target.value ? Number(e.target.value) : null)} className={className} aria-label={t("ticket.preferred")}>
      <option value="">{t("ticket.preferredNone")}</option>
      {members.map((a) => (
        <option key={a.id} value={a.id}>
          {a.name}
        </option>
      ))}
    </Select>
  );
}
