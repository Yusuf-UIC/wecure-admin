"""JSON API. The public intake endpoint is what every website entry point posts to; the staff
endpoints use the same session cookie as the portal and the same workflow actions."""
import asyncio
import hmac
import json
from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, Depends, File, Header, HTTPException, Request, Response, UploadFile
from fastapi import Form as FormField
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .. import config
from ..actions import ACTIONS, Form, allowed_actions, perform
from .. import ai_summary
from ..db import get_db
from ..realtime import hub
from ..hardening import RateLimiter, client_ip
from ..livekit_tokens import create_livekit_token, generate_room_name
from ..models import CallSession, Case, Consultation, Document, Enquiry, Hospital, User, utcnow
from ..realtime import hub, queue_event
from ..security import current_user, require_roles
from ..services import (SAFE_NAME, WorkflowError, audit, create_enquiry, notify, notify_patient, run_escalations, save_document,
                        users_with_role)
from ..workflow import (DOC_CATEGORIES, ENTRY_POINTS, STEPS, can_act_now, can_see, can_view_case, patient_stage,
                        visible_cases_stmt)

router = APIRouter(prefix="/api")


class EnquiryIn(BaseModel):
    model_config = {"extra": "ignore", "str_strip_whitespace": True}
    name: str = Field(min_length=1, max_length=160)
    email: str = Field(default="", max_length=200)
    phone: str = Field(default="", max_length=40)
    country: str = Field(default="", max_length=80)
    source_page: str = Field(default="homepage", max_length=40)
    campaign: str = Field(default="", max_length=120)
    treatment: str = Field(default="", max_length=200)
    destination: str = Field(default="", max_length=120)
    hospital_pref: str = Field(default="", max_length=200)
    message: str = Field(default="", max_length=10000)
    consent: bool = False
    # The sender's own id (e.g. the website case id). Sending the same value again returns the case
    # created the first time (HTTP 200) instead of creating a second one, so senders can safely retry.
    external_ref: str = Field(default="", max_length=64)


# Requests per client IP per minute on the public endpoint (the website server normally sends them all,
# so put the per-visitor limit on the website / WAF as well).
INTAKE_LIMIT = RateLimiter(max(config.PUBLIC_RATE_PER_MINUTE * 6, 60), 60)
# Document uploads for website enquiries: several files per enquiry, all from the website server.
DOCS_LIMIT = RateLimiter(max(config.PUBLIC_RATE_PER_MINUTE * 30, 300), 60)


def _check_intake_key(x_intake_key: str | None) -> None:
    if config.INTAKE_API_KEY and not hmac.compare_digest((x_intake_key or "").encode(),
                                                         config.INTAKE_API_KEY.encode()):
        raise HTTPException(401, "Invalid intake key")


def _enquiry_reply(enq: Enquiry, returning: bool, duplicate: bool) -> dict[str, Any]:
    return {"enquiry_ref": enq.ref, "case_ref": enq.case.ref, "returning_patient": returning,
            "patient_status": patient_stage(enq.case), "duplicate": duplicate}


def _enquiry_by_external_ref(db: Session, external_ref: str) -> Enquiry | None:
    return db.scalar(select(Enquiry).where(Enquiry.external_ref == external_ref)) if external_ref else None


@router.post("/public/enquiries", status_code=201, tags=["public"])
def public_enquiry(body: EnquiryIn, request: Request, response: Response, db: Session = Depends(get_db),
                   x_intake_key: str | None = Header(default=None)):
    """Single intake for every website entry point (homepage, treatment, hospital, doctor,
    destination, cost estimator, services, returning patient)."""
    _check_intake_key(x_intake_key)
    ip = client_ip(request)
    if INTAKE_LIMIT.blocked(ip):
        raise HTTPException(429, "Too many requests", headers={"Retry-After": "60"})
    INTAKE_LIMIT.hit(ip)
    data = body.model_dump()
    if data["source_page"] not in ENTRY_POINTS:
        raise HTTPException(422, f"source_page must be one of {sorted(ENTRY_POINTS)}")
    data["consent"] = "on" if body.consent else ""
    external_ref = data["external_ref"]
    existing = _enquiry_by_external_ref(db, external_ref)
    if existing and existing.case:
        response.status_code = 200
        return _enquiry_reply(existing, False, True)
    try:
        enq, case, returning = create_enquiry(db, data, None)
        db.commit()
        ai_summary.queue(case.id)
    except WorkflowError as e:
        db.rollback()
        raise HTTPException(422, str(e))
    except IntegrityError:
        # The same external_ref arrived twice at the same moment: the other request created the case.
        db.rollback()
        existing = _enquiry_by_external_ref(db, external_ref)
        if not existing or not existing.case:
            raise
        response.status_code = 200
        return _enquiry_reply(existing, False, True)
    return _enquiry_reply(enq, returning, False)


@router.post("/public/enquiries/{external_ref}/documents", status_code=201, tags=["public"])
def public_enquiry_document(external_ref: str, request: Request, response: Response,
                            file: UploadFile = File(...), category: str = FormField(default=""),
                            db: Session = Depends(get_db), x_intake_key: str | None = Header(default=None)):
    """Attach a medical record the patient uploaded on the website to the case created for that
    website enquiry (found by its external_ref). Sending the same file again returns the stored copy."""
    _check_intake_key(x_intake_key)
    ip = client_ip(request)
    if DOCS_LIMIT.blocked(ip):
        raise HTTPException(429, "Too many requests", headers={"Retry-After": "60"})
    DOCS_LIMIT.hit(ip)
    enq = _enquiry_by_external_ref(db, external_ref.strip())
    if not enq or not enq.case:
        raise HTTPException(404, "No enquiry with this external_ref")
    case = enq.case
    content = file.file.read(config.MAX_UPLOAD_BYTES + 1)
    if len(content) > config.MAX_UPLOAD_BYTES:
        raise HTTPException(413, f"File is larger than {config.MAX_UPLOAD_MB} MB.")
    category = category if category in DOC_CATEGORIES else "Other supporting document"
    clean = SAFE_NAME.sub("_", file.filename or "document").lstrip(".")[-120:] or "document"
    same = db.scalar(select(Document).where(Document.case_id == case.id, Document.filename == clean,
                                            Document.size == len(content), Document.uploaded_by_patient.is_(True)))
    if same:
        response.status_code = 200
        return {"document_id": same.id, "case_ref": case.ref, "filename": same.filename, "duplicate": True}
    try:
        doc = save_document(db, case, category, file.filename or "document", content, "", None,
                            by_patient=True, channel="website")
        owner = [case.owner] if case.owner else users_with_role(db, "manager")
        notify(db, owner, f"{case.ref}: {case.patient.name} sent {doc.filename} with the website enquiry",
               f"/cases/{case.id}")
        db.commit()
    except WorkflowError as e:
        db.rollback()
        raise HTTPException(422, str(e))
    return {"document_id": doc.id, "case_ref": case.ref, "filename": doc.filename, "duplicate": False}


def case_json(case: Case, user: User) -> dict[str, Any]:
    out: dict[str, Any] = {
        "id": case.id, "ref": case.ref, "step": case.step,
        "step_title": STEPS.get(case.step, {}).get("title", "Closed"),
        "status": case.status, "patient_stage": patient_stage(case), "hold_status": case.hold_status,
        "priority": case.priority, "treatment": case.treatment, "specialty": case.specialty, "country": case.country,
        "owner": case.owner.name if case.owner else None,
        "sla_due_at": case.sla_due_at, "escalated": case.escalated,
        "closure_type": case.closure_type, "closed_reason": case.closed_reason,
        "patient": {"ref": case.patient.ref, "name": case.patient.name},
        "can_act_now": can_act_now(user, case), "allowed_actions": sorted(allowed_actions(user, case)),
    }
    if can_see(user, "clinical"):
        out["ai_summary"] = case.ai_summary
        out["documents"] = [{"id": d.id, "category": d.category, "filename": d.filename,
                             "review_status": d.review_status} for d in case.documents]
        out["missing_docs"] = case.missing_docs
        out["clinical_reviews"] = [{"decision": r.decision, "notes": r.notes, "at": r.created_at} for r in case.reviews]
    if can_see(user, "hospitals"):
        out["hospital_submissions"] = [{"id": s.id, "hospital": s.hospital.name, "status": s.status,
                                        "sla_due_at": s.sla_due_at, "notes": s.response_notes} for s in case.submissions]
    if can_see(user, "financial"):
        out["quotations"] = [{"id": q.id, "ref": q.ref, "hospital": q.hospital.name, "status": q.status,
                              "currency": q.currency, "total": q.total,
                              "lines": [{"description": l.description, "category": l.category,
                                         "cost_type": l.cost_type, "amount": l.amount} for l in q.lines]}
                             for q in case.quotations]
        out["payments"] = [{"id": p.id, "kind": p.kind, "amount": p.amount, "verified": p.verified} for p in case.payments]
    if can_see(user, "contact"):
        out["patient"].update(email=case.patient.email, phone=case.patient.phone, country=case.patient.country)
    return out


@router.get("/me", tags=["staff"])
def me(user: User = Depends(current_user)):
    return {"id": user.id, "name": user.name, "email": user.email, "role": user.role}


@router.get("/cases", tags=["staff"])
def list_cases(db: Session = Depends(get_db), user: User = Depends(current_user)):
    return [case_json(c, user) for c in db.scalars(visible_cases_stmt(user).order_by(Case.id.desc()).limit(500))]


@router.get("/cases/{case_id}", tags=["staff"])
def get_case(case_id: int, db: Session = Depends(get_db), user: User = Depends(current_user)):
    case = db.get(Case, case_id)
    if not case or not can_view_case(user, case):
        raise HTTPException(404, "Case not found")
    return case_json(case, user)


@router.post("/cases/{case_id}/actions/{name}", tags=["staff"])
def case_action(case_id: int, name: str, body: dict[str, Any] | None = None,
                db: Session = Depends(get_db), user: User = Depends(current_user)):
    """Run a workflow action. Body fields are the same as the portal form fields;
    lists (e.g. hospital_ids, line_desc) are JSON arrays."""
    case = db.get(Case, case_id)
    if not case or not can_view_case(user, case):
        raise HTTPException(404, "Case not found")
    if name not in ACTIONS:
        raise HTTPException(404, "Unknown action")
    body = body or {}
    lists = {k: v for k, v in body.items() if isinstance(v, list)}
    try:
        message = perform(db, user, case, name, Form(body, lists))
    except WorkflowError as e:
        db.rollback()
        raise HTTPException(409, str(e))
    db.refresh(case)
    return {"message": message, "case": case_json(case, user)}


@router.get("/hospitals", tags=["staff"])
def hospitals(db: Session = Depends(get_db), user: User = Depends(current_user)):
    return [{"id": h.id, "name": h.name, "city": h.city, "country": h.country, "specialties": h.specialty_list,
             "review_sla_days": h.review_sla_days, "active": h.active}
            for h in db.scalars(select(Hospital).order_by(Hospital.name))]


@router.post("/admin/run-escalations", tags=["admin"])
def escalations(db: Session = Depends(get_db), user: User = Depends(require_roles("admin", "manager"))):
    return run_escalations(db)


@router.get("/staff/events", tags=["staff"])
async def stream_staff_events(request: Request, user: User = Depends(current_user)):
    """Server-Sent Events stream for logged-in staff (live bell badge & case messages)."""
    user_id = user.id

    async def event_generator():
        yield f"data: {json.dumps({'type': 'connected'})}\n\n"
        with hub.staff_queue(user_id) as q:
            try:
                while True:
                    if await request.is_disconnected():
                        break
                    try:
                        evt = await asyncio.wait_for(q.get(), timeout=20.0)
                        if evt.get("_shutdown"):
                            break
                        safe_evt = {k: v for k, v in evt.items() if k not in ("_pid", "staff_user_ids")}
                        yield f"data: {json.dumps(safe_evt)}\n\n"
                    except asyncio.TimeoutError:
                        yield ": keepalive\n\n"
            except asyncio.CancelledError:
                pass

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-transform",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


class StaffCallCreateIn(BaseModel):
    mode: str = Field(default="video", pattern="^(audio|video)$")
    call_type: str = Field(default="coordinator_call", pattern="^(coordinator_call|paid_consultation)$")


class StaffCallEndIn(BaseModel):
    status: str = Field(default="completed", pattern="^(completed|missed|cancelled)$")
    outcome_notes: str = Field(default="", max_length=2000)
    internal_notes: str = Field(default="", max_length=4000)


class StaffCallNotesIn(BaseModel):
    outcome_notes: str = Field(default="", max_length=2000)
    internal_notes: str = Field(default="", max_length=4000)


class StaffCallScheduleIn(BaseModel):
    mode: str = Field(default="video", pattern="^(audio|video)$")
    call_type: str = Field(default="coordinator_call", pattern="^(coordinator_call|paid_consultation)$")
    scheduled_at: str = Field(..., min_length=10, max_length=64)
    agenda: str = Field(default="", max_length=300)


class StaffCallRescheduleIn(BaseModel):
    scheduled_at: str = Field(..., min_length=10, max_length=64)
    agenda: str = Field(default="", max_length=300)


def _parse_utc_dt(raw: str) -> datetime:
    cleaned = (raw or "").strip().replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(cleaned)
    except ValueError:
        raise HTTPException(422, "Invalid date/time format. Use ISO format (e.g. 2026-12-15T15:00:00Z).")
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


def _serialize_staff_call(c: CallSession) -> dict[str, Any]:
    return {
        "id": c.id,
        "case_id": c.case_id,
        "case_ref": c.case.ref if c.case else "",
        "call_type": c.call_type,
        "mode": c.mode,
        "room_name": c.room_name,
        "status": c.status,
        "schedule_status": c.schedule_status or "",
        "reschedule_note": c.reschedule_note or "",
        "agenda": c.agenda or "",
        "scheduled_at": c.scheduled_at.isoformat() if c.scheduled_at else None,
        "initiated_by_name": c.initiated_by.name if c.initiated_by else "Care Coordinator",
        "started_at": c.started_at.isoformat() if c.started_at else None,
        "ended_at": c.ended_at.isoformat() if c.ended_at else None,
        "duration_seconds": c.duration_seconds or 0,
        "outcome_notes": c.outcome_notes or "",
        "internal_notes": c.internal_notes or "",
        "created_at": c.created_at.isoformat() if c.created_at else None,
    }


@router.post("/staff/cases/{case_id}/calls", status_code=201, tags=["staff"])
def staff_start_call(
    case_id: int,
    payload: StaffCallCreateIn,
    db: Session = Depends(get_db),
    user: User = Depends(current_user),
):
    case = db.get(Case, case_id)
    if not case or not can_view_case(user, case):
        raise HTTPException(404, "Case not found")

    room_name = generate_room_name(case.ref)
    call = CallSession(
        case_id=case.id,
        call_type=payload.call_type,
        mode=payload.mode,
        room_name=room_name,
        initiated_by_role=user.role,
        initiated_by_user_id=user.id,
        status="ringing",
        started_at=utcnow(),
        recording_enabled=False,
    )
    db.add(call)
    db.flush()

    mode_label = "Video call" if payload.mode == "video" else "Audio call"
    audit(db, user, "call_started", "call_session", call.id, case.id, f"{mode_label} ({payload.call_type}) room={room_name}")
    notify_patient(
        db,
        case.patient_id,
        f"Incoming {mode_label.lower()} from {user.name}",
        f"Your care coordinator is calling you regarding Case {case.ref}. Click to join now.",
        case=case,
        event_type="incoming_call",
        link_tab="messages",
    )
    queue_event(
        db,
        "incoming_call",
        patient_id=case.patient_id,
        staff_user_ids=[user.id],
        case_id=case.ref,
        extra={
            "call_id": call.id,
            "mode": call.mode,
            "call_type": call.call_type,
            "caller_name": user.name,
            "caller_role": user.role,
        },
    )
    db.commit()
    db.refresh(call)

    lk = create_livekit_token(
        room_name=call.room_name,
        identity=f"staff-{user.id}",
        display_name=user.name,
        role=user.role,
    )
    return {"call": _serialize_staff_call(call), "livekit": lk}


@router.post("/staff/calls/{call_id}/token", tags=["staff"])
def staff_call_token(
    call_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(current_user),
):
    call = db.get(CallSession, call_id)
    if not call or not call.case or not can_view_case(user, call.case):
        raise HTTPException(404, "Call not found")
    if call.status in ("completed", "cancelled", "missed"):
        raise HTTPException(409, "This call has already ended.")
    if call.status == "scheduled":
        call.status = "active"
        if not call.started_at:
            call.started_at = utcnow()
        mode_label = "video" if call.mode == "video" else "audio"
        notify_patient(
            db,
            call.case.patient_id,
            f"{user.name} is waiting in your scheduled {mode_label} call",
            f"Your coordinator has joined the room for Case {call.case.ref}. Click to join now.",
            case=call.case,
            event_type="incoming_call",
            link_tab="appointments",
        )
        queue_event(
            db,
            "incoming_call",
            patient_id=call.case.patient_id,
            staff_user_ids=[user.id],
            case_id=call.case.ref,
            extra={
                "call_id": call.id,
                "mode": call.mode,
                "call_type": call.call_type,
                "caller_name": user.name,
                "caller_role": user.role,
            },
        )
        queue_event(
            db,
            "case_updated",
            patient_id=call.case.patient_id,
            staff_user_ids=[user.id],
            case_id=call.case.ref,
            extra={"status": "Coordinator joined scheduled call"},
        )
        db.commit()
    lk = create_livekit_token(
        room_name=call.room_name,
        identity=f"staff-{user.id}",
        display_name=user.name,
        role=user.role,
    )
    return {"call": _serialize_staff_call(call), "livekit": lk}


@router.post("/staff/calls/{call_id}/end", tags=["staff"])
def staff_end_call(
    call_id: int,
    payload: StaffCallEndIn,
    db: Session = Depends(get_db),
    user: User = Depends(current_user),
):
    call = db.get(CallSession, call_id)
    if not call or not call.case or not can_view_case(user, call.case):
        raise HTTPException(404, "Call not found")
    now = utcnow()
    call.status = payload.status
    if not call.ended_at:
        call.ended_at = now
    if call.started_at:
        call.duration_seconds = max(0, int((call.ended_at - call.started_at).total_seconds()))
    if payload.outcome_notes.strip():
        call.outcome_notes = payload.outcome_notes.strip()
    if payload.internal_notes.strip():
        call.internal_notes = payload.internal_notes.strip()

    audit(db, user, "call_ended", "call_session", call.id, call.case_id, f"status={call.status} duration={call.duration_seconds}s")
    if call.status == "missed":
        mode_label = "video" if call.mode == "video" else "audio"
        notify_patient(
            db,
            call.case.patient_id,
            f"Missed {mode_label} call from {user.name}",
            f"Your care coordinator tried to reach you regarding Case {call.case.ref}. Send a message or check Appointments to connect.",
            case=call.case,
            event_type="missed_call",
            link_tab="messages",
        )
    queue_event(
        db,
        "call_ended",
        patient_id=call.case.patient_id,
        staff_user_ids=[user.id, call.case.owner_id],
        case_id=call.case.ref,
        extra={"call_id": call.id, "status": call.status},
    )
    db.commit()
    return {"call": _serialize_staff_call(call)}


@router.patch("/staff/calls/{call_id}/notes", tags=["staff"])
def staff_update_call_notes(
    call_id: int,
    payload: StaffCallNotesIn,
    db: Session = Depends(get_db),
    user: User = Depends(current_user),
):
    call = db.get(CallSession, call_id)
    if not call or not call.case or not can_view_case(user, call.case):
        raise HTTPException(404, "Call not found")
    call.outcome_notes = payload.outcome_notes.strip()
    call.internal_notes = payload.internal_notes.strip()
    audit(db, user, "call_notes_saved", "call_session", call.id, call.case_id, "updated call wrap-up notes")
    db.commit()
    return {"call": _serialize_staff_call(call)}


@router.post("/staff/cases/{case_id}/calls/schedule", status_code=201, tags=["staff"])
def staff_schedule_call(
    case_id: int,
    payload: StaffCallScheduleIn,
    db: Session = Depends(get_db),
    user: User = Depends(current_user),
):
    case = db.get(Case, case_id)
    if not case or not can_view_case(user, case):
        raise HTTPException(404, "Case not found")

    scheduled_dt = _parse_utc_dt(payload.scheduled_at)
    room_name = generate_room_name(case.ref)
    call = CallSession(
        case_id=case.id,
        call_type=payload.call_type,
        mode=payload.mode,
        room_name=room_name,
        initiated_by_role=user.role,
        initiated_by_user_id=user.id,
        status="scheduled",
        schedule_status="pending_patient",
        scheduled_at=scheduled_dt,
        agenda=payload.agenda.strip()[:300],
        recording_enabled=False,
    )
    db.add(call)
    db.flush()

    mode_label = "Video call" if payload.mode == "video" else "Audio call"
    when_label = scheduled_dt.strftime("%d %b %Y %H:%M UTC")
    audit(db, user, "call_scheduled", "call_session", call.id, case.id, f"{mode_label} proposed for {when_label}")
    notify_patient(
        db,
        case.patient_id,
        f"{mode_label} proposed by {user.name}",
        f"Proposed for {when_label}. Open Appointments to confirm this time or request a reschedule.",
        case=case,
        event_type="appointment_updated",
        link_tab="appointments",
    )
    queue_event(
        db,
        "case_updated",
        patient_id=case.patient_id,
        staff_user_ids=[user.id, case.owner_id],
        case_id=case.ref,
        extra={"status": f"{mode_label} scheduled"},
    )
    db.commit()
    db.refresh(call)
    return {"call": _serialize_staff_call(call)}


@router.patch("/staff/calls/{call_id}/schedule", tags=["staff"])
def staff_reschedule_call(
    call_id: int,
    payload: StaffCallRescheduleIn,
    db: Session = Depends(get_db),
    user: User = Depends(current_user),
):
    call = db.get(CallSession, call_id)
    if not call or not call.case or not can_view_case(user, call.case):
        raise HTTPException(404, "Call not found")
    if call.status in ("completed", "cancelled", "missed"):
        raise HTTPException(409, "Cannot reschedule a finished call.")

    scheduled_dt = _parse_utc_dt(payload.scheduled_at)
    call.scheduled_at = scheduled_dt
    call.status = "scheduled"
    call.schedule_status = "pending_patient"
    call.reschedule_note = ""
    if payload.agenda.strip():
        call.agenda = payload.agenda.strip()[:300]
    if call.consultation_id:
        consult = db.get(Consultation, call.consultation_id)
        if consult and consult.notes and "[Reschedule requested:" in consult.notes:
            consult.notes = consult.notes.split("[Reschedule requested:", 1)[0].strip()

    mode_label = "Video call" if call.mode == "video" else "Audio call"
    when_label = scheduled_dt.strftime("%d %b %Y %H:%M UTC")
    audit(db, user, "call_rescheduled", "call_session", call.id, call.case_id, f"re-proposed for {when_label}")
    notify_patient(
        db,
        call.case.patient_id,
        f"New {mode_label.lower()} time proposed",
        f"{user.name} proposed {when_label}. Open Appointments to confirm or suggest another time.",
        case=call.case,
        event_type="appointment_updated",
        link_tab="appointments",
    )
    queue_event(
        db,
        "case_updated",
        patient_id=call.case.patient_id,
        staff_user_ids=[user.id, call.case.owner_id],
        case_id=call.case.ref,
        extra={"status": "Updated call time proposed"},
    )
    db.commit()
    db.refresh(call)
    return {"call": _serialize_staff_call(call)}


@router.post("/staff/calls/{call_id}/confirm", tags=["staff"])
def staff_confirm_call(
    call_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(current_user),
):
    call = db.get(CallSession, call_id)
    if not call or not call.case or not can_view_case(user, call.case):
        raise HTTPException(404, "Call not found")
    if call.status in ("completed", "cancelled", "missed"):
        raise HTTPException(409, "Cannot confirm a finished call.")

    call.schedule_status = "confirmed"
    call.reschedule_note = ""
    if call.consultation_id:
        consult = db.get(Consultation, call.consultation_id)
        if consult and consult.notes and "[Reschedule requested:" in consult.notes:
            consult.notes = consult.notes.split("[Reschedule requested:", 1)[0].strip()
    if not call.initiated_by_user_id:
        call.initiated_by_user_id = user.id
    mode_label = "video call" if call.mode == "video" else "audio call"
    when_label = call.scheduled_at.strftime("%d %b %Y %H:%M UTC") if call.scheduled_at else "the scheduled time"
    audit(db, user, "staff_confirmed_call", "call_session", call.id, call.case_id, f"confirmed for {when_label}")
    notify_patient(
        db,
        call.case.patient_id,
        f"{user.name} confirmed your {mode_label}",
        f"Confirmed for {when_label}. Your Join Call button will unlock 5 minutes before the call.",
        case=call.case,
        event_type="appointment_updated",
        link_tab="appointments",
    )
    queue_event(
        db,
        "case_updated",
        patient_id=call.case.patient_id,
        staff_user_ids=[user.id, call.case.owner_id],
        case_id=call.case.ref,
        extra={"status": f"{mode_label.capitalize()} confirmed"},
    )
    db.commit()
    db.refresh(call)
    return {"call": _serialize_staff_call(call)}
