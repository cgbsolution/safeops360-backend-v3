# Golden-test fixtures

## Source

All four fixture videos are **synthetic**. `make_fixtures.py` draws them frame by frame with
OpenCV primitives: grey background, stick figures (filled rectangles, lines and a plain disc for a
head, with no facial features), coloured rectangles for vehicles and boxes. No photographs, no real
people, nothing downloaded from the internet. The output is deterministic (fixed seeds), so
regenerating gives byte-identical sidecars.

```
python tests/fixtures/make_fixtures.py              # writes tests/fixtures/generated/ (gitignored)
```

The tests build the fixtures automatically when `generated/` is missing.

| Scene | Length | What happens | Expected events |
|---|---|---|---|
| `helmet` | 160 s | Worker A, no helmet, enters a PPE zone at ~2 s and stays until ~148 s. Worker B, wearing a helmet, walks through the zone from 45 s to 60 s. | 3 × `PPE_HELMET_MISSING` for A: two `MAX_LENGTH` episodes of 60 s, then one `ENDED`. Nothing for B. |
| `intrusion` | 45 s | Person A walks along the bottom, always outside the restricted zone. Person B enters at ~7 s, leaves at ~21 s, and re-enters from 29 s to 37 s, inside the 300 s cooldown. | 1 × `ZONE_INTRUSION` (7 s to 21 s). The re-entry is suppressed. |
| `proximity` | 45 s | A person stands next to a forklift lane. A vehicle passes about 1.1 m from them (two-point calibration, 8 m over 0.4 of the frame width), then passes again inside the cooldown. | 1 × `VEHICLE_PERSON_PROXIMITY`, `distanceM` ≈ 1.06, `severityHint` HIGH. |
| `exit` | 65 s | A person carries a box into an exit keep-clear zone (2 s to 8 s) and leaves it there until 50 s. | 1 × `EXIT_BLOCKED` (≈ 17.7 s to 49.7 s, once stationary). `objectClass` is `suitcase`. |

## Files

- `configs/<scene>.json` is the config payload, shaped like `GET /edge/config`, plus a `replay`
  block (`startAt`, `cameraId`).
- `generated/<scene>.webm` is the VP8/WebM video, 640×360 at 6 fps, written with the agent's own
  non-GPL clip encoder.
- `generated/<scene>.detections.json` is the ground-truth sidecar: per-frame boxes (with small
  seeded jitter and about 4% dropped detections, like a real detector). The test-only
  `FixtureDetector` reads it, and refuses to load unless `EDGE_AGENT_ALLOW_FIXTURE_DETECTOR=1`.
- `golden/<scene>.events.jsonl` holds the expected events, exactly as the agent would uplink them.

## Comparing and updating

`tests/test_golden.py` runs each scene through the replay harness.

- **Exact:** the number of events, plus rule, zone, camera, source, episode sequence, close reason
  and object class.
- **Within tolerance:** `startedAt` and `endedAt` ±1 s, `peakConfidence` ±0.05, `distanceM` ±0.25 m,
  `framesCount` ±5.
- **Evidence:** every event must have KEYFRAME, KEYFRAME_ANNOTATED, THUMB and CLIP, each with
  `blurApplied: true`.

After an intended behaviour change, regenerate the golden files and review the diff:

```
EDGE_AGENT_UPDATE_GOLDEN=1 pytest tests/test_golden.py
```
