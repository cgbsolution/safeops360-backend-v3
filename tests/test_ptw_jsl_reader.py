"""How a JSL paper permit reaches the reading model (ptw_formats/jsl_scan.py, 2026-12-17).

Paper 6869 came as the back, then the front photographed sideways. Read as sent by Haiku 4.5 the front
was "not a permit", and turned upright it still put Yes / Done in nearly every tick box. Now the photos
are sorted (front / back) and turned upright first, each read is sent only its own side, the strips go
enlarged, and the reads run on settings.ptw_scan_jsl_model with an effort level. No test here calls the
AI service: every client is a fake.
"""

from __future__ import annotations

import asyncio
import io
import json
from types import SimpleNamespace

from PIL import Image

from app.services import ptw_scan as base
from app.services.ptw_formats import jsl_scan


def _jpeg(w: int, h: int) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (w, h), "white").save(buf, "JPEG")
    return buf.getvalue()


def _size(f: base.ScanFile) -> tuple[int, int]:
    return Image.open(io.BytesIO(f.data)).size


class _Beta:
    """Anthropic client stand-in for client.beta.messages.create: replies in order."""

    def __init__(self, replies, stop="end_turn"):
        self.replies, self.calls, self.options, self.stop = list(replies), [], [], stop
        self.beta = SimpleNamespace(messages=self)

    def with_options(self, **kw):
        self.options.append(kw)
        return self

    def create(self, **kw):
        self.calls.append(kw)
        r = self.replies.pop(0)
        if isinstance(r, Exception):
            raise r
        return SimpleNamespace(content=[SimpleNamespace(type="text", text=r)], stop_reason=self.stop, model=kw["model"],
                               usage=SimpleNamespace(input_tokens=1, output_tokens=1))


def _sort_reply(*photos: tuple[str, str]) -> str:
    return json.dumps({"photos": [{"photo": i, "side": s, "upright": u} for i, (s, u) in enumerate(photos, 1)]})


BACK = base.ScanFile("back.jpg", "image/jpeg", _jpeg(960, 1280))
FRONT_SIDEWAYS = base.ScanFile("front.jpg", "image/jpeg", _jpeg(1280, 960))  # its top on the right


# ── sorting ────────────────────────────────────────────────────────────────
def test_each_photo_is_shown_turned_four_ways_and_turned_upright(monkeypatch):
    fake = _Beta([_sort_reply(("back", "A"), ("front", "B"))])
    monkeypatch.setattr("app.services.ai.anthropic_client._get_client", lambda: fake)
    s = asyncio.run(jsl_scan.sort_pages([BACK, FRONT_SIDEWAYS], "claude-opus-5-5"))
    assert s.turned == [0, 90]
    assert s.backs == [BACK]                      # upright already: the photo as sent, not re-encoded
    assert _size(s.fronts[0]) == (960, 1280)      # turned upright
    call = fake.calls[0]
    content = call["messages"][0]["content"]
    assert [b["text"] for b in content if b["type"] == "text"][:4] == [
        "Photo 1, copy A:", "Photo 1, copy B:", "Photo 1, copy C:", "Photo 1, copy D:"]
    assert sum(b["type"] == "image" for b in content) == 8
    assert call["output_config"]["effort"] == "low" and call["output_config"]["format"]["type"] == "json_schema"
    assert call["extra_body"] == {"fallbacks": "default"} and fake.options[0]["timeout"] == jsl_scan.SORT_TIMEOUT_S


def test_copy_b_is_the_photo_turned_a_quarter_anticlockwise():
    """The letter the model picks must turn the page the same way the copy it saw was turned."""
    im = Image.new("RGB", (80, 40), "white")
    im.paste((255, 0, 0), (64, 0, 80, 16))  # the top right corner of a landscape photo
    buf = io.BytesIO()
    im.save(buf, "PNG")
    page = base.ScanFile("p.png", "image/png", buf.getvalue())
    turned = Image.open(io.BytesIO(jsl_scan._turn(page, jsl_scan._TURNS["B"]).data))
    assert turned.size == (40, 80)
    r, g, _ = turned.getpixel((6, 6))  # anticlockwise: the top right corner comes to the top left
    assert r > 200 and g < 80


def test_a_sort_that_fails_or_is_refused_leaves_the_photos_as_sent(monkeypatch):
    for client in (_Beta([RuntimeError("down")]), _Beta(['{"photos": []}'], stop="refusal"), None):
        monkeypatch.setattr("app.services.ai.anthropic_client._get_client", lambda c=client: c)
        assert asyncio.run(jsl_scan.sort_pages([BACK, FRONT_SIDEWAYS], "claude-opus-5-5")) is None
    junk = base.ScanFile("x.jpg", "image/jpeg", b"not an image")
    assert asyncio.run(jsl_scan.sort_pages([junk], "claude-opus-5-5")) is None


def test_haiku_5_is_sent_no_refusal_fallback(monkeypatch):
    fake = _Beta([_sort_reply(("front", "A"))])
    monkeypatch.setattr("app.services.ai.anthropic_client._get_client", lambda: fake)
    asyncio.run(jsl_scan.sort_pages([BACK], "claude-haiku-5-5"))
    assert "extra_body" not in fake.calls[0] and "betas" not in fake.calls[0]


# ── what each read is sent ─────────────────────────────────────────────────
def _capture(monkeypatch, sorted_pages):
    sent = {}

    async def fake_extract(files, *, system, labels, model, effort, timeout_s, **_):
        side = "front" if system == jsl_scan.FRONT_SYSTEM else "back"
        sent[side] = {"files": files, "labels": labels, "model": model, "effort": effort, "timeout": timeout_s}
        return ({"isPermit": True} if side == "front" else {"isBackSide": True}), "vision"

    async def fake_dates(pages, *, today):
        sent["dates"] = pages
        return None

    async def fake_sort(pages, model):
        sent["sorted"] = (len(pages), model)
        return sorted_pages(pages)

    monkeypatch.setattr(jsl_scan, "reader", lambda: ("claude-opus-5-5", "medium"))
    monkeypatch.setattr(jsl_scan, "sort_pages", fake_sort)
    monkeypatch.setattr(base, "extract", fake_extract)
    monkeypatch.setattr(jsl_scan.jsl_dates, "read_dates", fake_dates)
    return sent


def test_each_read_gets_its_own_side_upright_and_enlarged(monkeypatch):
    def sort(pages):  # as the model would: photo 1 the back, photo 2 the front turned upright
        return jsl_scan.Sorted([jsl_scan._turn(pages[1], 90)], [pages[0]], [], [0, 90])

    sent = _capture(monkeypatch, sort)
    front, back, method = asyncio.run(jsl_scan.read_permit([BACK, FRONT_SIDEWAYS], today="2026-12-17", plant_name="JSL"))
    assert sent["sorted"] == (2, "claude-opus-5-5") and method == "vision"
    assert sent["front"]["labels"] == ["Front side photo 1 of 1, top third:", "Front side photo 1 of 1, middle third:",
                                       "Front side photo 1 of 1, bottom third:",
                                       "First page, its upper left part enlarged:",
                                       "First page, its top right corner enlarged:"]
    assert sent["back"]["labels"] == ["Back side photo 1 of 1, top third:", "Back side photo 1 of 1, middle third:",
                                      "Back side photo 1 of 1, bottom third:"]
    assert sent["front"]["model"] == "claude-opus-5-5" and sent["front"]["effort"] == "medium"
    assert sent["front"]["timeout"] == jsl_scan.READ_TIMEOUT_S
    for strip in sent["front"]["files"][:3] + sent["back"]["files"]:
        w, h = _size(strip)
        assert w == 1920  # a 960 px wide photo goes twice as large ...
        assert max(w, h) <= 2576 and w * h <= jsl_scan.TILES_ENLARGED.pixels * 1.01  # ... within what the model sees
    assert [_size(p) for p in sent["dates"]] == [(960, 1280), (960, 1280)]  # the dates read: upright, front first
    assert sent["dates"][1] is BACK


def test_only_a_front_photo_means_no_back_read(monkeypatch):
    sent = _capture(monkeypatch, lambda pages: jsl_scan.Sorted(list(pages), [], [], [0]))
    _, back, _ = asyncio.run(jsl_scan.read_permit([BACK], today="2026-12-17", plant_name="JSL"))
    assert back == {"isBackSide": False} and "back" not in sent
    assert jsl_scan.normalise_back(back)["present"] is False


def test_unsorted_photos_go_to_both_reads_as_before(monkeypatch):
    sent = _capture(monkeypatch, lambda pages: None)
    asyncio.run(jsl_scan.read_permit([BACK, BACK], today="2026-12-17", plant_name="JSL"))
    assert len(sent["back"]["files"]) == 6 and len(sent["front"]["files"]) == 8
    assert sent["back"]["labels"][0] == "Photo 1 of 2, top third:"


def test_a_photo_the_sort_could_not_place_goes_to_the_back_read(monkeypatch):
    sent = _capture(monkeypatch, lambda pages: jsl_scan.Sorted([pages[0]], [], [pages[1]], [0, 0]))
    asyncio.run(jsl_scan.read_permit([BACK, BACK], today="2026-12-17", plant_name="JSL"))
    assert sent["back"]["labels"][0] == "Photo 1 of 1, top third:" and len(sent["front"]["files"]) == 5


def test_closing_from_the_paper_reads_the_front_only(monkeypatch):
    sent = _capture(monkeypatch, lambda pages: jsl_scan.Sorted([pages[0]], [], [], [0]))
    asyncio.run(jsl_scan.read_front([BACK], today="2026-12-17", plant_name="JSL"))
    assert "back" not in sent and len(sent["front"]["files"]) == 5


def test_an_empty_setting_is_the_old_read(monkeypatch):
    monkeypatch.setattr("app.core.config.get_settings",
                        lambda: SimpleNamespace(ptw_scan_jsl_model=" ", ptw_scan_jsl_effort="medium"))
    assert jsl_scan.reader() == (None, None)
    monkeypatch.setattr("app.core.config.get_settings",
                        lambda: SimpleNamespace(ptw_scan_jsl_model="claude-sonnet-5-5", ptw_scan_jsl_effort=""))
    assert jsl_scan.reader() == ("claude-sonnet-5-5", "medium")
    assert jsl_scan.tile_size(None) == jsl_scan.TILES
    assert jsl_scan.tile_size("claude-haiku-5-5") == jsl_scan.TILES_ENLARGED_1568

    async def no_sort(*_):  # the old read never sorts
        raise AssertionError("sorted")

    sent = {}

    async def fake_extract(files, *, system, model, effort, **_):
        sent[system == jsl_scan.FRONT_SYSTEM] = (len(files), model, effort)
        return {}, "vision"

    async def no_dates(pages, *, today):
        return None

    monkeypatch.setattr(jsl_scan, "reader", lambda: (None, None))
    monkeypatch.setattr(jsl_scan, "sort_pages", no_sort)
    monkeypatch.setattr(base, "extract", fake_extract)
    monkeypatch.setattr(jsl_scan.jsl_dates, "read_dates", no_dates)
    asyncio.run(jsl_scan.read_permit([BACK, FRONT_SIDEWAYS], today="2026-12-17", plant_name="JSL"))
    # 3 strips of the portrait photo + the sideways one whole (+ 2 enlarged parts for the front), old model.
    assert sent == {True: (6, None, None), False: (4, None, None)}


# ── the call with an effort level ──────────────────────────────────────────
def test_a_read_with_effort_gets_room_to_think_and_the_refusal_fallback(monkeypatch):
    fake = _Beta(['{"isPermit": true}', '{"isPermit": true}'])
    monkeypatch.setattr("app.services.ai.anthropic_client._get_client", lambda: fake)
    f = base.ScanFile("a.jpg", "image/jpeg", _jpeg(300, 400))
    data, _ = asyncio.run(base.extract([f], today="2026-12-17", plant_name=None, max_tokens=3600,
                                       model="claude-opus-5-5", effort="medium", timeout_s=75.0))
    call = fake.calls[0]
    assert data == {"isPermit": True} and call["model"] == "claude-opus-5-5"
    assert call["output_config"] == {"effort": "medium"} and call["max_tokens"] == base.THINKING_MAX_TOKENS
    assert call["betas"] == ["server-side-fallback-2026-07-01"] and call["extra_body"] == {"fallbacks": "default"}
    assert fake.options[0]["timeout"] == 75.0
    asyncio.run(base.extract([f], today="2026-12-17", plant_name=None, model="claude-haiku-5-5", effort="low"))
    assert "betas" not in fake.calls[1] and fake.calls[1]["output_config"] == {"effort": "low"}
