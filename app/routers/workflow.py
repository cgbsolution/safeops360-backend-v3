"""Workflow action router. Mirrors /api/workflow/* on the Node side.

Auth-only at the router boundary — the workflow engine itself does the
RBAC triple-check (assignee + role + module-action permission). See
`services/workflow_engine.py:_rbac_gate`.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db import get_db
from app.core.deps import get_current_user
from app.models.plant import Plant
from app.models.user import User, UserRole
from app.models.workflow import (
    Action,
    InstanceStatus,
    StepType,
    TaskStatus,
    TaskType,
    WorkflowDefinition,
    WorkflowHistory,
    WorkflowInstance,
    WorkflowStep,
    WorkflowTask,
)
from sqlalchemy.orm import selectinload
from app.schemas.workflow import (
    ApproveRequest,
    MyCountResponse,
    ReassignRequest,
    RejectRequest,
    ResubmitRequest,
    SubmitExecutionRequest,
    VerifyRequest,
    WorkflowHistoryEntry,
    WorkflowHistoryResponse,
    WorkflowPendingResponse,
    WorkflowPendingTask,
    WorkflowTaskListResponse,
    WorkflowTaskOut,
)
from app.services import workflow_engine
from app.services.permissions import get_user_role_codes
from app.services.workflow_engine import WorkflowError

router = APIRouter(prefix="/api/workflow", tags=["workflow"])


def _bad_request(e: WorkflowError) -> HTTPException:
    return HTTPException(status.HTTP_400_BAD_REQUEST, str(e))


async def _ptw_task_context(
    db: AsyncSession, task_id: str
) -> tuple[str, Any] | None:
    """(recordId, step-row) for a PTW task, or None for non-PTW/missing.

    Scalar-column queries only — loading the WorkflowTask entity here would
    poison the identity map for the engine's `_load_task_with_definition`
    (see the note in approve() below)."""
    row = (
        await db.execute(
            select(WorkflowTask.module, WorkflowTask.recordId, WorkflowTask.stepId)
            .where(WorkflowTask.id == task_id)
        )
    ).first()
    if row is None or row.module != "PTW":
        return None
    step = (
        await db.execute(
            select(
                WorkflowStep.stepType,
                WorkflowStep.approverField,
                WorkflowStep.approverRole,
                WorkflowStep.name,
            ).where(WorkflowStep.id == row.stepId)
        )
    ).first()
    return row.recordId, step


def _ptw_evidence_action_for_step(step: Any):
    """Map an approval step to its PermitEvidenceAction."""
    from app.models.permit import PermitEvidenceAction

    if step is not None:
        step_type = (
            step.stepType.value if hasattr(step.stepType, "value") else str(step.stepType)
        )
        if step_type == StepType.CLOSURE.value:
            return PermitEvidenceAction.CLOSE
        if step.approverField == "ISSUER":
            return PermitEvidenceAction.APPROVE_ISSUER
        if step.approverRole == "SAFETY_OFFICER":
            return PermitEvidenceAction.APPROVE_SAFETY
        if step.approverRole == "PLANT_HEAD":
            return PermitEvidenceAction.APPROVE_PLANT_HEAD
    return PermitEvidenceAction.APPROVE


async def _record_ptw_workflow_evidence(
    db: AsyncSession,
    *,
    task_id: str,
    user_id: str,
    evidence,
    comments: str | None,
    action_override=None,
    enforce: bool = True,
) -> None:
    """Validate + persist the field-evidence row for a PTW workflow action.
    Raises HTTP 422 with the full missing-element list when the policy for
    the action isn't met. No-op for non-PTW tasks."""
    ctx = await _ptw_task_context(db, task_id)
    if ctx is None:
        return
    record_id, step = ctx

    from app.models.permit import Permit
    from app.services.ptw_evidence import EvidenceError, record_action_evidence

    permit = await db.get(Permit, record_id)
    if permit is None:
        return

    action = action_override or _ptw_evidence_action_for_step(step)
    ev = evidence
    try:
        await record_action_evidence(
            db,
            permit=permit,
            action=action,
            actor_id=user_id,
            gps_latitude=ev.gpsLatitude if ev else None,
            gps_longitude=ev.gpsLongitude if ev else None,
            gps_accuracy_meters=ev.gpsAccuracyMeters if ev else None,
            signature_image=ev.signatureImageBase64 if ev else None,
            declaration_text=ev.declarationText if ev else None,
            comments=comments,
            photo_attachment_ids=ev.photoAttachmentIds if ev else None,
            enforce=enforce,
        )
    except EvidenceError as e:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, str(e)) from e


@router.post("/approve")
async def approve(
    payload: ApproveRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    try:
        # Section Head Review (CHECKER) is where the responsible person is
        # now assigned for OBSERVATION records. If recordData carries a
        # responsiblePersonId, persist it on the Observation BEFORE the
        # engine advances — so the next ASSIGNEE_TASK step's
        # _resolve_assignee finds it via _enrich_record_data.
        #
        # IMPORTANT: query only the scalar columns (module, recordId) so
        # SQLAlchemy doesn't load the WorkflowTask entity into the
        # identity map. If we used `db.get(WorkflowTask, ...)` here, the
        # engine's later `_load_task_with_definition` would receive that
        # cached instance and silently ignore its `selectinload(instance)`
        # option → `task.instance` would trigger a lazy load and fail
        # with MissingGreenlet under async.
        rp_id = (payload.recordData or {}).get("responsiblePersonId")
        if rp_id:
            row = (
                await db.execute(
                    select(WorkflowTask.module, WorkflowTask.recordId)
                    .where(WorkflowTask.id == payload.taskId)
                )
            ).first()
            if row is not None and row.module == "OBSERVATION":
                from app.models.observation import Observation

                obs = await db.get(Observation, row.recordId)
                if obs is not None and not obs.responsiblePersonId:
                    obs.responsiblePersonId = rp_id
                    await db.flush()

        # PTW closed-loop: every permit approval (issuer / safety officer /
        # plant head / closure) must carry field evidence — GPS + signature,
        # photo per policy. Validated + persisted BEFORE the engine advances;
        # a WorkflowError afterwards rolls the evidence row back with the
        # rest of the transaction. Non-PTW modules are untouched.
        await _record_ptw_workflow_evidence(
            db,
            task_id=payload.taskId,
            user_id=user.id,
            evidence=payload.evidence,
            comments=payload.comments,
        )

        return await workflow_engine.approve(
            db,
            task_id=payload.taskId,
            user_id=user.id,
            comments=payload.comments,
            attachments=payload.attachments,
            record_data=payload.recordData,
            plant_id=payload.plantId or user.plantId,
        )
    except WorkflowError as e:
        raise _bad_request(e) from e


@router.post("/reject")
async def reject(
    payload: RejectRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    try:
        # PTW: record whatever evidence the device provided (policy for
        # REJECT is fully optional — a rejection may happen off-site).
        if payload.evidence is not None:
            from app.models.permit import PermitEvidenceAction

            await _record_ptw_workflow_evidence(
                db,
                task_id=payload.taskId,
                user_id=user.id,
                evidence=payload.evidence,
                comments=payload.reason,
                action_override=PermitEvidenceAction.REJECT,
                enforce=False,
            )

        return await workflow_engine.reject(
            db,
            task_id=payload.taskId,
            user_id=user.id,
            reason=payload.reason,
            comments=payload.comments,
        )
    except WorkflowError as e:
        raise _bad_request(e) from e


@router.post("/submit-execution")
async def submit_execution(
    payload: SubmitExecutionRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    try:
        return await workflow_engine.submit_execution(
            db,
            task_id=payload.taskId,
            user_id=user.id,
            execution_data=payload.executionData,
            comments=payload.comments,
            attachments=payload.attachments,
            record_data=payload.recordData,
            plant_id=payload.plantId or user.plantId,
        )
    except WorkflowError as e:
        raise _bad_request(e) from e


@router.post("/verify")
async def verify(
    payload: VerifyRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    try:
        return await workflow_engine.verify(
            db,
            task_id=payload.taskId,
            user_id=user.id,
            accepted=payload.accepted,
            comments=payload.comments,
            record_data=payload.recordData,
            plant_id=payload.plantId or user.plantId,
        )
    except WorkflowError as e:
        raise _bad_request(e) from e


@router.post("/resubmit")
async def resubmit(
    payload: ResubmitRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    try:
        return await workflow_engine.resubmit(
            db,
            instance_id=payload.instanceId,
            user_id=user.id,
            comments=payload.comments,
            record_data=payload.recordData,
            plant_id=payload.plantId or user.plantId,
        )
    except WorkflowError as e:
        raise _bad_request(e) from e


@router.post("/reassign")
async def reassign(
    payload: ReassignRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Reassign a pending task to another user. Allowed by the current task
    holder OR HSE_MANAGER / ADMIN. Records an audit-trail entry so the
    workflow tracker shows who reassigned to whom and why."""
    task = await db.get(WorkflowTask, payload.taskId)
    if task is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Task not found")
    # OVERDUE / ESCALATED are still open SLA states — they are exactly the tasks
    # most in need of a hand-over, so they must be reassignable too.
    from app.services.workflow_engine import OPEN_TASK_STATUSES, escalation_task_roles

    if task.status not in OPEN_TASK_STATUSES:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, f"Task is not open (status {task.status})")
    role_codes = await get_user_role_codes(db, user.id)
    is_privileged = any(r in {"HSE_MANAGER", "ADMIN", "SYSTEM_ADMIN"} for r in role_codes)
    if task.assignedToId != user.id and not is_privileged:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Only the current task holder or HSE Manager can reassign")

    # Resolve old / new user names so the audit entry is human-readable
    # without the UI having to dereference IDs after the fact.
    old_user = await db.get(User, task.assignedToId)
    new_user = await db.get(User, payload.toUserId)
    if new_user is None:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Target user not found")
    # Refuse a hand-over the new holder could never complete: the engine's
    # action gate requires the step role (or, on an escalation task, the
    # escalation role). Reassigning to anyone else just moves the dead end.
    from app.models.workflow import WorkflowStep

    step = await db.get(WorkflowStep, task.stepId)
    if step is not None:
        allowed = escalation_task_roles(task, step)
        if allowed:
            target_roles = set(await get_user_role_codes(db, new_user.id))
            if not (set(allowed) & target_roles):
                raise HTTPException(
                    status.HTTP_400_BAD_REQUEST,
                    f"{new_user.name} cannot act on '{task.stepName}' — it needs the role "
                    + " or ".join(allowed) + ". Pick someone who holds it.",
                )

    reason = (payload.reason or "").strip() or "(no reason provided)"
    audit_msg = (
        f"Reassigned from {old_user.name if old_user else task.assignedToId} → "
        f"{new_user.name}. Reason: {reason}"
    )

    # Write the audit row BEFORE mutating the task — this way both rows
    # land in one flush and the history reflects the actor + the change.
    db.add(
        WorkflowHistory(
            instanceId=task.instanceId,
            stepId=task.stepId,
            stepName=task.stepName,
            action=Action.REASSIGNED.value,
            performedById=user.id,
            comments=audit_msg,
        )
    )

    now = datetime.now(timezone.utc)
    task.assignedToId = payload.toUserId
    task.assignedAt = now
    # A hand-over restarts the clock for the new holder: back to PENDING with a
    # fresh 24 h due date, otherwise the overdue sweep re-escalates it at once.
    if task.status != TaskStatus.PENDING.value:
        task.status = TaskStatus.PENDING.value
    due = task.dueAt if task.dueAt is None or task.dueAt.tzinfo else task.dueAt.replace(tzinfo=timezone.utc)
    if due is None or due < now:
        from datetime import timedelta

        task.dueAt = now + timedelta(hours=24)
    await db.flush()
    return {
        "ok": True,
        "task": {
            "id": task.id,
            "assignedToId": task.assignedToId,
            "assignedTo": {"id": new_user.id, "name": new_user.name, "designation": new_user.designation},
        },
        "audit": {
            "action": "REASSIGNED",
            "comments": audit_msg,
            "performedBy": user.name,
        },
    }


@router.post("/repair-orphan")
async def repair_orphan(
    payload: dict[str, Any],
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Self-heal endpoint. Finds the WorkflowInstance for module+recordId; if
    it has currentStepId set but no PENDING task, creates the missing task
    for the current step. Used by the observation/incident detail pages to
    repair instances orphaned by past task-creation bugs."""
    module = str(payload.get("module") or "").strip()
    record_id = str(payload.get("recordId") or "").strip()
    if not module or not record_id:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "module and recordId required")

    inst_stmt = (
        select(WorkflowInstance)
        .where(WorkflowInstance.module == module, WorkflowInstance.recordId == record_id)
        .options(
            selectinload(WorkflowInstance.definition).selectinload(WorkflowDefinition.steps)
        )
    )
    instance = (await db.execute(inst_stmt)).scalar_one_or_none()
    if instance is None:
        return {"repaired": False, "reason": "no instance"}

    # Workflow is already in a terminal state but stale PENDING tasks
    # remain (typically from past duplicate-creation bugs). Close them
    # so the page stops showing "Awaiting Action" / the action panel.
    if instance.status in (InstanceStatus.COMPLETED.value, "COMPLETED"):
        closed = await workflow_engine._close_pending_tasks(db, instance_id=instance.id)
        if closed:
            await db.flush()
            return {"repaired": True, "closedStaleTasks": closed, "reason": "instance is COMPLETED"}
        return {"repaired": False, "reason": "instance is COMPLETED"}

    # Recover instances that were marked REJECTED by an old verifier
    # rejection (pre-rework-flow). Convert to IN_PROGRESS, point at the
    # most recent ASSIGNEE_TASK step, and create a rework task.
    if instance.status == InstanceStatus.REJECTED.value:
        steps_sorted = sorted(instance.definition.steps, key=lambda s: s.sequence)
        last_history = (
            await db.execute(
                select(WorkflowHistory)
                .where(WorkflowHistory.instanceId == instance.id)
                .order_by(WorkflowHistory.performedAt.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        rejected_by_verifier = False
        if last_history is not None and last_history.action == Action.REJECTED.value:
            verifier_step = next((s for s in steps_sorted if s.id == last_history.stepId), None)
            if verifier_step is not None:
                vt = verifier_step.stepType.value if hasattr(verifier_step.stepType, "value") else str(verifier_step.stepType)
                rejected_by_verifier = vt == StepType.VERIFIER.value
        if rejected_by_verifier:
            rework_step = next(
                (
                    s
                    for s in reversed(steps_sorted)
                    if (s.stepType.value if hasattr(s.stepType, "value") else s.stepType)
                    == StepType.ASSIGNEE_TASK.value
                ),
                None,
            )
            if rework_step is not None:
                instance.status = InstanceStatus.IN_PROGRESS.value
                instance.currentStepId = rework_step.id
                instance.currentStepName = f"Rework — {rework_step.name}"
                instance.completedAt = None
                await db.flush()
                task = await workflow_engine._create_task_for_step(
                    db,
                    instance=instance,
                    step=rework_step,
                    record_data={},
                    record_number=instance.recordNumber,
                    record_title=None,
                    module=module,
                    record_id=record_id,
                    initiator_id=instance.initiatedById,
                    plant_id=None,
                )
                return {
                    "repaired": True,
                    "reworkRecovered": True,
                    "stepName": rework_step.name,
                    "taskId": task.id if task else None,
                }
        return {"repaired": False, "reason": "instance status is REJECTED (not recoverable)"}

    if instance.status != "IN_PROGRESS":
        return {"repaired": False, "reason": f"instance status is {instance.status}"}
    if not instance.currentStepId:
        return {"repaired": False, "reason": "no current step"}
    if module == "PTW":
        # A JSL paper permit waits at its closure step with no task on purpose: it is
        # closed by scanning the closed paper, not by anyone acting in the tool.
        from app.services.ptw_formats import service as ptw_formats  # noqa: PLC0415

        rec = await ptw_formats.load_record(db, record_id)
        if rec is not None and rec.source == "PAPER_SCAN":
            return {"repaired": False, "reason": "paper permit: closed from the scanned paper"}

    pending_rows = (
        await db.execute(
            select(WorkflowTask)
            .where(WorkflowTask.instanceId == instance.id)
            .where(WorkflowTask.status == TaskStatus.PENDING.value)
            .order_by(WorkflowTask.assignedAt.desc())
        )
    ).scalars().all()
    if pending_rows:
        # Dedupe in-place: keep the newest PENDING task per (stepId, assignee)
        # and mark the rest SKIPPED. Past engine bugs occasionally produced
        # duplicates; this collapses them so the UI shows one entry.
        seen: set[tuple[str, str]] = set()
        skipped = 0
        for t in pending_rows:
            key = (t.stepId, t.assignedToId)
            if key in seen:
                t.status = TaskStatus.SKIPPED.value
                t.completedAt = datetime.now(timezone.utc)
                skipped += 1
            else:
                seen.add(key)

        # Re-resolve assignee for tasks that were created when record_data
        # was incomplete (the old approval panel didn't pass
        # responsiblePersonId, so ACTION_OWNER steps fell back to the
        # workflow initiator). Only fix when the current holder IS the
        # initiator — that's the fingerprint of the fallback path; never
        # overwrite an intentional reassignment.
        reassigned = 0
        for t in pending_rows:
            if t.status != TaskStatus.PENDING.value:
                continue
            if t.assignedToId != instance.initiatedById:
                continue
            step = next((s for s in instance.definition.steps if s.id == t.stepId), None)
            if step is None or not step.approverField:
                continue
            enriched = await workflow_engine._enrich_record_data(
                db, module=module, record_id=record_id, base={}
            )
            new_assignee = await workflow_engine._resolve_assignee(
                db,
                approver_role=step.approverRole,
                approver_field=step.approverField,
                approver_user_id=step.approverUserId,
                approver_group_roles=step.approverGroupRoles,
                record_data=enriched,
                initiator_id=instance.initiatedById,
                plant_id=enriched.get("plantId"),
            )
            if new_assignee and new_assignee != t.assignedToId:
                t.assignedToId = new_assignee
                t.assignedAt = datetime.now(timezone.utc)
                reassigned += 1

        if skipped or reassigned:
            await db.flush()
            return {
                "repaired": True,
                "deduped": skipped,
                "reassigned": reassigned,
                "reason": "cleaned duplicates and/or re-resolved assignees",
            }
        return {"repaired": False, "reason": "already has pending task"}

    step = next((s for s in instance.definition.steps if s.id == instance.currentStepId), None)
    if step is None:
        return {"repaired": False, "reason": "current step missing from definition"}

    step_type_value = step.stepType.value if hasattr(step.stepType, "value") else str(step.stepType)
    # MAKER is implicit (no task). CLOSURE now creates an approval task,
    # so it's a valid repair target.
    if step_type_value == StepType.MAKER.value:
        return {"repaired": False, "reason": f"current step is {step_type_value}"}

    task = await workflow_engine._create_task_for_step(
        db,
        instance=instance,
        step=step,
        record_data={},
        record_number=instance.recordNumber,
        record_title=None,
        module=module,
        record_id=record_id,
        initiator_id=instance.initiatedById,
        plant_id=None,
    )
    if task is None:
        return {"repaired": False, "reason": "engine returned no task"}
    return {"repaired": True, "taskId": task.id, "stepName": step.name}


# ─── Inbox tab helpers ─────────────────────────────────────────────────────


_INBOX_TABS = (
    "pending_approvals",
    "my_tasks",
    "pending_verification",
    "submitted_by_me",
    "overdue_escalated",
)

# A task is still OPEN — and therefore still belongs in the assignee's queue —
# in every non-terminal state, not just PENDING. The SLA sweep rewrites
# PENDING → OVERDUE → ESCALATED in place, so filtering on PENDING alone made
# a task silently vanish from the inbox at the exact moment it became urgent.
# The web Inbox already used this broader set; the API tabs now match it.
_OPEN_TASK_STATUSES = (
    TaskStatus.PENDING.value,
    "OVERDUE",
    "ESCALATED",
)


def _apply_tab_filter(stmt, tab: str, user_id: str, now: datetime):
    """Narrow a WorkflowTask query to one of the five inbox tabs.

    Each tab corresponds to a column in the web Inbox segmented control:
      • pending_approvals    — open APPROVAL tasks assigned to me
      • my_tasks             — open EXECUTION tasks assigned to me
      • pending_verification — open VERIFICATION tasks assigned to me
      • submitted_by_me      — instances I started (any status)
      • overdue_escalated    — open tasks past their dueAt OR URGENT/ESCALATED
    """
    if tab == "pending_approvals":
        return (
            stmt.where(WorkflowTask.assignedToId == user_id)
            .where(WorkflowTask.status.in_(_OPEN_TASK_STATUSES))
            .where(WorkflowTask.taskType == TaskType.APPROVAL.value)
        )
    if tab == "my_tasks":
        return (
            stmt.where(WorkflowTask.assignedToId == user_id)
            .where(WorkflowTask.status.in_(_OPEN_TASK_STATUSES))
            .where(WorkflowTask.taskType == TaskType.EXECUTION.value)
        )
    if tab == "pending_verification":
        return (
            stmt.where(WorkflowTask.assignedToId == user_id)
            .where(WorkflowTask.status.in_(_OPEN_TASK_STATUSES))
            .where(WorkflowTask.taskType == TaskType.VERIFICATION.value)
        )
    if tab == "submitted_by_me":
        # tasks whose parent instance was kicked off by me
        my_instances = select(WorkflowInstance.id).where(WorkflowInstance.initiatedById == user_id)
        return stmt.where(WorkflowTask.instanceId.in_(my_instances))
    if tab == "overdue_escalated":
        return (
            stmt.where(WorkflowTask.assignedToId == user_id)
            .where(WorkflowTask.status.in_(_OPEN_TASK_STATUSES))
            .where(
                or_(
                    and_(WorkflowTask.dueAt.is_not(None), WorkflowTask.dueAt < now),
                    WorkflowTask.status.in_(("OVERDUE", "ESCALATED")),
                    WorkflowTask.priority.in_(("URGENT", "ESCALATED")),
                )
            )
        )
    return stmt


def _tab_order_by(tab: str | None):
    """Ordering clause for an inbox tab.

    The working tabs are a feed — the task that just landed is the one the
    assignee is looking for, so newest-assigned leads and lateness is conveyed
    by the row's SLA chip. Only Overdue / Escalated ranks by lateness, where
    "how long has this sat past due" IS the sort key: oldest dueAt first, and
    tasks with no SLA at all sort last rather than pretending to be the most
    overdue thing in the queue.
    """
    if (tab or "").lower() == "overdue_escalated":
        return (
            WorkflowTask.dueAt.asc().nullslast(),
            WorkflowTask.assignedAt.asc(),
        )
    return (WorkflowTask.assignedAt.desc(), WorkflowTask.id.desc())


@router.get("/my-count", response_model=MyCountResponse)
async def my_count(
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> MyCountResponse:
    """Inbox counters — totals for the five tabs the mobile Inbox renders."""
    now = datetime.now(timezone.utc)

    async def _count_tab(tab: str, *, unread_only: bool = False) -> int:
        stmt = _apply_tab_filter(select(func.count()).select_from(WorkflowTask), tab, user.id, now)
        if unread_only:
            stmt = stmt.where(WorkflowTask.readAt.is_(None))
        return int((await db.execute(stmt)).scalar_one())

    tab_pa = await _count_tab("pending_approvals")
    tab_my = await _count_tab("my_tasks")
    tab_pv = await _count_tab("pending_verification")
    tab_sm = await _count_tab("submitted_by_me")
    tab_oe = await _count_tab("overdue_escalated")

    # Unread = the assignee has never opened the record. Not computed for
    # submitted_by_me: those tasks are assigned to other people, so their read
    # state is not this user's to report.
    unread_pa = await _count_tab("pending_approvals", unread_only=True)
    unread_my = await _count_tab("my_tasks", unread_only=True)
    unread_pv = await _count_tab("pending_verification", unread_only=True)
    unread_oe = await _count_tab("overdue_escalated", unread_only=True)

    # "pending" here means OPEN, matching the tab counts above. Counting only
    # literal PENDING under-reported the moment the SLA sweep flipped a task to
    # OVERDUE, so this total disagreed with the sum of the tabs beside it.
    pending_stmt = (
        select(func.count())
        .select_from(WorkflowTask)
        .where(WorkflowTask.assignedToId == user.id)
        .where(WorkflowTask.status.in_(_OPEN_TASK_STATUSES))
    )
    completed_stmt = (
        select(func.count())
        .select_from(WorkflowTask)
        .where(WorkflowTask.assignedToId == user.id)
        .where(WorkflowTask.status == TaskStatus.COMPLETED.value)
    )
    pending = int((await db.execute(pending_stmt)).scalar_one())
    completed = int((await db.execute(completed_stmt)).scalar_one())

    return MyCountResponse(
        count=pending,
        pending=pending,
        overdue=tab_oe,
        completed=completed,
        tabPendingApprovals=tab_pa,
        tabMyTasks=tab_my,
        tabPendingVerification=tab_pv,
        tabSubmittedByMe=tab_sm,
        tabOverdueEscalated=tab_oe,
        unreadTotal=unread_pa + unread_my + unread_pv,
        unreadPendingApprovals=unread_pa,
        unreadMyTasks=unread_my,
        unreadPendingVerification=unread_pv,
        unreadOverdueEscalated=unread_oe,
    )


@router.get("/tasks", response_model=WorkflowTaskListResponse)
async def list_my_tasks(
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    tab: str | None = None,
    status_filter: str | None = None,
    limit: int = 50,
) -> WorkflowTaskListResponse:
    """Inbox feed.

    Two modes:
      • `tab=<tab>` (preferred) — one of pending_approvals / my_tasks /
        pending_verification / submitted_by_me / overdue_escalated. Matches
        the web Inbox segmented control.
      • `status_filter=PENDING|COMPLETED|ALL` (legacy) — kept for back-compat
        with the older single-list inbox.

    Results are capped at `limit` (max 200); ordering is per-tab — see
    `_tab_order_by`. The response includes initiator identity + an `isOverdue`
    flag so the mobile row can render the full web-style metadata in one pass.
    """
    capped_limit = max(1, min(limit, 200))
    now = datetime.now(timezone.utc)

    # Join the instance + initiator (and the initiator's plant) so a row can
    # render the initiator's full identity without a second round-trip.
    stmt = (
        select(WorkflowTask, WorkflowInstance, User, Plant.name)
        .join(WorkflowInstance, WorkflowInstance.id == WorkflowTask.instanceId)
        .outerjoin(User, User.id == WorkflowInstance.initiatedById)
        .outerjoin(Plant, Plant.id == User.plantId)
    )

    if tab and tab.lower() in _INBOX_TABS:
        stmt = _apply_tab_filter(stmt, tab.lower(), user.id, now)
    else:
        # Legacy status_filter path.
        stmt = stmt.where(WorkflowTask.assignedToId == user.id)
        sf = (status_filter or "PENDING").upper()
        if sf == "PENDING":
            stmt = stmt.where(WorkflowTask.status == TaskStatus.PENDING.value)
        elif sf == "COMPLETED":
            stmt = stmt.where(WorkflowTask.status == TaskStatus.COMPLETED.value)

    stmt = stmt.order_by(*_tab_order_by(tab)).limit(capped_limit)
    rows = (await db.execute(stmt)).all()

    items: list[WorkflowTaskOut] = []
    for t, _instance, initiator, initiator_plant in rows:
        due_aware = (
            t.dueAt.replace(tzinfo=timezone.utc)
            if t.dueAt is not None and t.dueAt.tzinfo is None
            else t.dueAt
        )
        # A task the sweep already marked OVERDUE / ESCALATED is overdue by
        # definition; checking only PENDING under-reported it, so the mobile
        # row lost its red flag the moment the sweep ran.
        is_overdue = t.status in ("OVERDUE", "ESCALATED") or (
            t.status == TaskStatus.PENDING.value
            and due_aware is not None
            and due_aware < now
        )
        items.append(
            WorkflowTaskOut(
                id=t.id,
                module=t.module,
                recordId=t.recordId,
                recordNumber=t.recordNumber,
                recordTitle=t.recordTitle,
                stepName=t.stepName,
                taskType=t.taskType.value if hasattr(t.taskType, "value") else str(t.taskType),
                status=t.status,
                priority=t.priority,
                assignedAt=t.assignedAt,
                dueAt=t.dueAt,
                initiatedById=initiator.id if initiator is not None else None,
                initiatedByName=initiator.name if initiator is not None else None,
                initiatedByDesignation=(initiator.designation if initiator is not None else None),
                initiatedByRole=initiator.role if initiator is not None else None,
                initiatedByDepartment=(initiator.department if initiator is not None else None),
                initiatedByPlantName=initiator_plant,
                isOverdue=is_overdue,
                isRead=t.readAt is not None,
                readAt=t.readAt,
            )
        )
    return WorkflowTaskListResponse(items=items, total=len(items))


@router.get(
    "/history/{module}/{record_id}",
    response_model=WorkflowHistoryResponse,
)
async def get_record_history(
    module: str,
    record_id: str,
    user: User = Depends(get_current_user),  # noqa: ARG001 — auth gate only
    db: AsyncSession = Depends(get_db),
) -> WorkflowHistoryResponse:
    """Per-record audit trail.

    Returns the chronological list of workflow actions taken on the given
    record (approvals / rejections / executions / verifications /
    reassignments / comments / escalations). Joins the User table so the
    mobile + web clients can render the actor's display name without an
    extra round-trip.

    `module` is the same uppercase string the workflow engine writes
    (`OBSERVATION`, `NEAR_MISS`, `PTW`, `FLRA`, `INCIDENT`, `CAPA`,
    `HIRA`). If no workflow instance exists for the record an empty list
    is returned — that's a valid state for records that bypass the
    workflow engine.
    """
    instance = (
        await db.execute(
            select(WorkflowInstance.id).where(
                WorkflowInstance.module == module.upper(),
                WorkflowInstance.recordId == record_id,
            )
        )
    ).scalar_one_or_none()

    if instance is None:
        return WorkflowHistoryResponse(items=[], total=0)

    # Plant is joined explicitly (WorkflowHistory has no ORM relationship to
    # User, so there is nothing to selectinload) — one round-trip for the whole
    # actor identity.
    rows = (
        await db.execute(
            select(WorkflowHistory, User, Plant.name)
            .outerjoin(User, User.id == WorkflowHistory.performedById)
            .outerjoin(Plant, Plant.id == User.plantId)
            .where(WorkflowHistory.instanceId == instance)
            .order_by(WorkflowHistory.performedAt.asc())
        )
    ).all()

    items = [
        WorkflowHistoryEntry(
            id=h.id,
            stepName=h.stepName,
            action=h.action.value if hasattr(h.action, "value") else str(h.action),
            performedById=h.performedById,
            performedByName=u.name if u is not None else None,
            performedByDesignation=u.designation if u is not None else None,
            performedByRole=u.role if u is not None else None,
            performedByDepartment=u.department if u is not None else None,
            performedByPlantName=plant_name,
            comments=h.comments,
            attachments=h.attachments,
            fromStatus=h.fromStatus,
            toStatus=h.toStatus,
            performedAt=h.performedAt,
        )
        for h, u, plant_name in rows
    ]
    return WorkflowHistoryResponse(items=items, total=len(items))


@router.get(
    "/pending/{module}/{record_id}",
    response_model=WorkflowPendingResponse,
)
async def get_record_pending_tasks(
    module: str,
    record_id: str,
    user: User = Depends(get_current_user),  # noqa: ARG001 — auth gate only
    db: AsyncSession = Depends(get_db),
) -> WorkflowPendingResponse:
    """Currently-pending workflow tasks for a record.

    Powers the "AWAITING ACTION" callout on every module detail page —
    surfaces who needs to act next, what step they're on, when it's due,
    and whether the deadline has already passed. Joins User + Plant so the
    mobile / web clients can render the assignee's full identity — name,
    designation, role, department and plant — in a single round-trip.

    Covers every OPEN status, not just PENDING: once the SLA sweep flips a
    task to OVERDUE / ESCALATED it is *more* urgent, so dropping it from this
    response would blank the callout exactly when it matters most.

    Returns an empty list when the record has no open task (e.g. the
    record is closed, hasn't been submitted, or bypasses the workflow
    engine altogether).
    """
    instance_id = (
        await db.execute(
            select(WorkflowInstance.id).where(
                WorkflowInstance.module == module.upper(),
                WorkflowInstance.recordId == record_id,
            )
        )
    ).scalar_one_or_none()

    if instance_id is None:
        return WorkflowPendingResponse(items=[], total=0)

    rows = (
        await db.execute(
            select(WorkflowTask, User, Plant.name)
            .outerjoin(User, User.id == WorkflowTask.assignedToId)
            .outerjoin(Plant, Plant.id == User.plantId)
            .where(WorkflowTask.instanceId == instance_id)
            .where(WorkflowTask.status.in_(_OPEN_TASK_STATUSES))
            .order_by(WorkflowTask.assignedAt.asc())
        )
    ).all()

    now = datetime.now(timezone.utc)
    items: list[WorkflowPendingTask] = []
    for t, u, plant_name in rows:
        due_aware = (
            t.dueAt.replace(tzinfo=timezone.utc)
            if t.dueAt is not None and t.dueAt.tzinfo is None
            else t.dueAt
        )
        is_overdue = due_aware is not None and due_aware < now
        items.append(
            WorkflowPendingTask(
                id=t.id,
                stepName=t.stepName,
                taskType=t.taskType.value if hasattr(t.taskType, "value") else str(t.taskType),
                priority=t.priority,
                assignedToId=t.assignedToId,
                assignedToName=u.name if u is not None else None,
                assignedToDesignation=u.designation if u is not None else None,
                assignedToRole=u.role if u is not None else None,
                assignedToDepartment=u.department if u is not None else None,
                assignedToPlantName=plant_name,
                assignedAt=t.assignedAt,
                dueAt=t.dueAt,
                isOverdue=is_overdue,
            )
        )

    return WorkflowPendingResponse(items=items, total=len(items))


# ─── Inbox read state ──────────────────────────────────────────────────────
#
# Same contract as /api/notifications: unread until the owner has actually
# looked at the thing. Read state is keyed on *opening the record*, not on
# tapping the Inbox row — someone who arrives via a deep link, a push
# notification or a modal has seen it just as much, and it would be maddening
# for the row to stay bold afterwards.


@router.post("/mark-read/{module}/{record_id}")
async def mark_record_tasks_read(
    module: str,
    record_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Mark the caller's own open tasks on one record as read.

    Scoped to `assignedToId == me`, so there is no request shape that lets one
    user clear another's queue. Idempotent — the `readAt IS NULL` guard keeps a
    re-open from churning the timestamp. No-op (marked=0) when the caller holds
    no task on the record, which is the common case for a passing reader.
    """
    result = await db.execute(
        update(WorkflowTask)
        .where(WorkflowTask.module == module.upper())
        .where(WorkflowTask.recordId == record_id)
        .where(WorkflowTask.assignedToId == user.id)
        .where(WorkflowTask.status.in_(_OPEN_TASK_STATUSES))
        .where(WorkflowTask.readAt.is_(None))
        .values(readAt=datetime.now(timezone.utc))
    )
    await db.flush()
    return {"ok": True, "marked": int(result.rowcount or 0)}


@router.post("/read-all")
async def mark_all_tasks_read(
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Clear unread state across the caller's whole inbox.

    The escape hatch for a backlog nobody will open one at a time — notably the
    first load after read-state shipped, when every pre-existing task is unread
    because we have no history of what was already seen.
    """
    result = await db.execute(
        update(WorkflowTask)
        .where(WorkflowTask.assignedToId == user.id)
        .where(WorkflowTask.status.in_(_OPEN_TASK_STATUSES))
        .where(WorkflowTask.readAt.is_(None))
        .values(readAt=datetime.now(timezone.utc))
    )
    await db.flush()
    return {"ok": True, "marked": int(result.rowcount or 0)}


@router.get("/bottleneck/{module}")
async def workflow_bottleneck(
    module: str,
    record_ids: str | None = None,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """"Where it's stuck" — per-step dwell across a module's OPEN instances.

    Replaces a computation the web register pages used to run in Next.js by
    querying WorkflowInstance + WorkflowHistory directly through Prisma. Doing
    it here means the register pages need no database connection, and the same
    numbers serve every module instead of being re-derived per page.

    Dwell = now − the most recent history entry for the instance (when the
    instance entered its current step), falling back to initiatedAt for an
    instance that has not transitioned yet.

    `record_ids` optionally narrows to a comma-separated set, so a page that
    has already filtered its list can ask about exactly those records.
    """
    stmt = (
        select(
            WorkflowInstance.id,
            WorkflowInstance.currentStepName,
            WorkflowInstance.initiatedAt,
        )
        .where(WorkflowInstance.module == module)
        .where(WorkflowInstance.status == "IN_PROGRESS")
    )
    if record_ids:
        ids = [r for r in (record_ids.split(",")) if r]
        if not ids:
            return {"items": []}
        stmt = stmt.where(WorkflowInstance.recordId.in_(ids))

    instances = (await db.execute(stmt)).all()
    if not instances:
        return {"items": []}

    # Latest history timestamp per instance — one grouped query, not one per row.
    entered = {
        iid: ts
        for iid, ts in (
            await db.execute(
                select(WorkflowHistory.instanceId, func.max(WorkflowHistory.performedAt))
                .where(WorkflowHistory.instanceId.in_([i[0] for i in instances]))
                .group_by(WorkflowHistory.instanceId)
            )
        ).all()
    }

    now = datetime.now(timezone.utc)
    agg: dict[str, dict[str, float]] = {}
    for iid, step, initiated_at in instances:
        if not step:
            continue
        ts = entered.get(iid) or initiated_at
        if ts is None:
            continue
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        days = max(0, int((now - ts).total_seconds() // 86400))
        e = agg.setdefault(step, {"count": 0, "totalDays": 0})
        e["count"] += 1
        e["totalDays"] += days

    items = [
        {
            "step": step,
            "count": int(v["count"]),
            "avgDays": round(v["totalDays"] / v["count"], 1) if v["count"] else 0,
        }
        for step, v in agg.items()
    ]
    items.sort(key=lambda x: x["avgDays"], reverse=True)
    return {"items": items}
