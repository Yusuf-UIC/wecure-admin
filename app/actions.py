"""Case actions. Every workflow transition and case update goes through `perform()`, which
enforces the step, the lane/role, ownership and hold state, and writes the audit trail."""
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Callable

from sqlalchemy import select
from sqlalchemy.orm import Session

from .livekit_tokens import generate_room_name
from .models import (
    CallSession, Case, ClinicalReview, Consultation, FollowUp, Hospital, HospitalSubmission, Invoice, Message, Note,
    Payment, Quotation, QuoteLine, Task, TreatmentUpdate, User, utcnow,
)
from .realtime import queue_event
from .services import (
    WorkflowError, audit, case_staff_watchers, close_case, get_int, message_patient, notify,
    notify_patient, save_document, set_step, users_with_role,
)
from .workflow import (
    CLOSED_STEP, DOC_CATEGORIES, HOLD_STATUSES, LINE_CATEGORIES, STEPS, SUBMISSION_CLOSED,
    SUBMISSION_STATUSES, TRAVEL_ITEMS, can_act_in_lane,
)


class Form:
    """Uniform access to HTML form data or JSON bodies."""

    def __init__(self, data: dict | None = None, lists: dict | None = None, files: dict | None = None):
        self.data = data or {}
        self.lists = lists or {}
        self.files = files or {}

    def get(self, key: str, default: str = "") -> str:
        v = self.data.get(key, default)
        return default if v is None else str(v).strip()

    def getlist(self, key: str) -> list[str]:
        if key in self.lists:
            return [str(v) for v in self.lists[key]]
        v = self.data.get(key)
        if isinstance(v, list):
            return [str(x) for x in v]
        return [str(v)] if v not in (None, "") else []

    def bool(self, key: str) -> bool:
        return str(self.data.get(key, "")).lower() in ("1", "true", "on", "yes")

    def int(self, key: str) -> int | None:
        v = self.get(key)
        try:
            return int(v) if v else None
        except ValueError:
            raise WorkflowError(f"'{key}' must be a number.")

    def float(self, key: str, required: bool = False) -> float | None:
        v = self.get(key).replace(",", "")
        if not v:
            if required:
                raise WorkflowError(f"'{key}' is required.")
            return None
        try:
            return float(v)
        except ValueError:
            raise WorkflowError(f"'{key}' must be a number.")

    def require(self, key: str, label: str | None = None) -> str:
        v = self.get(key)
        if not v:
            raise WorkflowError(f"{label or key} is required.")
        return v


@dataclass
class Action:
    fn: Callable
    steps: set[int] | None  # None = any open step
    lane: str | None  # None = any staff who can view the case (refined by roles)
    roles: set[str] | None = None
    allow_on_hold: bool = False
    allow_closed: bool = False


ACTIONS: dict[str, Action] = {}


def action(name, steps=None, lane=None, roles=None, allow_on_hold=False, allow_closed=False):
    def deco(fn):
        ACTIONS[name] = Action(fn, set(steps) if steps else None, lane, set(roles) if roles else None,
                               allow_on_hold, allow_closed)
        return fn
    return deco


def check_allowed(user: User, case: Case, name: str) -> Action:
    act = ACTIONS.get(name)
    if not act:
        raise WorkflowError(f"Unknown action '{name}'.")
    if case.is_closed and not act.allow_closed:
        raise WorkflowError("This case is closed.")
    if case.on_hold and not act.allow_on_hold:
        raise WorkflowError(f"Case is on hold ({case.hold_status}). Resume it first.")
    if act.steps is not None and case.step not in act.steps:
        raise WorkflowError(f"This action is not available at step {case.step} ({STEPS.get(case.step, {}).get('title', 'Closed')}).")
    if act.roles is not None and user.role not in act.roles:
        raise WorkflowError("Your role cannot perform this action.")
    if act.lane and not can_act_in_lane(user, case, act.lane):
        raise WorkflowError("Only the responsible team member for this step can perform this action.")
    return act


def perform(db: Session, user: User, case: Case, name: str, form: Form) -> str:
    act = check_allowed(user, case, name)
    msg = act.fn(db, user, case, form)
    case.updated_at = utcnow()
    db.commit()
    return msg


def allowed_actions(user: User, case: Case) -> set[str]:
    out = set()
    for name in ACTIONS:
        try:
            check_allowed(user, case, name)
            out.add(name)
        except WorkflowError:
            pass
    return out


COORD = {"coordinator", "manager", "admin"}
MGMT = {"manager", "admin"}
FIN = {"finance", "manager", "admin"}
ALL_OPEN = set(range(2, CLOSED_STEP))


# ================================================================ Step 2 - Triage (coordinator)
@action("triage_update", steps=[2], lane="coordinator")
def triage_update(db, user, case: Case, f: Form):
    changes = []
    for field in ("specialty", "country", "treatment", "priority"):
        v = f.get(field)
        if v and v != getattr(case, field):
            changes.append(f"{field}: {getattr(case, field) or '-'} -> {v}")
            setattr(case, field, v)
    consent = f.bool("consent_confirmed")
    if consent and not case.consent_confirmed:
        case.consent_confirmed = True
        case.consent_at = utcnow()
        changes.append("consent recorded")
    contacted = f.bool("contacted")
    if contacted and not case.contacted:
        case.contacted = True
        changes.append("patient contacted")
        if case.status == "New Enquiry":
            case.status = "Contact in Progress"
    audit(db, user, "triage_updated", "case", case.id, case.id, "; ".join(changes) or "no changes")
    return "Triage details saved."


@action("request_records", steps=[2, 4], lane="coordinator")
def request_records(db, user, case: Case, f: Form):
    cats = [c for c in f.getlist("categories") if c in DOC_CATEGORIES]
    if not cats:
        raise WorkflowError("Select at least one document category to request.")
    case.missing_docs = sorted(set(case.missing_docs or []) | set(cats))
    case.status = "Awaiting Medical Records"
    requested_list = ", ".join(cats)
    subject = f"Document requested: {requested_list}" if len(cats) == 1 else f"Documents requested: {requested_list}"
    message_patient(
        db,
        case,
        subject[:200],
        f"Please upload the following in your secure WCG portal so we can continue: {requested_list}.",
        user,
    )
    audit(db, user, "records_requested", "case", case.id, case.id, requested_list)
    return f"Requested {len(cats)} document(s) from the patient."


@action("send_to_review", steps=[2], lane="coordinator")
def send_to_review(db, user, case: Case, f: Form):
    problems = []
    if not case.consent_confirmed:
        problems.append("consent not recorded")
    if not case.contacted:
        problems.append("patient not contacted")
    if not case.specialty:
        problems.append("specialty not tagged")
    if not case.country:
        problems.append("country not tagged")
    if not case.documents:
        problems.append("no medical reports uploaded")
    if case.missing_docs:
        problems.append("requested documents still missing: " + ", ".join(case.missing_docs))
    if problems:
        raise WorkflowError("Cannot send to clinical review - " + "; ".join(problems) + ".")
    set_step(db, case, 3, "Initial Assessment", user)
    return "Sent to physician for clinical review."


# ================================================================ Step 3 - Clinical review (physician)
@action("clinical_review", steps=[3], lane="physician")
def clinical_review(db, user, case: Case, f: Form):
    decision = f.require("decision", "Decision")
    notes = f.get("notes")
    if decision not in ("approve", "more_info", "unsuitable"):
        raise WorkflowError("Invalid decision.")
    if decision != "approve" and not notes:
        raise WorkflowError("Notes are required when asking for more information or flagging as unsuitable.")
    db.add(ClinicalReview(case_id=case.id, physician_id=user.id, decision=decision, notes=notes))
    audit(db, user, "clinical_review", "case", case.id, case.id, f"{decision}: {notes}")
    if decision == "approve":
        set_step(db, case, 4, "Hospital Matching", user)
        return "Approved - case moved to hospital quotes."
    if decision == "more_info":
        cats = [c for c in f.getlist("categories") if c in DOC_CATEGORIES]
        if cats:
            case.missing_docs = sorted(set(case.missing_docs or []) | set(cats))
        set_step(db, case, 2, "Awaiting Medical Records", user)
        db.add(Note(case_id=case.id, author_id=user.id, text=f"Physician requested more information: {notes}"))
        return "Returned to coordinator for more information."
    message_patient(db, case, "Update on your enquiry",
                    "After review we are not able to arrange this treatment through WCG. We have sent you a referral "
                    "message with suggested next steps. Your coordinator is available for any questions.", user)
    close_case(db, case, "referral", f"Clinically unsuitable: {notes}", user)
    return "Flagged as unsuitable - case closed and referral message sent."


# ================================================================ Step 4 - Hospital quotes (coordinator)
@action("submit_to_hospitals", steps=[4], lane="coordinator")
def submit_to_hospitals(db, user, case: Case, f: Form):
    if not case.consent_confirmed:
        raise WorkflowError("Patient consent must be recorded before records are shared with hospitals.")
    ids = {int(x) for x in f.getlist("hospital_ids") if x.isdigit()}
    if not ids:
        raise WorkflowError("Select at least one hospital.")
    existing = {s.hospital_id for s in case.submissions}
    new_ids = ids - existing
    if not new_ids:
        raise WorkflowError("The selected hospitals already have this case.")
    active = [s for s in case.submissions if s.status != "unable_to_accept"]
    max_q = get_int(db, "max_quotes")
    if len(active) + len(new_ids) > max_q:
        raise WorkflowError(f"A case can be with at most {max_q} hospitals at once.")
    names = []
    for hid in new_ids:
        h = db.get(Hospital, hid)
        if not h or not h.active:
            raise WorkflowError("Unknown or inactive hospital.")
        sub = HospitalSubmission(case_id=case.id, hospital_id=h.id, status="sent",
                                 sla_due_at=utcnow() + timedelta(days=h.review_sla_days))
        db.add(sub)
        names.append(h.name)
        partners = list(db.scalars(select(User).where(User.role == "hospital", User.hospital_id == h.id)))
        notify(db, partners, f"New case {case.ref} shared for review", "/hospital-portal")
    case.status = "Hospital Review in Progress"
    audit(db, user, "sent_to_hospitals", "case", case.id, case.id,
          "Records shared with consent to: " + ", ".join(names))
    message_patient(db, case, "Hospital review started",
                    "With your consent we have shared your case with selected hospitals. We will update you as they respond.", user)
    return f"Case sent to {len(names)} hospital(s)."


def _record_hospital_response(db, user, case: Case, f: Form):
    sub = db.get(HospitalSubmission, f.int("submission_id") or 0)
    if not sub or sub.case_id != case.id:
        raise WorkflowError("Unknown hospital submission.")
    if user.role == "hospital" and sub.hospital_id != user.hospital_id:
        raise WorkflowError("You can only respond for your own hospital.")
    status = f.require("status", "Response status")
    if status not in SUBMISSION_STATUSES or status == "sent":
        raise WorkflowError("Invalid response status.")
    sub.status = status
    sub.response_notes = f.get("notes") or sub.response_notes
    sub.responded_at = utcnow()
    audit(db, user, "hospital_response", "submission", sub.id, case.id,
          f"{sub.hospital.name}: {SUBMISSION_STATUSES[status]} - {sub.response_notes}")
    if status in ("unable_to_accept",):
        notify(db, [case.owner] if case.owner else [], f"{case.ref}: {sub.hospital.name} declined - pick an alternative",
               f"/cases/{case.id}")
        message_patient(db, case, "Hospital review update",
                        "One of the hospitals reviewing your case is unable to accept it. Your coordinator is "
                        "identifying alternatives and will update you.", user)
    elif status == "review_completed":
        message_patient(db, case, "Hospital review update",
                        "A partner hospital has completed its review of your case. We are preparing your options.", user)
        if not any(q.hospital_id == sub.hospital_id and q.status not in ("Declined", "Expired") for q in case.quotations):
            q = Quotation(case_id=case.id, hospital_id=sub.hospital_id, created_by_id=user.id if user else None,
                          status="Awaiting Hospital Pricing")
            db.add(q)
            db.flush()
            q.ref = f"Q-{q.id:05d}"
    elif case.owner and user.role == "hospital":
        notify(db, [case.owner], f"{case.ref}: {sub.hospital.name} responded ({SUBMISSION_STATUSES[status]})",
               f"/cases/{case.id}")
    if all(s.status == "unable_to_accept" for s in case.submissions):
        case.status = "Hospital Matching"
    return f"Response from {sub.hospital.name} recorded."


@action("hospital_response", steps=[4], lane="coordinator")
def hospital_response(db, user, case, f):
    return _record_hospital_response(db, user, case, f)


@action("hospital_partner_response", steps=[4], roles={"hospital"})
def hospital_partner_response(db, user, case, f):
    return _record_hospital_response(db, user, case, f)


def _parse_lines(f: Form) -> list[QuoteLine]:
    descs, cats = f.getlist("line_desc"), f.getlist("line_cat")
    types, amounts = f.getlist("line_type"), f.getlist("line_amount")
    lines = []
    for i, d in enumerate(descs):
        d = d.strip()
        amt = (amounts[i] if i < len(amounts) else "").replace(",", "").strip()
        if not d and not amt:
            continue
        if not d:
            raise WorkflowError(f"Line {i + 1}: description is required.")
        try:
            value = float(amt)
        except ValueError:
            raise WorkflowError(f"Line {i + 1}: amount must be a number.")
        if value < 0:
            raise WorkflowError(f"Line {i + 1}: amount cannot be negative.")
        cat = cats[i] if i < len(cats) and cats[i] in LINE_CATEGORIES else "hospital"
        ctype = types[i] if i < len(types) and types[i] in ("confirmed", "indicative") else "confirmed"
        lines.append(QuoteLine(description=d[:255], category=cat, cost_type=ctype, amount=round(value, 2)))
    return lines


@action("save_quotation", steps=[4], lane="coordinator")
def save_quotation(db, user, case: Case, f: Form):
    hid = f.int("hospital_id")
    sub = next((s for s in case.submissions if s.hospital_id == hid), None)
    if not sub:
        raise WorkflowError("Send the case to this hospital before logging its quote.")
    if sub.status == "unable_to_accept":
        raise WorkflowError("This hospital declined the case.")
    lines = _parse_lines(f)
    if not lines:
        raise WorkflowError("Add at least one itemized cost line.")
    q = next((q for q in case.quotations if q.hospital_id == hid and q.status not in ("Declined", "Expired")), None)
    created = q is None
    if created:
        q = Quotation(case_id=case.id, hospital_id=hid, created_by_id=user.id)
        db.add(q)
        db.flush()
        q.ref = f"Q-{q.id:05d}"
    q.lines.clear()
    q.lines.extend(lines)
    q.currency = (f.get("currency") or "USD").upper()[:8]
    q.valid_until = f.get("valid_until")
    q.inclusions = f.get("inclusions")
    q.exclusions = f.get("exclusions")
    q.status = "Draft"
    db.flush()
    audit(db, user, "quotation_saved", "quotation", q.id, case.id,
          f"{q.ref} {sub.hospital.name}: {len(lines)} lines, total {q.currency} {q.total:,.2f}")
    return f"Quotation {q.ref} {'created' if created else 'updated'}."


@action("submit_for_qc", steps=[4], lane="coordinator")
def submit_for_qc(db, user, case: Case, f: Form):
    quotes = [q for q in case.quotations if q.status in ("Draft", "Revised") and q.lines]
    min_q = get_int(db, "min_quotes")
    if len(quotes) < min_q:
        raise WorkflowError(f"At least {min_q} itemized hospital quotes are needed (have {len(quotes)}).")
    for q in quotes:
        q.status = "Awaiting Internal Review"
    set_step(db, case, 5, "Treatment Options in Preparation", user)
    return f"{len(quotes)} quotes sent to finance for quality check."


# ================================================================ Step 5 - Quality check (finance/manager)
@action("qc_quote", steps=[5], lane="finance")
def qc_quote(db, user, case: Case, f: Form):
    q = db.get(Quotation, f.int("quotation_id") or 0)
    if not q or q.case_id != case.id:
        raise WorkflowError("Unknown quotation.")
    decision = f.require("decision", "Decision")
    q.qc_notes = f.get("notes")
    if decision == "approve":
        q.status = "Ready to Share"
    elif decision == "reject":
        if not q.qc_notes:
            raise WorkflowError("Add a note explaining what needs fixing.")
        q.status = "Revised"
    else:
        raise WorkflowError("Invalid decision.")
    audit(db, user, "quote_qc", "quotation", q.id, case.id, f"{q.ref}: {decision} {q.qc_notes}")
    return f"{q.ref} marked {q.status}."


@action("publish_options", steps=[5], lane="finance")
def publish_options(db, user, case: Case, f: Form):
    pending = [q for q in case.quotations if q.status == "Awaiting Internal Review"]
    if pending:
        raise WorkflowError("Quality-check every quote first (" + ", ".join(q.ref for q in pending) + ").")
    ready = [q for q in case.quotations if q.status == "Ready to Share"]
    if not ready:
        raise WorkflowError("No approved quotes to publish.")
    for q in ready:
        q.status = "Shared with Patient"
    days = get_int(db, "no_reply_days")
    set_step(db, case, 6, "Options Shared", user)
    case.decision_due_at = utcnow() + timedelta(days=days)
    message_patient(db, case, "Your treatment options are ready",
                    f"{len(ready)} hospital option(s) with itemized estimates are now in your secure dashboard.", user)
    audit(db, user, "options_published", "case", case.id, case.id,
          f"{len(ready)} options; decision window {days} days")
    return f"Options pack with {len(ready)} option(s) published to the patient."


@action("return_to_coordinator", steps=[5], lane="finance")
def return_to_coordinator(db, user, case: Case, f: Form):
    notes = f.require("notes", "A note for the coordinator")
    db.add(Note(case_id=case.id, author_id=user.id, text=f"Returned from quality check: {notes}"))
    for q in case.quotations:
        if q.status in ("Awaiting Internal Review", "Ready to Share"):
            q.status = "Revised"
    set_step(db, case, 4, "Treatment Options in Preparation", user)
    return "Returned to the coordinator for changes."


# ================================================================ Step 6 - Patient decision (coordinator)
@action("send_reminder", steps=[6], lane="coordinator")
def send_reminder(db, user, case: Case, f: Form):
    message_patient(db, case, "Reminder: your treatment options",
                    "Your treatment options are waiting in your dashboard. Reply or call your coordinator with any questions.",
                    user, channel=f.get("channel") or "email")
    case.status = "Awaiting Patient Decision"
    return "Reminder sent."


@action("patient_accepts", steps=[6], lane="coordinator")
def patient_accepts(db, user, case: Case, f: Form):
    q = db.get(Quotation, f.int("quotation_id") or 0)
    if not q or q.case_id != case.id or q.status != "Shared with Patient":
        raise WorkflowError("Select one of the options shared with the patient.")
    for other in case.quotations:
        if other.id != q.id and other.status == "Shared with Patient":
            other.status = "Declined"
    q.status = "Accepted"
    case.selected_quotation_id = q.id
    case.decision_due_at = None
    audit(db, user, "patient_accepted", "quotation", q.id, case.id, f"{q.ref} - {q.hospital.name}")
    set_step(db, case, 7, "Booking in Progress", user)
    return f"Patient accepted {q.hospital.name}. Sent to finance for confirmation and deposit."


@action("patient_requests_changes", steps=[6], lane="coordinator")
def patient_requests_changes(db, user, case: Case, f: Form):
    notes = f.require("notes", "What the patient wants changed")
    for q in case.quotations:
        if q.status == "Shared with Patient":
            q.status = "Revised"
    case.decision_due_at = None
    db.add(Note(case_id=case.id, author_id=user.id, text=f"Patient requested changes/alternatives: {notes}"))
    set_step(db, case, 4, "Hospital Matching", user)
    return "Back to hospital quotes to prepare revised options."


@action("close_lost", steps=[6], lane="coordinator")
def close_lost(db, user, case: Case, f: Form):
    reason = f.require("reason", "Reason")
    for q in case.quotations:
        if q.status == "Shared with Patient":
            q.status = "Declined"
    close_case(db, case, "lost", reason, user)
    return "Case closed as lost."


# ================================================================ Step 7 - Booking confirmation (finance)
@action("confirm_hospital", steps=[7], lane="finance")
def confirm_hospital(db, user, case: Case, f: Form):
    ref = f.require("confirmation_ref", "Written confirmation reference")
    case.hospital_confirmed = True
    case.hospital_confirmation_ref = ref
    audit(db, user, "hospital_confirmed", "case", case.id, case.id, ref)
    return "Hospital written confirmation recorded."


@action("record_payment", lane=None, roles=FIN, allow_on_hold=True)
def record_payment(db, user, case: Case, f: Form):
    amount = f.float("amount", required=True)
    if amount <= 0:
        raise WorkflowError("Amount must be positive.")
    kind = f.get("kind") or "deposit"
    p = Payment(case_id=case.id, kind=kind, amount=amount, currency=(f.get("currency") or "USD").upper()[:8],
                reference=f.get("reference"), verified=f.bool("verified"))
    if p.verified:
        p.verified_by_id = user.id
    db.add(p)
    db.flush()
    audit(db, user, "payment_recorded", "payment", p.id, case.id,
          f"{kind} {p.currency} {amount:,.2f} ref {p.reference} {'verified' if p.verified else 'unverified'}")
    return "Payment recorded."


@action("verify_payment", lane=None, roles=FIN, allow_on_hold=True)
def verify_payment(db, user, case: Case, f: Form):
    p = db.get(Payment, f.int("payment_id") or 0)
    if not p or p.case_id != case.id:
        raise WorkflowError("Unknown payment.")
    p.verified = True
    p.verified_by_id = user.id
    audit(db, user, "payment_verified", "payment", p.id, case.id, f"{p.kind} {p.amount:,.2f}")
    return "Payment verified."


@action("confirm_booking", steps=[7], lane="finance")
def confirm_booking(db, user, case: Case, f: Form):
    if not case.hospital_confirmed:
        raise WorkflowError("Record the hospital's written confirmation first.")
    if not any(p.kind == "deposit" and p.verified for p in case.payments):
        raise WorkflowError("A verified deposit is required.")
    case.travel_checklist = {k: "pending" for k in TRAVEL_ITEMS}
    set_step(db, case, 8, "Travel Preparation", user)
    message_patient(db, case, "Booking confirmed",
                    "Your booking is confirmed. Please share your travel details in your dashboard.", user)
    return "Booking confirmed - case moved to travel prep."


# ================================================================ Step 8 - Travel prep (coordinator)
@action("update_travel", steps=[8], lane="coordinator")
def update_travel(db, user, case: Case, f: Form):
    checklist = dict(case.travel_checklist or {})
    for key in TRAVEL_ITEMS:
        v = f.get(f"item_{key}")
        if v in ("pending", "done", "na"):
            checklist[key] = v
    case.travel_checklist = checklist
    case.arrival_date = f.get("arrival_date") or case.arrival_date
    case.travel_notes = f.get("travel_notes") or case.travel_notes
    lc_id = f.int("local_coordinator_id")
    if lc_id:
        lc = db.get(User, lc_id)
        if not lc or lc.role != "local_coordinator" or not lc.active:
            raise WorkflowError("Pick an active local coordinator.")
        if case.local_coordinator_id != lc.id:
            case.local_coordinator_id = lc.id
            case.local_coordinator = lc
            notify(db, [lc], f"You are the local coordinator for {case.ref}", f"/cases/{case.id}")
    audit(db, user, "travel_updated", "case", case.id, case.id,
          ", ".join(f"{k}={v}" for k, v in checklist.items()) + f"; arrival {case.arrival_date}")
    return "Travel details saved."


@action("start_treatment", steps=[8], lane="coordinator")
def start_treatment(db, user, case: Case, f: Form):
    pending = [TRAVEL_ITEMS[k] for k, v in (case.travel_checklist or {}).items() if v == "pending"]
    if pending:
        raise WorkflowError("Travel checklist still pending: " + ", ".join(pending) + ".")
    if not case.local_coordinator_id:
        raise WorkflowError("Assign a local coordinator first.")
    set_step(db, case, 9, "Patient Arrived", user)
    message_patient(db, case, "Welcome - arrival recorded",
                    f"Your arrival has been recorded. Your local coordinator, {case.local_coordinator.name}, is your "
                    "contact on the ground for anything you need.", user)
    return "Patient arrived - handed to the local coordinator."


# ================================================================ Step 9 - In treatment (local coordinator)
@action("treatment_update", steps=[9], lane="local_coordinator")
def treatment_update(db, user, case: Case, f: Form):
    kind = f.get("kind") or "daily"
    if kind not in ("daily", "complication", "family"):
        raise WorkflowError("Invalid update type.")
    text = f.require("text", "Update text")
    db.add(TreatmentUpdate(case_id=case.id, author_id=user.id, kind=kind, text=text))
    case.status = "Treatment Ongoing"
    audit(db, user, f"treatment_{kind}", "case", case.id, case.id, text[:300])
    if kind == "complication":
        case.priority = "urgent"
        managers = users_with_role(db, "manager")
        notify(db, managers + ([case.owner] if case.owner else []),
               f"COMPLICATION {case.ref}: {text[:120]}", f"/cases/{case.id}")
        for m in managers[:1]:
            db.add(Task(case_id=case.id, title=f"Complication escalated on {case.ref}", assignee_id=m.id,
                        created_by_id=user.id, due_at=utcnow() + timedelta(hours=4)))
        return "Complication escalated to the manager."
    if kind == "family":
        message_patient(db, case, "Update for family", text, user, channel=f.get("channel") or "phone")
    return "Update recorded."


@action("mark_discharged", steps=[9], lane="local_coordinator")
def mark_discharged(db, user, case: Case, f: Form):
    case.discharge_date = f.require("discharge_date", "Discharge date")
    set_step(db, case, 10, "Discharged", user)
    message_patient(db, case, "Discharge recorded",
                    "Your discharge has been recorded. Your coordinator will confirm your return journey and follow-up plan.", user)
    return "Discharge recorded - back to the coordinator."


# ================================================================ Step 10 - Discharge (coordinator)
@action("reconcile_billing", steps=[10], lane="coordinator")
def reconcile_billing(db, user, case: Case, f: Form):
    case.final_bill_amount = f.float("final_bill_amount", required=True)
    case.billing_reconciled = f.bool("billing_reconciled")
    audit(db, user, "billing_reconciled", "case", case.id, case.id,
          f"final bill {case.final_bill_amount:,.2f}; reconciled={case.billing_reconciled}")
    return "Hospital billing saved."


@action("start_followup", steps=[10], lane="coordinator")
def start_followup(db, user, case: Case, f: Form):
    if not any(d.category == "Discharge summary" for d in case.documents):
        raise WorkflowError("Upload the discharge summary first.")
    if not case.billing_reconciled:
        raise WorkflowError("Reconcile the hospital billing first.")
    d, w = get_int(db, "followup_days"), get_int(db, "followup_weeks")
    now = utcnow()
    db.add(FollowUp(case_id=case.id, label=f"{d}-day check-in", due_at=now + timedelta(days=d)))
    db.add(FollowUp(case_id=case.id, label=f"{w}-week check-in", due_at=now + timedelta(weeks=w)))
    set_step(db, case, 11, "Post-Care Follow-up", user)
    message_patient(db, case, "Follow-up schedule",
                    f"We will check in with you in {d} days and {w} weeks. Contact us any time in between.", user)
    return f"Follow-ups scheduled at {d} days and {w} weeks."


# ================================================================ Step 11 - Follow-up (coordinator)
@action("complete_followup", steps=[11], lane="coordinator")
def complete_followup(db, user, case: Case, f: Form):
    fu = db.get(FollowUp, f.int("followup_id") or 0)
    if not fu or fu.case_id != case.id:
        raise WorkflowError("Unknown follow-up.")
    fu.done = True
    fu.done_at = utcnow()
    fu.notes = f.require("notes", "Check-in notes")
    audit(db, user, "followup_done", "followup", fu.id, case.id, f"{fu.label}: {fu.notes}")
    return f"{fu.label} completed."


@action("ready_to_close", steps=[11], lane="coordinator")
def ready_to_close(db, user, case: Case, f: Form):
    open_fu = [fu.label for fu in case.followups if not fu.done]
    if open_fu:
        raise WorkflowError("Complete all follow-ups first: " + ", ".join(open_fu) + ".")
    set_step(db, case, 12, "Post-Care Follow-up", user)
    return "Sent to finance/manager for closure."


# ================================================================ Step 12 - Close (finance/manager)
@action("raise_invoice", steps=[12], lane="finance")
def raise_invoice(db, user, case: Case, f: Form):
    amount = f.float("amount", required=True)
    inv = Invoice(case_id=case.id, amount=amount, currency=(f.get("currency") or "USD").upper()[:8],
                  notes=f.get("notes"), status="issued")
    db.add(inv)
    db.flush()
    inv.ref = f"INV-{inv.id:05d}"
    audit(db, user, "invoice_raised", "invoice", inv.id, case.id, f"{inv.ref} {inv.currency} {amount:,.2f}")
    return f"Invoice {inv.ref} raised."


@action("close_completed", steps=[12], lane="finance")
def close_completed(db, user, case: Case, f: Form):
    rating = f.int("feedback_rating")
    if rating is None or not 1 <= rating <= 5:
        raise WorkflowError("Record the patient's feedback rating (1-5).")
    outcome = f.require("outcome", "Outcome")
    if not case.invoices:
        raise WorkflowError("Raise the invoice first.")
    case.feedback_rating = rating
    case.feedback_comment = f.get("feedback_comment")
    case.outcome = outcome
    close_case(db, case, "completed", outcome, user)
    return "Case closed - journey completed."


# ================================================================ Any step - cross-cutting actions
@action("put_on_hold", steps=ALL_OPEN, roles=COORD)
def put_on_hold(db, user, case: Case, f: Form):
    if user.role == "coordinator" and case.owner_id != user.id:
        raise WorkflowError("Only the case owner can place it on hold.")
    status = f.require("hold_status", "Hold status")
    if status not in HOLD_STATUSES:
        raise WorkflowError("Invalid hold status.")
    case.hold_status = status
    case.hold_reason = f.require("reason", "Reason")
    audit(db, user, "put_on_hold", "case", case.id, case.id, f"{status}: {case.hold_reason}")
    return f"Case placed {status}."


@action("resume", steps=ALL_OPEN, roles=COORD, allow_on_hold=True)
def resume(db, user, case: Case, f: Form):
    if not case.on_hold:
        raise WorkflowError("Case is not on hold.")
    if user.role == "coordinator" and case.owner_id != user.id:
        raise WorkflowError("Only the case owner can resume it.")
    audit(db, user, "resumed", "case", case.id, case.id, f"from {case.hold_status}")
    case.hold_status = ""
    case.hold_reason = ""
    hours = (case.sla_due_at - case.step_entered_at) if case.sla_due_at else None
    case.step_entered_at = utcnow()
    case.sla_due_at = utcnow() + hours if hours else None
    case.escalated = False
    if case.step == 6:
        case.decision_due_at = utcnow() + timedelta(days=get_int(db, "no_reply_days"))
    return "Case resumed."


@action("cancel_case", steps=ALL_OPEN, roles=COORD, allow_on_hold=True)
def cancel_case(db, user, case: Case, f: Form):
    if user.role == "coordinator" and case.owner_id != user.id:
        raise WorkflowError("Only the case owner can cancel it.")
    reason = f.require("reason", "Reason")
    kind = f.get("closure_type") or "cancelled"
    if kind not in ("cancelled", "not_proceeding", "unreachable", "hospital_declined"):
        kind = "cancelled"
    close_case(db, case, kind, reason, user)
    return "Case closed."


@action("reassign_owner", roles=MGMT, allow_on_hold=True)
def reassign_owner(db, user, case: Case, f: Form):
    new = db.get(User, f.int("owner_id") or 0)
    if not new or new.role != "coordinator" or not new.active:
        raise WorkflowError("Pick an active coordinator.")
    old = case.owner.name if case.owner else "unassigned"
    case.owner_id = new.id
    case.owner = new
    notify(db, [new], f"{case.ref} has been assigned to you", f"/cases/{case.id}")
    audit(db, user, "owner_changed", "case", case.id, case.id, f"{old} -> {new.name}")
    return f"Owner changed to {new.name}."


@action("add_note", roles={"admin", "manager", "coordinator", "physician", "local_coordinator"},
        allow_on_hold=True, allow_closed=True)
def add_note(db, user, case: Case, f: Form):
    text = f.require("text", "Note")
    db.add(Note(case_id=case.id, author_id=user.id, text=text))
    audit(db, user, "note_added", "case", case.id, case.id, text[:200])
    return "Internal note added."


@action("add_task", roles={"admin", "manager", "coordinator", "finance", "local_coordinator"}, allow_on_hold=True)
def add_task(db, user, case: Case, f: Form):
    title = f.require("title", "Task title")
    assignee = db.get(User, f.int("assignee_id") or user.id)
    due = f.get("due_date")
    from datetime import datetime
    due_at = datetime.fromisoformat(due) if due else None
    t = Task(case_id=case.id, title=title, assignee_id=assignee.id if assignee else user.id,
             created_by_id=user.id, due_at=due_at)
    db.add(t)
    if assignee and assignee.id != user.id:
        notify(db, [assignee], f"New task on {case.ref}: {title}", f"/cases/{case.id}")
    audit(db, user, "task_created", "case", case.id, case.id, title)
    return "Task created."


@action("log_contact", roles={"admin", "manager", "coordinator", "local_coordinator"}, allow_on_hold=True)
def log_contact(db, user, case: Case, f: Form):
    body = f.require("body", "Summary")
    m = Message(case_id=case.id, patient_id=case.patient_id, channel=f.get("channel") or "phone",
                direction=f.get("direction") if f.get("direction") in ("in", "out") else "out",
                subject=f.get("subject") or "Contact logged", body=body, author_id=user.id,
                visible_to_patient=(f.get("channel") == "portal" and f.get("direction") != "in"))
    db.add(m)
    if case.step == 2 and not case.contacted:
        case.contacted = True
        if case.status == "New Enquiry":
            case.status = "Contact in Progress"
    audit(db, user, "contact_logged", "case", case.id, case.id, f"{m.channel}/{m.direction}: {body[:200]}")
    if m.visible_to_patient:
        notify_patient(
            db,
            case.patient_id,
            m.subject or "New message from your care coordinator",
            body[:500],
            case=case,
            event_type="message",
            link_tab="messages",
        )
    queue_event(
        db,
        "message_created",
        patient_id=case.patient_id if m.visible_to_patient else None,
        staff_user_ids=case_staff_watchers(db, case),
        case_id=case.ref,
        extra={
            "direction": m.direction,
            "case_pk": case.id,
            "channel": m.channel,
            "subject": (m.subject or "Contact logged")[:120],
            "body": body[:1000],
            "sender_name": user.name if user else "Staff",
            "visible_to_patient": bool(m.visible_to_patient),
            "created_at": utcnow().strftime("%d %b %Y %H:%M"),
        },
    )
    return "Contact logged."


@action("upload_document", roles={"admin", "manager", "coordinator", "local_coordinator"}, allow_on_hold=True)
def upload_document(db, user, case: Case, f: Form):
    category = f.get("category")
    if category not in DOC_CATEGORIES:
        raise WorkflowError("Pick a document category.")
    up = f.files.get("file")
    if not up:
        raise WorkflowError("Choose a file to upload.")
    filename, content, ctype = up
    save_document(db, case, category, filename, content, ctype, user)
    return f"{category} uploaded."


@action("review_document", roles={"admin", "manager", "coordinator", "physician"}, allow_on_hold=True)
def review_document(db, user, case: Case, f: Form):
    from .models import Document
    d = db.get(Document, f.int("document_id") or 0)
    if not d or d.case_id != case.id:
        raise WorkflowError("Unknown document.")
    status = f.get("review_status")
    if status not in ("received", "reviewed", "clarification"):
        raise WorkflowError("Invalid status.")
    d.review_status = status
    audit(db, user, "document_reviewed", "document", d.id, case.id, f"{d.filename}: {status}")
    if status == "clarification":
        message_patient(db, case, "Clarification needed on a document",
                        "We need a clearer or updated copy of one of your documents. Details are in your dashboard.", user)
    return "Document status updated."


@action("add_consultation", steps=ALL_OPEN, roles=COORD)
def add_consultation(db, user, case: Case, f: Form):
    c = Consultation(case_id=case.id, doctor_name=f.require("doctor_name", "Doctor"), specialty=f.get("specialty"),
                     fee=f.float("fee", required=True), currency=(f.get("currency") or "USD").upper()[:8],
                     appointment_at=f.get("appointment_at"), status="requested")
    db.add(c)
    db.flush()
    audit(db, user, "consultation_requested", "consultation", c.id, case.id,
          f"Paid consultation with {c.doctor_name}, fee {c.fee:,.2f}")
    message_patient(db, case, "Consultation payment pending",
                    "Your paid medical consultation is being arranged. Payment details are in your dashboard.", user)
    return "Paid consultation request recorded."


@action("update_consultation", roles={"admin", "manager", "coordinator", "finance"}, allow_on_hold=True)
def update_consultation(db, user, case: Case, f: Form):
    c = db.get(Consultation, f.int("consultation_id") or 0)
    if not c or c.case_id != case.id:
        raise WorkflowError("Unknown consultation.")
    ps, st = f.get("payment_status"), f.get("status")
    old_pay, old_status, old_slot = c.payment_status, c.status, c.appointment_at
    filled_in = False
    # Requests made by the patient arrive without a doctor or fee; the coordinator fills them in.
    if f.get("doctor_name") and f.get("doctor_name") != c.doctor_name:
        c.doctor_name, filled_in = f.get("doctor_name"), True
    if f.get("specialty"):
        c.specialty = f.get("specialty")
    if f.get("fee") and f.float("fee") != c.fee:
        c.fee, filled_in = f.float("fee"), True
    if ps in ("pending", "paid", "refunded"):
        if ps == "paid" and c.payment_status != "paid":
            db.add(Payment(case_id=case.id, kind="consultation", amount=c.fee, currency=c.currency,
                           reference=f"Consultation #{c.id}", verified=True, verified_by_id=user.id))
        c.payment_status = ps
    if st in ("requested", "confirmed", "completed", "cancelled"):
        if st == "confirmed" and c.payment_status != "paid":
            raise WorkflowError("The patient pays WCG before the appointment is confirmed.")
        c.status = st
    c.appointment_at = f.get("appointment_at") or c.appointment_at
    c.notes = f.get("notes") or c.notes

    # Keep a linked CallSession (call_type='paid_consultation') in sync so both patient & physician can join via LiveKit
    linked_call = db.scalar(
        select(CallSession).where(CallSession.consultation_id == c.id).order_by(CallSession.id.desc())
    )
    raw_utc = (f.get("appointment_at_utc") or c.appointment_at or "").strip().replace("Z", "+00:00")
    parsed_dt = None
    if raw_utc:
        try:
            dt_obj = datetime.fromisoformat(raw_utc)
            if dt_obj.tzinfo is not None:
                dt_obj = dt_obj.astimezone(timezone.utc).replace(tzinfo=None)
            parsed_dt = dt_obj
        except ValueError:
            parsed_dt = None

    if c.payment_status == "paid" and c.status == "confirmed":
        if not linked_call or linked_call.status in ("cancelled", "completed", "missed"):
            linked_call = CallSession(
                case_id=case.id,
                consultation_id=c.id,
                call_type="paid_consultation",
                mode="video",
                room_name=generate_room_name(case.ref),
                initiated_by_role=user.role,
                initiated_by_user_id=user.id,
                status="scheduled",
                schedule_status="confirmed",
                scheduled_at=parsed_dt,
                agenda=f"Paid consultation with {c.doctor_name}"[:300],
                recording_enabled=False,
            )
            db.add(linked_call)
        else:
            linked_call.schedule_status = "confirmed"
            linked_call.reschedule_note = ""
            if parsed_dt is not None:
                linked_call.scheduled_at = parsed_dt
            linked_call.agenda = f"Paid consultation with {c.doctor_name}"[:300]
        if c.notes and "[Reschedule requested:" in c.notes:
            c.notes = c.notes.split("[Reschedule requested:", 1)[0].strip()
    elif linked_call and linked_call.status in ("scheduled", "ringing", "active"):
        if c.status == "cancelled" or c.payment_status == "refunded":
            linked_call.status = "cancelled"
            linked_call.ended_at = utcnow()
        elif c.status == "completed":
            linked_call.status = "completed"
            linked_call.ended_at = linked_call.ended_at or utcnow()

    audit(db, user, "consultation_updated", "consultation", c.id, case.id,
          f"{c.doctor_name}, fee {c.fee:,.2f}, payment={c.payment_status}, status={c.status}")
    if c.payment_status == "paid" and old_pay != "paid":
        message_patient(db, case, "Consultation payment received",
                        "Thank you - we have received your consultation payment.", user)
    if c.status != old_status and c.status in CONSULT_MESSAGES:
        message_patient(db, case, *CONSULT_MESSAGES[c.status], user)
    elif c.status == "confirmed" and old_slot and c.appointment_at != old_slot:
        message_patient(db, case, "Consultation rescheduled",
                        "Your consultation appointment has a new time. Details are in your dashboard.", user)
    if filled_in and c.requested_by_patient and c.payment_status == "pending" and c.status == "requested":
        message_patient(db, case, "Consultation payment pending",
                        "Your consultation has been arranged. Doctor, fee and payment details are in your dashboard.",
                        user)
    return "Consultation updated."


CONSULT_MESSAGES = {
    "confirmed": ("Consultation appointment confirmed",
                  "Your consultation appointment is confirmed. Details are in your dashboard."),
    "cancelled": ("Consultation cancelled", "Your consultation has been cancelled. Your coordinator will contact you."),
    "completed": ("Consultation completed", "Your consultation is complete. Your coordinator will share the next steps."),
}


# ================================================================ Destination / preference change (path E)
@action("change_destination", steps=[4, 5, 6], lane="coordinator")
def change_destination(db, user, case: Case, f: Form):
    country = f.require("country", "New destination")
    treatment = f.get("treatment") or case.treatment
    reason = f.require("reason", "Reason for the change")
    old = f"{case.country or '-'} / {case.treatment or '-'}"
    case.country, case.treatment = country, treatment
    for q in case.quotations:
        if q.status in ("Awaiting Internal Review", "Ready to Share", "Shared with Patient"):
            q.status = "Revised"
    case.decision_due_at = None
    db.add(Note(case_id=case.id, author_id=user.id,
                text=f"Destination/preferences changed ({reason}): {old} -> {country} / {treatment}"))
    audit(db, user, "destination_changed", "case", case.id, case.id, f"{old} -> {country} / {treatment}: {reason}")
    message_patient(db, case, "Your preferences were updated",
                    f"We have updated your treatment destination to {country}. We will match hospitals again and "
                    "share revised options.", user)
    if case.step != 4:
        set_step(db, case, 4, "Hospital Matching", user)
    else:
        case.status = "Hospital Matching"
    return f"Destination changed to {country} - back to hospital matching."
