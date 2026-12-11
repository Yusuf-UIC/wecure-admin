"""What a patient can do from the patient portal (spec 4.2-4.8, section 9).

The rules mirror the staff workflow: patients can upload requested records, message their coordinator,
choose a published option, ask for changes, decline, pause or withdraw, and request a paid consultation.
Every action is audited with the patient as the actor and notifies the case owner.
"""
import secrets

from sqlalchemy import select
from sqlalchemy.orm import Session

from .models import Case, Consultation, Message, Note, Patient, Quotation, utcnow
from .realtime import queue_event
from .hardening import password_problem
from .security import hash_password
from .services import (
    WorkflowError, audit, case_staff_watchers, close_case, message_patient, notify, save_document, set_step, users_with_role,
)
from .workflow import DOC_CATEGORIES, HOLD_STATUSES

MIN_PASSWORD = 8


def _actor(patient: Patient) -> str:
    return f"{patient.name} (patient portal)"


def _owner(db: Session, case: Case):
    return [case.owner] if case.owner else users_with_role(db, "manager")


def _open(case: Case, allow_hold: bool = False) -> None:
    if case.is_closed:
        raise WorkflowError("This request is closed.")
    if case.on_hold and not allow_hold:
        raise WorkflowError("This request is paused. Message your coordinator to continue.")


def _inbound(db: Session, patient: Patient, case: Case | None, subject: str, body: str) -> None:
    db.add(Message(case_id=case.id if case else None, patient_id=patient.id, channel="portal", direction="in",
                   subject=subject, body=body, visible_to_patient=True))


# ---------------------------------------------------------------- account
def set_password(db: Session, patient: Patient, password: str, confirm: str, ip: str = "") -> None:
    problem = password_problem(password, MIN_PASSWORD, patient.email, patient.name)
    if problem:
        raise WorkflowError(problem.replace("the password", "your password"))
    if password != confirm:
        raise WorkflowError("The two passwords do not match.")
    first = not patient.account_activated
    patient.password_hash = hash_password(password)
    patient.account_activated = True
    patient.activated_at = patient.activated_at or utcnow()
    # Links are single-use: replace the token and expire it at once.
    patient.activation_token = secrets.token_urlsafe(24)
    patient.activation_expires_at = utcnow()
    patient.failed_logins, patient.locked_until = 0, None
    audit(db, None, "account_activated" if first else "password_reset", "patient", patient.id, None,
          "linked to existing profile and cases" if first else "password changed with emailed link",
          actor=_actor(patient), ip=ip)


def update_profile(db: Session, patient: Patient, data: dict) -> None:
    changes = []
    for field in ("phone", "country", "dob", "gender"):
        v = str(data.get(field, "")).strip()
        if v != (getattr(patient, field) or ""):
            changes.append(field)
            setattr(patient, field, v)
    if changes:
        audit(db, None, "patient_updated", "patient", patient.id, None, ", ".join(changes), actor=_actor(patient))


# ---------------------------------------------------------------- case actions
def upload(db: Session, patient: Patient, case: Case, category: str, filename: str, content: bytes,
           content_type: str) -> None:
    _open(case, allow_hold=True)
    if category not in DOC_CATEGORIES:
        raise WorkflowError("Choose what kind of document this is.")
    had_missing = bool(case.missing_docs)
    save_document(db, case, category, filename, content, content_type, None, by_patient=True)
    message_patient(db, case, "Document received",
                    "Thank you - we have received your document. Your coordinator will check it.")
    owner = _owner(db, case)
    notify(db, owner, f"{case.ref}: {patient.name} uploaded {category}", f"/cases/{case.id}")
    if had_missing and not case.missing_docs:
        notify(db, owner, f"{case.ref}: all requested documents received - review can resume", f"/cases/{case.id}")
        audit(db, None, "records_complete", "case", case.id, case.id, "all requested documents uploaded",
              actor=_actor(patient))


def send_message(db: Session, patient: Patient, case: Case, body: str) -> None:
    body = (body or "").strip()
    if not body:
        raise WorkflowError("Write a message first.")
    if case.is_closed:
        raise WorkflowError("This request is closed. Start a new enquiry instead.")
    _inbound(db, patient, case, "Message from patient", body[:4000])
    audit(db, None, "patient_message", "case", case.id, case.id, body[:200], actor=_actor(patient))
    notify(db, _owner(db, case), f"{case.ref}: new message from {patient.name}", f"/cases/{case.id}#comms")
    queue_event(
        db,
        "message_created",
        patient_id=patient.id,
        staff_user_ids=case_staff_watchers(db, case),
        case_id=case.ref,
        extra={
            "direction": "in",
            "case_pk": case.id,
            "channel": "portal",
            "subject": "Message from patient",
            "body": body[:1000],
            "sender_name": patient.name,
            "visible_to_patient": True,
            "created_at": utcnow().strftime("%d %b %Y %H:%M"),
        },
    )


def choose_option(db: Session, patient: Patient, case: Case, quotation_id: int | None) -> Quotation:
    _open(case)
    q = db.get(Quotation, quotation_id or 0)
    if case.step != 6 or not q or q.case_id != case.id or q.status != "Shared with Patient":
        raise WorkflowError("This option is no longer available. Refresh the page or contact your coordinator.")
    for other in case.quotations:
        if other.id != q.id and other.status == "Shared with Patient":
            other.status = "Declined"
    q.status = "Accepted"
    case.selected_quotation_id = q.id
    case.decision_due_at = None
    audit(db, None, "patient_accepted", "quotation", q.id, case.id, f"{q.ref} - {q.hospital.name} (chosen in portal)",
          actor=_actor(patient))
    set_step(db, case, 7, "Booking in Progress", None)
    notify(db, _owner(db, case), f"{case.ref}: {patient.name} chose {q.hospital.name}", f"/cases/{case.id}")
    message_patient(db, case, "Your choice is confirmed",
                    f"Thank you - you chose {q.hospital.name}. We are now confirming the booking with the hospital "
                    "and will send deposit details.")
    return q


def request_changes(db: Session, patient: Patient, case: Case, notes: str) -> None:
    _open(case)
    notes = (notes or "").strip()
    if case.step != 6:
        raise WorkflowError("You can ask for changes once your options are ready.")
    if not notes:
        raise WorkflowError("Tell us what you would like to change.")
    for q in case.quotations:
        if q.status == "Shared with Patient":
            q.status = "Revised"
    case.decision_due_at = None
    db.add(Note(case_id=case.id, author_id=None, text=f"Patient requested changes/alternatives (portal): {notes}"))
    _inbound(db, patient, case, "Request for changes", notes)
    audit(db, None, "patient_requested_changes", "case", case.id, case.id, notes[:200], actor=_actor(patient))
    set_step(db, case, 4, "Hospital Matching", None)


def decline_all(db: Session, patient: Patient, case: Case, reason: str) -> None:
    _open(case)
    if case.step != 6:
        raise WorkflowError("There are no options to decline yet.")
    for q in case.quotations:
        if q.status == "Shared with Patient":
            q.status = "Declined"
    _close_by_patient(db, patient, case, "Patient declined all options", reason)


def withdraw(db: Session, patient: Patient, case: Case, reason: str) -> None:
    _open(case, allow_hold=True)
    if case.step >= 9:
        raise WorkflowError("You are already in treatment. Please contact your coordinator.")
    _close_by_patient(db, patient, case, "Patient withdrew", reason)


def _close_by_patient(db: Session, patient: Patient, case: Case, what: str, reason: str) -> None:
    reason = (reason or "").strip() or "no reason given"
    owner = _owner(db, case)
    audit(db, None, "patient_withdrew", "case", case.id, case.id, f"{what}: {reason}", actor=_actor(patient))
    close_case(db, case, "not_proceeding", f"{what} (portal): {reason}", None)
    notify(db, owner, f"{case.ref}: {patient.name} is not proceeding ({reason[:80]})", f"/cases/{case.id}")
    message_patient(db, case, "Your request is closed",
                    "We have closed this request as you asked. You can start a new enquiry at any time - your "
                    "history stays in your account.")


def pause(db: Session, patient: Patient, case: Case, reason: str) -> None:
    _open(case)
    if case.step >= 9:
        raise WorkflowError("You are in treatment - please contact your coordinator directly.")
    reason = (reason or "").strip() or "no reason given"
    case.hold_status = HOLD_STATUSES[0]  # On Hold
    case.hold_reason = f"Patient paused via portal: {reason}"
    audit(db, None, "put_on_hold", "case", case.id, case.id, f"On Hold: {case.hold_reason}", actor=_actor(patient))
    notify(db, _owner(db, case), f"{case.ref}: {patient.name} paused the request", f"/cases/{case.id}")
    message_patient(db, case, "Your request is paused",
                    "We have paused your request. Message your coordinator whenever you are ready to continue.")


def request_resume(db: Session, patient: Patient, case: Case) -> None:
    if not case.on_hold or case.is_closed:
        raise WorkflowError("This request is not paused.")
    _inbound(db, patient, case, "Ready to continue", "I would like to continue with my request.")
    audit(db, None, "patient_resume_request", "case", case.id, case.id, "asked to resume", actor=_actor(patient))
    notify(db, _owner(db, case), f"{case.ref}: {patient.name} wants to continue - resume the case", f"/cases/{case.id}")


def request_consultation(db: Session, patient: Patient, case: Case, specialty: str, preferred: str,
                         details: str) -> Consultation:
    _open(case)
    if any(c.requested_by_patient and c.status == "requested" and c.fee == 0 for c in case.consultations):
        raise WorkflowError("You already have a consultation request being arranged.")
    c = Consultation(case_id=case.id, doctor_name="To be confirmed", specialty=(specialty or "").strip()[:80],
                     fee=0, appointment_at=(preferred or "").strip()[:30], status="requested",
                     requested_by_patient=True, patient_request=(details or "").strip()[:2000])
    db.add(c)
    db.flush()
    audit(db, None, "consultation_requested", "consultation", c.id, case.id,
          f"Paid consultation requested by patient ({c.specialty or 'any specialty'})", actor=_actor(patient))
    notify(db, _owner(db, case), f"{case.ref}: {patient.name} requested a paid consultation", f"/cases/{case.id}#consult")
    message_patient(db, case, "Consultation request received",
                    "We have received your consultation request. Your coordinator will confirm the doctor, fee and "
                    "available times.")
    return c


def patient_case(db: Session, patient: Patient, ref: str) -> Case | None:
    return db.scalar(select(Case).where(Case.ref == ref, Case.patient_id == patient.id))
