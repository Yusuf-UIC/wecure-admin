"""What a patient owes and pays in the patient portal.

Three things can be paid online:
- the booking deposit, once the patient has chosen a hospital (a share of the chosen option, set in Settings)
- a paid medical consultation, once the coordinator has set the fee
- an invoice finance has issued

Amounts are always worked out here on the server from the case, never taken from the browser.

WCG_PAYMENTS=demo uses a built-in test checkout: nothing is charged and no card details are asked for.
For live payments, replace `charge()` with a call to your card gateway's hosted checkout (Stripe, Adyen,
Checkout.com...) and record the payment from the gateway's signed webhook, so card details never touch
these servers.
"""
import secrets
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import config
from .models import Case, Consultation, Invoice, Patient, Payment, Quotation
from .services import WorkflowError, audit, get_setting, message_patient, notify, users_with_role

KIND_LABELS = {"deposit": "Booking deposit", "balance": "Invoice payment", "consultation": "Consultation fee",
               "refund": "Refund"}


@dataclass
class Due:
    key: str            # deposit-<case id> | consultation-<id> | invoice-<id>
    kind: str           # payment kind recorded when paid
    case: Case
    label: str
    detail: str
    amount: float
    currency: str


def enabled() -> bool:
    return config.PAYMENTS_MODE == "demo"


def deposit_percent(db: Session) -> int:
    try:
        return min(100, max(1, int(get_setting(db, "deposit_percent"))))
    except (TypeError, ValueError):
        return 20


def _deposit(db: Session, case: Case) -> Due | None:
    if case.is_closed or case.step < 7 or not case.selected_quotation_id:
        return None
    if any(p.kind == "deposit" for p in case.payments):  # paid online, or recorded by finance
        return None
    q = db.get(Quotation, case.selected_quotation_id)
    if not q or q.case_id != case.id or q.total <= 0:
        return None
    pct = deposit_percent(db)
    return Due(f"deposit-{case.id}", "deposit", case, "Booking deposit",
               f"{pct}% of your chosen option at {q.hospital.name} ({q.currency} {q.total:,.2f}). "
               "The balance is settled with the hospital as agreed in your option.",
               round(q.total * pct / 100, 2), q.currency)


def dues_for_case(db: Session, case: Case) -> list[Due]:
    dues = []
    d = _deposit(db, case)
    if d:
        dues.append(d)
    for c in case.consultations:
        if c.fee and c.fee > 0 and c.payment_status == "pending" and c.status in ("requested", "confirmed"):
            dues.append(Due(f"consultation-{c.id}", "consultation", case, "Consultation fee",
                            f"{c.doctor_name}{' · ' + c.specialty if c.specialty else ''}", round(c.fee, 2),
                            c.currency))
    for inv in case.invoices:
        if inv.status == "issued" and inv.amount > 0:
            dues.append(Due(f"invoice-{inv.id}", "balance", case, f"Invoice {inv.ref}", inv.notes or "Final invoice",
                            round(inv.amount, 2), inv.currency))
    return dues


def dues_for_patient(db: Session, patient: Patient) -> list[Due]:
    return [d for case in patient.cases for d in dues_for_case(db, case)]


def find_due(db: Session, patient: Patient, key: str) -> Due | None:
    """The item behind a key, only if it belongs to this patient and is still unpaid."""
    kind, _, raw = (key or "").partition("-")
    if not raw.isdigit():
        return None
    obj_id = int(raw)
    case = None
    if kind == "deposit":
        case = db.get(Case, obj_id)
    elif kind == "consultation":
        c = db.get(Consultation, obj_id)
        case = c.case if c else None
    elif kind == "invoice":
        inv = db.get(Invoice, obj_id)
        case = inv.case if inv else None
    if not case or case.patient_id != patient.id:
        return None
    return next((d for d in dues_for_case(db, case) if d.key == key), None)


def charge(due: Due) -> str:
    """Take the money and return the gateway's reference. Demo: nothing is charged."""
    if not enabled():
        raise WorkflowError("Online payment is not available. Your coordinator will send payment details.")
    return "DEMO-" + secrets.token_hex(6).upper()


def pay(db: Session, patient: Patient, key: str, ip: str = "") -> Payment:
    # Lock the case row so two clicks (or two tabs) cannot pay the same item twice.
    kind, _, raw = (key or "").partition("-")
    due = find_due(db, patient, key)
    if due:
        db.execute(select(Case.id).where(Case.id == due.case.id).with_for_update())
        db.expire(due.case)
        due = find_due(db, patient, key)
    if not due:
        raise WorkflowError("This payment is not due any more. It may already be paid - check Payments & billing.")
    reference = charge(due)
    p = Payment(case_id=due.case.id, kind=due.kind, amount=due.amount, currency=due.currency, reference=reference,
                verified=True, method="online")
    db.add(p)
    if kind == "consultation":
        db.get(Consultation, int(raw)).payment_status = "paid"
    elif kind == "invoice":
        db.get(Invoice, int(raw)).status = "paid"
    db.flush()
    audit(db, None, "payment_received_online", "payment", p.id, due.case.id,
          f"{due.label} {due.currency} {due.amount:,.2f} ref {reference}", actor=f"{patient.name} (patient portal)",
          ip=ip)
    case = due.case
    notify(db, users_with_role(db, "finance") + ([case.owner] if case.owner else []),
           f"{case.ref}: {patient.name} paid {due.label.lower()} online ({due.currency} {due.amount:,.2f})",
           f"/cases/{case.id}#payments")
    message_patient(db, case, "Payment received",
                    f"Thank you - we have received your payment of {due.currency} {due.amount:,.2f} "
                    f"({due.label.lower()}). Your receipt is in Payments & billing, reference {reference}.")
    return p


def history(patient: Patient) -> list[Payment]:
    return sorted((p for c in patient.cases for p in c.payments), key=lambda p: p.created_at, reverse=True)
