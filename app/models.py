from datetime import datetime, timezone

from sqlalchemy import JSON, Boolean, DateTime, Float, ForeignKey, Integer, String, Text, false
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .db import Base


def utcnow() -> datetime:
    """Naive UTC timestamp (SQLite stores no timezone)."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


class User(Base):
    __tablename__ = "users"
    id: Mapped[int] = mapped_column(primary_key=True)
    email: Mapped[str] = mapped_column(String(200), unique=True, index=True)
    name: Mapped[str] = mapped_column(String(120))
    role: Mapped[str] = mapped_column(String(30))
    password_hash: Mapped[str] = mapped_column(String(300))
    hospital_id: Mapped[int | None] = mapped_column(ForeignKey("hospitals.id"), nullable=True)
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    # Sign-in security: consecutive wrong passwords lock the account for a while.
    failed_logins: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    locked_until: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    password_changed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    hospital = relationship("Hospital", foreign_keys=[hospital_id])


class Setting(Base):
    __tablename__ = "settings"
    key: Mapped[str] = mapped_column(String(60), primary_key=True)
    value: Mapped[str] = mapped_column(String(500))


class Patient(Base):
    __tablename__ = "patients"
    id: Mapped[int] = mapped_column(primary_key=True)
    ref: Mapped[str] = mapped_column(String(30), default="", index=True)
    name: Mapped[str] = mapped_column(String(160))
    email: Mapped[str] = mapped_column(String(200), default="", index=True)
    phone: Mapped[str] = mapped_column(String(40), default="", index=True)
    country: Mapped[str] = mapped_column(String(80), default="")
    dob: Mapped[str] = mapped_column(String(20), default="")
    gender: Mapped[str] = mapped_column(String(20), default="")
    account_activated: Mapped[bool] = mapped_column(Boolean, default=False)
    activation_token: Mapped[str] = mapped_column(String(80), default="")
    # Patient portal account (enquiry-first: the password is set through the activation link).
    password_hash: Mapped[str] = mapped_column(String(300), default="", server_default="")
    activated_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    registered_directly: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    # Activation / reset links expire; consecutive wrong passwords lock the account for a while.
    activation_expires_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    failed_logins: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    locked_until: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    cases = relationship("Case", back_populates="patient", order_by="Case.id.desc()")
    enquiries = relationship("Enquiry", back_populates="patient", order_by="Enquiry.id.desc()")


class Enquiry(Base):
    __tablename__ = "enquiries"
    id: Mapped[int] = mapped_column(primary_key=True)
    ref: Mapped[str] = mapped_column(String(30), default="", index=True)
    patient_id: Mapped[int] = mapped_column(ForeignKey("patients.id"))
    case_id: Mapped[int | None] = mapped_column(ForeignKey("cases.id"), nullable=True)
    source_page: Mapped[str] = mapped_column(String(60), default="homepage")
    enquiry_type: Mapped[str] = mapped_column(String(60), default="General enquiry")
    campaign: Mapped[str] = mapped_column(String(120), default="")
    channel: Mapped[str] = mapped_column(String(30), default="web")
    treatment: Mapped[str] = mapped_column(String(160), default="")
    destination: Mapped[str] = mapped_column(String(80), default="")
    hospital_pref: Mapped[str] = mapped_column(String(160), default="")
    message: Mapped[str] = mapped_column(Text, default="")
    consent: Mapped[bool] = mapped_column(Boolean, default=False)
    # The sender's own id for this enquiry (e.g. the website case id), so a resend never creates a second case.
    external_ref: Mapped[str | None] = mapped_column(String(64), nullable=True, unique=True, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    patient = relationship("Patient", back_populates="enquiries")
    case = relationship("Case", foreign_keys=[case_id])


class Hospital(Base):
    __tablename__ = "hospitals"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(160))
    city: Mapped[str] = mapped_column(String(80), default="")
    country: Mapped[str] = mapped_column(String(80), default="")
    specialties: Mapped[str] = mapped_column(String(400), default="")
    accreditation: Mapped[str] = mapped_column(String(120), default="")
    contact_email: Mapped[str] = mapped_column(String(200), default="")
    review_sla_days: Mapped[int] = mapped_column(Integer, default=3)
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    notes: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    @property
    def specialty_list(self) -> list[str]:
        return [s.strip() for s in self.specialties.split(",") if s.strip()]


class Case(Base):
    __tablename__ = "cases"
    id: Mapped[int] = mapped_column(primary_key=True)
    ref: Mapped[str] = mapped_column(String(30), default="", index=True)
    patient_id: Mapped[int] = mapped_column(ForeignKey("patients.id"))
    owner_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    local_coordinator_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)

    step: Mapped[int] = mapped_column(Integer, default=1)
    status: Mapped[str] = mapped_column(String(60), default="New Enquiry")
    hold_status: Mapped[str] = mapped_column(String(60), default="")
    hold_reason: Mapped[str] = mapped_column(Text, default="")
    priority: Mapped[str] = mapped_column(String(20), default="normal")

    treatment: Mapped[str] = mapped_column(String(160), default="")
    specialty: Mapped[str] = mapped_column(String(80), default="")
    country: Mapped[str] = mapped_column(String(80), default="")
    ai_summary: Mapped[str] = mapped_column(Text, default="")

    consent_confirmed: Mapped[bool] = mapped_column(Boolean, default=False)
    consent_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    contacted: Mapped[bool] = mapped_column(Boolean, default=False)
    missing_docs: Mapped[list] = mapped_column(JSON, default=list)

    step_entered_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    sla_due_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    escalated: Mapped[bool] = mapped_column(Boolean, default=False)
    decision_due_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    selected_quotation_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    hospital_confirmed: Mapped[bool] = mapped_column(Boolean, default=False)
    hospital_confirmation_ref: Mapped[str] = mapped_column(String(200), default="")

    travel_checklist: Mapped[dict] = mapped_column(JSON, default=dict)
    arrival_date: Mapped[str] = mapped_column(String(20), default="")
    travel_notes: Mapped[str] = mapped_column(Text, default="")
    discharge_date: Mapped[str] = mapped_column(String(20), default="")
    final_bill_amount: Mapped[float | None] = mapped_column(Float, nullable=True)
    billing_reconciled: Mapped[bool] = mapped_column(Boolean, default=False)

    feedback_rating: Mapped[int | None] = mapped_column(Integer, nullable=True)
    feedback_comment: Mapped[str] = mapped_column(Text, default="")
    outcome: Mapped[str] = mapped_column(Text, default="")

    closure_type: Mapped[str] = mapped_column(String(30), default="")
    closed_reason: Mapped[str] = mapped_column(Text, default="")
    closed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)

    patient = relationship("Patient", back_populates="cases")
    owner = relationship("User", foreign_keys=[owner_id])
    local_coordinator = relationship("User", foreign_keys=[local_coordinator_id])
    documents = relationship("Document", back_populates="case", order_by="Document.id.desc()")
    reviews = relationship("ClinicalReview", back_populates="case", order_by="ClinicalReview.id.desc()")
    submissions = relationship("HospitalSubmission", back_populates="case", order_by="HospitalSubmission.id")
    quotations = relationship("Quotation", back_populates="case", order_by="Quotation.id")
    payments = relationship("Payment", back_populates="case", order_by="Payment.id.desc()")
    invoices = relationship("Invoice", back_populates="case", order_by="Invoice.id.desc()")
    consultations = relationship("Consultation", back_populates="case", order_by="Consultation.id.desc()")
    updates = relationship("TreatmentUpdate", back_populates="case", order_by="TreatmentUpdate.id.desc()")
    followups = relationship("FollowUp", back_populates="case", order_by="FollowUp.due_at")
    notes = relationship("Note", back_populates="case", order_by="Note.id.desc()")
    tasks = relationship("Task", back_populates="case", order_by="Task.id.desc()")
    messages = relationship("Message", back_populates="case", order_by="Message.id.desc()")
    call_sessions = relationship("CallSession", back_populates="case", order_by="CallSession.id.desc()")
    enquiries = relationship("Enquiry", foreign_keys="Enquiry.case_id", viewonly=True)

    @property
    def is_closed(self) -> bool:
        return self.step >= 13

    @property
    def on_hold(self) -> bool:
        return bool(self.hold_status)


class Document(Base):
    __tablename__ = "documents"
    id: Mapped[int] = mapped_column(primary_key=True)
    case_id: Mapped[int] = mapped_column(ForeignKey("cases.id"))
    category: Mapped[str] = mapped_column(String(80))
    filename: Mapped[str] = mapped_column(String(255))
    stored_name: Mapped[str] = mapped_column(String(255))
    content_type: Mapped[str] = mapped_column(String(120), default="application/octet-stream")
    size: Mapped[int] = mapped_column(Integer, default=0)
    review_status: Mapped[str] = mapped_column(String(30), default="received")
    uploaded_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    uploaded_by_patient: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    case = relationship("Case", back_populates="documents")
    uploaded_by = relationship("User")


class ClinicalReview(Base):
    __tablename__ = "clinical_reviews"
    id: Mapped[int] = mapped_column(primary_key=True)
    case_id: Mapped[int] = mapped_column(ForeignKey("cases.id"))
    physician_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    decision: Mapped[str] = mapped_column(String(30))
    notes: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    case = relationship("Case", back_populates="reviews")
    physician = relationship("User")


class HospitalSubmission(Base):
    __tablename__ = "hospital_submissions"
    id: Mapped[int] = mapped_column(primary_key=True)
    case_id: Mapped[int] = mapped_column(ForeignKey("cases.id"))
    hospital_id: Mapped[int] = mapped_column(ForeignKey("hospitals.id"))
    status: Mapped[str] = mapped_column(String(40), default="sent")
    submitted_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    sla_due_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    responded_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    response_notes: Mapped[str] = mapped_column(Text, default="")
    overdue_flagged: Mapped[bool] = mapped_column(Boolean, default=False)

    case = relationship("Case", back_populates="submissions")
    hospital = relationship("Hospital")


class Quotation(Base):
    __tablename__ = "quotations"
    id: Mapped[int] = mapped_column(primary_key=True)
    ref: Mapped[str] = mapped_column(String(30), default="")
    case_id: Mapped[int] = mapped_column(ForeignKey("cases.id"))
    hospital_id: Mapped[int] = mapped_column(ForeignKey("hospitals.id"))
    status: Mapped[str] = mapped_column(String(40), default="Draft")
    currency: Mapped[str] = mapped_column(String(8), default="USD")
    valid_until: Mapped[str] = mapped_column(String(20), default="")
    inclusions: Mapped[str] = mapped_column(Text, default="")
    exclusions: Mapped[str] = mapped_column(Text, default="")
    qc_notes: Mapped[str] = mapped_column(Text, default="")
    created_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    case = relationship("Case", back_populates="quotations")
    hospital = relationship("Hospital")
    lines = relationship("QuoteLine", back_populates="quotation", cascade="all, delete-orphan", order_by="QuoteLine.id")

    @property
    def total(self) -> float:
        return round(sum(line.amount for line in self.lines), 2)

    def subtotal(self, category: str) -> float:
        return round(sum(line.amount for line in self.lines if line.category == category), 2)


class QuoteLine(Base):
    __tablename__ = "quote_lines"
    id: Mapped[int] = mapped_column(primary_key=True)
    quotation_id: Mapped[int] = mapped_column(ForeignKey("quotations.id"))
    description: Mapped[str] = mapped_column(String(255))
    category: Mapped[str] = mapped_column(String(30), default="hospital")  # hospital | wcg_fee | third_party
    cost_type: Mapped[str] = mapped_column(String(20), default="confirmed")  # confirmed | indicative
    amount: Mapped[float] = mapped_column(Float, default=0)

    quotation = relationship("Quotation", back_populates="lines")


class Consultation(Base):
    """Paid medical consultation - distinct from the free coordinator call and free hospital review."""
    __tablename__ = "consultations"
    id: Mapped[int] = mapped_column(primary_key=True)
    case_id: Mapped[int] = mapped_column(ForeignKey("cases.id"))
    doctor_name: Mapped[str] = mapped_column(String(160))
    specialty: Mapped[str] = mapped_column(String(80), default="")
    fee: Mapped[float] = mapped_column(Float, default=0)
    currency: Mapped[str] = mapped_column(String(8), default="USD")
    payment_status: Mapped[str] = mapped_column(String(20), default="pending")
    appointment_at: Mapped[str] = mapped_column(String(30), default="")
    status: Mapped[str] = mapped_column(String(20), default="requested")
    notes: Mapped[str] = mapped_column(Text, default="")
    requested_by_patient: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    patient_request: Mapped[str] = mapped_column(Text, default="", server_default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    case = relationship("Case", back_populates="consultations")


class Payment(Base):
    __tablename__ = "payments"
    id: Mapped[int] = mapped_column(primary_key=True)
    case_id: Mapped[int] = mapped_column(ForeignKey("cases.id"))
    kind: Mapped[str] = mapped_column(String(30), default="deposit")
    amount: Mapped[float] = mapped_column(Float, default=0)
    currency: Mapped[str] = mapped_column(String(8), default="USD")
    reference: Mapped[str] = mapped_column(String(120), default="")
    verified: Mapped[bool] = mapped_column(Boolean, default=False)
    verified_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    # manual = recorded by finance (bank transfer etc.); online = paid by the patient in the patient portal
    method: Mapped[str] = mapped_column(String(20), default="manual", server_default="manual")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    case = relationship("Case", back_populates="payments")
    verified_by = relationship("User")


class Invoice(Base):
    __tablename__ = "invoices"
    id: Mapped[int] = mapped_column(primary_key=True)
    ref: Mapped[str] = mapped_column(String(30), default="")
    case_id: Mapped[int] = mapped_column(ForeignKey("cases.id"))
    amount: Mapped[float] = mapped_column(Float, default=0)
    currency: Mapped[str] = mapped_column(String(8), default="USD")
    status: Mapped[str] = mapped_column(String(20), default="issued")
    notes: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    case = relationship("Case", back_populates="invoices")


class TreatmentUpdate(Base):
    __tablename__ = "treatment_updates"
    id: Mapped[int] = mapped_column(primary_key=True)
    case_id: Mapped[int] = mapped_column(ForeignKey("cases.id"))
    author_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    kind: Mapped[str] = mapped_column(String(20), default="daily")  # daily | complication | family
    text: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    case = relationship("Case", back_populates="updates")
    author = relationship("User")


class FollowUp(Base):
    __tablename__ = "followups"
    id: Mapped[int] = mapped_column(primary_key=True)
    case_id: Mapped[int] = mapped_column(ForeignKey("cases.id"))
    label: Mapped[str] = mapped_column(String(80))
    due_at: Mapped[datetime] = mapped_column(DateTime)
    done: Mapped[bool] = mapped_column(Boolean, default=False)
    done_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    notes: Mapped[str] = mapped_column(Text, default="")
    reminded: Mapped[bool] = mapped_column(Boolean, default=False)

    case = relationship("Case", back_populates="followups")


class Note(Base):
    """Internal staff note - never visible to the patient."""
    __tablename__ = "notes"
    id: Mapped[int] = mapped_column(primary_key=True)
    case_id: Mapped[int] = mapped_column(ForeignKey("cases.id"))
    author_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    text: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    case = relationship("Case", back_populates="notes")
    author = relationship("User")


class Task(Base):
    __tablename__ = "tasks"
    id: Mapped[int] = mapped_column(primary_key=True)
    case_id: Mapped[int | None] = mapped_column(ForeignKey("cases.id"), nullable=True)
    title: Mapped[str] = mapped_column(String(255))
    assignee_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    created_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    due_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    status: Mapped[str] = mapped_column(String(20), default="open")  # open | done | cancelled
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    case = relationship("Case", back_populates="tasks")
    assignee = relationship("User", foreign_keys=[assignee_id])


class Message(Base):
    """Patient communication log (outbound notifications and logged contacts)."""
    __tablename__ = "messages"
    id: Mapped[int] = mapped_column(primary_key=True)
    case_id: Mapped[int | None] = mapped_column(ForeignKey("cases.id"), nullable=True)
    patient_id: Mapped[int] = mapped_column(ForeignKey("patients.id"))
    channel: Mapped[str] = mapped_column(String(20), default="email")
    direction: Mapped[str] = mapped_column(String(10), default="out")
    subject: Mapped[str] = mapped_column(String(200), default="")
    body: Mapped[str] = mapped_column(Text, default="")
    # True for notifications sent to the patient; staff contact-log summaries stay internal.
    visible_to_patient: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    read_by_patient: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    author_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    case = relationship("Case", back_populates="messages")
    author = relationship("User")


class StaffNotification(Base):
    __tablename__ = "staff_notifications"
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    text: Mapped[str] = mapped_column(String(400))
    link: Mapped[str] = mapped_column(String(200), default="")
    read: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class PatientNotification(Base):
    __tablename__ = "patient_notifications"
    id: Mapped[int] = mapped_column(primary_key=True)
    patient_id: Mapped[int] = mapped_column(ForeignKey("patients.id"), index=True)
    case_id: Mapped[int | None] = mapped_column(ForeignKey("cases.id"), nullable=True, index=True)
    case_ref: Mapped[str] = mapped_column(String(30), default="")
    event_type: Mapped[str] = mapped_column(String(40), default="info")
    title: Mapped[str] = mapped_column(String(200))
    body: Mapped[str] = mapped_column(String(500), default="")
    link_tab: Mapped[str] = mapped_column(String(30), default="dashboard")
    is_read: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class CallSession(Base):
    """Encrypted WebRTC audio/video call linked to a Case.
    Strictly distinguishes free coordinator calls from paid clinical consultations."""
    __tablename__ = "call_sessions"
    id: Mapped[int] = mapped_column(primary_key=True)
    case_id: Mapped[int] = mapped_column(ForeignKey("cases.id"), index=True)
    consultation_id: Mapped[int | None] = mapped_column(ForeignKey("consultations.id"), nullable=True)
    call_type: Mapped[str] = mapped_column(String(30), default="coordinator_call")  # coordinator_call | paid_consultation
    mode: Mapped[str] = mapped_column(String(10), default="video")  # audio | video
    room_name: Mapped[str] = mapped_column(String(80), unique=True, index=True)
    initiated_by_role: Mapped[str] = mapped_column(String(30), default="coordinator")
    initiated_by_user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    status: Mapped[str] = mapped_column(String(20), default="ringing")  # ringing | scheduled | active | completed | missed | cancelled
    schedule_status: Mapped[str] = mapped_column(String(30), default="", server_default="")  # pending_patient | confirmed | reschedule_requested
    reschedule_note: Mapped[str] = mapped_column(Text, default="", server_default="")
    agenda: Mapped[str] = mapped_column(String(300), default="", server_default="")
    scheduled_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    ended_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    duration_seconds: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    outcome_notes: Mapped[str] = mapped_column(Text, default="", server_default="")
    internal_notes: Mapped[str] = mapped_column(Text, default="", server_default="")
    recording_enabled: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    case = relationship("Case", back_populates="call_sessions")
    initiated_by = relationship("User", foreign_keys=[initiated_by_user_id])


class AuditLog(Base):
    __tablename__ = "audit_log"
    id: Mapped[int] = mapped_column(primary_key=True)
    at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)
    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    actor: Mapped[str] = mapped_column(String(160), default="system")
    action: Mapped[str] = mapped_column(String(60))
    entity: Mapped[str] = mapped_column(String(40), default="")
    entity_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    case_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    detail: Mapped[str] = mapped_column(Text, default="")
    ip: Mapped[str] = mapped_column(String(64), default="", server_default="")
