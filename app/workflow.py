"""Workflow definition: the 12 steps of the admin portal flow, roles and access rules."""
from sqlalchemy import or_, select

from .models import Case, HospitalSubmission, User

ROLES = {
    "admin": "Administrator",
    "manager": "Operations Manager",
    "coordinator": "Coordinator",
    "physician": "Physician Reviewer",
    "finance": "Finance",
    "local_coordinator": "Local Coordinator",
    "hospital": "Hospital Partner",
}

# What the patient sees, in order (top row of the flow).
PATIENT_STAGES = [
    "Received", "Under review", "Options ready", "Confirmed",
    "Travel prep", "In treatment", "Recovery", "Follow-up",
]

LANES = {
    "system": "System (AI agent)",
    "coordinator": "Coordinator",
    "physician": "Physician reviewer",
    "finance": "Finance / Manager",
    "local_coordinator": "Local coordinator",
}

STEPS = {
    1: {"lane": "system", "title": "Case created",
        "desc": "Case created, AI agent drafts summary, response clock starts", "stage": "Received"},
    2: {"lane": "coordinator", "title": "Triage",
        "desc": "Check consent and contact, request missing reports, tag specialty and country", "stage": "Received"},
    3: {"lane": "physician", "title": "Clinical review",
        "desc": "Approve, ask for more information, or flag as unsuitable", "stage": "Under review"},
    4: {"lane": "coordinator", "title": "Hospital quotes",
        "desc": "Request quotes from 2 to 3 hospitals and log itemized costs", "stage": "Under review"},
    # The patient keeps seeing "Under review" until finance publishes the options pack.
    5: {"lane": "finance", "title": "Quality check",
        "desc": "Quality check, then publish the options pack to the patient", "stage": "Under review"},
    6: {"lane": "coordinator", "title": "Patient decision",
        "desc": "Support the patient decision: answer questions, send reminders", "stage": "Options ready"},
    7: {"lane": "finance", "title": "Booking confirmation",
        "desc": "Hospital confirms in writing. Verify deposit", "stage": "Confirmed"},
    8: {"lane": "coordinator", "title": "Travel prep",
        "desc": "Invitation letter, visa, flights, stay, pickup. Assign local coordinator", "stage": "Travel prep"},
    9: {"lane": "local_coordinator", "title": "In treatment",
        "desc": "Daily updates, escalate complications, update family", "stage": "In treatment"},
    10: {"lane": "coordinator", "title": "Discharge",
         "desc": "Upload records, reconcile hospital billing", "stage": "Recovery"},
    11: {"lane": "coordinator", "title": "Follow-up",
         "desc": "Follow-up check-ins at the configured days and weeks", "stage": "Follow-up"},
    12: {"lane": "finance", "title": "Close",
         "desc": "Collect feedback, raise invoice, record outcome", "stage": "Follow-up"},
}
CLOSED_STEP = 13

MAIN_STATUSES = [
    "New Enquiry", "Contact in Progress", "Awaiting Medical Records", "Initial Assessment",
    "Hospital Matching", "Hospital Review in Progress", "Awaiting Patient Input", "Consultation Pending",
    "Treatment Options in Preparation", "Options Shared", "Awaiting Patient Decision", "Booking in Progress",
    "Travel Preparation", "Patient Arrived", "Treatment Ongoing", "Discharged", "Post-Care Follow-up",
    "Completed", "Closed",
]
HOLD_STATUSES = ["On Hold", "Patient Not Responding", "Hospital Declined", "Not Proceeding"]

ENTRY_POINTS = {
    "homepage": "General enquiry",
    "treatment": "Treatment enquiry",
    "hospital": "Hospital-specific enquiry",
    "doctor": "Doctor/consultation enquiry",
    "destination": "Destination enquiry",
    "cost_estimator": "Cost-estimate enquiry",
    "services": "Service enquiry",
    "returning": "Returning patient enquiry",
    "phone": "Phone / walk-in enquiry",
    "referral": "Referral enquiry",
}

DOC_CATEGORIES = [
    "Medical history / diagnosis", "Pathology / biopsy", "Imaging / radiology",
    "Blood / laboratory investigations", "Previous treatment records", "Discharge summary",
    "Prescriptions", "Passport / ID", "Hospital confirmation letter", "Other supporting document",
]

SUBMISSION_STATUSES = {
    "sent": "Sent to hospital",
    "accepted_for_review": "Accepted for review",
    "documents_required": "Additional documents required",
    "review_in_progress": "Review in progress",
    "review_completed": "Review completed",
    "unable_to_accept": "Unable to accept",
    "recommends_consultation": "Recommends further consultation",
}
SUBMISSION_CLOSED = {"review_completed", "unable_to_accept"}

QUOTE_STATUSES = [
    "Draft", "Awaiting Hospital Pricing", "Awaiting Internal Review", "Ready to Share",
    "Shared with Patient", "Revised", "Accepted", "Declined", "Expired",
]

TRAVEL_ITEMS = {
    "invitation_letter": "Hospital invitation letter",
    "visa": "Visa support",
    "flights": "Flights booked",
    "stay": "Accommodation",
    "pickup": "Airport pickup / transfers",
    "admission": "Hospital admission date confirmed",
    "interpreter": "Interpreter",
    "caregiver": "Caregiver / elderly assistance",
    "accessibility": "Accessibility requirements",
}

LINE_CATEGORIES = {"hospital": "Hospital / treatment", "wcg_fee": "WCG service fee", "third_party": "Third-party cost"}

# Who can act in each lane (in addition to ownership checks).
LANE_ROLES = {
    "system": set(),
    "coordinator": {"coordinator", "manager", "admin"},
    # Clinical decisions belong to qualified physicians only.
    "physician": {"physician"},
    "finance": {"finance", "manager", "admin"},
    "local_coordinator": {"local_coordinator", "coordinator", "manager", "admin"},
}

# Which case sections each role may see.
SECTIONS = {
    "clinical": {"admin", "manager", "coordinator", "physician"},
    "financial": {"admin", "manager", "coordinator", "finance"},
    "hospitals": {"admin", "manager", "coordinator", "finance", "physician"},
    "travel": {"admin", "manager", "coordinator", "local_coordinator"},
    "contact": {"admin", "manager", "coordinator", "local_coordinator", "finance"},
    "notes": {"admin", "manager", "coordinator", "physician", "local_coordinator"},
    "audit": {"admin", "manager"},
}

STAFF_ROLES = set(ROLES) - {"hospital"}


def patient_stage(case: Case) -> str:
    if case.step >= CLOSED_STEP:
        return "Closed"
    return STEPS[case.step]["stage"]


def can_see(user: User, section: str) -> bool:
    return user.role in SECTIONS[section]


def visible_cases_stmt(user: User):
    """Role-based access: coordinators see their own cases, physicians the clinical queue,
    local coordinators their assigned cases, finance and admins everything (finance gets
    the financial view only, enforced in the UI/API)."""
    stmt = select(Case)
    role = user.role
    if role in ("admin", "manager", "finance"):
        return stmt
    if role == "coordinator":
        return stmt.where(Case.owner_id == user.id)
    if role == "physician":
        from .models import ClinicalReview
        reviewed = select(ClinicalReview.case_id).where(ClinicalReview.physician_id == user.id)
        return stmt.where(or_(Case.step == 3, Case.id.in_(reviewed)))
    if role == "local_coordinator":
        return stmt.where(Case.local_coordinator_id == user.id)
    if role == "hospital":
        sent = select(HospitalSubmission.case_id).where(HospitalSubmission.hospital_id == user.hospital_id)
        return stmt.where(Case.id.in_(sent))
    return stmt.where(Case.id == -1)


def can_view_case(user: User, case: Case) -> bool:
    role = user.role
    if role in ("admin", "manager", "finance"):
        return True
    if role == "coordinator":
        return case.owner_id == user.id
    if role == "physician":
        return case.step == 3 or any(r.physician_id == user.id for r in case.reviews)
    if role == "local_coordinator":
        return case.local_coordinator_id == user.id
    if role == "hospital":
        return any(s.hospital_id == user.hospital_id for s in case.submissions)
    return False


def can_act_in_lane(user: User, case: Case, lane: str) -> bool:
    if user.role not in LANE_ROLES[lane]:
        return False
    if user.role == "coordinator":
        return case.owner_id == user.id
    if user.role == "local_coordinator":
        return case.local_coordinator_id == user.id
    return True


def can_act_now(user: User, case: Case) -> bool:
    if case.is_closed or case.on_hold:
        return False
    return can_act_in_lane(user, case, STEPS[case.step]["lane"])
