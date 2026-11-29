"""Detection events → reviewable candidates (docs/vision/ARCHITECTURE.md §7).

`ingest()` runs INLINE in the edge ingest transaction (hooks.on_events_ingested):
for each accepted event, attach it to the open candidate for (camera, zone, rule)
inside the merge window, or open a new one — with its PTW/LOTO context, its
template draft and, for escalating rules, the first escalation notification, all
in the same transaction as the raw event.

Merge maths (pure, tested in tests/test_vision_pipeline_aggregator.py):
  • the window is the binding's mergeWindowSec, else VisionSettings.mergeWindowSec;
  • an event joins a candidate when its interval is within `window` of the
    candidate's [firstSeenAt, lastSeenAt] on either side — `startedAt − window ≤
    lastSeenAt` (the contract's forward rule) AND `endedAt + window ≥ firstSeenAt`
    (so a store-and-forward event from an hour earlier does not glue onto a
    candidate it never overlapped). A gap equal to the window is inside;
  • late events use event time, never receive time; an event earlier than
    firstSeenAt extends the candidate backwards;
  • different track ids in the same zone and window stay ONE candidate ("3 people
    without helmets between 10:02 and 10:09"), with the distinct track count.

`close_idle()` (the 60 s tick) stops candidates accepting events once the window
has passed with nothing new, then runs the gated auto-promotion and assigns
evidence retention for the terminal ones.
"""

from __future__ import annotations

import hashlib
import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError

from app.models.vision import (
    CANDIDATE_REVIEWABLE,
    CANDIDATE_TERMINAL,
    VisionCamera,
    VisionCandidate,
    VisionCandidateEvent,
    VisionDetectionEvent,
    VisionEvidence,
    VisionReview,
    VisionRuleBinding,
    VisionRuleDef,
    VisionZone,
)
from app.services.vision import context as context_svc
from app.services.vision import templates
from app.services.vision.templates import as_utc

log = logging.getLogger("safeops360.vision.aggregator")

# A closed candidate never reopens, so the close-out waits this long after the
# candidate was last touched — room for a store-and-forward backlog arriving in
# several batches seconds apart to land on the candidate it belongs to.
CLOSE_GRACE_SEC = 120
PRIMARY_KINDS = ("KEYFRAME", "KEYFRAME_ANNOTATED")


# ── pure merge maths ─────────────────────────────────────────────────────────
@dataclass
class CandState:
    first: datetime
    last: datetime
    event_count: int = 0
    track_keys: list[str] = field(default_factory=list)
    peak: float | None = None
    max_track_count: int = 1

    @property
    def distinct_tracks(self) -> int:
        return max(len(set(self.track_keys)), self.max_track_count, 1 if self.event_count else 0)


@dataclass(frozen=True)
class EventLite:
    started: datetime
    ended: datetime | None = None
    track_id: str | None = None
    episode: str | None = None
    track_count: int = 1
    peak: float | None = None


def track_key(ev: EventLite) -> str:
    return str(ev.track_id) if ev.track_id not in (None, "") else f"ep:{ev.episode or '?'}"


def within_window(first: datetime, last: datetime, ev_start: datetime, ev_end: datetime | None,
                  window_sec: float) -> bool:
    """True when the event is within the merge window of the candidate's span
    (inclusive at exactly `window_sec`)."""
    w = timedelta(seconds=float(window_sec))
    first, last, ev_start = as_utc(first), as_utc(last), as_utc(ev_start)
    ev_end = as_utc(ev_end) or ev_start
    return ev_start - w <= last and ev_end + w >= first  # type: ignore[operator]


def choose_candidate(open_states: list[tuple[Any, CandState]], ev: EventLite, window_sec: float) -> Any | None:
    """The open candidate this event joins (the most recently seen one in
    window), or None for a new candidate."""
    hits = [(key, st) for key, st in open_states if within_window(st.first, st.last, ev.started, ev.ended, window_sec)]
    if not hits:
        return None
    return max(hits, key=lambda h: as_utc(h[1].last))[0]


def apply_event(st: CandState, ev: EventLite) -> CandState:
    """Fold one event into a candidate's running state (pure)."""
    end = as_utc(ev.ended) or as_utc(ev.started)
    keys = list(st.track_keys)
    k = track_key(ev)
    if k not in keys:
        keys.append(k)
    peaks = [p for p in (st.peak, ev.peak) if p is not None]
    return CandState(
        first=min(as_utc(st.first), as_utc(ev.started)),  # type: ignore[type-var]
        last=max(as_utc(st.last), end),  # type: ignore[type-var]
        event_count=st.event_count + 1,
        track_keys=keys,
        peak=max(peaks) if peaks else None,
        max_track_count=max(st.max_track_count, int(ev.track_count or 1)),
    )


def new_state(ev: EventLite) -> CandState:
    start = as_utc(ev.started)
    return apply_event(CandState(first=start, last=start, event_count=0, track_keys=[], peak=None), ev)  # type: ignore[arg-type]


def initial_status(*, airgapped: bool, enrichment_enabled: bool, suppressed: bool, rule_code: str) -> tuple[str, str]:
    """(candidate status, enrichment status) at creation."""
    if suppressed:
        return "REJECTED", "NOT_REQUESTED"
    if airgapped:
        return "PENDING_REVIEW", "DISABLED"
    if not enrichment_enabled or rule_code == "PATROL_VLM":
        return "PENDING_REVIEW", "NOT_REQUESTED"
    return "PENDING_ENRICHMENT", "PENDING"


def is_idle(last_seen: datetime, updated_at: datetime | None, window_sec: float, now: datetime,
            grace_sec: float = CLOSE_GRACE_SEC) -> bool:
    now = as_utc(now)  # type: ignore[assignment]
    if as_utc(last_seen) >= now - timedelta(seconds=float(window_sec)):  # type: ignore[operator]
        return False
    return updated_at is None or as_utc(updated_at) < now - timedelta(seconds=grace_sec)  # type: ignore[operator]


def pick_primary(items: list[tuple[str, str, float | None, datetime | None]]) -> str | None:
    """Primary evidence = the highest-confidence clean keyframe (annotated only
    when no clean one exists); ties go to the earliest capture."""
    for kind in PRIMARY_KINDS:
        cands = [i for i in items if i[1] == kind]
        if cands:
            far = datetime.max.replace(tzinfo=timezone.utc)
            best = sorted(cands, key=lambda i: (-(i[2] if i[2] is not None else -1.0), as_utc(i[3]) or far))
            return best[0][0]
    return None


def spot_check_sampled(candidate_id: str, pct: int) -> bool:
    """Deterministic spot-check sample: stable per candidate, ≈ pct% of them."""
    if pct <= 0:
        return False
    return int(hashlib.sha256(candidate_id.encode()).hexdigest()[:8], 16) % 100 < pct


def _ev_lite(e: VisionDetectionEvent) -> EventLite:
    return EventLite(started=e.startedAt, ended=e.endedAt, track_id=e.trackId, episode=e.episodeUuid,
                     track_count=int(e.trackCount or 1), peak=e.peakConfidence)


def _state_of(c: VisionCandidate) -> CandState:
    return CandState(first=c.firstSeenAt, last=c.lastSeenAt, event_count=int(c.eventCount or 0),
                     track_keys=list(c.trackKeys or []), peak=c.peakConfidence,
                     max_track_count=int(c.distinctTrackCount or 1))


# ── DB helpers ───────────────────────────────────────────────────────────────
async def binding_for(db: Any, camera_id: str, zone_id: str | None, rule_code: str) -> VisionRuleBinding | None:
    """(camera, zone, rule), else the camera-wide (camera, NULL, rule) binding."""
    if zone_id:
        row = (await db.execute(
            select(VisionRuleBinding).where(VisionRuleBinding.cameraId == camera_id,
                                            VisionRuleBinding.zoneId == zone_id,
                                            VisionRuleBinding.ruleCode == rule_code)
        )).scalars().first()
        if row is not None:
            return row
    return (await db.execute(
        select(VisionRuleBinding).where(VisionRuleBinding.cameraId == camera_id,
                                        VisionRuleBinding.zoneId.is_(None),
                                        VisionRuleBinding.ruleCode == rule_code)
    )).scalars().first()


def merge_window(binding: VisionRuleBinding | None, eff: Any) -> int:
    return int((binding.mergeWindowSec if binding and binding.mergeWindowSec else None) or eff.merge_window_sec)


async def _lock_key(db: Any, camera_id: str, zone_id: str | None, rule_code: str) -> None:
    """Serialise concurrent ingests for one (camera, zone, rule) so two batches
    cannot each open a candidate for the same episode (transaction-scoped)."""
    try:
        if db.bind.dialect.name != "postgresql":
            return
    except Exception:  # noqa: BLE001
        return
    k = int.from_bytes(hashlib.sha256(f"vision:{camera_id}:{zone_id or ''}:{rule_code}".encode()).digest()[:8],
                       "big", signed=True)
    await db.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": k})


async def next_candidate_number(db: Any, plant_id: str, at: datetime) -> str:
    from app.models.plant import Plant  # noqa: PLC0415
    from app.services.numbering import next_number  # noqa: PLC0415

    plant = await db.get(Plant, plant_id)
    code = plant.code if plant else "XX"
    return await next_number(db, column=VisionCandidate.number, stem=f"VC-{as_utc(at).year}-{code}-")  # type: ignore[union-attr]


async def _names(db: Any, area_id: str | None, equipment_id: str | None) -> tuple[str | None, str | None]:
    from app.models.equipment import Equipment  # noqa: PLC0415
    from app.models.plant import Area  # noqa: PLC0415

    area = await db.get(Area, area_id) if area_id else None
    eq = await db.get(Equipment, equipment_id) if equipment_id else None
    return (area.name if area else None), (f"{eq.name} ({eq.code})" if eq else None)


async def create_candidate(
    db: Any, *, camera: VisionCamera, zone: VisionZone | None, rule: VisionRuleDef,
    binding: VisionRuleBinding | None, state: CandState, eff: Any, now: datetime, source: str = "EDGE_DETECTOR",
    distance_m: float | None = None, native_event: str | None = None, finding: dict | None = None,
    patrol_run_id: str | None = None, primary_evidence_id: str | None = None, send_mail: bool = True,
) -> VisionCandidate:
    """A new candidate with its context, template draft and (when the rule
    escalates) the first escalation — the one place candidates are born."""
    from app.services.vision import settings as vsettings  # noqa: PLC0415

    base_sev = (binding.severityOverride if binding and binding.severityOverride else None) or rule.defaultSeverity
    if finding and finding.get("severity") in templates.SEVERITY_ORDER and rule.code == "PATROL_VLM":
        base_sev = finding["severity"]
    ctx = await context_svc.build(
        db, rule_code=rule.code, plant_id=camera.plantId, area_id=camera.areaId, at=state.first,
        base_severity=base_sev, zone_type=zone.zoneType if zone else None,
        zone_equipment_id=zone.equipmentId if zone else None,
        binding_required_ppe=list(binding.requiredPpe or []) if binding else [], now=now,
    )
    status, enrich = initial_status(
        airgapped=vsettings.is_airgapped(), enrichment_enabled=eff.enrichment_enabled,
        suppressed=ctx.suppress, rule_code=rule.code,
    )
    if source == "PATROL":
        enrich = "DONE"
    area_name, equipment_label = await _names(db, camera.areaId, zone.equipmentId if zone else None)

    cand: VisionCandidate | None = None
    for attempt in range(3):
        number = await next_candidate_number(db, camera.plantId, state.first)
        cand = VisionCandidate(
            plantId=camera.plantId, number=number, cameraId=camera.id, areaId=camera.areaId,
            zoneId=zone.id if zone else None, ruleCode=rule.code, source=source, status=status, isOpen=source != "PATROL",
            firstSeenAt=as_utc(state.first), lastSeenAt=as_utc(state.last), eventCount=state.event_count,
            distinctTrackCount=state.distinct_tracks, trackKeys=list(state.track_keys), peakConfidence=state.peak,
            severity=ctx.severity, contextJson=ctx.snapshot, contextFlags=list(ctx.flags),
            suppressedByContext=ctx.suppress, suppressionReason=ctx.suppression_reason,
            enrichmentStatus=enrich, patrolRunId=patrol_run_id, primaryEvidenceId=primary_evidence_id,
            closedAt=now if source == "PATROL" else None, spotCheck=False, splitObservationIds=[],
            escalationState="NONE", escalationLevel=0,
        )
        try:
            async with db.begin_nested():
                db.add(cand)
                await db.flush()
            break
        except IntegrityError:
            if attempt == 2:
                raise
            log.info("candidate number %s taken, retrying", number)
    assert cand is not None

    cand.draftObservationJson = templates.draft(templates.DraftInputs(
        rule=templates.RuleInfo.of(rule), camera_name=camera.name, area_id=camera.areaId, area_name=area_name,
        first_seen=state.first, last_seen=state.last, tz_name=eff.timezone,
        zone_name=zone.name if zone else None, zone_type=zone.zoneType if zone else None,
        sub_location=zone.subLocation if zone else None, equipment_label=equipment_label,
        track_count=state.distinct_tracks, event_count=state.event_count, severity=ctx.severity,
        context_flags=list(ctx.flags), context=ctx.snapshot, candidate_number=cand.number,
        binding_params=(binding.paramsJson or {}) if binding else {}, distance_m=distance_m,
        native_event=native_event, finding=finding,
    ))
    if finding:
        cand.enrichmentJson = {"patrolFinding": finding}

    if ctx.suppress:
        cand.reviewedAt = now
        db.add(VisionReview(
            plantId=cand.plantId, candidateId=cand.id, reviewerId=None, isSystem=True,
            decision="SYSTEM_SUPPRESS", rejectReason=ctx.suppression_reason,
            note="; ".join(ctx.snapshot.get("notes") or []) or "Authorised by PTW/LOTO context.",
            decidedAt=now,
        ))
        try:
            from app.services.audit_log import record_event  # noqa: PLC0415

            await record_event(
                db, entity_type="VisionCandidate", entity_id=cand.id, entity_code=cand.number,
                plant_id=cand.plantId, action="STATE_TRANSITION",
                after={"status": "REJECTED", "suppressedByContext": True, "reason": ctx.suppression_reason},
                reason="Suppressed by PTW/LOTO context (system)",
            )
        except Exception as e:  # noqa: BLE001 — audit is best-effort here, the review row is the record
            log.warning("suppression audit failed for %s: %s", cand.number, e)
    else:
        from app.services.vision import escalation  # noqa: PLC0415

        if escalation.should_escalate(rule.code, bool(rule.escalate), cand.severity):
            try:
                async with db.begin_nested():
                    await escalation.notify_initial(db, cand, rule=rule, camera=camera, area_name=area_name,
                                                    eff=eff, now=now, send_mail=send_mail)
            except Exception as e:  # noqa: BLE001 — a failed notification must not lose the finding
                log.warning("escalation failed for %s: %s", cand.number, e)
    await db.flush()
    return cand


# ── the ingest seam ──────────────────────────────────────────────────────────
async def ingest(
    db: Any, gateway: Any, events: list[VisionDetectionEvent], *, now: datetime | None = None,
    send_mail: bool = True,
) -> list[VisionCandidate]:
    """Attach newly accepted (non-duplicate) events to candidates. Called by
    hooks.on_events_ingested inside the ingest transaction."""
    from app.services.vision import settings as vsettings  # noqa: PLC0415

    if not events:
        return []
    now = as_utc(now) or datetime.now(timezone.utc)
    await db.flush()
    eff_cache: dict[str, Any] = {}
    cams: dict[str, VisionCamera | None] = {}
    zones: dict[str, VisionZone | None] = {}
    rules: dict[str, VisionRuleDef | None] = {}
    touched: dict[str, VisionCandidate] = {}

    for ev in sorted(events, key=lambda e: as_utc(e.startedAt)):  # type: ignore[arg-type, return-value]
        if ev.cameraId not in cams:
            cams[ev.cameraId] = await db.get(VisionCamera, ev.cameraId)
        camera = cams[ev.cameraId]
        if ev.ruleCode not in rules:
            rules[ev.ruleCode] = await db.get(VisionRuleDef, ev.ruleCode)
        rule = rules[ev.ruleCode]
        if camera is None or rule is None:
            log.warning("event %s skipped: unknown camera or rule", ev.id)
            continue
        zone = None
        if ev.zoneId:
            if ev.zoneId not in zones:
                zones[ev.zoneId] = await db.get(VisionZone, ev.zoneId)
            zone = zones[ev.zoneId]
        if camera.plantId not in eff_cache:
            eff_cache[camera.plantId] = await vsettings.for_plant(db, camera.plantId)
        eff = eff_cache[camera.plantId]
        binding = await binding_for(db, camera.id, ev.zoneId, ev.ruleCode)
        window = merge_window(binding, eff)

        await _lock_key(db, camera.id, ev.zoneId, ev.ruleCode)
        q = select(VisionCandidate).where(
            VisionCandidate.cameraId == camera.id, VisionCandidate.ruleCode == ev.ruleCode,
            VisionCandidate.isOpen.is_(True),
        )
        q = q.where(VisionCandidate.zoneId == ev.zoneId) if ev.zoneId else q.where(VisionCandidate.zoneId.is_(None))
        open_rows = list((await db.execute(q.with_for_update())).scalars().all())
        lite = _ev_lite(ev)
        target = choose_candidate([(c, _state_of(c)) for c in open_rows], lite, window)

        payload = ev.payloadJson or {}
        if target is None:
            target = await create_candidate(
                db, camera=camera, zone=zone, rule=rule, binding=binding, state=new_state(lite), eff=eff, now=now,
                source=ev.source or "EDGE_DETECTOR", distance_m=payload.get("distanceM"),
                native_event=(payload.get("nativeEvent") or {}).get("type") if isinstance(payload.get("nativeEvent"), dict)
                else payload.get("nativeEvent"),
                send_mail=send_mail,
            )
        else:
            st = apply_event(_state_of(target), lite)
            target.firstSeenAt, target.lastSeenAt = st.first, st.last
            target.eventCount, target.trackKeys = st.event_count, list(st.track_keys)
            target.distinctTrackCount, target.peakConfidence = st.distinct_tracks, st.peak
        db.add(VisionCandidateEvent(candidateId=target.id, eventId=ev.id))
        ev.candidateId = target.id
        touched[target.id] = target
        await db.flush()
    return list(touched.values())


async def attach_evidence(db: Any, evidence: VisionEvidence) -> None:
    """Link a stored artifact to its event's candidate and re-pick the primary
    keyframe. Called by hooks.on_evidence_stored."""
    cand: VisionCandidate | None = None
    if evidence.candidateId:
        cand = await db.get(VisionCandidate, evidence.candidateId)
    elif evidence.eventId:
        ev = await db.get(VisionDetectionEvent, evidence.eventId)
        if ev is not None and ev.candidateId:
            cand = await db.get(VisionCandidate, ev.candidateId)
    if cand is None:
        return
    evidence.candidateId = cand.id
    await db.flush()
    rows = (await db.execute(
        select(VisionEvidence.id, VisionEvidence.kind, VisionEvidence.confidence, VisionEvidence.capturedAt)
        .where(VisionEvidence.candidateId == cand.id, VisionEvidence.deletedAt.is_(None))
    )).all()
    cand.primaryEvidenceId = pick_primary([(r[0], r[1], r[2], r[3]) for r in rows]) or cand.primaryEvidenceId
    if cand.status in CANDIDATE_TERMINAL and evidence.retentionUntil is None:
        from app.services.vision import retention  # noqa: PLC0415

        await retention.assign_for_candidate(db, cand)
    await db.flush()


# ── close-out (60 s tick) ────────────────────────────────────────────────────
async def close_idle(db: Any, now: datetime | None = None, *, limit: int = 500,
                     only_ids: list[str] | None = None, ignore_grace: bool = False) -> dict[str, Any]:
    """Close idle candidates; auto-promote the eligible ones; date retention.
    `only_ids` / `ignore_grace` exist for the demo seed, which replays history
    with a simulated clock (its rows' updatedAt is the real wall clock)."""
    from app.services.vision import performance, retention  # noqa: PLC0415
    from app.services.vision import settings as vsettings  # noqa: PLC0415

    now = as_utc(now) or datetime.now(timezone.utc)
    q = select(VisionCandidate).where(VisionCandidate.isOpen.is_(True),
                                      VisionCandidate.lastSeenAt < now - timedelta(seconds=30))
    if only_ids is not None:
        q = q.where(VisionCandidate.id.in_(only_ids))
    rows = list((await db.execute(q.order_by(VisionCandidate.lastSeenAt).limit(limit))).scalars().all())
    eff_cache: dict[str, Any] = {}
    closed = promoted = blocked = 0
    notes: list[str] = []
    for c in rows:
        if c.plantId not in eff_cache:
            eff_cache[c.plantId] = await vsettings.for_plant(db, c.plantId)
        eff = eff_cache[c.plantId]
        binding = await binding_for(db, c.cameraId, c.zoneId, c.ruleCode)
        if not is_idle(c.lastSeenAt, None if ignore_grace else c.updatedAt, merge_window(binding, eff), now):
            continue
        c.isOpen = False
        c.closedAt = now
        closed += 1
        if c.status in CANDIDATE_REVIEWABLE and not c.suppressedByContext and binding is not None:
            rule = await db.get(VisionRuleDef, c.ruleCode)
            if rule is not None and performance.auto_promote_allowed(binding, rule):
                try:
                    from app.services.vision import promotion  # noqa: PLC0415

                    res = await promotion.auto_accept(db, c, rule=rule, binding=binding, eff=eff, now=now)
                    if res.get("ok"):
                        promoted += 1
                    else:
                        blocked += 1
                        notes.append(f"{c.number}: {res.get('reason')}")
                except Exception as e:  # noqa: BLE001 — stays in the queue for a human
                    blocked += 1
                    notes.append(f"{c.number}: {str(e)[:120]}")
                    log.warning("auto-promote failed for %s: %s", c.number, e)
        if c.status in CANDIDATE_TERMINAL:
            await retention.assign_for_candidate(db, c, now=now)
    await db.flush()
    return {"closed": closed, "autoPromoted": promoted, "autoPromoteBlocked": blocked, "notes": notes[:10]}


__all__ = [
    "CLOSE_GRACE_SEC", "CandState", "EventLite", "apply_event", "attach_evidence", "binding_for",
    "choose_candidate", "close_idle", "create_candidate", "ingest", "initial_status", "is_idle",
    "merge_window", "new_state", "pick_primary", "spot_check_sampled", "track_key", "within_window",
]
