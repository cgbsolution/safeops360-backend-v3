# SafeOps Vision Edge Agent

The Edge Agent is the on-site component of SafeOps Vision. It reads the plant's CCTV streams and
detects safety violations against the zones and rules published from SafeOps360. It blurs faces
**on site**, and sends events plus blurred evidence to the SafeOps360 API over outbound HTTPS. It
opens no inbound ports and keeps working, queueing locally, when the server or the internet is
unreachable.

```
camera/NVR --RTSP/ONVIF--> ingest -> sample (1-10 fps) -> detect (ONNX) -> track (ByteTrack-style)
   -> zones/rules -> episode -> face blur -> keyframe/clip/thumb -> SQLite queue -> HTTPS uplink
```

- **Contract:** `safeops_360/docs/vision/ARCHITECTURE.md` §4.
- **Install and sizing:** `safeops_360/docs/vision/EDGE_INSTALL_GUIDE.md`.
- **Licences:** `safeops_360/docs/vision/MODEL_LICENSES.md`.

This package must not import the backend's `app` package. It speaks only the HTTP contract.

## Modules

| Module | What it does |
|---|---|
| `config_sync` + `config_model` | Pulls `GET /edge/config?have=N` at start and every `configPollSec`, validates the whole payload, applies it atomically, and caches the last good config on disk. It runs on the cache when offline. |
| `ingest` | One worker thread per camera. Decodes with PyAV/FFmpeg (RTSP over TCP), reconnects with jittered backoff, and only converts frames it needs (samples and the clip ring). |
| `onvif` + `streams` | WS-Discovery, plus GetCapabilities / GetProfiles / GetStreamUri with a WS-Security digest. The stream table maps `streamRef` to URL and credentials, Fernet-encrypted under a gateway key; it never leaves the gateway. |
| `detector` + `models/` | The `Detector` interface (`load`, `infer`), run on ONNX Runtime (TensorRT, then CUDA, then CPU). The registry is keyed `model_id@version` with a SHA-256 check. Base model: YOLOX. A PPE slot takes site-supplied models. |
| `tracker` | ByteTrack-style tracker, written for this project: Kalman filter, two-stage association, Hungarian matching, buffered IoU for low fps. Gives a stable `track_id` per camera. |
| `zones` | Shapely polygons in normalised coordinates. "In zone" means the foot point (bottom-centre of the box) is inside. Two-point calibration gives metres. |
| `rules` + `schedule` | All 12 edge rules, plus the episode state machine (dwell, ratio, cooldown, maximum episode length, early flush for escalating rules) and plant-local schedules. |
| `privacy` | YuNet face blur and optional full-body blur, both on a copy, before any write. Fails closed. |
| `evidence` | 20 s in-memory ring buffer, best keyframe, annotated copy, thumbnail, and a VP8/WebM clip (5 s before and after, at most 20 s). |
| `store` + `uplink` + `transport` | SQLite store-and-forward. Batched idempotent events, multipart evidence, jittered backoff, TLS with optional certificate pinning, and the token in a header only. |
| `native_events` | ONVIF PullPoint and the Hikvision ISAPI `alertStream`, both mapped to `NVR_NATIVE_EVENT`. |
| `health` | 60 s heartbeat (contract shape plus rule capabilities), SNAPSHOT/PATROL_FRAME commands, token rotation, and the local health file. |
| `license` | Vendored offline Ed25519 licence verifier and the degradation ladder. |
| `bench`, `replay`, `cli`, `main` | Sizing bench, replay harness, the `edge-agent` command, and the runtime. |

## Install

**Production** runs in a container. `docker-compose.edge.yml` covers one gateway; the full
procedure is in EDGE_INSTALL_GUIDE.md.

```bash
REGISTRY=registry.example.com/safeops TAG=1.0.0 VARIANT=cpu scripts/build_image.sh   # build only, never pushes
mkdir license && cp /path/to/licence.lic license/
docker compose -f docker-compose.edge.yml run --rm edge-agent enrol --api https://<backend-host> --code VEC-XXXX-XXXX-XXXX
docker compose -f docker-compose.edge.yml run --rm edge-agent streams add --ref bay4-north \
    --url 'rtsp://user:pass@10.0.0.5:554/Streaming/Channels/101'
docker compose -f docker-compose.edge.yml up -d
docker compose -f docker-compose.edge.yml run --rm edge-agent status
```

**Development** runs from source (Python 3.11+; this repo uses 3.12):

```bash
python -m venv .venv && .venv/Scripts/python -m pip install -e .[dev]     # Linux: .venv/bin/python
.venv/Scripts/python -m edge_agent models fetch          # YOLOX-s, YOLOX-tiny, YuNet into .data/models (SHA-256 pinned)
.venv/Scripts/python -m edge_agent --help
```

Data lives in `EDGE_AGENT_DATA_DIR`: `/data` in the container, `./.data` from source. The layout
is:

| Path | Contents |
|---|---|
| `config/current.json` | last good config |
| `queue/uplink.sqlite3` | store-and-forward queue |
| `spool/` | blurred evidence files |
| `models/` | model store |
| `secrets/device.json` | device token (0600) |
| `secrets/gateway.key` | Fernet key |
| `secrets/streams.sqlite3` | encrypted stream table |
| `license/licence.lic` | signed licence |
| `state/licence_clock.json` | licence clock high-water mark |
| `health.json` | local health file |

The other environment variables are documented in `edge_agent/settings.py`.

## Enrolment

1. In SafeOps360, go to **SafeOps Vision → Gateways → Register gateway**. It shows a one-time code
   `VEC-…`, which expires after 24 h.
2. On the gateway, run `edge-agent enrol --api https://<backend-origin> --code VEC-…`. This swaps
   the code for a device token (`vgt_…`) and stores it in `secrets/device.json` with 0600
   permissions. On Windows the permissions are best effort; Linux is the supported platform.
3. Start the agent. It pulls its config, starts the cameras and heartbeats every 60 s.

Rotation and revocation:

- **Rotation is automatic:** when a heartbeat response says `rotateToken: true`, the agent calls
  `/edge/rotate` and stores the new token atomically.
- **After revocation, re-enrol** with a new code:
  `edge-agent enrol --force --api … --code VEC-…`.

## Adding cameras

1. **Find the camera.** Run `edge-agent discover` (ONVIF WS-Discovery). It needs the camera LAN's
   multicast, so in a container use `--network host`.
2. **Store the stream on the gateway**, under the same opaque `streamRef` the camera has in
   SafeOps360. Either give the URL:
   ```
   edge-agent streams add --ref bay4-north --url 'rtsp://user:pass@10.0.0.5:554/...'
   ```
   or resolve it through ONVIF:
   ```
   edge-agent streams add --ref bay4-north --onvif 10.0.0.5 --username admin --password '…' [--profile 0|<token>|<name>]
   ```
   `edge-agent streams list` shows the table with credentials masked. Credentials are never sent
   to the server, which only ever sees `streamRef`.
3. **Configure the camera in SafeOps360:**
   1. Create the camera with that `streamRef`.
   2. Draw zones on the blurred snapshot (the agent answers SNAPSHOT commands).
   3. Bind rules.
   4. Publish the config.
4. **Check it in the heartbeat or `edge-agent status`.** The camera should show
   `online: true`, `fps` close to `sampleFps`, and a rising `framesProcessed`.

## Rules on the edge

All of the following run on the edge. The thresholds come from each binding. Each rule needs the
model classes shown; a rule whose classes are not installed reports `UNAVAILABLE` in
`capabilities.rules` and never fires.

| Rule | Needs | Edge logic |
|---|---|---|
| PPE_HELMET_MISSING / PPE_VEST_MISSING | PPE model (`no_helmet` / `no_vest`) | The foot is in the zone, and a `no_*` box associated with the person covers at least `minFrameRatio` of the frames over the dwell. |
| ZONE_INTRUSION | base | The foot point of a target class (`params.targets`) is in a RESTRICTED zone. |
| VEHICLE_PERSON_PROXIMITY | base | Ground distance from the person's foot to the vehicle's bottom edge is under `proximityM` (two-point calibration) or `proximityPx` (uncalibrated). It also fires when the person is in the lane while a vehicle moves in it. `severityHint: HIGH` below `highBelowM`. |
| PEDESTRIAN_OFF_WALKWAY | base | The foot is outside the lane polygon (optionally only inside `params.scopePolygon`). |
| EXIT_BLOCKED | base (`object`/`vehicle`) | A stationary box covers at least `overlapPct` of the keep-clear zone. |
| PERSON_DOWN | base | Box aspect ratio (w/h, in pixels) of at least `aspectRatioMin`, and stationary. |
| SMOKE_FIRE | PPE model (`smoke`/`fire`) | The class persists. |
| HOT_WORK_NO_PERMIT | PPE model (`fire`/`welding_arc`/`sparks`) | Flame or sparks touch a HOT_WORK_AREA (edge part only; the server checks permits). |
| WORK_AT_HEIGHT_NO_HARNESS | PPE model (`harness`) | The person is in a HEIGHT_WORK_AREA with no harness. |
| PHONE_NEAR_MACHINERY | PPE model (`phone`) | A phone is associated with a person in the zone. |
| GUARD_ZONE_ENTRY_NO_LOTO | base | A person is in a MACHINE_GUARD zone (edge part only; the server checks LOTO). |
| NVR_NATIVE_EVENT | NVR/camera analytics | Comes from `native_events`, not the frame engine. |

**Episodes.** There is one episode per (track, rule, zone):

- **Dwell:** the run must last `dwellSec` with at least `minTrackFrames` frames, and the hit share
  over the trailing window must reach `minFrameRatio` (default 0.8; 0.6 for the PPE rules).
- **Release:** the episode closes when there has been no hit for `releaseSec`.
- **Cooldown:** after that, `cooldownSec` applies before that track can open the episode again.
- **Maximum length:** an episode longer than `maxEpisodeSec` (60 s) is closed and continued at once
  in a new episode, with no dwell and no cooldown. A long violation therefore becomes several
  consecutive episodes, which the server merges.
- **Schedules:** `activeSchedule` uses plant-local days (ISO 1 = Monday) and time windows. A window
  that crosses midnight belongs to the day it starts on.

**Event timing.** Each episode is uplinked **once, when it closes**. The contract has no event
update, so `startedAt` is the first hit of the qualifying window and `endedAt` the last hit.
PERSON_DOWN and SMOKE_FIRE close their first segment the moment they open, so real-time escalation
is never delayed.

**Idempotency key:** `{gatewayId}:{cameraId}:{episodeUuid}`.

**Payload additions.** The payload also carries `bindingId`, `episodeSeq`, `continuesEpisode` and
`closeReason`, and, per rule, `severityHint`, `laneConflict`, `vehicleTrackId`, `overlapShare` and
`aspectRatio`.

## Privacy

Every keyframe, clip frame and snapshot is blurred **before** it is written to disk or queued.
The unblurred 20 s ring buffer exists only in memory. Every artifact's `meta` carries
`blurApplied: true` and `blurModelVersion`.

**If blurring fails, the evidence is dropped and the event is still sent, as metadata only.**
Blurring fails when the model is missing or corrupt, or when it raises an error. The uplink also
refuses any queued item without `blurApplied: true`.

There is no face recognition, no embeddings and no re-identification. `fullBodyBlur` on a camera or
zone blurs whole person boxes.

## Licence and the degradation ladder

The licence file is `EDGE_AGENT_LICENSE_FILE` (default `/data/license/licence.lic`). It is the
platform's offline Ed25519 licence, verified with the embedded public key. Clock rollback is
defeated by a persisted high-water mark.

| State | Detection on site | Uplink |
|---|---|---|
| ACTIVE, EXPIRING_SOON | runs | everything |
| GRACE | runs | everything; state in heartbeat and health |
| EXPIRED_LOCKED, INVALID, MISSING | **still runs** (detect, track, blur, evidence, queue) | heartbeat plus **PERSON_DOWN and SMOKE_FIRE** only. Everything else is held in the queue (the cap evicts old evidence, never events) and drains once a valid licence is installed. Commands are answered FAILED. |

Check it with `edge-agent license`.

## Models

```
edge-agent models list | verify
edge-agent models fetch [--model yolox_nano@0.1.1rc0] [--all]
edge-agent models install --file site_ppe.onnx --role ppe --classes head:no_helmet,helmet,vest,no_vest \
    --license "Apache-2.0 code; weights + data owned by <client>, reviewed <date>" [--format yolox|xyxysc|rtdetr]
```

The default base model is `yolox_s@0.1.1rc0` on GPU and `yolox_tiny@0.1.1rc0` on CPU. Override it
with `EDGE_AGENT_BASE_MODEL`.

No PPE model ships: none of the candidates passed the licence review (see MODEL_LICENSES.md). Until
one is installed, the PPE rules are `UNAVAILABLE`. `models install` refuses copyleft licence text
and Ultralytics-exported ONNX files.

## Bench (sizing)

```
edge-agent bench --find-max --fps 3                       # sustainable stream count on this box
edge-agent bench --streams 8 --fps 3 --decode --source-fps 25 --json bench.json
```

The bench runs the real pipeline: shared batching detector, tracker, rules and the clip ring
buffer. It reports per-stage latency (mean and p95), inference utilisation, CPU and RAM. A trial is
sustainable when every stream reaches at least 95% of the target fps. Gateway sizing in the install
guide comes from this tool.

## Replay

```
python -m edge_agent.replay --video bay4.mp4 --config fixture.json --out events.jsonl [--speed 10] [--evidence-dir ev/]
```

Replay runs the full pipeline on a recorded file with no network, and writes:

- the events it would have uplinked, to `events.jsonl`;
- the evidence `meta` manifests, to `events.evidence.jsonl`.

Use it to tune bindings on a client's sample footage before go-live. `--config` takes the config
payload, so you can copy it from the **Publish config** preview.

## Tests

```
.venv/Scripts/python -m pytest              # ~1 min; builds the synthetic fixtures on first run
```

| Area | What the tests cover |
|---|---|
| Unit | zones (foot point), schedules (including midnight wrap), the episode state machine, proximity calibration maths, the tracker |
| Store-and-forward | a local fake HTTPS backend is killed, events are generated, the backend is restored with one lost reply, and every event must be delivered exactly once, with the server counting the duplicates |
| Privacy | blur-failure drops evidence but sends the event; `blurApplied` is set in meta; queue eviction never drops events |
| Platform | licence ladder, config cache, stream table, ONVIF and native events |
| Golden | four synthetic fixture videos through the replay harness (`tests/fixtures/README.md`) |
| Optional | real YOLOX on a fixture frame (skipped without weights) |
| End to end | the real `Agent` against the fake backend |

The tests never contact a real backend or database.

## Packaging (protected code)

`docker/Dockerfile.cpu` and `docker/Dockerfile.cuda` are multi-stage builds:

1. **LGPL-only FFmpeg**, built from the pinned source.
2. **PyAV from source.** The PyPI wheel bundles GPL x264/x265, so it is not used.
3. **Every `edge_agent` module compiled with Cython** (`setup_protect.py`, including package
   `__init__` files; the test-only `edge_agent/testing` package is excluded).
4. **Optional `--target test`**, which runs the pytest suite against the compiled modules.
5. **Runtime.** This stage contains only the `.so` modules, the third-party venv, the FFmpeg shared
   libraries, the baked weights and licence notices. It runs as non-root uid 10001, with a
   HEALTHCHECK. The entry point is a one-line `python -c` import of the compiled CLI.

`docker/check_image.sh` fails the build if any `edge_agent` `.py`, `.pyc` or `.c` file is present,
or if a GPL codec library is. `scripts/build_image.sh` builds and never pushes.

## Troubleshooting

| Symptom | Check |
|---|---|
| `gateway not enrolled` in the logs | Run `enrol`. The code is single-use and expires after 24 h. |
| `device token rejected (401)` | The gateway was revoked, or the token rotated elsewhere. Re-enrol with `--force` and a new code. |
| Camera `online: false`, `STREAM_REF_UNKNOWN` | `streams add --ref <the camera's streamRef>`. |
| Camera `online: false`, connection errors | Can the gateway reach the RTSP port? Try the ONVIF `--profile` sub-stream. The decode error count is in heartbeat `decodeErrors`. |
| `fps` well below `sampleFps` | The gateway is overloaded: run `bench`, lower `sampleFps`, use `yolox_tiny`, or add a GPU. |
| Rule shows UNAVAILABLE | The rule's classes are not installed (PPE). See `models list`. |
| Events but no evidence | Face model missing or corrupt (`models verify`, `health.json` `uplink.modelErrors` / `blurFailures`). Evidence is dropped by design when blurring is impossible. |
| Queue growing | Server unreachable (`health.json` `uplink.lastError`), TLS pin mismatch (`PinMismatch`), or a locked licence (`restrictedToRules`). |
| `refusing plain http://` | The API must be HTTPS. `EDGE_AGENT_ALLOW_INSECURE_HTTP=1` exists for local tests only. |
| Self-signed on-prem server | `EDGE_AGENT_PIN_SHA256=<sha256 of the server cert>` and `EDGE_AGENT_TLS_VERIFY=pin-only`. |
