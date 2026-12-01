"""Files through signed addresses (services/file_links.py): an MCP client uploads with ``curl -T`` and
downloads with ``curl -o`` instead of putting the file into a tool call (#40). No login: the address
names the token, whose rights are checked again here. Each use is in the token's audit."""

from __future__ import annotations

import mimetypes
import tempfile

from fastapi import APIRouter, Request
from fastapi.responses import FileResponse, PlainTextResponse

from ..config import get_config
from ..services import board as board_service
from ..services import file_links
from ..services import personal_tokens as token_service
from ..services.errors import NotFound, ServiceError
from .deps import Session

router = APIRouter(prefix="/api/public/files", tags=["files"])
SPOOL = 1024 * 1024  # an upload is held in memory up to this size, then on disk


@router.put("/upload/{task_id}/{signed}", status_code=201)
async def upload(task_id: int, signed: str, request: Request, session: Session) -> PlainTextResponse:
    link = await file_links.redeem(session, signed, file_links.UPLOAD, "t", task_id, "POST", "/api/tasks/{task_id}/attachments", "task_id")
    task = await board_service.get_task(session, task_id)
    user_id, token_id, project_id = link.user.id, link.principal.token_id or 0, task.project_id  # a rollback expires the rows
    limit_mb = get_config().max_upload_mb
    too_large = ServiceError(f"File too large (max {limit_mb} MB)", 413)
    error = ""
    try:
        length = request.headers.get("content-length", "")
        if length.isdigit() and int(length) > limit_mb * 1024 * 1024:
            raise too_large
        await file_links.use_once(session, link.data["n"])
        with tempfile.SpooledTemporaryFile(max_size=SPOOL) as spool:
            size = 0
            async for chunk in request.stream():
                size += len(chunk)
                if size > limit_mb * 1024 * 1024:
                    raise too_large
                spool.write(chunk)
            spool.seek(0)
            filename = link.data["f"]
            kind = mimetypes.guess_type(filename)[0] or request.headers.get("content-type") or "application/octet-stream"
            attachment = await board_service.add_attachment(session, task, filename, kind, spool, replaces=link.data.get("r"))
    except ServiceError as exc:
        error = str(exc)
        raise
    except Exception as exc:  # e.g. the client went away mid-upload, or the database failed
        error = type(exc).__name__
        await session.rollback()  # the audit below writes with this session
        raise
    finally:
        await token_service.audit(session, user_id, token_id, "upload_file", project_id, error)
    return PlainTextResponse(f"Attached {attachment.id} {attachment.filename} ({attachment.size} bytes) to #{task.number}.\n", status_code=201)


@router.get("/download/{attachment_id}/{signed}")
async def download(attachment_id: int, signed: str, session: Session) -> FileResponse:
    link = await file_links.redeem(session, signed, file_links.DOWNLOAD, "a", attachment_id, "GET", "/api/attachments/{attachment_id}", "attachment_id")
    attachment = await board_service.get_attachment(session, attachment_id)
    path = board_service.storage_path(attachment)
    failure: ServiceError | None = None
    if attachment.purged_at is not None:
        failure = ServiceError(board_service.purged_text(attachment), 410)
    elif not path.exists():
        failure = NotFound("File missing on disk")
    await token_service.audit(session, link.user.id, link.principal.token_id or 0, "download_file", attachment.project_id, str(failure) if failure else "")
    if failure:
        raise failure
    headers = {"X-Content-Type-Options": "nosniff", "Content-Security-Policy": "default-src 'none'; sandbox"}
    return FileResponse(path, media_type=attachment.content_type, filename=attachment.filename, content_disposition_type="attachment", headers=headers)
