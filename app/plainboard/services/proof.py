"""Visual proof of a ticket (#34): a "before" picture (the reproduced state) and an "after" picture (the result).
A picture is one by its name: it starts with "before" or "after" (e.g. before.png, after-login.png). A newer
version of it (#21) replaces it; the newest current one of each counts."""

from __future__ import annotations

from ..models import Attachment, Task

KINDS = ("before", "after")
RULE = 'attach a picture named before-….png (the reproduced state, before you change code) and one named after-….png (the result)'


def kind(a: Attachment) -> str:
    name = a.filename.lower()
    if not (a.content_type or "").startswith("image/") or a.purged_at is not None:
        return ""
    return next((k for k in KINDS if name.startswith(k)), "")


def pair(attachments: list[Attachment]) -> dict[str, Attachment]:
    """The current "before" and "after" picture, each where there is one."""
    replaced = {a.replaces_id for a in attachments if a.replaces_id}
    found: dict[str, Attachment] = {}
    for a in sorted(attachments, key=lambda a: a.id):
        if a.id not in replaced and (k := kind(a)):
            found[k] = a
    return found


def missing(task: Task, attachments: list[Attachment]) -> list[str]:
    """What the visual proof of a ticket that needs one still lacks; [] when complete or not needed."""
    if not task.needs_visual_proof:
        return []
    have = pair(attachments)
    return [k for k in KINDS if k not in have]
