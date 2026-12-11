"""Domain services shared by the UI and JSON API: intake, audit, notifications, SLA escalation."""
import json
import os
import re
import secrets
import uuid
from datetime import datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from . import config
from .realtime import queue_event
from .hardening import ALLOWED_UPLOAD_LABEL, check_upload
from .models import (
    AuditLog, Case, Document, Enquiry, FollowUp, HospitalSubmission, Message, Patient,
    PatientNotification, Quotation, Setting, StaffNotification, Task, User, utcnow,
)
from .workflow import CLOSED_STEP, ENTRY_POINTS, STEPS, SUBMISSION_CLOSED

DEFAULT_SETTINGS = {
    # The [X] values from the flow, all configurable from Settings.
    "no_reply_days": "7",
    "followup_days": "7",
    "followup_weeks": "6",
    "min_quotes": "2",
    "max_quotes": "3",
    "deposit_percent": "20",
    "step_sla_hours": json.dumps({
        "2": 24, "3": 48, "4": 120, "5": 24, "6": 0, "7": 72,
        "8": 336, "9": 0, "10": 72, "11": 0, "12": 72,
    }),
}


class WorkflowError(Exception):
    pass


# ---------------------------------------------------------------- settings
def get_setting(db: Session, key: str) -> str:
    row = db.get(Setting, key)
    return row.value if row else DEFAULT_SETTINGS[key]


def get_int(db: Session, key: str) -> int:
    return int(get_setting(db, key))


def set_setting(db: Session, key: str, value: str) -> None:
    row = db.get(Setting, key)
    if row:
        row.value = value
    else:
        db.add(Setting(key=key, value=value))


def step_sla_hours(db: Session) -> dict[str, int]:
    return {k: int(v) for k, v in json.loads(get_setting(db, "step_sla_hours")).items()}


# ---------------------------------------------------------------- audit & notifications
def audit(db: Session, user: User | None, action: str, entity: str = "", entity_id: int | None = None,
          case_id: int | None = None, detail: str = "", actor: str | None = None, ip: str = "") -> None:
    """actor overrides the label for non-staff actors, e.g. a patient acting in the patient portal.
    ip is recorded for security events (sign-ins, lockouts, password changes)."""
    db.add(AuditLog(
        user_id=user.id if user else None,
        actor=actor or (f"{user.name} ({user.role})" if user else "system"),
        action=action, entity=entity, entity_id=entity_id, case_id=case_id, detail=detail, ip=ip,
    ))


def notify(db: Session, users, text: str, link: str = "") -> None:
    seen = set()
    notified_ids: list[int] = []
    for u in users:
        if u and u.id not in seen and u.active:
            seen.add(u.id)
            notified_ids.append(u.id)
            db.add(StaffNotification(user_id=u.id, text=text, link=link))
    if notified_ids:
        queue_event(
            db,
            "staff_notification",
            staff_user_ids=notified_ids,
            extra={"text": text[:200], "link": link},
        )


def users_with_role(db: Session, *roles: str) -> list[User]:
    return list(db.scalars(select(User).where(User.role.in_(roles), User.active.is_(True))))


def case_staff_watchers(db: Session, case: Case) -> list[int]:
    ids: set[int] = set()
    if case.owner_id:
        ids.add(case.owner_id)
    if case.local_coordinator_id:
        ids.add(case.local_coordinator_id)
    for u in users_with_role(db, "admin", "manager"):
        ids.add(u.id)
    return sorted(ids)


def notify_patient(
    db: Session,
    patient_id: int,
    title: str,
    body: str = "",
    *,
    case: Case | None = None,
    event_type: str = "info",
    link_tab: str = "dashboard",
) -> PatientNotification:
    notif = PatientNotification(
        patient_id=patient_id,
        case_id=case.id if case else None,
        case_ref=case.ref if case else "",
        event_type=event_type[:40],
        title=title[:200],
        body=(body or "")[:500],
        link_tab=link_tab[:30],
    )
    db.add(notif)
    queue_event(
        db,
        "patient_notification",
        patient_id=patient_id,
        case_id=case.ref if case else "",
        extra={"title": title[:120], "link_tab": link_tab},
    )
    return notif


def message_patient(db: Session, case: Case, subject: str, body: str, user: User | None = None,
                    channel: str = "email") -> Message:
    """Record an outbound patient notification. Content stays generic: no medical details in
    unsecured channels, the patient reads details in their secure dashboard."""
    msg = Message(case_id=case.id, patient_id=case.patient_id, channel=channel, direction="out",
                  subject=subject, body=body, author_id=user.id if user else None, visible_to_patient=True)
    db.add(msg)
    audit(db, user, "patient_notified", "case", case.id, case.id, subject)
    subj_low = (subject or "").lower()
    if subj_low.startswith(("document requested", "documents requested", "medical documents required")):
        ev_type, tab = "doc_requested", "documents"
    elif "consultation" in subj_low:
        ev_type, tab = "appointment_updated", "appointments"
    else:
        ev_type, tab = "message", "messages"
    notify_patient(
        db,
        case.patient_id,
        subject or "New message from your care coordinator",
        body,
        case=case,
        event_type=ev_type,
        link_tab=tab,
    )
    queue_event(
        db,
        "message_created",
        patient_id=case.patient_id,
        staff_user_ids=case_staff_watchers(db, case),
        case_id=case.ref,
        extra={
            "direction": "out",
            "case_pk": case.id,
            "channel": channel,
            "subject": (subject or "")[:120],
            "body": (body or "")[:1000],
            "sender_name": user.name if user else "system",
            "visible_to_patient": True,
            "created_at": utcnow().strftime("%d %b %Y %H:%M"),
        },
    )
    return msg


# ---------------------------------------------------------------- case lifecycle helpers
def set_step(db: Session, case: Case, step: int, status: str, user: User | None) -> None:
    old = case.step
    case.step = step
    case.status = status
    case.step_entered_at = utcnow()
    case.escalated = False
    hours = step_sla_hours(db).get(str(step), 0) if step < CLOSED_STEP else 0
    case.sla_due_at = utcnow() + timedelta(hours=hours) if hours else None
    audit(db, user, "step_changed", "case", case.id, case.id,
          f"Step {old} -> {step} ({STEPS.get(step, {}).get('title', 'Closed')}); status '{status}'")
    lane = STEPS.get(step, {}).get("lane")
    link = f"/cases/{case.id}"
    if lane == "coordinator" and case.owner:
        notify(db, [case.owner], f"{case.ref}: action needed - {STEPS[step]['title']}", link)
    elif lane == "physician":
        notify(db, users_with_role(db, "physician"), f"{case.ref} is ready for clinical review", link)
    elif lane == "finance":
        notify(db, users_with_role(db, "finance"), f"{case.ref}: {STEPS[step]['title']} needed", link)
    elif lane == "local_coordinator" and case.local_coordinator:
        notify(db, [case.local_coordinator], f"{case.ref}: patient in treatment, daily updates due", link)
    queue_event(
        db,
        "case_updated",
        patient_id=case.patient_id,
        staff_user_ids=[case.owner_id],
        case_id=case.ref,
        extra={"step": step, "status": status},
    )
    if step != old:
        step_tab = "dashboard" if step == 6 else ("travel" if step == 8 else "journey")
        step_event = "quote_shared" if step == 6 else "stage_changed"
        if step in (3, 6, 7, 8, 9, 10, 11):
            notify_patient(
                db,
                case.patient_id,
                f"Case {case.ref}: {status}",
                STEPS.get(step, {}).get("desc", ""),
                case=case,
                event_type=step_event,
                link_tab=step_tab,
            )


def close_case(db: Session, case: Case, closure_type: str, reason: str, user: User | None) -> None:
    case.closure_type = closure_type
    case.closed_reason = reason
    case.closed_at = utcnow()
    case.hold_status = ""
    case.decision_due_at = None
    for t in case.tasks:
        if t.status == "open":
            t.status = "cancelled"
    set_step(db, case, CLOSED_STEP, "Completed" if closure_type == "completed" else "Closed", user)
    audit(db, user, "case_closed", "case", case.id, case.id, f"{closure_type}: {reason}")


# ---------------------------------------------------------------- patient accounts
def new_activation_token(patient: Patient) -> None:
    """A fresh single-use link token (192 random bits) that expires after ACTIVATION_TTL_HOURS."""
    patient.activation_token = secrets.token_urlsafe(24)
    patient.activation_expires_at = utcnow() + timedelta(hours=config.ACTIVATION_TTL_HOURS)


def activation_valid(patient: Patient | None, token: str) -> bool:
    return bool(patient and token and patient.activation_token
                and secrets.compare_digest(patient.activation_token, token)
                and patient.activation_expires_at and patient.activation_expires_at > utcnow())


def activation_link(patient: Patient) -> str:
    """Link the patient uses to set a password for the patient portal (also used for password resets)."""
    if not activation_valid(patient, patient.activation_token):
        new_activation_token(patient)
    return f"{config.PATIENT_PORTAL_URL}/activate/{patient.activation_token}"


def send_activation(db: Session, patient: Patient, user: User | None = None, reset: bool = False) -> str:
    """Issue a fresh activation / reset link and record the message sent to the patient."""
    new_activation_token(patient)
    link = activation_link(patient)
    subject = "Reset your WCG password" if reset else "Activate your WCG account"
    db.add(Message(case_id=None, patient_id=patient.id, channel="email", direction="out", subject=subject,
                   body=f"Use this secure link to {'reset your password' if reset else 'activate your account'}: {link}",
                   author_id=user.id if user else None, visible_to_patient=False))
    audit(db, user, "activation_sent", "patient", patient.id, None, subject)
    return link


# ---------------------------------------------------------------- intake
def _norm_phone(p: str) -> str:
    return re.sub(r"\D", "", p or "")[-10:]


def find_patient(db: Session, email: str, phone: str) -> Patient | None:
    if email:
        p = db.scalar(select(Patient).where(func.lower(Patient.email) == email.strip().lower()))
        if p:
            return p
    np = _norm_phone(phone)
    if len(np) >= 7:
        for p in list(db.scalars(select(Patient).where(Patient.phone != ""))):
            if _norm_phone(p.phone) == np:
                return p
    return None


def pick_owner(db: Session) -> User | None:
    """Every case has one named owner: the active coordinator with the fewest open cases."""
    coords = users_with_role(db, "coordinator")
    if not coords:
        return None
    loads = dict(db.execute(
        select(Case.owner_id, func.count(Case.id)).where(Case.step < CLOSED_STEP).group_by(Case.owner_id)
    ).all())
    return min(coords, key=lambda u: (loads.get(u.id, 0), u.id))


SPECIALTY_KEYWORDS = {
    "Cardiology": ["heart", "cardiac", "bypass", "cabg", "angioplasty", "valve", "stent"],
    "Orthopaedics": ["knee", "hip", "spine", "joint", "replacement", "ortho", "acl", "fracture"],
    "Oncology": ["cancer", "tumour", "tumor", "chemo", "oncology", "radiation", "biopsy"],
    "Neurology": ["brain", "neuro", "stroke", "epilepsy", "parkinson"],
    "Fertility": ["ivf", "fertility", "infertility", "iui"],
    "Transplant": ["transplant", "liver", "kidney", "bone marrow"],
    "Cosmetic": ["cosmetic", "rhinoplasty", "liposuction", "hair"],
    "Ophthalmology": ["eye", "cataract", "lasik", "retina"],
    "Dental": ["dental", "implant", "teeth", "tooth"],
}


def suggest_specialty(text: str) -> str:
    t = (text or "").lower()
    for spec, words in SPECIALTY_KEYWORDS.items():
        if any(w in t for w in words):
            return spec
    return ""


def draft_summary(patient: Patient, enquiry: Enquiry, returning: bool) -> str:
    """Step 1 'AI agent' summary. Deterministic draft for the coordinator to verify; swap this
    function for an LLM call if you want a generated summary."""
    spec = suggest_specialty(f"{enquiry.treatment} {enquiry.message}")
    parts = [
        f"{patient.name} ({patient.country or 'country not given'}) enquired via "
        f"{enquiry.source_page.replace('_', ' ')} - {enquiry.enquiry_type}.",
        f"Requested: {enquiry.treatment or 'not specified'}.",
    ]
    if enquiry.destination:
        parts.append(f"Destination preference: {enquiry.destination}.")
    if enquiry.hospital_pref:
        parts.append(f"Hospital preference: {enquiry.hospital_pref}.")
    if spec:
        parts.append(f"Suggested specialty tag: {spec}.")
    parts.append("Returning patient - previous history retained." if returning else "New patient.")
    parts.append("Consent acknowledged on the form." if enquiry.consent else "Consent NOT yet recorded - confirm at triage.")
    if enquiry.message:
        parts.append(f'Patient message: "{enquiry.message[:400]}"')
    parts.append("[Draft by AI agent - coordinator to verify. Not clinical advice.]")
    return " ".join(parts)


def create_enquiry(db: Session, data: dict, user: User | None = None) -> tuple[Enquiry, Case, bool]:
    """Single entry point for every enquiry source. Matches or creates the patient, creates the
    enquiry and a new case, runs step 1 (system) and hands the case to the coordinator (step 2)."""
    name = (data.get("name") or "").strip()
    email = (data.get("email") or "").strip()
    phone = (data.get("phone") or "").strip()
    if not name or not (email or phone):
        raise WorkflowError("Name and an email or phone number are required.")
    source = data.get("source_page") or "homepage"
    patient = find_patient(db, email, phone)
    returning = patient is not None
    if not patient:
        patient = Patient(name=name, email=email, phone=phone, country=data.get("country", ""))
        new_activation_token(patient)
        db.add(patient)
        db.flush()
        patient.ref = f"P-{patient.id:06d}"
        audit(db, user, "patient_created", "patient", patient.id, None, f"{patient.ref} via {source}")
    else:
        if email and not patient.email:
            patient.email = email
        if phone and not patient.phone:
            patient.phone = phone
    consent = str(data.get("consent", "")).lower() in ("1", "true", "on", "yes")
    enquiry = Enquiry(
        patient_id=patient.id, source_page=source,
        enquiry_type=data.get("enquiry_type") or ENTRY_POINTS.get(source, "General enquiry"),
        campaign=data.get("campaign", ""), channel=data.get("channel", "web"),
        treatment=data.get("treatment", ""), destination=data.get("destination", ""),
        hospital_pref=data.get("hospital_pref", ""), message=data.get("message", ""), consent=consent,
        external_ref=(data.get("external_ref") or "").strip() or None,
    )
    db.add(enquiry)
    db.flush()
    enquiry.ref = f"ENQ-{enquiry.id:06d}"

    owner = pick_owner(db)
    case = Case(
        patient_id=patient.id, owner_id=owner.id if owner else None, treatment=enquiry.treatment,
        country=enquiry.destination, consent_confirmed=False, missing_docs=[], travel_checklist={},
        specialty=suggest_specialty(f"{enquiry.treatment} {enquiry.message}"),
    )
    db.add(case)
    db.flush()
    case.ref = f"WCG-{utcnow():%Y}-{case.id:05d}"
    case.owner = owner
    enquiry.case_id = case.id
    # Step 1 - system: draft summary, start response clock.
    case.ai_summary = draft_summary(patient, enquiry, returning)
    if consent:
        case.consent_at = utcnow()
    audit(db, user, "case_created", "case", case.id, case.id,
          f"{case.ref} from {enquiry.ref} ({enquiry.enquiry_type}, source {source}); owner "
          f"{owner.name if owner else 'unassigned'}; AI summary drafted")
    message_patient(
        db,
        case,
        "We received your enquiry",
        f"Thank you, {patient.name}. Your reference is {case.ref}. A coordinator will contact you shortly. "
        "You can follow your case, upload medical reports, and message your care team anytime in your WeCureGlobal Patient Portal.",
    )
    set_step(db, case, 2, "New Enquiry", None)
    if not owner:
        notify(db, users_with_role(db, "manager", "admin"), f"{case.ref} has no coordinator - assign an owner",
               f"/cases/{case.id}")
    return enquiry, case, returning


# ---------------------------------------------------------------- documents
SAFE_NAME = re.compile(r"[^A-Za-z0-9._-]+")


def save_document(db: Session, case: Case, category: str, filename: str, content: bytes,
                  content_type: str, user: User | None, by_patient: bool = False,
                  channel: str = "patient portal") -> Document:
    if not content:
        raise WorkflowError("The uploaded file is empty.")
    if len(content) > config.MAX_UPLOAD_BYTES:
        raise WorkflowError(f"File is larger than {config.MAX_UPLOAD_MB} MB.")
    clean = SAFE_NAME.sub("_", filename or "document").lstrip(".")[-120:] or "document"
    # Only known document and image types, checked by their content; the browser's claimed type is ignored.
    safe_type = check_upload(clean, content)
    if not safe_type:
        raise WorkflowError(f"This file type is not accepted. Upload {ALLOWED_UPLOAD_LABEL}.")
    # Stored under a random name only (no user-controlled part on disk), readable by the app user only.
    stored = uuid.uuid4().hex
    fd = os.open(config.UPLOAD_DIR / stored, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600)
    with os.fdopen(fd, "wb") as fh:
        fh.write(content)
    doc = Document(case_id=case.id, category=category, filename=clean, stored_name=stored,
                   content_type=safe_type, size=len(content),
                   uploaded_by_id=user.id if user else None, uploaded_by_patient=by_patient,
                   review_status="pending" if by_patient else "received")
    db.add(doc)
    if category in (case.missing_docs or []):
        case.missing_docs = [c for c in case.missing_docs if c != category]
    db.flush()
    audit(db, user, "document_uploaded", "document", doc.id, case.id, f"{category}: {clean}",
          actor=f"{case.patient.name} ({channel})" if by_patient else None)
    return doc


# ---------------------------------------------------------------- escalation job
def run_escalations(db: Session) -> dict:
    """Anything past its time limit escalates to the manager; patients who do not reply within
    the decision window are closed as lost; hospital review and follow-up SLAs are flagged."""
    now = utcnow()
    counts = {"escalated": 0, "closed_lost": 0, "hospital_overdue": 0, "followups_due": 0, "quotes_expired": 0}
    managers = users_with_role(db, "manager")

    for case in list(db.scalars(select(Case).where(
            Case.step < CLOSED_STEP, Case.hold_status == "", Case.escalated.is_(False),
            Case.sla_due_at.is_not(None), Case.sla_due_at < now))):
        case.escalated = True
        step = STEPS[case.step]
        notify(db, managers + ([case.owner] if case.owner else []),
               f"ESCALATION {case.ref}: '{step['title']}' is past its time limit", f"/cases/{case.id}")
        for m in managers[:1]:
            db.add(Task(case_id=case.id, title=f"Escalation: {case.ref} overdue at step {case.step} ({step['title']})",
                        assignee_id=m.id, due_at=now + timedelta(hours=24)))
        audit(db, None, "escalated", "case", case.id, case.id, f"Step {case.step} SLA breached")
        counts["escalated"] += 1

    days = get_int(db, "no_reply_days")
    for case in list(db.scalars(select(Case).where(
            Case.step == 6, Case.hold_status == "", Case.decision_due_at.is_not(None), Case.decision_due_at < now))):
        for q in case.quotations:
            if q.status == "Shared with Patient":
                q.status = "Expired"
        close_case(db, case, "lost", f"No reply after {days} days", None)
        notify(db, [case.owner] if case.owner else [], f"{case.ref} closed as lost (no reply after {days} days)",
               f"/cases/{case.id}")
        counts["closed_lost"] += 1

    for sub in list(db.scalars(select(HospitalSubmission).where(
            HospitalSubmission.overdue_flagged.is_(False), HospitalSubmission.sla_due_at.is_not(None),
            HospitalSubmission.sla_due_at < now, HospitalSubmission.status.not_in(SUBMISSION_CLOSED)))):
        if sub.case.is_closed:
            continue
        sub.overdue_flagged = True
        notify(db, ([sub.case.owner] if sub.case.owner else []) + managers,
               f"{sub.case.ref}: {sub.hospital.name} review overdue", f"/cases/{sub.case_id}")
        audit(db, None, "hospital_review_overdue", "submission", sub.id, sub.case_id, sub.hospital.name)
        counts["hospital_overdue"] += 1

    # Quotations past their validity date expire; the coordinator prepares a revised estimate.
    today = f"{now:%Y-%m-%d}"
    for q in list(db.scalars(select(Quotation).where(
            Quotation.status.in_(("Ready to Share", "Shared with Patient")), Quotation.valid_until != "",
            Quotation.valid_until < today))):
        if q.case.is_closed or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", q.valid_until or ""):
            continue
        was_shared = q.status == "Shared with Patient"
        q.status = "Expired"
        audit(db, None, "quotation_expired", "quotation", q.id, q.case_id, f"{q.ref} valid until {q.valid_until}")
        notify(db, [q.case.owner] if q.case.owner else [], f"{q.case.ref}: quotation {q.ref} has expired",
               f"/cases/{q.case_id}")
        if was_shared:
            message_patient(db, q.case, "An estimate has expired",
                            "One of your treatment estimates has passed its validity date. Your coordinator will "
                            "send you an updated estimate.")
        counts["quotes_expired"] += 1

    for fu in list(db.scalars(select(FollowUp).where(FollowUp.done.is_(False), FollowUp.reminded.is_(False),
                                                FollowUp.due_at < now))):
        fu.reminded = True
        if fu.case.owner:
            notify(db, [fu.case.owner], f"{fu.case.ref}: follow-up '{fu.label}' is due", f"/cases/{fu.case_id}")
        counts["followups_due"] += 1

    db.commit()
    return counts
