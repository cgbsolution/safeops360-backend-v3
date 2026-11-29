"""Optional enrichment of camera findings (Tier B; off by default).

What it does: sends the BLURRED primary keyframe of a candidate (bytes from
`storage.download_object`) plus structured context — the triggering rule, zone
type, area name, permit summary — to the configured model with a CCTV-specific
prompt, and stores the reading in `enrichmentJson`: a richer description of the
triggering finding plus `secondaryFindings[]` (other unsafe acts/conditions in
the frame), every coded field clamped onto the live STOP taxonomy by the Snap &
Report `clamp_ai_output`. The reviewer chooses whether to split a secondary
finding into its own observation.

What it never does:
  • run when the deployment is air-gapped — `client()` returns None BEFORE the
    model client is constructed (`anthropic_client._get_client` is not called),
    and the candidate's enrichment status is DISABLED;
  • send unblurred imagery (evidence rows cannot exist unblurred: CHECK
    blurApplied = true), or any imagery when air-gapped;
  • block review — a 30 s timeout falls back to the template draft (FAILED);
  • expose model name, tokens, cost or latency on the API: those go to the
    server log and the AgentInvocation row only.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import time
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import select

from app.models.vision import CANDIDATE_TERMINAL, VisionCandidate, VisionEvidence
from app.services.vision.templates import MIN_DESCRIPTION, as_utc

log = logging.getLogger("safeops360.vision.enrichment")

AGENT_CODE = "VISION_ENRICHMENT"
SOURCE_MODULE = "VISION"
TIMEOUT_SEC = 30.0
TICK_BUDGET_SEC = 45.0
MAX_PER_TICK = 4
NO_KEYFRAME_GRACE_SEC = 120
MAX_SECONDARY = 4
PROMPT_VERSION = "vision-cctv-v1"

CCTV_SYSTEM = """You review still frames from fixed industrial CCTV cameras for a workplace safety system.
The frame was taken automatically by a camera, not by a person reporting something. Faces have already been blurred.
You are told which automatic rule fired, the zone type, the area name and any work permits live in that area.
Rules:
- Describe only what is visible in the frame: equipment, materials, the act or condition, PPE and body position.
  Never guess or describe who anyone is, and never try to identify a person. Never guess causes, injuries,
  what happened before or after, or the plant's process. Mark anything uncertain with "(to confirm)".
- primary: your reading of the finding the rule fired on. If the frame does not show it, say so in description
  and set confidence low.
- secondaryFindings: OTHER unsafe acts or unsafe conditions clearly visible in the same frame (housekeeping,
  spills, unsafe stacking, loose cables, blocked access, missing guards, PPE, positions of people). Empty list
  if there are none. At most 4. Do not repeat the primary finding.
- For every finding use observationType UNSAFE_ACT or UNSAFE_CONDITION, and pick categoryCode +
  subCategoryCode ONLY from the vocabulary for that axis (stop[ACT] for acts, stop[CONDITION] for conditions).
- description: 2-3 factual sentences, at least 60 characters, suitable for a safety observation register.
- severity: LOW, MEDIUM, HIGH or CRITICAL — the realistic worst credible outcome if nothing changes.
Respond ONLY with JSON:
{"summary": "<one sentence on the whole frame>",
 "primary": {"title": "<max 80 chars>", "description": "...", "observationType": "...", "categoryCode": "...",
             "subCategoryCode": "...", "severity": "...", "immediateAction": "...", "confidence": <0..1>},
 "secondaryFindings": [{"title": "...", "description": "...", "observationType": "...", "categoryCode": "...",
                        "subCategoryCode": "...", "severity": "...", "immediateAction": "...", "confidence": <0..1>}]}"""

PATROL_SYSTEM = CCTV_SYSTEM.replace(
    "You are told which automatic rule fired,",
    "This is a scheduled virtual safety walk: no rule fired. You are told",
).replace(
    "- primary: your reading of the finding the rule fired on. If the frame does not show it, say so in description\n"
    "  and set confidence low.",
    "- primary: null. Put every unsafe act or condition you can see in secondaryFindings (at most 4); an empty\n"
    "  list is the right answer for a safe, tidy frame.",
)


# ── the client (never constructed when air-gapped) ───────────────────────────
def airgapped() -> bool:
    from app.services.vision import settings as vsettings  # noqa: PLC0415

    return vsettings.is_airgapped()


def client() -> Any | None:
    """The model client, or None. Checks the air-gap switch FIRST, so on an
    air-gapped deployment the SDK client is never constructed."""
    if airgapped():
        return None
    from app.services.ai.anthropic_client import _get_client  # noqa: PLC0415

    return _get_client()


# ── pure pieces ──────────────────────────────────────────────────────────────
def prompt_text(stop_rows: list[dict[str, Any]], ctx: dict[str, Any]) -> str:
    from app.services.observation_snap import vocabulary_for_prompt  # noqa: PLC0415

    vocab = vocabulary_for_prompt(stop_rows)
    vocab.pop("hazardCategories", None)
    vocab["observationTypes"] = ["UNSAFE_ACT", "UNSAFE_CONDITION"]
    return "Vocabulary:\n" + json.dumps(vocab, ensure_ascii=False) + "\nCamera context:\n" + json.dumps(ctx, ensure_ascii=False)


def finding_context(cand: Any, *, rule_name: str | None, zone_type: str | None, area_name: str | None) -> dict[str, Any]:
    """The structured context sent with the frame (no ids, no people)."""
    ptw = (cand.contextJson or {}).get("ptw") or {} if cand is not None else {}
    return {
        "rule": {"code": getattr(cand, "ruleCode", None), "name": rule_name} if cand is not None else None,
        "zoneType": zone_type, "area": area_name,
        "permits": [{"number": p.get("number"), "type": p.get("type"), "status": p.get("status"),
                     "fireWatchAssigned": p.get("fireWatchAssigned")} for p in (ptw.get("livePermits") or [])],
        "contextFlags": list(getattr(cand, "contextFlags", None) or []),
    }


def _clamp_one(raw: Any, stop_rows: list[dict[str, Any]]) -> dict[str, Any] | None:
    from app.services.observation_snap import clamp_ai_output  # noqa: PLC0415

    if not isinstance(raw, dict):
        return None
    raw = dict(raw)
    if str(raw.get("observationType") or "").upper() not in ("UNSAFE_ACT", "UNSAFE_CONDITION"):
        raw["observationType"] = "UNSAFE_CONDITION"
    c = clamp_ai_output(raw, stop_rows)
    desc = c.get("description") or ""
    if len(desc) < MIN_DESCRIPTION and c.get("title"):
        desc = f"{c['title'].rstrip('.')}. {desc}".strip()
    return {
        "title": c.get("title") or "", "description": desc, "observationType": c["observationType"],
        "categoryCode": c.get("categoryCode"), "subCategoryCode": c.get("subCategoryCode"),
        "severity": c.get("severity"), "immediateAction": c.get("immediateAction") or "",
        "confidence": c.get("confidence"), "clamped": c.get("clamped") or [],
    }


def normalise(raw: dict[str, Any] | None, stop_rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Model JSON → `enrichmentJson` (clamped, no model metadata). Pure."""
    raw = raw if isinstance(raw, dict) else {}
    primary = _clamp_one(raw.get("primary"), stop_rows)
    secondary = []
    for f in (raw.get("secondaryFindings") if isinstance(raw.get("secondaryFindings"), list) else [])[:MAX_SECONDARY]:
        c = _clamp_one(f, stop_rows)
        if c and (c["description"] or c["title"]):
            secondary.append(c)
    summary = " ".join(str(raw.get("summary") or "").split())[:500]
    return {"summary": summary, "primary": primary, "secondaryFindings": secondary, "promptVersion": PROMPT_VERSION}


def apply_to_draft(draft: dict[str, Any], enrichment: dict[str, Any]) -> dict[str, Any]:
    """Enriched draft: a richer description (kept only when ≥ 50 chars) and the
    secondary findings. The STOP pair stays the rule's — the rule is what fired."""
    out = dict(draft or {})
    prim = enrichment.get("primary") or {}
    if len((prim.get("description") or "").strip()) >= MIN_DESCRIPTION:
        out["templateDescription"] = out.get("description")
        out["description"] = prim["description"][:2000]
        out["source"] = "ENRICHMENT"
        if prim.get("immediateAction"):
            out["immediateAction"] = prim["immediateAction"]
    out["secondaryFindings"] = enrichment.get("secondaryFindings") or []
    return out


# ── model call ───────────────────────────────────────────────────────────────
async def analyze(image: bytes, stop_rows: list[dict[str, Any]], ctx: dict[str, Any], *, patrol: bool = False,
                  timeout: float = TIMEOUT_SEC) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    """(raw JSON or None, meta). Meta (model, latency, tokens, error) is for the
    server log and AgentInvocation — never for an API response."""
    meta: dict[str, Any] = {"model": None, "latencyMs": None, "inputTokens": None, "outputTokens": None, "error": None}
    cl = client()
    if cl is None:
        meta["error"] = "airgapped" if airgapped() else "not_configured"
        return None, meta
    from app.core.config import get_settings  # noqa: PLC0415
    from app.services.ai.capture_providers import (  # noqa: PLC0415
        _VISION_MAX_RAW_BYTES,
        _VISION_MEDIA_TYPES,
        _shrink_image,
        _sniff_image_type,
    )

    media = _sniff_image_type(image)
    if media is None or len(image) > _VISION_MAX_RAW_BYTES:
        shrunk = _shrink_image(image)
        if shrunk is None:
            meta["error"] = "bad_image"
            return None, meta
        image, media = shrunk, "image/jpeg"
    if media not in _VISION_MEDIA_TYPES:
        meta["error"] = "bad_image"
        return None, meta
    model = get_settings().anthropic_model
    meta["model"] = model
    content = [
        {"type": "image", "source": {"type": "base64", "media_type": media, "data": base64.b64encode(image).decode()}},
        {"type": "text", "text": prompt_text(stop_rows, ctx)},
    ]
    t0 = time.monotonic()
    try:
        create = cl.with_options(timeout=timeout, max_retries=0).messages.create
        msg = await asyncio.wait_for(asyncio.to_thread(
            create, model=model, max_tokens=2000, system=PATROL_SYSTEM if patrol else CCTV_SYSTEM,
            messages=[{"role": "user", "content": content}],
        ), timeout=timeout + 2)
    except Exception as e:  # noqa: BLE001 — includes the timeout
        meta["latencyMs"] = int((time.monotonic() - t0) * 1000)
        meta["error"] = "timeout" if isinstance(e, asyncio.TimeoutError) else f"call_failed: {str(e)[:200]}"
        log.warning("vision enrichment failed model=%s latency_ms=%s: %s", model, meta["latencyMs"], meta["error"])
        return None, meta
    usage = getattr(msg, "usage", None)
    meta.update(latencyMs=int((time.monotonic() - t0) * 1000),
                inputTokens=getattr(usage, "input_tokens", None), outputTokens=getattr(usage, "output_tokens", None))
    log.info("vision enrichment model=%s patrol=%s latency_ms=%s input_tokens=%s output_tokens=%s",
             model, patrol, meta["latencyMs"], meta["inputTokens"], meta["outputTokens"])
    raw = "".join(getattr(b, "text", "") or "" for b in (msg.content or [])).strip()
    try:
        data = json.loads(raw[raw.find("{"): raw.rfind("}") + 1])
    except Exception:  # noqa: BLE001
        meta["error"] = "unparseable"
        return None, meta
    return (data if isinstance(data, dict) else None), meta


# ── AgentInvocation (audit of every enrichment call) ─────────────────────────
async def _agent_and_prompt(db: Any, creator_id: str | None) -> tuple[str, str] | None:
    from sqlalchemy import func  # noqa: PLC0415

    from app.core.config import get_settings  # noqa: PLC0415
    from app.models.agent import Agent, AgentPrompt  # noqa: PLC0415

    agent = (await db.execute(select(Agent).where(Agent.code == AGENT_CODE))).scalar_one_or_none()
    if agent is None:
        if not creator_id:
            return None
        agent = Agent(
            code=AGENT_CODE, name="SafeOps Vision enrichment", module=SOURCE_MODULE,
            description="Reads the blurred keyframe of a camera finding and drafts the observation text and any "
                        "secondary findings; every coded field is clamped to the STOP taxonomy. Optional, off by "
                        "default, never runs on an air-gapped deployment.",
            capabilities={"describe": "Describes the finding seen on camera",
                          "secondary_findings": "Lists other unsafe acts/conditions in the frame"},
            primaryModelId=get_settings().anthropic_model, currentAuthorityLevel="L0", maxAuthorityLevel="L0",
            authorityRationale="Suggests text only; a reviewer accepts or rejects every finding.",
            availableTools=[], isActive=True, isInPilot=True,
        )
        db.add(agent)
        await db.flush()
    if agent.activePromptId is None:
        if not creator_id:
            return None
        last = (await db.execute(select(func.max(AgentPrompt.version)).where(AgentPrompt.agentId == agent.id))).scalar()
        prompt = AgentPrompt(agentId=agent.id, version=(last or 0) + 1, systemPrompt=CCTV_SYSTEM,
                             promptDescription=f"[auto] {PROMPT_VERSION} (app/services/vision/enrichment.py)",
                             createdById=creator_id)
        db.add(prompt)
        await db.flush()
        agent.activePromptId = prompt.id
    return agent.id, agent.activePromptId


async def write_invocation(db: Any, *, record_id: str, record_type: str, plant_id: str, creator_id: str | None,
                           context: dict[str, Any], meta: dict[str, Any], suggestion: dict[str, Any] | None,
                           raw: dict[str, Any] | None) -> str | None:
    from app.models.agent import AgentInvocation  # noqa: PLC0415
    from app.services.numbering import next_number  # noqa: PLC0415

    try:
        async with db.begin_nested():
            ids = await _agent_and_prompt(db, creator_id)
            if ids is None:
                log.info("vision enrichment: no service user to own the agent prompt; invocation not recorded")
                return None
            number = await next_number(db, column=AgentInvocation.invocationNumber,
                                       stem=f"AVIS-{datetime.now(timezone.utc).year}-", width=6)
            row = AgentInvocation(
                invocationNumber=number, agentId=ids[0], invokedById=None, invocationTrigger="SYSTEM",
                sourceModule=SOURCE_MODULE, sourceRecordId=record_id, sourceRecordType=record_type,
                sourcePlantId=plant_id, authorityLevelUsed="L0", promptVersionId=ids[1],
                modelUsed=meta.get("model") or "unknown", inputTokens=meta.get("inputTokens"),
                outputTokens=meta.get("outputTokens"), latencyMs=meta.get("latencyMs"),
                inputContext={"context": context, "promptVersion": PROMPT_VERSION}, rawApiResponse=raw,
                agentSuggestion=suggestion, status="ERRORED" if meta.get("error") else "PENDING_REVIEW",
                hadError=bool(meta.get("error")), errorType=(meta.get("error") or None),
            )
            db.add(row)
            await db.flush()
            return row.id
    except Exception as e:  # noqa: BLE001 — the audit row must never sink the enrichment
        log.warning("vision AgentInvocation write failed: %s", e)
        return None


# ── the queue ────────────────────────────────────────────────────────────────
async def enrich_candidate(db: Any, cand: VisionCandidate, *, now: datetime | None = None,
                           timeout: float = TIMEOUT_SEC) -> str:
    """Run enrichment for one PENDING candidate; returns the new enrichment status."""
    from app.models.plant import Area  # noqa: PLC0415
    from app.models.vision import VisionRuleDef, VisionZone  # noqa: PLC0415
    from app.services import storage  # noqa: PLC0415
    from app.services.observation_snap import load_stop_rows  # noqa: PLC0415
    from app.services.vision import settings as vsettings  # noqa: PLC0415

    now = as_utc(now) or datetime.now(timezone.utc)

    def finish(status: str, payload: dict[str, Any] | None = None) -> str:
        cand.enrichmentStatus = status
        if payload is not None:
            cand.enrichmentJson = {**(cand.enrichmentJson or {}), **payload}
        if cand.status == "PENDING_ENRICHMENT":
            cand.status = "PENDING_REVIEW"
        return status

    if airgapped():
        return finish("DISABLED", {"note": "Enrichment is disabled: this deployment is air-gapped."})
    if cand.status in CANDIDATE_TERMINAL:
        cand.enrichmentStatus = "NOT_REQUESTED"
        cand.enrichmentJson = {**(cand.enrichmentJson or {}), "note": "Reviewed before enrichment ran."}
        return cand.enrichmentStatus
    eff = await vsettings.for_plant(db, cand.plantId)
    if not eff.enrichment_enabled:
        return finish("NOT_REQUESTED", {"note": "Enrichment is off for this plant."})
    ev = await db.get(VisionEvidence, cand.primaryEvidenceId) if cand.primaryEvidenceId else None
    if ev is None or ev.deletedAt is not None:
        if as_utc(cand.createdAt) and now - as_utc(cand.createdAt) < timedelta(seconds=NO_KEYFRAME_GRACE_SEC):  # type: ignore[operator]
            return "PENDING"  # the keyframe upload usually trails the event by seconds
        return finish("FAILED", {"error": "No blurred keyframe arrived for this finding; the template draft is used."})
    if not ev.blurApplied:  # cannot happen (DB CHECK), kept as the code-level invariant
        return finish("FAILED", {"error": "Evidence is not blurred; not sent."})
    rule = await db.get(VisionRuleDef, cand.ruleCode)
    zone = await db.get(VisionZone, cand.zoneId) if cand.zoneId else None
    area = await db.get(Area, cand.areaId) if cand.areaId else None
    ctx = finding_context(cand, rule_name=rule.name if rule else None, zone_type=zone.zoneType if zone else None,
                          area_name=area.name if area else None)
    try:
        image = await asyncio.to_thread(storage.download_object, ev.storagePath)
    except Exception as e:  # noqa: BLE001
        return finish("FAILED", {"error": f"Keyframe could not be read from storage: {str(e)[:120]}"})
    stop_rows = await load_stop_rows(db)
    raw, meta = await analyze(image, stop_rows, ctx, timeout=timeout)
    result = normalise(raw, stop_rows) if raw else None
    cand.agentInvocationId = await write_invocation(
        db, record_id=cand.id, record_type="VisionCandidate", plant_id=cand.plantId, creator_id=eff.service_user_id,
        context=ctx, meta=meta, suggestion=result, raw=raw,
    )
    if result is None:
        why = "timed out" if meta.get("error") == "timeout" else "was unavailable"
        return finish("FAILED", {"error": f"Enrichment {why}; the template draft is used."})
    cand.draftObservationJson = apply_to_draft(cand.draftObservationJson or {}, result)
    return finish("DONE", result)


async def process_queue(db: Any, now: datetime | None = None, *, limit: int = MAX_PER_TICK) -> dict[str, Any]:
    """The 60 s tick's enrichment step: a few PENDING candidates per tick, inside
    a time budget (the scheduler is sequential)."""
    now = as_utc(now) or datetime.now(timezone.utc)
    rows = list((await db.execute(
        select(VisionCandidate).where(VisionCandidate.enrichmentStatus == "PENDING")
        .order_by(VisionCandidate.createdAt).limit(limit * 3)
    )).scalars().all())
    started = time.monotonic()
    out: dict[str, int] = {}
    done = 0
    for c in rows:
        if done >= limit or time.monotonic() - started > TICK_BUDGET_SEC:
            break
        status = await enrich_candidate(db, c, now=now)
        out[status] = out.get(status, 0) + 1
        if status != "PENDING":
            done += 1
        await db.flush()
    return {"considered": len(rows), **{k.lower(): v for k, v in out.items()}}


__all__ = [
    "AGENT_CODE", "CCTV_SYSTEM", "PATROL_SYSTEM", "airgapped", "analyze", "apply_to_draft", "client",
    "enrich_candidate", "finding_context", "normalise", "process_queue", "prompt_text", "write_invocation",
]
