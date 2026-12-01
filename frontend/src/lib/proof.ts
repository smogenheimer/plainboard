import type { Attachment } from "../api/types";

/** A ticket's visual proof (#34), as the app finds it (services/proof.py): the newest current image whose name
 * starts with "before", and the one with "after". */
export const PROOF_KINDS = ["before", "after"] as const;
export type ProofKind = (typeof PROOF_KINDS)[number];

export function proofPair(attachments: Attachment[]): Partial<Record<ProofKind, Attachment>> {
  const replaced = new Set(attachments.map((a) => a.replaces_id).filter(Boolean));
  const found: Partial<Record<ProofKind, Attachment>> = {};
  for (const a of [...attachments].sort((x, y) => x.id - y.id)) {
    if (replaced.has(a.id) || a.purged_at || !a.content_type.startsWith("image/")) continue;
    const kind = PROOF_KINDS.find((k) => a.filename.toLowerCase().startsWith(k));
    if (kind) found[kind] = a;
  }
  return found;
}
