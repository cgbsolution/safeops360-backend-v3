"""File storage helper: Supabase Storage, or Azure Blob Storage when it is configured.

Supabase (the original provider, a direct port of `src/lib/storage/supabase-storage.ts`) uses the
supabase-py service-role client. Browser clients never touch this: they PUT directly to short-lived
signed URLs minted here. Service-role key must NEVER be exposed to the browser.

Azure Blob is used instead when AZURE_STORAGE_ACCOUNT + AZURE_STORAGE_ACCOUNT_KEY are set. Downloads
are read-only SAS links. Uploads cannot be: a browser PUT to a blob SAS URL also needs the
`x-ms-blob-type: BlockBlob` header, and the portal's upload code (about 18 call sites) sends only
Content-Type. So the signed upload URL points at this backend instead
(PUT /api/storage/upload?token=..., app/routers/storage_upload.py), which checks the signed,
short-lived token and writes the bytes to the container.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import re
import secrets
import time
from datetime import datetime, timedelta, timezone
from typing import IO, Any
from urllib.parse import quote

from supabase import Client, create_client

from app.core.config import get_settings
from app.core.face_blur import require_face_blur

settings = get_settings()

_client: Client | None = None


def _azure_enabled() -> bool:
    return bool(settings.azure_storage_account and settings.azure_storage_account_key)


def is_storage_configured() -> bool:
    return _azure_enabled() or bool(settings.supabase_url and settings.supabase_service_role_key)


_azure_container_client: Any = None


def _azure_container() -> Any:
    global _azure_container_client
    if _azure_container_client is None:
        from azure.storage.blob import BlobServiceClient

        service = BlobServiceClient(
            account_url=f"https://{settings.azure_storage_account}.blob.core.windows.net",
            credential=settings.azure_storage_account_key,
        )
        _azure_container_client = service.get_container_client(settings.azure_storage_container)
    return _azure_container_client


# ── Upload tokens (Azure Blob) ──────────────────────────────────────────────
# The token names one storage path and an expiry, signed with a key derived from JWT_SECRET (a
# different purpose string, so it can never pass as a login token and vice versa).
UPLOAD_TOKEN_TTL_SEC = 600


def _upload_signing_key() -> bytes:
    return hashlib.sha256(b"safeops360/storage-upload/v1:" + settings.jwt_secret.encode()).digest()


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def make_upload_token(storage_path: str, ttl_sec: int = UPLOAD_TOKEN_TTL_SEC) -> str:
    body = _b64(json.dumps({"p": storage_path, "e": int(time.time()) + ttl_sec}, separators=(",", ":")).encode())
    sig = _b64(hmac.new(_upload_signing_key(), body.encode(), hashlib.sha256).digest())
    return f"{body}.{sig}"


def verify_upload_token(token: str) -> str:
    """The storage path the token allows, or ValueError when it is forged, malformed or expired."""
    try:
        body, sig = token.split(".", 1)
        expected = _b64(hmac.new(_upload_signing_key(), body.encode(), hashlib.sha256).digest())
        if not hmac.compare_digest(sig, expected):
            raise ValueError("bad signature")
        claims = json.loads(_unb64(body))
        path, exp = claims["p"], int(claims["e"])
    except ValueError:
        raise
    except Exception as e:  # noqa: BLE001 — any malformed token is just "not valid"
        raise ValueError("malformed upload token") from e
    if not isinstance(path, str) or not path:
        raise ValueError("malformed upload token")
    if exp < time.time():
        raise ValueError("upload token expired")
    return path


def store_signed_upload(storage_path: str, data: IO[bytes] | bytes, content_type: str) -> None:
    """The write behind PUT /api/storage/upload. Refuses to replace an existing file, as a
    Supabase signed upload does (FileExistsError)."""
    from azure.core.exceptions import ResourceExistsError
    from azure.storage.blob import ContentSettings

    try:
        _azure_container().upload_blob(
            storage_path, data, overwrite=False, content_settings=ContentSettings(content_type=content_type)
        )
    except ResourceExistsError as e:
        raise FileExistsError(storage_path) from e


def _get_client() -> Client:
    global _client
    if not is_storage_configured():
        raise RuntimeError(
            "Supabase Storage is not configured. Set SUPABASE_URL + SUPABASE_SERVICE_ROLE_KEY in .env."
        )
    if _client is None:
        _client = create_client(settings.supabase_url, settings.supabase_service_role_key)  # type: ignore[arg-type]
    return _client


def build_storage_path(*, incident_id: str, category: str, file_name: str) -> str:
    safe = re.sub(r"[\\/]", "_", file_name)
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", safe)[:80]
    short_id = secrets.token_hex(4)
    return f"incidents/{incident_id}/{category.lower()}/{short_id}-{safe}"


def build_risk_storage_path(*, risk_id: str, category: str, file_name: str) -> str:
    safe = re.sub(r"[\\/]", "_", file_name)
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", safe)[:80]
    short_id = secrets.token_hex(4)
    return f"risks/{risk_id}/{category.lower()}/{short_id}-{safe}"


def build_control_storage_path(*, control_id: str, category: str, file_name: str) -> str:
    safe = re.sub(r"[\\/]", "_", file_name)
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", safe)[:80]
    short_id = secrets.token_hex(4)
    return f"controls/{control_id}/{category.lower()}/{short_id}-{safe}"


def build_permit_storage_path(*, permit_id: str, category: str, file_name: str) -> str:
    """PTW closed-loop attachments (drawings, action-evidence photos,
    return/verification photos)."""
    safe = re.sub(r"[\\/]", "_", file_name)
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", safe)[:80]
    short_id = secrets.token_hex(4)
    return f"permits/{permit_id}/{category.lower()}/{short_id}-{safe}"


def build_moc_storage_path(*, moc_id: str, category: str, file_name: str) -> str:
    """MOC supporting documents (drawings, P&IDs, vendor specs, risk docs)."""
    safe = re.sub(r"[\\/]", "_", file_name)
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", safe)[:80]
    short_id = secrets.token_hex(4)
    return f"moc/{moc_id}/{category.lower()}/{short_id}-{safe}"


def build_evidence_storage_path(
    *, entity_type: str, entity_id: str, category: str, file_name: str
) -> str:
    """Generic path for the shared Evidence Attachment layer (Stream B §5).
    One builder for every attachable entity, replacing the per-parent
    build_*_storage_path clones for new surfaces:
        evidence/{entityType}/{entityId}/{category}/{shortid}-{safe}
    """
    safe_type = re.sub(r"[^A-Za-z0-9_-]", "_", entity_type)[:40]
    safe = re.sub(r"[\\/]", "_", file_name)
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", safe)[:80]
    short_id = secrets.token_hex(4)
    return f"evidence/{safe_type}/{entity_id}/{category.lower()}/{short_id}-{safe}"


_log = logging.getLogger("safeops360.storage")


def storage_error_message(e: BaseException, action: str = "upload") -> str:
    """What a user is told when the storage service fails. The raw error (bucket,
    path, the provider's response) is logged, never shown.

    action: "upload" (the file was not saved) or "open" (a stored file can't be shown).
    A face-blur refusal from the storage backstop keeps its own message."""
    detail = getattr(e, "detail", None)
    if isinstance(detail, str) and getattr(e, "status_code", 0) == 422:
        return detail
    _log.warning("storage call failed (%s): %s", action, e)
    raw = str(e).lower()
    outcome = "the file was not saved" if action == "upload" else "the file can't be opened right now"
    if "quota" in raw or "402" in raw or "payment required" in raw or "restricted" in raw:
        return (f"File storage is unavailable: the storage plan's usage limit has been reached, so {outcome}. "
                "Tell your administrator.")
    return f"File storage could not be reached, so {outcome}. Try again in a minute."


def create_signed_upload_url(storage_path: str) -> dict[str, str]:
    """60-second window for the browser to PUT directly. Defensive against
    different supabase-py versions that have used `signed_url` (snake_case)
    vs `signedURL` (camelCase) for the response key.

    DPDP backstop: an image path is refused unless the request says its faces were blurred on the
    device (app/core/face_blur.py). Routes check first so the user gets a clean 422; this catches a
    route that forgets (it surfaces through the route's own storage-error handler)."""
    require_face_blur(storage_path)
    if _azure_enabled():
        base = (settings.backend_public_url or "").rstrip("/")
        if not base:
            raise RuntimeError("BACKEND_PUBLIC_URL is not set, so no upload link can be made for Azure Blob.")
        return {"uploadUrl": f"{base}/api/storage/upload?token={make_upload_token(storage_path)}", "token": ""}
    client = _get_client()
    try:
        res = client.storage.from_(settings.supabase_incident_bucket).create_signed_upload_url(storage_path)
    except Exception as e:
        # Surface bucket misconfiguration clearly. Common: bucket doesn't
        # exist, wrong key, or RLS denies the path.
        raise RuntimeError(
            f"Supabase signed-upload call failed for bucket "
            f"'{settings.supabase_incident_bucket}', path '{storage_path}': {e}"
        ) from e
    if not res:
        raise RuntimeError("Supabase returned an empty response for createSignedUploadUrl")
    url = (
        res.get("signed_url")
        or res.get("signedURL")
        or res.get("signedUrl")
    )
    if not url:
        raise RuntimeError(
            f"Supabase response missing signed-url field. Got keys: {list(res.keys())}; "
            f"full response: {res}"
        )
    return {"uploadUrl": url, "token": res.get("token", "")}


def create_signed_download_url(
    storage_path: str, expires_in_sec: int = 300, download: str | None = None
) -> str:
    if _azure_enabled():
        return _azure_download_url(storage_path, expires_in_sec, download)
    client = _get_client()
    options: dict[str, Any] = {}
    if download:
        options["download"] = download
    res = client.storage.from_(settings.supabase_incident_bucket).create_signed_url(
        storage_path, expires_in_sec, options=options or None
    )
    url = (res or {}).get("signed_url") or (res or {}).get("signedURL")
    if not url:
        raise RuntimeError(f"createSignedDownloadUrl failed: {res}")
    return url


def _azure_download_url(storage_path: str, expires_in_sec: int, download: str | None) -> str:
    from azure.storage.blob import BlobSasPermissions, generate_blob_sas

    now = datetime.now(timezone.utc)
    disposition = None
    if download:
        ascii_name = re.sub(r'[^A-Za-z0-9._ -]', "_", download)[:150] or "download"
        disposition = f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(download)}"
    sas = generate_blob_sas(
        account_name=settings.azure_storage_account,
        container_name=settings.azure_storage_container,
        blob_name=storage_path,
        account_key=settings.azure_storage_account_key,
        permission=BlobSasPermissions(read=True),
        start=now - timedelta(minutes=5),  # allow for clock skew between this server and Azure
        expiry=now + timedelta(seconds=expires_in_sec),
        content_disposition=disposition,
    )
    return (
        f"https://{settings.azure_storage_account}.blob.core.windows.net/"
        f"{settings.azure_storage_container}/{quote(storage_path, safe='/')}?{sas}"
    )


def delete_storage_object(storage_path: str) -> None:
    if _azure_enabled():
        from azure.core.exceptions import ResourceNotFoundError

        try:
            _azure_container().delete_blob(storage_path, delete_snapshots="include")
        except ResourceNotFoundError:
            pass  # already gone: the same outcome Supabase's remove() reports
        return
    client = _get_client()
    res = client.storage.from_(settings.supabase_incident_bucket).remove([storage_path])
    if isinstance(res, dict) and res.get("error"):
        raise RuntimeError(f"deleteStorageObject failed: {res['error']}")


def download_object(storage_path: str) -> bytes:
    """Server-side read (transcription pipeline needs the raw audio bytes)."""
    if _azure_enabled():
        try:
            return _azure_container().download_blob(storage_path).readall()
        except Exception as e:
            raise RuntimeError(f"Azure Blob download failed for path '{storage_path}': {e}") from e
    client = _get_client()
    try:
        return client.storage.from_(settings.supabase_incident_bucket).download(storage_path)
    except Exception as e:
        raise RuntimeError(f"Supabase download failed for path '{storage_path}': {e}") from e


def upload_object(storage_path: str, data: bytes, content_type: str, *, face_blur: str | None = None) -> None:
    """Server-side upload (chunked-upload assembly path — Guided Field Capture).
    The browser normally PUTs to a signed URL; here the backend has already
    assembled the bytes, so it pushes directly with the service-role client.
    file_options values must be strings (supabase-py quirk).

    DPDP: an image is stored only with a face-blur proof — the request's x-face-blur header, or
    `face_blur=` (SafeOps Vision passes the evidence's blurModelVersion)."""
    require_face_blur(storage_path, content_type, by=face_blur)
    if _azure_enabled():
        from azure.storage.blob import ContentSettings

        try:
            _azure_container().upload_blob(
                storage_path, data, overwrite=True, content_settings=ContentSettings(content_type=content_type)
            )
        except Exception as e:
            raise RuntimeError(
                f"Azure Blob upload failed for container '{settings.azure_storage_container}', "
                f"path '{storage_path}': {e}"
            ) from e
        return
    client = _get_client()
    try:
        client.storage.from_(settings.supabase_incident_bucket).upload(
            storage_path, data, {"content-type": content_type, "upsert": "true"}
        )
    except Exception as e:
        raise RuntimeError(
            f"Supabase upload failed for bucket '{settings.supabase_incident_bucket}', "
            f"path '{storage_path}': {e}"
        ) from e
