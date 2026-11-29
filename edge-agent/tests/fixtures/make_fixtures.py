"""Generate the four synthetic golden-test fixtures (videos + ground-truth detection sidecars).

    python tests/fixtures/make_fixtures.py [--out tests/fixtures/generated]

Everything is DRAWN with OpenCV (stick figures, rectangles): no photographs, no real people,
nothing downloaded. Output is deterministic (fixed seeds). Videos are VP8/WebM written with the
agent's own (non-GPL) clip encoder; sidecars list per-frame detections for the test-only
FixtureDetector.

Scenes (640x360, 6 fps):
  helmet     - a worker without a helmet stays in a PPE zone for ~140 s (spans 3 max-length
               episodes); a second worker WITH a helmet walks through (must not fire).
  intrusion  - one person walks outside a restricted zone; another enters it for 12 s, leaves,
               and re-enters inside the cooldown (must be suppressed).
  proximity  - a vehicle passes within ~1.1 m of a standing person (calibrated), then passes
               again inside the cooldown.
  exit       - a person carries a box into an exit keep-clear zone, leaves it there ~40 s, then
               it is removed.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from pathlib import Path

import cv2
import numpy as np

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
sys.path.insert(0, str(ROOT))

W, H, FPS = 640, 360, 6.0


def _rng(seed):
    return np.random.default_rng(seed)


def draw_background(img, seed=0):
    img[:] = (88, 92, 96)
    cv2.rectangle(img, (0, int(H * 0.45)), (W, H), (70, 74, 78), -1)  # floor
    for x in range(0, W, 80):
        cv2.line(img, (x, int(H * 0.45)), (x - 60, H), (80, 84, 88), 1)
    return img


def draw_person(img, bbox, helmet=False, lying=False):
    x1, y1, x2, y2 = [int(v) for v in (bbox[0] * W, bbox[1] * H, bbox[2] * W, bbox[3] * H)]
    w, h = x2 - x1, y2 - y1
    if lying:
        cv2.rectangle(img, (x1 + w // 5, y1 + h // 4), (x2, y2 - h // 4), (60, 120, 200), -1)
        cv2.circle(img, (x1 + w // 8, (y1 + y2) // 2), max(3, h // 4), (150, 170, 200), -1)
        return
    head_r = max(3, w // 4)
    cx = (x1 + x2) // 2
    hy = y1 + head_r
    cv2.rectangle(img, (x1 + w // 6, y1 + 2 * head_r), (x2 - w // 6, y1 + int(h * 0.62)), (60, 120, 200), -1)  # torso
    cv2.line(img, (cx - w // 6, y1 + int(h * 0.62)), (x1 + w // 5, y2), (40, 60, 90), max(2, w // 8))  # legs
    cv2.line(img, (cx + w // 6, y1 + int(h * 0.62)), (x2 - w // 5, y2), (40, 60, 90), max(2, w // 8))
    cv2.circle(img, (cx, hy), head_r, (150, 170, 200), -1)  # head (plain disc; no facial features)
    if helmet:
        cv2.ellipse(img, (cx, hy - head_r // 3), (head_r + 2, head_r), 0, 180, 360, (0, 220, 255), -1)


def draw_vehicle(img, bbox):
    x1, y1, x2, y2 = [int(v) for v in (bbox[0] * W, bbox[1] * H, bbox[2] * W, bbox[3] * H)]
    cv2.rectangle(img, (x1, y1), (x2, y2 - (y2 - y1) // 5), (40, 90, 200), -1)
    r = max(3, (y2 - y1) // 6)
    cv2.circle(img, (x1 + r * 2, y2 - r), r, (20, 20, 20), -1)
    cv2.circle(img, (x2 - r * 2, y2 - r), r, (20, 20, 20), -1)


def draw_box(img, bbox):
    x1, y1, x2, y2 = [int(v) for v in (bbox[0] * W, bbox[1] * H, bbox[2] * W, bbox[3] * H)]
    cv2.rectangle(img, (x1, y1), (x2, y2), (40, 80, 140), -1)
    cv2.line(img, (x1, y1), (x2, y2), (30, 60, 110), 2)
    cv2.line(img, (x2, y1), (x1, y2), (30, 60, 110), 2)


def jitter(rng, b, amt=0.003):
    j = rng.normal(0, amt, 4)
    return [float(min(1.0, max(0.0, v + d))) for v, d in zip(b, j)]


def person_box(fx, fy, h=0.34, ar=0.38):
    """Box from foot point (normalised) and height (fraction of frame height)."""
    w = h * H * ar / W
    return [fx - w / 2, fy - h, fx + w / 2, fy]


def head_box(pb):
    x1, y1, x2, y2 = pb
    w = x2 - x1
    return [x1 + w * 0.2, y1, x2 - w * 0.2, y1 + (y2 - y1) * 0.18]


def lerp(a, b, u):
    return a + (b - a) * min(1.0, max(0.0, u))


# ------------------------------------------------------------------ scenes ---------------------
def scene_helmet(t, rng):
    objs = []
    # worker A, no helmet: walks in from the left (t 0..5), stays in the zone, drifts slowly, leaves at 145..150
    if t <= 152:
        if t < 5:
            fx = lerp(0.05, 0.30, t / 5)
        elif t < 145:
            fx = 0.30 + 0.05 * math.sin(t / 9)
        else:
            fx = lerp(0.30, 0.02, (t - 145) / 5)
        fy = 0.82
        pb = person_box(fx, fy)
        objs.append(("person", pb, False, {"no_helmet": 0.78 + 0.08 * math.sin(t)}))
    # worker B with a helmet walks through the zone 20..60
    if 20 <= t <= 60:
        fx = lerp(0.95, 0.55, (t - 20) / 40)
        pb = person_box(fx, 0.88)
        objs.append(("person", pb, True, {"helmet": 0.85}))
    return objs


def scene_intrusion(t, rng):
    objs = []
    # A walks along the bottom-left, never in the zone
    fx = 0.05 + (t / 45.0) * 0.4
    objs.append(("person", person_box(fx, 0.95, h=0.30), False, {}))
    # B: outside (0..6) -> walks in (6..8) -> inside (8..20) -> out (20..22) -> away -> back inside 30..36 -> out
    if t < 6:
        fx = 0.45
    elif t < 8:
        fx = lerp(0.45, 0.75, (t - 6) / 2)
    elif t < 20:
        fx = 0.75 + 0.02 * math.sin(t)
    elif t < 22:
        fx = lerp(0.75, 0.45, (t - 20) / 2)
    elif t < 28:
        fx = 0.45
    elif t < 30:
        fx = lerp(0.45, 0.75, (t - 28) / 2)
    elif t < 36:
        fx = 0.75
    elif t < 38:
        fx = lerp(0.75, 0.45, (t - 36) / 2)
    else:
        fx = 0.45
    objs.append(("person", person_box(fx, 0.80), False, {}))
    return objs


def scene_proximity(t, rng):
    objs = [("person", person_box(0.50, 0.80, h=0.30), False, {})]
    # vehicle: pass 1 left->right t 0..12 (x1 from -0.2 to 0.8), pass 2 right->left t 30..42
    vw = 0.20
    if t <= 12:
        x1 = -0.20 + t * (1.0 / 12)
    elif 30 <= t <= 42:
        x1 = 0.80 - (t - 30) * (1.0 / 12)
    else:
        x1 = None
    if x1 is not None:
        vb = [max(0.0, x1), 0.70, min(1.0, x1 + vw), 0.90]
        if vb[2] - vb[0] > 0.04:
            objs.append(("vehicle", vb, False, {}))
    return objs


def scene_exit(t, rng):
    objs = []
    # person carries a box from the left into the exit zone (t 2..8), leaves (8..14)
    if 2 <= t <= 14:
        if t < 8:
            fx = lerp(0.20, 0.70, (t - 2) / 6)
        else:
            fx = lerp(0.70, 0.30, (t - 8) / 6)
        objs.append(("person", person_box(fx, 0.85), False, {}))
    if 2 <= t < 50:
        if t < 8:
            bx = lerp(0.24, 0.74, (t - 2) / 6)
        else:
            bx = 0.74
        objs.append(("object", [bx, 0.66, bx + 0.14, 0.90], False, {"label": "suitcase"}))
    return objs


SCENES = {
    "helmet": (scene_helmet, 160.0, 11),
    "intrusion": (scene_intrusion, 45.0, 12),
    "proximity": (scene_proximity, 45.0, 13),
    "exit": (scene_exit, 65.0, 14),
}


def render(name: str, out_dir: Path) -> tuple[Path, Path]:
    from edge_agent.evidence import encode_clip, pick_encoder

    fn, dur, seed = SCENES[name]
    rng = _rng(seed)
    frames_meta = []
    imgs = []
    n = int(dur * FPS)
    classes = {"person", "vehicle", "object", "no_helmet", "helmet"}
    for i in range(n):
        t = i / FPS
        img = np.zeros((H, W, 3), np.uint8)
        draw_background(img)
        dets = []
        for cls, box, helmet, extra in fn(t, rng):
            if cls == "person":
                draw_person(img, box, helmet=helmet)
            elif cls == "vehicle":
                draw_vehicle(img, box)
            else:
                draw_box(img, box)
            if rng.random() < 0.04:  # occasional missed detection, like a real detector
                continue
            jb = jitter(rng, box)
            conf = float(np.clip(rng.normal(0.86, 0.04), 0.55, 0.99))
            dets.append({"cls": cls, "conf": round(conf, 3), "bbox": [round(v, 4) for v in jb],
                         **({"label": extra["label"]} if "label" in extra else {})})
            for ppe in ("no_helmet", "helmet"):
                if ppe in extra:
                    dets.append({"cls": ppe, "conf": round(float(extra[ppe]), 3),
                                 "bbox": [round(v, 4) for v in head_box(jb)]})
        frames_meta.append({"i": i, "t": round(t, 4), "dets": dets})
        imgs.append(img)
    out_dir.mkdir(parents=True, exist_ok=True)
    enc = pick_encoder(["libvpx"])
    if enc is None:
        raise SystemExit("libvpx encoder not available in this FFmpeg build")
    vpath = out_dir / f"{name}.webm"
    vpath.write_bytes(encode_clip(imgs, FPS, enc, bitrate=600_000))
    spath = out_dir / f"{name}.detections.json"
    spath.write_text(json.dumps({"fps": FPS, "width": W, "height": H, "scene": name,
                                 "classes": sorted(classes), "frames": frames_meta}), "utf-8")
    return vpath, spath


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", type=Path, default=HERE / "generated")
    ap.add_argument("--scene", action="append")
    a = ap.parse_args(argv)
    for name in a.scene or SCENES:
        v, s = render(name, a.out)
        print(f"{name}: {v} ({v.stat().st_size} bytes), {s}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
