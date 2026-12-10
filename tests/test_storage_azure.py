"""Azure Blob storage path: upload tokens, the signed upload URL, SAS download links and the
PUT /api/storage/upload relay. No network: the container client is a fake."""

from __future__ import annotations

import io
from urllib.parse import parse_qs, urlparse

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.core import face_blur
from app.routers import storage_upload
from app.services import storage

# A syntactically valid key (base64); SAS signing needs one, Azure is never called.
_KEY = "dGVzdC1rZXktZm9yLXNhcy1zaWduaW5nLW9ubHktbm90LXJlYWwtMDEyMzQ1Njc4OQ=="


class _FakeContainer:
    def __init__(self) -> None:
        self.blobs: dict[str, tuple[bytes, str]] = {}

    def upload_blob(self, name, data, overwrite=False, content_settings=None):
        from azure.core.exceptions import ResourceExistsError

        if name in self.blobs and not overwrite:
            raise ResourceExistsError("exists")
        raw = data.read() if hasattr(data, "read") else data
        self.blobs[name] = (raw, content_settings.content_type if content_settings else "")


@pytest.fixture()
def azure(monkeypatch):
    s = storage.settings
    monkeypatch.setattr(s, "azure_storage_account", "acct")
    monkeypatch.setattr(s, "azure_storage_account_key", _KEY)
    monkeypatch.setattr(s, "azure_storage_container", "jsl")
    monkeypatch.setattr(s, "backend_public_url", "https://api.example.net/")
    fake = _FakeContainer()
    monkeypatch.setattr(storage, "_azure_container_client", fake)
    return fake


def test_token_round_trip_and_tamper(azure):
    tok = storage.make_upload_token("incidents/1/photo/ab-x.pdf")
    assert storage.verify_upload_token(tok) == "incidents/1/photo/ab-x.pdf"
    body, sig = tok.split(".")
    with pytest.raises(ValueError):
        storage.verify_upload_token(body + "." + sig[:-2] + ("AA" if sig[-2:] != "AA" else "BB"))
    with pytest.raises(ValueError):
        storage.verify_upload_token("not-a-token")


def test_token_expires(azure):
    tok = storage.make_upload_token("a/b.pdf", ttl_sec=-1)
    with pytest.raises(ValueError):
        storage.verify_upload_token(tok)


def test_signed_upload_url_points_at_backend(azure):
    out = storage.create_signed_upload_url("moc/9/doc/ab-spec.pdf")
    url = urlparse(out["uploadUrl"])
    assert (url.scheme, url.netloc, url.path) == ("https", "api.example.net", "/api/storage/upload")
    assert storage.verify_upload_token(parse_qs(url.query)["token"][0]) == "moc/9/doc/ab-spec.pdf"


def test_signed_upload_url_still_refuses_unblurred_image(azure):
    with pytest.raises(face_blur.FaceBlurRequired):
        storage.create_signed_upload_url("observations/1/photo/ab-face.jpg")


def test_download_url_is_read_only_sas(azure):
    url = storage.create_signed_download_url("incidents/1/doc/ab-report v2.pdf", 300, download="report v2.pdf")
    u = urlparse(url)
    assert u.netloc == "acct.blob.core.windows.net"
    assert u.path == "/jsl/incidents/1/doc/ab-report%20v2.pdf"
    q = parse_qs(u.query)
    assert q["sp"] == ["r"]
    assert "attachment" in q["rscd"][0]


def _client() -> TestClient:
    app = FastAPI()
    app.include_router(storage_upload.router)
    return TestClient(app)


def test_put_relay_stores_once(azure):
    tok = storage.make_upload_token("permits/7/evidence/ab-gas.pdf")
    c = _client()
    r = c.put(f"/api/storage/upload?token={tok}", content=b"%PDF-1", headers={"Content-Type": "application/pdf"})
    assert r.status_code == 200, r.text
    assert azure.blobs["permits/7/evidence/ab-gas.pdf"] == (b"%PDF-1", "application/pdf")
    again = c.put(f"/api/storage/upload?token={tok}", content=b"other", headers={"Content-Type": "application/pdf"})
    assert again.status_code == 409
    assert azure.blobs["permits/7/evidence/ab-gas.pdf"][0] == b"%PDF-1"


def test_put_relay_rejects_bad_or_expired_token(azure):
    c = _client()
    assert c.put("/api/storage/upload?token=x.y", content=b"1").status_code == 403
    old = storage.make_upload_token("a/b.pdf", ttl_sec=-5)
    assert c.put(f"/api/storage/upload?token={old}", content=b"1").status_code == 403
    assert azure.blobs == {}


def test_put_relay_size_limit(azure, monkeypatch):
    monkeypatch.setattr(storage_upload, "MAX_UPLOAD_BYTES", 10)
    tok = storage.make_upload_token("a/big.pdf")
    r = _client().put(f"/api/storage/upload?token={tok}", content=io.BytesIO(b"x" * 11).read())
    assert r.status_code == 413
    assert azure.blobs == {}


def test_supabase_path_unchanged_without_azure(monkeypatch):
    s = storage.settings
    monkeypatch.setattr(s, "azure_storage_account", None)
    monkeypatch.setattr(s, "azure_storage_account_key", None)
    monkeypatch.setattr(s, "supabase_url", None)
    monkeypatch.setattr(s, "supabase_service_role_key", None)
    assert storage.is_storage_configured() is False
    with pytest.raises(RuntimeError, match="Supabase Storage is not configured"):
        storage.create_signed_upload_url("a/b.pdf")
