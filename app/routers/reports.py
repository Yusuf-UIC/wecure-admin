"""Operational reporting for managers (spec phase 3: "advanced notifications and reporting")."""
from collections import Counter, defaultdict
from datetime import timedelta

from fastapi import APIRouter, Depends, Request
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..db import get_db
from ..models import AuditLog, Case, Enquiry, HospitalSubmission, Invoice, Payment, User, utcnow
from ..security import require_roles
from ..workflow import CLOSED_STEP, ENTRY_POINTS, PATIENT_STAGES, patient_stage
from .ui import render

router = APIRouter(include_in_schema=False)

PERIODS = {"30": 30, "90": 90, "365": 365, "all": None}


def _days(a, b) -> float:
    return (b - a).total_seconds() / 86400


@router.get("/reports")
def reports(request: Request, period: str = "90", db: Session = Depends(get_db),
            user: User = Depends(require_roles("admin", "manager"))):
    days = PERIODS.get(period, 90)
    since = utcnow() - timedelta(days=days) if days else None

    def in_period(stmt, col):
        return stmt.where(col >= since) if since else stmt

    enquiries = list(db.scalars(in_period(select(Enquiry), Enquiry.created_at)))
    cases = list(db.scalars(in_period(select(Case), Case.created_at)))
    open_cases = list(db.scalars(select(Case).where(Case.step < CLOSED_STEP)))

    by_source = Counter(ENTRY_POINTS.get(e.source_page, e.source_page) for e in enquiries)
    by_campaign = Counter(e.campaign for e in enquiries if e.campaign)
    returning = sum(1 for c in cases if c.patient and min(x.id for x in c.patient.cases) != c.id)
    closed = [c for c in cases if c.is_closed]
    closures = Counter(c.closure_type or "closed" for c in closed)
    completed = closures.get("completed", 0)
    booked = sum(1 for c in cases if c.step >= 7 and c.closure_type in ("", "completed"))
    ratings = [c.feedback_rating for c in cases if c.feedback_rating]

    # Time from case creation to key milestones, from the audit trail.
    case_ids = {c.id: c for c in cases}
    milestones = {"options_published": "Options shared", "patient_accepted": "Option accepted",
                  "case_closed": "Case closed"}
    durations = defaultdict(list)
    if case_ids:
        for a in db.scalars(select(AuditLog).where(AuditLog.action.in_(milestones),
                                                   AuditLog.case_id.in_(case_ids))):
            durations[milestones[a.action]].append(_days(case_ids[a.case_id].created_at, a.at))
    first_contact = []
    for c in cases:
        ts = [m.created_at for m in c.messages if m.author_id] + \
             [a.at for a in db.scalars(select(AuditLog).where(AuditLog.case_id == c.id,
                                                              AuditLog.action == "contact_logged").limit(1))]
        if ts:
            first_contact.append(_days(c.created_at, min(ts)) * 24)

    # Hospital performance (free case review SLA tracked per submission).
    subs = list(db.scalars(in_period(select(HospitalSubmission), HospitalSubmission.submitted_at)))
    hosp = defaultdict(lambda: {"sent": 0, "responded": 0, "declined": 0, "overdue": 0, "days": [], "accepted": 0})
    for s in subs:
        h = hosp[s.hospital.name]
        h["sent"] += 1
        if s.responded_at:
            h["responded"] += 1
            h["days"].append(_days(s.submitted_at, s.responded_at))
        h["declined"] += s.status == "unable_to_accept"
        h["overdue"] += s.overdue_flagged
    for c in cases:
        for q in c.quotations:
            if q.status == "Accepted":
                hosp[q.hospital.name]["accepted"] += 1

    # Coordinator workload (current).
    load = defaultdict(lambda: {"open": 0, "escalated": 0, "hold": 0})
    for c in open_cases:
        name = c.owner.name if c.owner else "Unassigned"
        load[name]["open"] += 1
        load[name]["escalated"] += c.escalated
        load[name]["hold"] += c.on_hold

    payments = list(db.scalars(in_period(select(Payment).where(Payment.verified.is_(True)), Payment.created_at)))
    revenue = defaultdict(float)
    for p in payments:
        revenue[(p.kind, p.currency)] += p.amount
    invoices = list(db.scalars(in_period(select(Invoice), Invoice.created_at)))
    invoiced = defaultdict(float)
    for i in invoices:
        invoiced[i.currency] += i.amount

    avg = lambda xs: round(sum(xs) / len(xs), 1) if xs else None  # noqa: E731
    return render(
        request, "reports.html", user, db, period=period, periods=PERIODS,
        kpi={"enquiries": len(enquiries), "cases": len(cases), "open": len(open_cases),
             "completed": completed, "booked": booked, "returning": returning,
             "conversion": round(100 * booked / len(cases)) if cases else 0,
             "rating": avg(ratings), "first_contact_h": avg(first_contact),
             "escalated": sum(c.escalated for c in open_cases), "hold": sum(c.on_hold for c in open_cases)},
        by_source=by_source.most_common(), by_campaign=by_campaign.most_common(10),
        stages=Counter(patient_stage(c) for c in open_cases), stage_order=PATIENT_STAGES,
        closures=closures.most_common(), durations={k: avg(v) for k, v in durations.items()},
        hospitals=sorted(((n, {**v, "avg_days": avg(v["days"])}) for n, v in hosp.items()), key=lambda x: -x[1]["sent"]),
        load=sorted(load.items(), key=lambda x: -x[1]["open"]),
        revenue=sorted(revenue.items()), invoiced=sorted(invoiced.items()),
    )
