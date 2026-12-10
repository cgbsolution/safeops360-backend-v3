"""PUT /api/storage/upload: where the browser sends a file when storage is Azure Blob.

The upload URL the attachment routes hand out (app/services/storage.create_signed_upload_url)
points here with a signed token naming one storage path and an expiry about 10 minutes away.
The token is the authorisation, as a Supabase signed upload URL's is: the browser PUTs the
raw file with only a Content-Type header and no session. Everything the attachment route
checks (permission, plant scope, face blur) was checked when it signed the token.

Ungated by licence: every attachment route that can mint a token sits behind its own module.
"""

from __future__ import annotations

import tempfile

from fastapi import APIRouter, HTTPException, Query, Request
from starlette.concurrency import run_in_threadpool

from app.services import storage

router = APIRouter(prefix="/api/storage", tags=["storage"])

MAX_UPLOAD_BYTES = 100 * 1024 * 1024
_TOO_LARGE = "This file is larger than 100 MB, so it was not saved."


@router.put("/upload")
async def upload(request: Request, token: str = Query(...)) -> dict[str, str]:
    if not storage.is_storage_configured():
        raise HTTPException(503, "File storage isn't set up on this server.")
    try:
        path = storage.verify_upload_token(token)
    except ValueError:
        raise HTTPException(403, "This upload link has expired. Add the file again.") from None

    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > MAX_UPLOAD_BYTES:
        raise HTTPException(413, _TOO_LARGE)
    content_type = request.headers.get("content-type") or "application/octet-stream"

    with tempfile.SpooledTemporaryFile(max_size=8 * 1024 * 1024) as buf:
        size = 0
        async for chunk in request.stream():
            size += len(chunk)
            if size > MAX_UPLOAD_BYTES:
                raise HTTPException(413, _TOO_LARGE)
            buf.write(chunk)
        buf.seek(0)
        try:
            await run_in_threadpool(storage.store_signed_upload, path, buf, content_type)
        except FileExistsError:
            raise HTTPException(409, "This file was already uploaded. Add it again to upload a new copy.") from None
        except Exception as e:  # noqa: BLE001 — logged by storage_error_message, never shown raw
            raise HTTPException(502, storage.storage_error_message(e, "upload")) from None
    return {"Key": path}
