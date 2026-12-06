"""DPDP face blur: the backend stores, or shows the AI, an image only when the browser says it blurred the faces.

No network: storage clients are faked; nothing here reaches Supabase or a model.
"""

from __future__ import annotations

import asyncio
import base64
import pathlib
import re

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from app.core import face_blur as fb
from app.core.face_blur import FaceBlurMiddleware, FaceBlurRequired, attesting, is_image, require_face_blur
from app.services import storage

ROOT = pathlib.Path(__file__).resolve().parents[1]
JPEG = b"\xff\xd8\xff\xe0" + b"\x00\x10JFIF" + b"\x00" * 200
PDF = b"%PDF-1.4\n" + b"0" * 200


# ── what counts as an image ──────────────────────────────────────────────────

@pytest.mark.parametrize("path,mime", [
    ("a/b/photo.jpg", None), ("IMG_0001.JPEG", None), ("x.heic", None), ("scan.TIFF", None), ("p.webp", None),
    (None, "image/jpeg"), ("evidence.bin", "image/png"), ("noext", "image/gif"), ("x.pdf", "image/jpeg"),
])
def test_images(path, mime):
    assert is_image(path, mime)


@pytest.mark.parametrize("path,mime", [
    ("report.pdf", "application/pdf"), ("clip.mp4", "video/mp4"), ("layout.svg", "image/svg+xml"),
    ("data.csv", "text/csv"), ("notes.docx", None), (".jpg", None), (None, None), ("folder.jpg/file", None),
])
def test_not_images(path, mime):
    assert not is_image(path, mime)


# ── the rule ─────────────────────────────────────────────────────────────────

def test_image_without_attestation_is_refused():
    with pytest.raises(FaceBlurRequired) as e:
        require_face_blur("observations/1/photo.jpg", "image/jpeg")
    assert e.value.status_code == 422
    assert "Refresh the page" in e.value.detail


def test_image_with_attestation_passes_and_returns_version():
    with attesting("yunet-2023mar"):
        assert require_face_blur("observations/1/photo.jpg", "image/jpeg") == "yunet-2023mar"


def test_blank_attestation_is_refused():
    with attesting("   "), pytest.raises(FaceBlurRequired):
        require_face_blur("x.png")


def test_vision_proof_counts_without_a_header():
    assert require_face_blur("vision/k.jpg", "image/jpeg", by="yunet-2023mar") == "yunet-2023mar"


def test_non_images_need_nothing():
    assert require_face_blur("r.pdf", "application/pdf") is None
    assert require_face_blur("c.mp4", "video/mp4") is None
    assert require_face_blur("layout.svg", "image/svg+xml") is None


def test_a_renamed_photo_is_still_an_image_by_its_mime():
    with pytest.raises(FaceBlurRequired):
        require_face_blur("innocent.pdf", "image/jpeg")


# ── the header reaches every kind of endpoint, and never leaks between requests ──

def _app() -> FastAPI:
    app = FastAPI()
    app.add_middleware(FaceBlurMiddleware)

    @app.post("/async")
    async def a():
        return {"v": require_face_blur("p.jpg")}

    @app.post("/sync")
    def s():  # runs in the threadpool
        return {"v": require_face_blur("p.jpg")}

    @app.post("/thread")
    async def t():
        return {"v": await asyncio.to_thread(require_face_blur, "p.jpg")}

    @app.post("/pdf")
    async def pdf():
        return {"v": require_face_blur("r.pdf", "application/pdf")}

    return app


@pytest.mark.parametrize("route", ["/async", "/sync", "/thread"])
def test_header_reaches_the_endpoint(route):
    with TestClient(_app()) as c:
        r = c.post(route, headers={"x-face-blur": "yunet-2023mar"})
        assert r.status_code == 200 and r.json() == {"v": "yunet-2023mar"}
        r = c.post(route)
        assert r.status_code == 422 and "Refresh the page" in r.json()["detail"]


def test_attestation_does_not_leak_into_the_next_request():
    with TestClient(_app()) as c:
        assert c.post("/async", headers={"X-Face-Blur": "yunet-2023mar"}).status_code == 200  # header names are case-blind
        assert c.post("/async").status_code == 422
    assert fb.attested() is None


def test_documents_upload_without_the_header():
    with TestClient(_app()) as c:
        assert c.post("/pdf").status_code == 200


def test_the_portal_app_installs_the_middleware():
    src = (ROOT / "app" / "main.py").read_text(encoding="utf-8")
    assert "app.add_middleware(FaceBlurMiddleware)" in src


# ── storage backstops: refused before Supabase is touched ─────────────────────

class _Bucket:
    def __init__(self, log):
        self.log = log

    def create_signed_upload_url(self, path):
        self.log.append(("sign", path))
        return {"signed_url": "https://storage.example/upload", "token": "t"}

    def upload(self, path, data, opts):
        self.log.append(("upload", path))


@pytest.fixture
def fake_storage(monkeypatch):
    log: list = []
    client = type("C", (), {"storage": type("S", (), {"from_": lambda self, b: _Bucket(log)})()})()
    monkeypatch.setattr(storage, "_get_client", lambda: client)
    return log


def test_signed_upload_for_an_image_needs_the_header(fake_storage):
    with pytest.raises(FaceBlurRequired):
        storage.create_signed_upload_url("observations/1/initial_photo/ab-photo.jpg")
    assert fake_storage == []
    with attesting("yunet-2023mar"):
        assert storage.create_signed_upload_url("observations/1/initial_photo/ab-photo.jpg")["uploadUrl"]
    assert fake_storage == [("sign", "observations/1/initial_photo/ab-photo.jpg")]


def test_signed_upload_for_a_document_is_unchanged(fake_storage):
    assert storage.create_signed_upload_url("moc/1/drawing/ab-p_and_id.pdf")["uploadUrl"]


def test_server_side_write_of_an_image_needs_a_proof(fake_storage):
    with pytest.raises(FaceBlurRequired):
        storage.upload_object("capture/1/photo/ab-x.jpg", JPEG, "image/jpeg")
    assert fake_storage == []
    storage.upload_object("vision/k.jpg", JPEG, "image/jpeg", face_blur="yunet-2023mar")
    with attesting("yunet-2023mar"):
        storage.upload_object("capture/1/photo/ab-x.jpg", JPEG, "image/jpeg")
    storage.upload_object("forms/f.pdf", PDF, "application/pdf")
    assert [p for _, p in fake_storage] == ["vision/k.jpg", "capture/1/photo/ab-x.jpg", "forms/f.pdf"]


# ── every route that signs an upload checks first (clean 422, not a storage 503) ──

def test_every_signed_upload_route_checks_face_blur_first():
    calls, missing = 0, []
    for p in sorted((ROOT / "app" / "routers").glob("*.py")):
        lines = p.read_text(encoding="utf-8").split("\n")
        for i, line in enumerate(lines):
            if re.search(r"create_signed_upload_url[(,]", line) and "import" not in line and not line.strip().endswith(","):
                calls += 1
                before = lines[i - 2] if lines[i - 1].strip() == "try:" else lines[i - 1]
                if "require_face_blur(" not in before:
                    missing.append(f"{p.name}:{i + 1}")
    assert calls >= 17
    assert missing == []


def test_every_server_side_image_write_carries_a_proof():
    for p in (ROOT / "app").rglob("*.py"):
        if p.name in ("storage.py", "face_blur.py"):
            continue
        lines = p.read_text(encoding="utf-8").split("\n")
        for i, line in enumerate(lines):
            prose = line.lstrip().startswith(("#", '"')) or "`" in line  # comments and docstrings
            if re.search(r"\bupload_object\b[(,]", line) and "import" not in line and not prose:
                window = "\n".join(lines[max(0, i - 15): i + 1])  # the check may sit before the file is read
                ok = "face_blur=" in line or "require_face_blur(" in window or "application/pdf" in line
                assert ok, f"{p.relative_to(ROOT)}:{i + 1} stores bytes without a face-blur check"


# ── AI endpoints: a photo reaches the model only face-blurred ─────────────────

def test_copilot_photos_need_the_header():
    from app.services.copilot import photos
    raw = [{"mediaType": "image/jpeg", "data": base64.b64encode(JPEG).decode()}]
    with pytest.raises(HTTPException) as e:
        photos.validate_photos(raw)
    assert e.value.status_code == 422
    assert photos.validate_photos([]) == []  # a text-only message needs nothing
    with attesting("yunet-2023mar"):
        assert len(photos.validate_photos(raw)) == 1


def test_permit_scan_photos_need_the_header_but_a_pdf_does_not():
    from app.services import ptw_scan as sc
    jpeg = [{"name": "p1.jpg", "dataB64": base64.b64encode(JPEG).decode()}]
    with pytest.raises(sc.ScanError) as e:
        sc.decode_files(jpeg)
    assert "Refresh the page" in e.value.message
    assert sc.decode_files([{"name": "p.pdf", "dataB64": base64.b64encode(PDF).decode()}])[0].media_type == "application/pdf"
    with attesting("yunet-2023mar"):
        assert sc.decode_files(jpeg)[0].media_type == "image/jpeg"


@pytest.mark.parametrize("rel,needle,read", [
    ("app/routers/capture.py", 'require_face_blur(mime=mime_type)  # DPDP: a photo reaches the AI', "b64decode"),
    ("app/routers/observation_reporting.py", 'require_face_blur(mime="image/jpeg")  # DPDP: a photo reaches the AI',
     "_decode_image(body.imageB64)"),
])
def test_ai_photo_routes_check_before_reading_the_image(rel, needle, read):
    src = (ROOT / rel).read_text(encoding="utf-8")
    i = src.index(needle)
    assert i < src.index(read, i), f"{rel}: the check must come before the photo is decoded"
