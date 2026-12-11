"""
Keycloak RS256-authenticated JSON API for the Next.js WeCureGlobal Patient Portal.

Routes under `/api/wecure/portal/*` reuse `app/patient_actions.py` and read/write
directly against `wcg-admin-portal`'s PostgreSQL database so coordinator/hospital/finance
updates appear live in the Next.js Patient Portal UI (zero internal notes exposed).
"""

import asyncio
import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Request, UploadFile, status
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .. import config, patient_actions
from ..db import get_db
from ..keycloak_auth import KeycloakPatientIdentity, verify_keycloak_patient
from ..livekit_tokens import create_livekit_token, generate_room_name
from ..models import CallSession, Case, Consultation, Document, Enquiry, FollowUp, Message, Patient, PatientNotification, Quotation, User, utcnow
from ..realtime import hub, queue_event
from ..services import WorkflowError, audit, notify, users_with_role
from ..workflow import CLOSED_STEP, DOC_CATEGORIES, STEPS, TRAVEL_ITEMS, patient_stage

router = APIRouter(prefix="/api/wecure/portal", tags=["Next.js Patient Portal"])


# ---------------------------------------------------------------- helpers
def _initials(name: str) -> str:
    parts = [p for p in (name or "").strip().split() if p]
    if not parts:
        return "WC"
    if len(parts) == 1:
        return parts[0][:2].upper()
    return (parts[0][0] + parts[-1][0]).upper()


def _iso(dt: Optional[datetime]) -> str:
    if not dt:
        return datetime.now(timezone.utc).isoformat()
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc).isoformat()
    return dt.isoformat()


def _case_public_id(case: Case) -> str:
    return case.ref or f"CASE-{case.id}"


def _find_patient(db: Session, identity: KeycloakPatientIdentity) -> Optional[Patient]:
    return db.scalar(select(Patient).where(func.lower(Patient.email) == identity.email.lower()))


def _find_owned_case(db: Session, patient: Patient, case_ref: str) -> Case:
    cleaned = (case_ref or "").strip()
    for c in patient.cases:
        if c.ref == cleaned or f"CASE-{c.id}" == cleaned:
            return c
    # Also match website external_ref (e.g. WCG-20261209-XXXX)
    enq = db.scalar(
        select(Enquiry).where(
            Enquiry.patient_id == patient.id,
            Enquiry.external_ref == cleaned,
        )
    )
    if enq and enq.case:
        return enq.case
    raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Case '{case_ref}' not found for your account.")


def _stage_index_from_step(step: int) -> int:
    if step <= 3:
        return 1
    if step <= 6:
        return 2
    if step <= 8:
        return 3
    if step <= 10:
        return 4
    return 5


def _build_5_milestones(case: Case) -> List[Dict[str, Any]]:
    stage_idx = _stage_index_from_step(case.step)
    is_closed = case.step >= CLOSED_STEP
    defs = [
        (1, "Medical review", "Specialists review your medical reports and clinical history."),
        (2, "Treatment plan", "Compare JCI-accredited hospital options, surgeon credentials, and itemized quotes."),
        (3, "Travel & visa", "Complete visa invitation, flights, accommodation, and airport transfers."),
        (4, "Treatment", "Hospital admission, procedure, and on-ground local coordinator support."),
        (5, "Recovery & follow-up", "Discharge summary, recovery support, and scheduled remote check-ins."),
    ]
    out = []
    for num, title, desc in defs:
        if is_closed or num < stage_idx:
            st = "completed"
            meta = "Completed"
        elif num == stage_idx:
            st = "in_progress"
            meta = STEPS.get(case.step, {}).get("title", "In progress")
        else:
            st = "pending"
            meta = "Upcoming"
        out.append(
            {
                "id": num,
                "step_number": num,
                "title": title,
                "description": desc,
                "status": st,
                "meta_label": meta,
            }
        )
    return out


def _serialize_care_team(case: Case) -> List[Dict[str, Any]]:
    team: List[Dict[str, Any]] = []
    if case.owner:
        team.append(
            {
                "id": case.owner.id,
                "member_name": case.owner.name,
                "initials": _initials(case.owner.name),
                "role_title": "Primary Care Coordinator",
                "sub_detail": "Avg response: <15 mins",
                "member_type": "coordinator",
                "badge_label": "Coordinator Active",
                "email": case.owner.email,
                "hotline_phone": "+44 20 7946 0912",
                "availability_label": "Available 24/7",
                "is_online": True,
            }
        )
    if case.local_coordinator and (not case.owner or case.local_coordinator.id != case.owner.id):
        team.append(
            {
                "id": case.local_coordinator.id,
                "member_name": case.local_coordinator.name,
                "initials": _initials(case.local_coordinator.name),
                "role_title": "Local On-Ground Coordinator",
                "sub_detail": case.country or "Destination Support",
                "member_type": "reviewer",
                "badge_label": "Local Liaison",
                "email": case.local_coordinator.email,
                "hotline_phone": None,
                "availability_label": "On-ground support",
                "is_online": True,
            }
        )
    if not team:
        team.append(
            {
                "id": 0,
                "member_name": "WeCureGlobal Care Desk",
                "initials": "WC",
                "role_title": "International Patient Coordination",
                "sub_detail": "Avg response: <15 mins",
                "member_type": "coordinator",
                "badge_label": "Coordinator Active",
                "email": "care@wecureglobal.com",
                "hotline_phone": "+44 20 7946 0912",
                "availability_label": "Available 24/7",
                "is_online": True,
            }
        )
    return team


def _serialize_documents(case: Case) -> List[Dict[str, Any]]:
    docs = []
    for d in case.documents:
        ext = Path(d.filename).suffix.lstrip(".").upper() or "PDF"
        status_map = {
            "received": "Reviewed",
            "pending": "Pending check",
            "clarification": "Clarification needed",
        }
        docs.append(
            {
                "id": d.id,
                "filename": d.filename,
                "category": d.category,
                "size_bytes": d.size or 0,
                "is_verified": d.review_status == "received",
                "status_label": status_map.get(d.review_status, d.review_status or "Uploaded"),
                "uploaded_by": "patient" if d.uploaded_by_patient else "wecureglobal",
                "file_format": ext,
                "description": d.category,
                "downloadable": bool(d.stored_name),
                "uploaded_at": _iso(d.created_at),
            }
        )
    return docs


def _serialize_action_items(case: Case) -> List[Dict[str, Any]]:
    items = []
    for idx, doc_cat in enumerate(case.missing_docs or [], start=1):
        items.append(
            {
                "id": idx,
                "title": f"Upload {doc_cat}",
                "description": f"Requested by your care coordinator for {case.treatment or 'your medical review'}.",
                "action_type": "upload",
                "cta_label": "Upload",
                "is_required": True,
                "is_completed": False,
            }
        )
    return items


def _serialize_quotations(case: Case) -> List[Dict[str, Any]]:
    visible_statuses = ("Shared with Patient", "Accepted")
    quotes = [q for q in case.quotations if q.status in visible_statuses]
    result: List[Dict[str, Any]] = []
    for q in quotes:
        hosp = q.hospital
        result.append(
            {
                "id": q.id,
                "ref": q.ref or f"Q-{q.id}",
                "hospital_name": hosp.name if hosp else "Partner Hospital",
                "hospital_city": hosp.city if hosp else "",
                "hospital_country": hosp.country if hosp else (case.country or ""),
                "hospital_accreditation": hosp.accreditation if hosp else "",
                "status": q.status,
                "currency": q.currency or "USD",
                "total": q.total,
                "valid_until": q.valid_until or "",
                "inclusions": q.inclusions or "",
                "exclusions": q.exclusions or "",
                "can_accept": case.step == 6 and q.status == "Shared with Patient" and not case.is_closed and not case.on_hold,
                "is_selected": case.selected_quotation_id == q.id or q.status == "Accepted",
                "lines": [
                    {
                        "id": line.id,
                        "description": line.description,
                        "category": line.category,
                        "cost_type": line.cost_type,
                        "amount": round(float(line.amount or 0), 2),
                    }
                    for line in q.lines
                ],
                "created_at": _iso(q.created_at),
            }
        )
    return result


def _unread_outbound_count(case: Case) -> int:
    return sum(
        1
        for m in case.messages
        if m.visible_to_patient and m.direction == "out" and not bool(m.read_by_patient)
    )


def _serialize_travel_checklist(case: Case) -> List[Dict[str, Any]]:
    raw = case.travel_checklist or {}
    items = []
    order = 1
    for key, label in TRAVEL_ITEMS.items():
        val = raw.get(key)
        if val == "not_needed":
            continue
        if val in (True, "done", "completed"):
            st = "done"
            action_type = "none"
            cta = ""
        elif key in ("visa", "invitation_letter"):
            st = "required" if key == "visa" and case.step >= 7 else "in_preparation"
            action_type = "upload" if st == "required" else "none"
            cta = f"Upload {label.lower()}" if action_type == "upload" else ""
        elif key == "flights":
            st = "pending_visa"
            action_type = "none"
            cta = ""
        else:
            st = "in_preparation"
            action_type = "none"
            cta = ""
        items.append(
            {
                "id": order,
                "milestone_id": 3,
                "title": label,
                "description": f"Coordinated with your care team ({case.country or 'destination'}).",
                "status": st,
                "action_type": action_type,
                "cta_label": cta,
                "linked_document_id": None,
                "display_order": order,
            }
        )
        order += 1

    # Surface any requested missing documents as required upload tasks too
    for doc_cat in case.missing_docs or []:
        items.insert(
            0,
            {
                "id": 100 + order,
                "milestone_id": _stage_index_from_step(case.step),
                "title": doc_cat,
                "description": "Requested by your coordinator so we can proceed with your case.",
                "status": "required",
                "action_type": "upload",
                "cta_label": f"Upload {doc_cat.lower()}",
                "linked_document_id": None,
                "display_order": 0,
            },
        )
        order += 1
    return items


def _serialize_quotations(case: Case) -> List[Dict[str, Any]]:
    visible_statuses = ("Shared with Patient", "Accepted")
    quotes = [q for q in case.quotations if q.status in visible_statuses]
    result: List[Dict[str, Any]] = []
    for q in quotes:
        hosp = q.hospital
        result.append(
            {
                "id": q.id,
                "ref": q.ref or f"Q-{q.id}",
                "hospital_name": hosp.name if hosp else "Partner Hospital",
                "hospital_city": hosp.city if hosp else "",
                "hospital_country": hosp.country if hosp else (case.country or ""),
                "hospital_accreditation": hosp.accreditation if hosp else "",
                "status": q.status,
                "currency": q.currency or "USD",
                "total": q.total,
                "valid_until": q.valid_until or "",
                "inclusions": q.inclusions or "",
                "exclusions": q.exclusions or "",
                "can_accept": case.step == 6 and q.status == "Shared with Patient" and not case.is_closed and not case.on_hold,
                "is_selected": case.selected_quotation_id == q.id or q.status == "Accepted",
                "lines": [
                    {
                        "id": line.id,
                        "description": line.description,
                        "category": line.category,
                        "cost_type": line.cost_type,
                        "amount": round(float(line.amount or 0), 2),
                    }
                    for line in q.lines
                ],
                "created_at": _iso(q.created_at),
            }
        )
    return result


def _unread_outbound_count(case: Case) -> int:
    return sum(
        1
        for m in case.messages
        if m.visible_to_patient and m.direction == "out" and not bool(m.read_by_patient)
    )


def _build_dashboard_payload(
    identity: KeycloakPatientIdentity,
    patient: Optional[Patient],
    requested_case_id: Optional[str],
    db: Session,
) -> Dict[str, Any]:
    patient_info = {
        "id": str(patient.id) if patient else identity.sub,
        "first_name": identity.first_name,
        "last_name": identity.last_name,
        "full_name": patient.name if patient else identity.full_name,
        "email": identity.email,
        "is_verified": identity.email_verified,
    }

    if not patient or not patient.cases:
        if requested_case_id:
            raise HTTPException(status_code=404, detail=f"Case '{requested_case_id}' not found in your Patient Portal.")
        return {
            "patient": patient_info,
            "has_cases": False,
            "active_case": None,
            "stage": None,
            "action_items": [],
            "documents": [],
            "milestones": [],
            "care_team": [],
            "quotations": [],
            "badges": {"stage_badge": "Stage 1", "options_count": 0, "pending_documents_count": 0, "unread_messages_count": 0},
            "all_cases": [],
        }

    active_case = _find_owned_case(db, patient, requested_case_id) if requested_case_id else patient.cases[0]
    audit(db, None, "patient_portal_view", "case", active_case.id, active_case.id, "dashboard", actor=f"{patient.name} (patient portal)")
    db.commit()

    stage_idx = _stage_index_from_step(active_case.step)
    stage_label = patient_stage(active_case)
    step_info = STEPS.get(active_case.step, {"title": "Closed", "desc": "Case completed."})

    published_quotes = [q for q in active_case.quotations if q.status == "Shared with Patient"]
    unread_count = _unread_outbound_count(active_case)
    action_items = _serialize_action_items(active_case)

    headline = (
        f"Your {len(published_quotes)} hospital options are ready for review"
        if published_quotes
        else f"{stage_label}: {step_info['title']}"
    )
    reviewer_quote = (
        active_case.travel_notes
        if active_case.step >= 8 and active_case.travel_notes
        else f"Current status: {active_case.status}. {step_info['desc']}"
    )

    return {
        "patient": patient_info,
        "has_cases": True,
        "active_case": {
            "case_id": _case_public_id(active_case),
            "patient_name": patient.name,
            "email": patient.email or identity.email,
            "phone_number": patient.phone or "",
            "country": patient.country or "",
            "procedure_or_diagnosis": active_case.treatment or "Medical Consultation",
            "considered_countries": active_case.country or "Flexible / Recommended",
            "clinical_notes": "",
            "travelling_party": "Patient",
            "travel_window": active_case.arrival_date or "Flexible — to be confirmed",
            "status": active_case.status,
            "is_closed": bool(active_case.is_closed),
            "created_at": _iso(active_case.created_at),
        },
        "stage": {
            "current_stage": stage_idx,
            "total_stages": 5,
            "phase_label": f"Stage {stage_idx}: {stage_label}",
            "headline": headline,
            "reviewer_name": active_case.owner.name if active_case.owner else "WeCure Clinical Board",
            "reviewer_role": "Assigned Care Coordinator" if active_case.owner else "Specialist Review Panel",
            "reviewer_quote": reviewer_quote,
        },
        "action_items": action_items,
        "documents": _serialize_documents(active_case),
        "milestones": _build_5_milestones(active_case),
        "care_team": _serialize_care_team(active_case),
        "quotations": _serialize_quotations(active_case),
        "badges": {
            "stage_badge": f"Stage {stage_idx}",
            "options_count": len(published_quotes),
            "pending_documents_count": len(action_items),
            "unread_messages_count": min(unread_count, 99),
        },
        "all_cases": [
            {
                "case_id": _case_public_id(c),
                "procedure_or_diagnosis": c.treatment or "Medical Consultation",
                "considered_countries": c.country or "Flexible",
                "current_stage": _stage_index_from_step(c.step),
                "status": c.status,
                "created_at": _iso(c.created_at),
            }
            for c in patient.cases
        ],
    }


# ---------------------------------------------------------------- schemas
class ClaimCaseIn(BaseModel):
    claim_token: str = ""


class CaseUpdateIn(BaseModel):
    model_config = ConfigDict(extra="ignore")
    procedure_or_diagnosis: Optional[str] = Field(default=None, max_length=200)
    considered_countries: Optional[str] = Field(default=None, max_length=255)
    travelling_party: Optional[str] = Field(default=None, max_length=80)
    travel_window: Optional[str] = Field(default=None, max_length=120)
    clinical_notes: Optional[str] = Field(default=None, max_length=4000)


class MessageCreateIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    body: str = Field(..., min_length=1, max_length=4000)


class RescheduleIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    preferred_time_note: str = Field(..., min_length=3, max_length=500)


class QuotationChangeRequestIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    notes: str = Field(..., min_length=3, max_length=2000)


class ConsultationRequestIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    specialty: str = Field(default="", max_length=80)
    preferred_time: str = Field(default="", max_length=60)
    details: str = Field(default="", max_length=2000)


class NotificationReadIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    notification_id: Optional[int] = None


class PatientCallRequestIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mode: str = Field(default="video", pattern="^(audio|video)$")
    scheduled_at: str = Field(..., min_length=10, max_length=64)
    agenda: str = Field(default="", max_length=300)


_LEGACY_ACTIVATE_RE = re.compile(
    r"\s*Activate your WCG account to follow your case and upload your reports:\s*\S+",
    re.IGNORECASE,
)


# ---------------------------------------------------------------- endpoints
@router.post("/claim-case")
def claim_case(
    payload: ClaimCaseIn,
    identity: KeycloakPatientIdentity = Depends(verify_keycloak_patient),
    db: Session = Depends(get_db),
):
    _ = payload
    patient = _find_patient(db, identity)
    case_ref = _case_public_id(patient.cases[0]) if (patient and patient.cases) else ""
    return {
        "status": "success",
        "case_id": case_ref,
        "message": "Your case is linked to your Patient Portal.",
    }


@router.get("/dashboard")
def get_dashboard(
    case_id: Optional[str] = Query(default=None),
    identity: KeycloakPatientIdentity = Depends(verify_keycloak_patient),
    db: Session = Depends(get_db),
):
    patient = _find_patient(db, identity)
    return _build_dashboard_payload(identity, patient, case_id, db)


@router.patch("/cases/{case_id}")
def update_case(
    case_id: str,
    payload: CaseUpdateIn,
    identity: KeycloakPatientIdentity = Depends(verify_keycloak_patient),
    db: Session = Depends(get_db),
):
    patient = _find_patient(db, identity)
    if not patient:
        raise HTTPException(status_code=404, detail="Patient profile not found.")
    case = _find_owned_case(db, patient, case_id)
    if payload.procedure_or_diagnosis is not None:
        case.treatment = payload.procedure_or_diagnosis.strip()[:160]
    if payload.considered_countries is not None:
        case.country = payload.considered_countries.strip()[:80]
    if payload.travel_window is not None:
        case.arrival_date = payload.travel_window.strip()[:20]
    audit(db, None, "patient_case_updated", "case", case.id, case.id, "updated summary in portal", actor=f"{patient.name} (patient portal)")
    db.commit()
    return _build_dashboard_payload(identity, patient, _case_public_id(case), db)


@router.get("/cases/{case_id}/journey")
def get_journey(
    case_id: str,
    identity: KeycloakPatientIdentity = Depends(verify_keycloak_patient),
    db: Session = Depends(get_db),
):
    patient = _find_patient(db, identity)
    if not patient:
        raise HTTPException(status_code=404, detail="Patient profile not found.")
    case = _find_owned_case(db, patient, case_id)
    stage_idx = _stage_index_from_step(case.step)
    step_info = STEPS.get(case.step, {"title": "Closed", "desc": "Case completed."})
    return {
        "case_id": _case_public_id(case),
        "procedure_or_diagnosis": case.treatment or "Medical Consultation",
        "current_stage": stage_idx,
        "total_stages": 5,
        "milestones": _build_5_milestones(case),
        "current_step_title": patient_stage(case),
        "current_step_subtitle": step_info["desc"],
        "tasks": _serialize_travel_checklist(case),
    }


@router.get("/cases/{case_id}/appointments")
def get_appointments(
    case_id: str,
    identity: KeycloakPatientIdentity = Depends(verify_keycloak_patient),
    db: Session = Depends(get_db),
):
    patient = _find_patient(db, identity)
    if not patient:
        raise HTTPException(status_code=404, detail="Patient profile not found.")
    case = _find_owned_case(db, patient, case_id)

    upcoming: List[Dict[str, Any]] = []
    past: List[Dict[str, Any]] = []

    # 1. Scheduled Coordinator Calls (exclude consultation-linked calls so paid consultations render once below)
    now_utc = utcnow()
    cs_by_consult: Dict[int, CallSession] = {}
    for cs in case.call_sessions:
        if cs.consultation_id:
            cs_by_consult.setdefault(cs.consultation_id, cs)
            continue
        if cs.status not in ("scheduled", "active", "completed", "cancelled", "missed"):
            continue
        if cs.status == "ringing":
            continue
        if not cs.scheduled_at and cs.status == "scheduled":
            continue
        mode_title = "Coordinator Video Call" if cs.mode == "video" else "Coordinator Audio Call"
        sched_st = cs.schedule_status or ("confirmed" if cs.status in ("active", "completed") else "pending_patient")
        window_open = (
            cs.status == "active"
            or (
                cs.status == "scheduled"
                and sched_st == "confirmed"
                and (not cs.scheduled_at or now_utc >= cs.scheduled_at - timedelta(minutes=5))
            )
        )
        item = {
            "id": 20000 + cs.id,
            "call_session_id": cs.id,
            "call_type": cs.call_type or "coordinator_call",
            "mode": cs.mode or "video",
            "schedule_status": sched_st,
            "can_join": window_open,
            "title": mode_title,
            "provider_name": cs.initiated_by.name if cs.initiated_by else (case.owner.name if case.owner else "Care Coordinator"),
            "provider_specialty": "Free Coordinator Call" if cs.call_type == "coordinator_call" else "Paid Medical Consultation",
            "description": cs.agenda or cs.outcome_notes or "Scheduled coordination call",
            "scheduled_at": _iso(cs.scheduled_at or cs.started_at or cs.created_at),
            "duration_minutes": max(15, int(round((cs.duration_seconds or 0) / 60))) if cs.duration_seconds else 30,
            "status": (
                "completed"
                if cs.status == "completed"
                else ("cancelled" if cs.status in ("cancelled", "missed") else ("reschedule_requested" if sched_st == "reschedule_requested" else "upcoming"))
            ),
            "meeting_url": None,
            "reschedule_note": cs.reschedule_note or None,
        }
        if cs.status in ("completed", "cancelled", "missed"):
            past.append(item)
        else:
            upcoming.append(item)

    # 2. Paid Medical Consultations (separate from free coordinator calls; payment-gated LiveKit room)
    for c in case.consultations:
        linked = cs_by_consult.get(c.id)
        is_paid_confirmed = c.payment_status == "paid" and c.status == "confirmed"
        linked_sched_status = (linked.schedule_status or "confirmed") if (is_paid_confirmed and linked) else ""
        resched_marker = "[Reschedule requested:"
        if linked:
            resched_note = (linked.reschedule_note or "").strip() or None
        elif c.notes and resched_marker in c.notes:
            resched_note = c.notes.split(resched_marker, 1)[1].rstrip("]").strip() or None
        else:
            resched_note = None
        clean_notes = (
            c.notes.split(resched_marker, 1)[0].strip()
            if (c.notes and resched_marker in c.notes)
            else (c.notes or "")
        )
        paid_window_open = bool(
            is_paid_confirmed
            and linked
            and linked_sched_status != "reschedule_requested"
            and (
                linked.status == "active"
                or (
                    linked.status == "scheduled"
                    and (not linked.scheduled_at or now_utc >= linked.scheduled_at - timedelta(minutes=5))
                )
            )
        )
        appt_status = (
            "completed"
            if c.status == "completed"
            else (
                "cancelled"
                if c.status == "cancelled"
                else ("reschedule_requested" if (resched_note or linked_sched_status == "reschedule_requested") else "upcoming")
            )
        )
        fee_label = f"{c.currency} {c.fee:,.0f}" if c.fee else ""
        pay_badge = "Paid" if c.payment_status == "paid" else "Payment pending"
        desc_parts = [p for p in [f"Paid Medical Consultation ({pay_badge})", fee_label, clean_notes] if p]
        item = {
            "id": c.id,
            "call_session_id": linked.id if (is_paid_confirmed and linked) else None,
            "call_type": "paid_consultation",
            "mode": linked.mode if linked else "video",
            "schedule_status": linked_sched_status,
            "can_join": paid_window_open,
            "title": "Paid Specialist Consultation",
            "provider_name": c.doctor_name or "Assigned Specialist",
            "provider_specialty": c.specialty or case.specialty or "Paid Medical Consultation",
            "description": " · ".join(desc_parts),
            "scheduled_at": (
                _iso(linked.scheduled_at)
                if (linked and linked.scheduled_at)
                else (c.appointment_at or _iso(c.created_at))
            ),
            "duration_minutes": 45,
            "status": appt_status,
            "meeting_url": None,
            "reschedule_note": resched_note,
        }
        if item["status"] in ("completed", "cancelled"):
            past.append(item)
        else:
            upcoming.append(item)

    for f in case.followups:
        resched_marker = "[Reschedule requested:"
        resched_note = None
        if f.notes and resched_marker in f.notes:
            resched_note = f.notes.split(resched_marker, 1)[1].rstrip("]").strip()
        appt_status = "completed" if f.done else ("reschedule_requested" if resched_note else "upcoming")
        item = {
            "id": 10000 + f.id,
            "title": f.label or "Coordinator Follow-Up",
            "provider_name": case.owner.name if case.owner else "Care Coordinator",
            "provider_specialty": "Care Coordination",
            "description": f.notes or "Scheduled check-in",
            "scheduled_at": _iso(f.due_at),
            "duration_minutes": 30,
            "status": appt_status,
            "meeting_url": None,
            "reschedule_note": resched_note,
        }
        if f.done:
            past.append(item)
        else:
            upcoming.append(item)

    return {"case_id": _case_public_id(case), "upcoming": upcoming, "past": past}


@router.post("/cases/{case_id}/appointments/request", status_code=status.HTTP_201_CREATED)
def request_consultation_endpoint(
    case_id: str,
    payload: ConsultationRequestIn,
    identity: KeycloakPatientIdentity = Depends(verify_keycloak_patient),
    db: Session = Depends(get_db),
):
    patient = _find_patient(db, identity)
    if not patient:
        raise HTTPException(status_code=404, detail="Patient profile not found.")
    case = _find_owned_case(db, patient, case_id)
    try:
        c = patient_actions.request_consultation(
            db,
            patient,
            case,
            payload.specialty or case.specialty or "",
            payload.preferred_time,
            payload.details,
        )
        db.commit()
    except WorkflowError as exc:
        db.rollback()
        raise HTTPException(status_code=422, detail=str(exc))

    return {
        "id": c.id,
        "title": "Specialist Consultation",
        "provider_name": c.doctor_name or "To be confirmed",
        "provider_specialty": c.specialty or case.specialty or "",
        "description": c.patient_request or "Consultation request received — coordinator confirming slot",
        "scheduled_at": c.appointment_at or _iso(c.created_at),
        "duration_minutes": 45,
        "status": "upcoming",
        "meeting_url": None,
        "reschedule_note": None,
    }


@router.post("/cases/{case_id}/appointments/{appointment_id}/reschedule")
def reschedule_appointment(
    case_id: str,
    appointment_id: int,
    payload: RescheduleIn,
    identity: KeycloakPatientIdentity = Depends(verify_keycloak_patient),
    db: Session = Depends(get_db),
):
    patient = _find_patient(db, identity)
    if not patient:
        raise HTTPException(status_code=404, detail="Patient profile not found.")
    case = _find_owned_case(db, patient, case_id)
    note_clean = payload.preferred_time_note.strip()
    marker = f"[Reschedule requested: {note_clean}]"

    if appointment_id >= 10000:
        f = db.scalar(select(FollowUp).where(FollowUp.id == appointment_id - 10000, FollowUp.case_id == case.id))
        if f:
            base = (f.notes or "").split("[Reschedule requested:")[0].strip()
            f.notes = f"{base} {marker}".strip()
    else:
        c = db.scalar(select(Consultation).where(Consultation.id == appointment_id, Consultation.case_id == case.id))
        if c:
            base = (c.notes or "").split("[Reschedule requested:")[0].strip()
            c.notes = f"{base} {marker}".strip()

    try:
        patient_actions.send_message(
            db,
            patient,
            case,
            f"Reschedule request for appointment #{appointment_id}: {note_clean}",
        )
        db.commit()
    except WorkflowError as exc:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(exc))
    return {
        "id": appointment_id,
        "title": "Appointment",
        "provider_name": case.owner.name if case.owner else "Care Coordinator",
        "provider_specialty": "",
        "description": "Reschedule request sent to your coordinator",
        "scheduled_at": _iso(datetime.now(timezone.utc)),
        "duration_minutes": 30,
        "status": "reschedule_requested",
        "meeting_url": None,
        "reschedule_note": note_clean,
    }


@router.post("/cases/{case_id}/quotations/{quotation_id}/accept")
def accept_quotation(
    case_id: str,
    quotation_id: int,
    identity: KeycloakPatientIdentity = Depends(verify_keycloak_patient),
    db: Session = Depends(get_db),
):
    patient = _find_patient(db, identity)
    if not patient:
        raise HTTPException(status_code=404, detail="Patient profile not found.")
    case = _find_owned_case(db, patient, case_id)
    try:
        patient_actions.choose_option(db, patient, case, quotation_id)
        db.commit()
    except WorkflowError as exc:
        db.rollback()
        raise HTTPException(status_code=422, detail=str(exc))
    return _build_dashboard_payload(identity, patient, _case_public_id(case), db)


@router.post("/cases/{case_id}/quotations/request-changes")
def request_quotation_changes(
    case_id: str,
    payload: QuotationChangeRequestIn,
    identity: KeycloakPatientIdentity = Depends(verify_keycloak_patient),
    db: Session = Depends(get_db),
):
    patient = _find_patient(db, identity)
    if not patient:
        raise HTTPException(status_code=404, detail="Patient profile not found.")
    case = _find_owned_case(db, patient, case_id)
    try:
        patient_actions.request_changes(db, patient, case, payload.notes)
        db.commit()
    except WorkflowError as exc:
        db.rollback()
        raise HTTPException(status_code=422, detail=str(exc))
    return _build_dashboard_payload(identity, patient, _case_public_id(case), db)


@router.get("/cases/{case_id}/documents")
def list_documents(
    case_id: str,
    identity: KeycloakPatientIdentity = Depends(verify_keycloak_patient),
    db: Session = Depends(get_db),
):
    patient = _find_patient(db, identity)
    if not patient:
        raise HTTPException(status_code=404, detail="Patient profile not found.")
    case = _find_owned_case(db, patient, case_id)
    return {
        "case_id": _case_public_id(case),
        "documents": _serialize_documents(case),
        "required_uploads": _serialize_action_items(case),
    }


@router.post("/cases/{case_id}/documents")
def upload_document(
    case_id: str,
    file: UploadFile = File(...),
    action_item_id: Optional[int] = Form(default=None),
    checklist_item_id: Optional[int] = Form(default=None),
    identity: KeycloakPatientIdentity = Depends(verify_keycloak_patient),
    db: Session = Depends(get_db),
):
    patient = _find_patient(db, identity)
    if not patient:
        raise HTTPException(status_code=404, detail="Patient profile not found.")
    case = _find_owned_case(db, patient, case_id)
    content = file.file.read(config.MAX_UPLOAD_BYTES + 1)
    if len(content) > config.MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail=f"File exceeds {config.MAX_UPLOAD_MB} MB limit.")

    category = "Other supporting document"
    if action_item_id is not None and case.missing_docs and 1 <= action_item_id <= len(case.missing_docs):
        candidate = case.missing_docs[action_item_id - 1]
        if candidate in DOC_CATEGORIES:
            category = candidate
    elif checklist_item_id is not None and "passport" in (file.filename or "").lower():
        category = "Passport / ID"

    try:
        patient_actions.upload(
            db,
            patient,
            case,
            category,
            file.filename or "document.pdf",
            content,
            file.content_type or "application/octet-stream",
        )
        db.commit()
    except WorkflowError as exc:
        db.rollback()
        raise HTTPException(status_code=422, detail=str(exc))

    return _build_dashboard_payload(identity, patient, _case_public_id(case), db)


@router.get("/cases/{case_id}/documents/{document_id}/download")
def download_document(
    case_id: str,
    document_id: int,
    identity: KeycloakPatientIdentity = Depends(verify_keycloak_patient),
    db: Session = Depends(get_db),
):
    patient = _find_patient(db, identity)
    if not patient:
        raise HTTPException(status_code=404, detail="Patient profile not found.")
    case = _find_owned_case(db, patient, case_id)
    doc = db.scalar(select(Document).where(Document.id == document_id, Document.case_id == case.id))
    if not doc or not doc.stored_name:
        raise HTTPException(status_code=404, detail="Document not found.")

    upload_root = config.UPLOAD_DIR.resolve()
    file_path = (config.UPLOAD_DIR / doc.stored_name).resolve()
    if not str(file_path).startswith(str(upload_root)) or not file_path.is_file():
        raise HTTPException(status_code=404, detail="Document file unavailable on storage.")

    audit(db, None, "patient_document_download", "document", doc.id, case.id, doc.filename, actor=f"{patient.name} (patient portal)")
    db.commit()
    return FileResponse(path=str(file_path), filename=doc.filename)


@router.delete("/cases/{case_id}/documents/{document_id}")
def delete_document(
    case_id: str,
    document_id: int,
    identity: KeycloakPatientIdentity = Depends(verify_keycloak_patient),
    db: Session = Depends(get_db),
):
    patient = _find_patient(db, identity)
    if not patient:
        raise HTTPException(status_code=404, detail="Patient profile not found.")
    case = _find_owned_case(db, patient, case_id)
    doc = db.scalar(select(Document).where(Document.id == document_id, Document.case_id == case.id))
    if not doc:
        raise HTTPException(status_code=404, detail="Document not found.")
    if not doc.uploaded_by_patient:
        raise HTTPException(status_code=403, detail="Hospital or coordinator-issued documents cannot be deleted.")

    stored_name = doc.stored_name
    filename = doc.filename
    db.delete(doc)
    audit(db, None, "patient_document_deleted", "document", document_id, case.id, filename, actor=f"{patient.name} (patient portal)")
    db.commit()

    if stored_name:
        try:
            upload_root = config.UPLOAD_DIR.resolve()
            file_path = (config.UPLOAD_DIR / stored_name).resolve()
            if str(file_path).startswith(str(upload_root)) and file_path.is_file():
                file_path.unlink(missing_ok=True)
        except OSError:
            pass

    return _build_dashboard_payload(identity, patient, _case_public_id(case), db)


@router.get("/cases/{case_id}/travel")
def get_travel(
    case_id: str,
    identity: KeycloakPatientIdentity = Depends(verify_keycloak_patient),
    db: Session = Depends(get_db),
):
    patient = _find_patient(db, identity)
    if not patient:
        raise HTTPException(status_code=404, detail="Patient profile not found.")
    case = _find_owned_case(db, patient, case_id)
    checklist = _serialize_travel_checklist(case)
    completed = sum(1 for c in checklist if c["status"] == "done")
    accepted_quote = next((q for q in case.quotations if q.status == "Accepted"), None)
    hospital_name = accepted_quote.hospital.name if (accepted_quote and accepted_quote.hospital) else ""

    travel_plan = {
        "destination_city": accepted_quote.hospital.city if (accepted_quote and accepted_quote.hospital) else "",
        "destination_country": case.country or "",
        "target_departure_date": case.arrival_date or "To be confirmed",
        "flight_number": "",
        "airline": "Coordinated with concierge",
        "departure_airport_code": "HOME",
        "departure_airport_name": patient.country or "Your departure airport",
        "arrival_airport_code": (case.country[:3].upper() if case.country else "TBD"),
        "arrival_airport_name": case.country or "Destination Airport",
        "flight_duration_label": "To be confirmed",
        "recommended_dates_label": case.arrival_date or "To be confirmed",
        "hotel_name": f"Partner Recovery Hotel ({case.country or 'Destination'})",
        "hotel_distance_label": f"Near {hospital_name}" if hospital_name else "Near selected partner hospital",
        "hotel_nights_label": case.travel_notes or "Arranged by your care coordinator",
        "hotel_accessibility_note": "Accessible recovery room available on request",
        "hotel_companion_note": "Companion stay coordinated with hotel",
        "hotel_confirmation_no": case.hospital_confirmation_ref or "Pending confirmation",
        "hotel_status": "Confirmed" if case.hospital_confirmed else "Pending",
        "transfer_protocol": "Terminal gate greeting with WecureGlobal nameboard",
        "transfer_liaison_name": case.local_coordinator.name if case.local_coordinator else (case.owner.name if case.owner else "WeCure Concierge"),
        "transfer_liaison_phone": "+44 20 7946 0912",
        "transfer_vehicle_name": "Private Medical Transfer",
        "transfer_vehicle_notes": "Climate-controlled · Luggage assist included",
        "hospital_district_name": hospital_name or f"{case.country or 'International'} Partner Medical Network",
        "destination_timezone": "",
        "destination_languages": "English & Local Care",
    }

    return {
        "case_id": _case_public_id(case),
        "current_stage": _stage_index_from_step(case.step),
        "total_stages": 5,
        "completed_count": completed,
        "total_checklist_count": len(checklist),
        "checklist": checklist,
        "travel_plan": travel_plan,
        "care_team": _serialize_care_team(case),
    }


@router.get("/cases/{case_id}/messages")
def get_messages(
    case_id: str,
    identity: KeycloakPatientIdentity = Depends(verify_keycloak_patient),
    db: Session = Depends(get_db),
):
    patient = _find_patient(db, identity)
    if not patient:
        raise HTTPException(status_code=404, detail="Patient profile not found.")
    case = _find_owned_case(db, patient, case_id)

    visible = [m for m in reversed(case.messages) if m.visible_to_patient]
    stage_idx = _stage_index_from_step(case.step)
    accepted_quote = next((q for q in case.quotations if q.status == "Accepted"), None)

    serialized = []
    latest_doc_req_id = next(
        (
            m.id
            for m in reversed(visible)
            if m.direction == "out"
            and (m.subject or "").startswith(("Document requested:", "Documents requested:", "Medical documents required"))
        ),
        None,
    )
    for m in visible:
        is_patient = m.direction == "in"
        sender_name = patient.name if is_patient else (m.author.name if m.author else (case.owner.name if case.owner else "Care Coordinator"))
        clean_body = _LEGACY_ACTIVATE_RE.sub("", m.body or "").strip()
        body_text = f"{m.subject}\n{clean_body}".strip() if (m.subject and not is_patient and m.subject != "Message from patient") else clean_body
        show_upload_cta = (m.id == latest_doc_req_id) and bool(case.missing_docs)
        serialized.append(
            {
                "id": m.id,
                "sender_role": "patient" if is_patient else "coordinator",
                "sender_name": sender_name,
                "body": body_text,
                "action_title": f"Please upload: {', '.join(case.missing_docs)}" if show_upload_cta else None,
                "action_cta_label": "Upload now" if show_upload_cta else None,
                "linked_action_item_id": 1 if show_upload_cta else None,
                "is_read": True if is_patient else bool(m.read_by_patient),
                "created_at": _iso(m.created_at),
            }
        )

    unread_count = _unread_outbound_count(case)

    return {
        "case_id": _case_public_id(case),
        "procedure_or_diagnosis": case.treatment or "Medical Consultation",
        "partner_hospital_name": accepted_quote.hospital.name if (accepted_quote and accepted_quote.hospital) else "",
        "current_stage": stage_idx,
        "total_stages": 5,
        "current_stage_label": patient_stage(case),
        "overall_progress_pct": min(100, int(round((stage_idx / 5) * 100))),
        "destination_label": case.country or "",
        "estimated_flight_label": "",
        "destination_timezone": "",
        "messages": serialized,
        "care_team": _serialize_care_team(case),
        "unread_count": unread_count,
        "is_closed": bool(case.is_closed),
    }


@router.post("/cases/{case_id}/messages", status_code=status.HTTP_201_CREATED)
def post_message(
    case_id: str,
    payload: MessageCreateIn,
    identity: KeycloakPatientIdentity = Depends(verify_keycloak_patient),
    db: Session = Depends(get_db),
):
    patient = _find_patient(db, identity)
    if not patient:
        raise HTTPException(status_code=404, detail="Patient profile not found.")
    case = _find_owned_case(db, patient, case_id)
    try:
        patient_actions.send_message(db, patient, case, payload.body)
        db.commit()
    except WorkflowError as exc:
        db.rollback()
        raise HTTPException(status_code=422, detail=str(exc))

    latest = db.scalar(
        select(Message)
        .where(Message.case_id == case.id, Message.direction == "in")
        .order_by(Message.id.desc())
        .limit(1)
    )
    return {
        "id": latest.id if latest else 0,
        "sender_role": "patient",
        "sender_name": patient.name,
        "body": latest.body if latest else payload.body.strip(),
        "action_title": None,
        "action_cta_label": None,
        "linked_action_item_id": None,
        "is_read": True,
        "created_at": _iso(latest.created_at if latest else None),
    }


@router.patch("/cases/{case_id}/messages/read")
def mark_messages_read(
    case_id: str,
    identity: KeycloakPatientIdentity = Depends(verify_keycloak_patient),
    db: Session = Depends(get_db),
):
    patient = _find_patient(db, identity)
    if not patient:
        raise HTTPException(status_code=404, detail="Patient profile not found.")
    case = _find_owned_case(db, patient, case_id)
    updated = 0
    for m in case.messages:
        if m.visible_to_patient and m.direction == "out" and not bool(m.read_by_patient):
            m.read_by_patient = True
            updated += 1
    if updated:
        db.commit()
    return {"status": "ok", "updated_count": updated}


@router.get("/notifications")
def list_notifications(
    identity: KeycloakPatientIdentity = Depends(verify_keycloak_patient),
    db: Session = Depends(get_db),
):
    patient = _find_patient(db, identity)
    if not patient:
        return {"unread_count": 0, "notifications": []}
    rows = list(
        db.scalars(
            select(PatientNotification)
            .where(PatientNotification.patient_id == patient.id)
            .order_by(PatientNotification.id.desc())
            .limit(30)
        )
    )
    unread_count = db.scalar(
        select(func.count(PatientNotification.id)).where(
            PatientNotification.patient_id == patient.id,
            PatientNotification.is_read.is_(False),
        )
    ) or 0
    return {
        "unread_count": int(unread_count),
        "notifications": [
            {
                "id": n.id,
                "case_ref": n.case_ref or "",
                "event_type": n.event_type,
                "title": n.title,
                "body": n.body,
                "link_tab": n.link_tab or "dashboard",
                "is_read": bool(n.is_read),
                "created_at": _iso(n.created_at),
            }
            for n in rows
        ],
    }


@router.patch("/notifications/read")
def mark_notifications_read(
    payload: Optional[NotificationReadIn] = None,
    identity: KeycloakPatientIdentity = Depends(verify_keycloak_patient),
    db: Session = Depends(get_db),
):
    patient = _find_patient(db, identity)
    if not patient:
        return {"status": "ok", "updated_count": 0}
    stmt = select(PatientNotification).where(
        PatientNotification.patient_id == patient.id,
        PatientNotification.is_read.is_(False),
    )
    if payload and payload.notification_id is not None:
        stmt = stmt.where(PatientNotification.id == payload.notification_id)
    rows = list(db.scalars(stmt))
    for n in rows:
        n.is_read = True
    if rows:
        db.commit()
    return {"status": "ok", "updated_count": len(rows)}


def _serialize_patient_call(c: CallSession) -> Dict[str, Any]:
    """Never expose internal_notes to the Patient Portal."""
    return {
        "id": c.id,
        "case_id": _case_public_id(c.case) if c.case else "",
        "call_type": c.call_type,
        "mode": c.mode,
        "status": c.status,
        "schedule_status": c.schedule_status or "",
        "reschedule_note": c.reschedule_note or "",
        "agenda": c.agenda or "",
        "caller_name": c.initiated_by.name if c.initiated_by else "Care Coordinator",
        "caller_role": "Care Coordinator" if c.call_type == "coordinator_call" else "Specialist Physician",
        "scheduled_at": _iso(c.scheduled_at) if c.scheduled_at else None,
        "started_at": _iso(c.started_at) if c.started_at else None,
        "ended_at": _iso(c.ended_at) if c.ended_at else None,
        "duration_seconds": c.duration_seconds or 0,
        "outcome_notes": c.outcome_notes or "",
        "created_at": _iso(c.created_at),
    }


@router.get("/cases/{case_id}/calls")
def list_patient_calls(
    case_id: str,
    identity: KeycloakPatientIdentity = Depends(verify_keycloak_patient),
    db: Session = Depends(get_db),
):
    patient = _find_patient(db, identity)
    if not patient:
        raise HTTPException(status_code=404, detail="Patient profile not found.")
    case = _find_owned_case(db, patient, case_id)

    # Auto-expire stale ringing calls (>60s old) or abandoned active calls (>2h old)
    now = utcnow()
    stale_changed = False
    for c in case.call_sessions:
        if c.status == "ringing" and c.created_at and (now - c.created_at) > timedelta(seconds=60):
            c.status = "missed"
            c.ended_at = now
            stale_changed = True
        elif c.status == "active" and (c.started_at or c.created_at) and (now - (c.started_at or c.created_at)) > timedelta(hours=2):
            c.status = "completed"
            c.ended_at = now
            stale_changed = True
    if stale_changed:
        db.commit()

    active_calls = [_serialize_patient_call(c) for c in case.call_sessions if c.status in ("ringing", "active", "scheduled")]
    history = [_serialize_patient_call(c) for c in case.call_sessions if c.status in ("completed", "missed", "cancelled")][:20]
    return {"case_id": _case_public_id(case), "active_calls": active_calls, "history": history}


@router.post("/cases/{case_id}/calls/{call_id}/token")
def patient_join_call_token(
    case_id: str,
    call_id: int,
    identity: KeycloakPatientIdentity = Depends(verify_keycloak_patient),
    db: Session = Depends(get_db),
):
    patient = _find_patient(db, identity)
    if not patient:
        raise HTTPException(status_code=404, detail="Patient profile not found.")
    case = _find_owned_case(db, patient, case_id)
    call = db.scalar(select(CallSession).where(CallSession.id == call_id, CallSession.case_id == case.id))
    if not call:
        raise HTTPException(status_code=404, detail="Call session not found.")
    if call.status in ("completed", "cancelled", "missed"):
        raise HTTPException(status_code=409, detail="This call has already ended.")

    if call.call_type == "paid_consultation" and call.consultation_id:
        consult = db.get(Consultation, call.consultation_id)
        if not consult or consult.payment_status != "paid" or consult.status == "cancelled":
            raise HTTPException(
                status_code=403,
                detail="Consultation payment must be verified before joining this medical consultation.",
            )

    was_scheduled = call.status == "scheduled"
    if was_scheduled:
        if call.schedule_status and call.schedule_status != "confirmed":
            raise HTTPException(status_code=403, detail="Please confirm the scheduled call time before joining.")
        if call.scheduled_at and utcnow() < (call.scheduled_at - timedelta(minutes=5)):
            raise HTTPException(status_code=409, detail="This call opens 5 minutes before the scheduled time.")

    if call.status in ("ringing", "scheduled"):
        call.status = "active"
        if not call.started_at:
            call.started_at = utcnow()
    audit(db, None, "patient_joined_call", "call_session", call.id, case.id, f"room={call.room_name}", actor=f"{patient.name} (patient portal)")
    if was_scheduled:
        recipients = [call.initiated_by] if call.initiated_by else ([case.owner] if case.owner else users_with_role(db, "manager"))
        notify(
            db,
            recipients,
            f"{case.ref}: {patient.name} joined your scheduled {call.mode} call and is waiting — join now!",
            f"/cases/{case.id}#comms",
        )
    queue_event(
        db,
        "call_answered",
        patient_id=patient.id,
        staff_user_ids=[call.initiated_by_user_id, case.owner_id],
        case_id=case.ref,
        extra={"call_id": call.id, "patient_name": patient.name},
    )
    db.commit()

    lk = create_livekit_token(
        room_name=call.room_name,
        identity=f"patient-{patient.id}",
        display_name=patient.name,
        role="patient",
    )
    return {"call": _serialize_patient_call(call), "livekit": lk}


@router.post("/cases/{case_id}/calls/{call_id}/decline")
def patient_decline_call(
    case_id: str,
    call_id: int,
    identity: KeycloakPatientIdentity = Depends(verify_keycloak_patient),
    db: Session = Depends(get_db),
):
    patient = _find_patient(db, identity)
    if not patient:
        raise HTTPException(status_code=404, detail="Patient profile not found.")
    case = _find_owned_case(db, patient, case_id)
    call = db.scalar(select(CallSession).where(CallSession.id == call_id, CallSession.case_id == case.id))
    if not call:
        raise HTTPException(status_code=404, detail="Call session not found.")
    if call.status == "ringing":
        call.status = "missed"
        call.ended_at = utcnow()
        audit(db, None, "patient_declined_call", "call_session", call.id, case.id, f"room={call.room_name}", actor=f"{patient.name} (patient portal)")
        queue_event(
            db,
            "call_ended",
            patient_id=patient.id,
            staff_user_ids=[call.initiated_by_user_id, case.owner_id],
            case_id=case.ref,
            extra={"call_id": call.id, "status": "missed"},
        )
        db.commit()
    return {"call": _serialize_patient_call(call)}


@router.post("/cases/{case_id}/calls/{call_id}/confirm")
def patient_confirm_scheduled_call(
    case_id: str,
    call_id: int,
    identity: KeycloakPatientIdentity = Depends(verify_keycloak_patient),
    db: Session = Depends(get_db),
):
    patient = _find_patient(db, identity)
    if not patient:
        raise HTTPException(status_code=404, detail="Patient profile not found.")
    case = _find_owned_case(db, patient, case_id)
    call = db.scalar(select(CallSession).where(CallSession.id == call_id, CallSession.case_id == case.id))
    if not call:
        raise HTTPException(status_code=404, detail="Scheduled call not found.")
    if call.status in ("completed", "cancelled", "missed"):
        raise HTTPException(status_code=409, detail="This call has already ended.")

    call.schedule_status = "confirmed"
    call.reschedule_note = ""
    when_label = call.scheduled_at.strftime("%d %b %Y %H:%M UTC") if call.scheduled_at else "scheduled time"
    audit(db, None, "patient_confirmed_call", "call_session", call.id, case.id, f"confirmed for {when_label}", actor=f"{patient.name} (patient portal)")
    recipients = [call.initiated_by] if call.initiated_by else ([case.owner] if case.owner else users_with_role(db, "manager"))
    notify(db, recipients, f"{case.ref}: {patient.name} confirmed {call.mode} call for {when_label}", f"/cases/{case.id}#comms")
    db.commit()
    return {"call": _serialize_patient_call(call)}


@router.post("/cases/{case_id}/calls/{call_id}/reschedule")
def patient_reschedule_scheduled_call(
    case_id: str,
    call_id: int,
    payload: RescheduleIn,
    identity: KeycloakPatientIdentity = Depends(verify_keycloak_patient),
    db: Session = Depends(get_db),
):
    patient = _find_patient(db, identity)
    if not patient:
        raise HTTPException(status_code=404, detail="Patient profile not found.")
    case = _find_owned_case(db, patient, case_id)
    call = db.scalar(select(CallSession).where(CallSession.id == call_id, CallSession.case_id == case.id))
    if not call:
        raise HTTPException(status_code=404, detail="Scheduled call not found.")
    if call.status in ("completed", "cancelled", "missed"):
        raise HTTPException(status_code=409, detail="This call has already ended.")

    note_clean = payload.preferred_time_note.strip()
    call.schedule_status = "reschedule_requested"
    call.reschedule_note = note_clean
    audit(db, None, "patient_reschedule_call", "call_session", call.id, case.id, note_clean[:200], actor=f"{patient.name} (patient portal)")
    recipients = [call.initiated_by] if call.initiated_by else ([case.owner] if case.owner else users_with_role(db, "manager"))
    notify(db, recipients, f"{case.ref}: {patient.name} requested to reschedule {call.mode} call ({note_clean[:80]})", f"/cases/{case.id}#comms")
    try:
        patient_actions.send_message(db, patient, case, f"Requested reschedule for scheduled {call.mode} call: {note_clean}")
    except WorkflowError:
        pass
    db.commit()
    return {"call": _serialize_patient_call(call)}


@router.post("/cases/{case_id}/calls/request", status_code=status.HTTP_201_CREATED)
def patient_request_coordinator_call(
    case_id: str,
    payload: PatientCallRequestIn,
    identity: KeycloakPatientIdentity = Depends(verify_keycloak_patient),
    db: Session = Depends(get_db),
):
    """Patient requests a free scheduled video/audio call with their Care Coordinator."""
    patient = _find_patient(db, identity)
    if not patient:
        raise HTTPException(status_code=404, detail="Patient profile not found.")
    case = _find_owned_case(db, patient, case_id)
    if case.is_closed:
        raise HTTPException(status_code=422, detail="This case is closed. Start a new enquiry to schedule a call.")

    cleaned = payload.scheduled_at.strip().replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(cleaned)
    except ValueError:
        raise HTTPException(status_code=422, detail="Please choose a valid date and time.")
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc).replace(tzinfo=None)

    call = CallSession(
        case_id=case.id,
        call_type="coordinator_call",
        mode=payload.mode,
        room_name=generate_room_name(case.ref),
        initiated_by_role="patient",
        initiated_by_user_id=case.owner_id,
        status="scheduled",
        schedule_status="pending_coordinator",
        scheduled_at=dt,
        agenda=payload.agenda.strip()[:300],
        recording_enabled=False,
    )
    db.add(call)
    db.flush()

    mode_label = "video call" if payload.mode == "video" else "audio call"
    when_label = dt.strftime("%d %b %Y %H:%M UTC")
    audit(db, None, "patient_requested_call", "call_session", call.id, case.id, f"{mode_label} requested for {when_label}", actor=f"{patient.name} (patient portal)")
    recipients = [case.owner] if case.owner else users_with_role(db, "manager")
    notify(
        db,
        recipients,
        f"{case.ref}: {patient.name} requested a free {mode_label} for {when_label}",
        f"/cases/{case.id}#comms",
    )
    db.commit()
    db.refresh(call)
    return {"call": _serialize_patient_call(call)}


@router.get("/events")
async def stream_patient_events(
    request: Request,
    identity: KeycloakPatientIdentity = Depends(verify_keycloak_patient),
    db: Session = Depends(get_db),
):
    """Server-Sent Events stream scoped strictly to the authenticated Keycloak patient."""
    patient = _find_patient(db, identity)
    patient_id = patient.id if patient else None
    # Release DB connection immediately before holding the SSE stream open
    db.close()

    async def event_generator():
        yield f"data: {json.dumps({'type': 'connected'})}\n\n"
        if patient_id is None:
            while not await request.is_disconnected():
                await asyncio.sleep(20)
                yield ": keepalive\n\n"
            return

        with hub.patient_queue(patient_id) as q:
            idle_ticks = 0
            try:
                while True:
                    if await request.is_disconnected():
                        break
                    try:
                        evt = await asyncio.wait_for(q.get(), timeout=1.0)
                        idle_ticks = 0
                        if evt.get("_shutdown"):
                            break
                        safe_evt = {k: v for k, v in evt.items() if k not in ("_pid", "staff_user_ids", "patient_id")}
                        yield f"data: {json.dumps(safe_evt)}\n\n"
                    except asyncio.TimeoutError:
                        idle_ticks += 1
                        if idle_ticks >= 20:
                            idle_ticks = 0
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

